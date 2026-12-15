"""
apps/inventory/services.py

Keeps the `inventory` table (per-library, per-book aggregate counts)
in sync with the real source of truth: individual rows in
`book_copies`. This implements the HYBRID strategy chosen for this
app:

  1. sync_inventory() / sync_inventory_for_copy() / sync_inventory_many()
     are called EXPLICITLY, right after any book_copies write that
     could change the counts — checkout, return, create, bulk-update,
     CSV import, reservation claim/release. This keeps numbers correct
     in real time for the overwhelming majority of requests, matching
     the same "explicit call, not a signal" convention already used by
     apps/reservations/services.py.

  2. reconcile_all_inventory() (see apps/inventory/tasks.py for the
     scheduled Celery job that calls it) recomputes EVERY inventory
     row from scratch. It's a safety net for the one thing explicit
     calls can never catch: deleting a Book or Library cascades onto
     book_copies entirely inside PostgreSQL (ON DELETE CASCADE) —
     Django never runs any Python for those rows individually, so
     nothing explicit ever fires for them.

DESIGN CHOICE — recompute, not increment:
    sync_inventory() always derives its numbers from a fresh aggregate
    query over book_copies; it never adds/subtracts a delta from the
    previous count. That makes it IDEMPOTENT and SELF-HEALING — calling
    it twice, out of order, or after a previous call was missed always
    leaves the row in the one genuinely correct state. A delta/F()-
    expression version would be marginally cheaper per call, but any
    missed or double-counted call would drift forever. Not worth that
    risk given how small a (library, book) group of copies actually is
    (typically single digits to a few dozen rows) — an indexed
    aggregate over that many rows is cheap every time.
"""
from django.db import transaction
from django.db.models import Count, Q

from .models import Inventory
import logging

logger = logging.getLogger(__name__)


def sync_inventory(library_id, book_id):
    """
    Recomputes and saves the inventory row for ONE (library, book)
    pair, from the CURRENT state of book_copies. Safe to call as often
    as you like — every call is authoritative, not additive.
    """
    # Imported inside the function, not at module level: book_copies
    # doesn't import inventory, so importing BookCopy lazily here
    # avoids forcing an import order between the two apps.
    from apps.book_copies.models import BookCopy

    with transaction.atomic():
        # select_for_update() locks (or creates) this ONE inventory
        # row, so two concurrent syncs for the same pair — e.g. a
        # checkout and a return landing at nearly the same instant —
        # serialize instead of racing to overwrite each other's result.
        inventory, _created = Inventory.objects.select_for_update().get_or_create(
            library_id=library_id,
            book_id=book_id,
        )

        counts = BookCopy.objects.filter(
            library_id=library_id, book_id=book_id
        ).aggregate(
            total=Count("id"),
            available=Count("id", filter=Q(status=BookCopy.STATUS_AVAILABLE)),
            borrowed=Count("id", filter=Q(status=BookCopy.STATUS_BORROWED)),
            reserved=Count("id", filter=Q(status=BookCopy.STATUS_RESERVED)),
        )

        inventory.total_copies = counts["total"] or 0
        inventory.available_copies = counts["available"] or 0
        inventory.borrowed_copies = counts["borrowed"] or 0
        inventory.reserved_copies = counts["reserved"] or 0
        inventory.save(
            update_fields=[
                "total_copies",
                "available_copies",
                "borrowed_copies",
                "reserved_copies",
                "updated_at",
            ]
        )

    return inventory

def sync_inventory_pairs(pairs):
    """
    Syncs inventory for a set of (library_id, book_id) pairs, ONE AT A
    TIME, in sorted order — and meant to be called AFTER the caller's
    transaction.atomic() block has committed.

    WHY AFTER THE COMMIT
    --------------------
    sync_inventory() locks the title's inventory row. Called from inside
    a big atomic block (a checkout, a return, a 200-loan bulk update) the
    row stays locked until the WHOLE block commits, so every other
    checkout or return of the same title waits for it, and two requests
    that touch the same two titles can deadlock. Called here, after the
    commit, each sync is its own tiny transaction: the lock is held for a
    few milliseconds and never together with another lock.

    This is safe because sync_inventory() RECOMPUTES from book_copies
    (see the module docstring) instead of adding a delta — running it a
    moment after the commit gives the same answer.

    If a sync fails (a database hiccup), the loan/return has ALREADY been
    committed, so we must not turn that into a 500 for the client. The
    error is logged, and the next sync of that title or the scheduled
    reconcile_all_inventory() job repairs the counts.
    """
    for library_id, book_id in sorted(pairs, key=lambda pair: (str(pair[0]), str(pair[1]))):
        try:
            sync_inventory(library_id, book_id)
        except Exception:
            logger.exception("inventory sync failed for library=%s book=%s", library_id, book_id)


def sync_inventory_for_copy(book_copy):
    """
    Convenience wrapper for the common single-copy case — e.g. right
    after one checkout or return changes one book_copy's status.
    """
    return sync_inventory(book_copy.library_id, book_copy.book_id)


# How many (library, book) pairs one batched recount handles at a time.
# Each chunk is its own short transaction, so a huge import never holds
# thousands of inventory-row locks at once.
BATCH_SYNC_CHUNK_SIZE = 200


def sync_inventory_batch(pairs):
    """
    Recounts the inventory rows of MANY (library, book) pairs in a few
    queries, instead of ~8 queries per pair like sync_inventory_pairs().
    Same rules as sync_inventory_pairs(): call it AFTER your transaction
    has committed, and it logs a failure instead of raising (the data is
    already saved; the nightly reconcile job repairs the counts).

    Per chunk of up to BATCH_SYNC_CHUNK_SIZE pairs, inside one short
    transaction:
      1. Lock the existing inventory rows, sorted by (library, book).
         The fixed order means two batches can never deadlock, and the
         lock makes a concurrent recount of the same row wait.
      2. Count the copies of every pair in ONE grouped query. This runs
         AFTER the locks are held, so it sees every change committed
         before them (same reasoning as sync_inventory()).
      3. Write every row with ONE "upsert" (INSERT ... ON CONFLICT
         (library_id, book_id) DO UPDATE): rows that exist are
         overwritten, missing ones are created. That relies on the
         uq_inventory_library_book unique constraint.

    The numbers are RECOMPUTED from book_copies, never adjusted by a
    delta, so this is as self-healing as sync_inventory(). A pair with
    no copies gets a row of zeros, like sync_inventory() gives it.
    """
    from apps.book_copies.models import BookCopy
    from django.utils import timezone

    ordered = sorted(set(pairs), key=lambda pair: (str(pair[0]), str(pair[1])))
    for start in range(0, len(ordered), BATCH_SYNC_CHUNK_SIZE):
        chunk = ordered[start:start + BATCH_SYNC_CHUNK_SIZE]
        try:
            _sync_inventory_chunk(chunk, BookCopy, timezone.now())
        except Exception:
            logger.exception("batched inventory sync failed for %d pairs", len(chunk))


def _sync_inventory_chunk(chunk, BookCopy, now):
    """One chunk of sync_inventory_batch(): lock, count, upsert."""
    in_chunk = Q()
    for library_id, book_id in chunk:
        in_chunk |= Q(library_id=library_id, book_id=book_id)

    with transaction.atomic():
        # 1. Lock existing rows in a fixed order.
        list(
            Inventory.objects.select_for_update()
            .filter(in_chunk)
            .order_by("library_id", "book_id")
            .values_list("pk", flat=True)
        )

        # 2. One grouped count for the whole chunk.
        counts = {
            (row["library_id"], row["book_id"]): row
            for row in (
                BookCopy.objects.filter(in_chunk)
                .values("library_id", "book_id")
                .annotate(
                    total=Count("id"),
                    available=Count("id", filter=Q(status=BookCopy.STATUS_AVAILABLE)),
                    borrowed=Count("id", filter=Q(status=BookCopy.STATUS_BORROWED)),
                    reserved=Count("id", filter=Q(status=BookCopy.STATUS_RESERVED)),
                )
                .order_by()
            )
        }

        # 3. One upsert for the whole chunk.
        rows = []
        for library_id, book_id in chunk:
            row = counts.get((library_id, book_id), {})
            rows.append(Inventory(
                library_id=library_id,
                book_id=book_id,
                total_copies=row.get("total", 0),
                available_copies=row.get("available", 0),
                borrowed_copies=row.get("borrowed", 0),
                reserved_copies=row.get("reserved", 0),
                updated_at=now,
            ))
        Inventory.objects.bulk_create(
            rows,
            update_conflicts=True,
            unique_fields=["library", "book"],
            update_fields=[
                "total_copies", "available_copies", "borrowed_copies",
                "reserved_copies", "updated_at",
            ],
        )


def sync_inventory_many(pairs):
    """
    Call once, after a BATCH of book_copies writes, with the set of
    DISTINCT (library_id, book_id) pairs touched during that batch —
    e.g. from a bulk-create, bulk-update, or CSV import. This is what
    keeps a 500-copy request down to a handful of sync calls (one per
    distinct book/library combination actually touched) instead of
    500 redundant recomputes of the same few rows.

    `pairs` is any iterable of (library_id, book_id) tuples, typically
    built with a set() while looping over the affected copies:

        touched_pairs = {(c.library_id, c.book_id) for c in copies}
        sync_inventory_many(touched_pairs)
    """
    for library_id, book_id in pairs:
        sync_inventory(library_id, book_id)


def reconcile_all_inventory():
    """
    Recomputes EVERY inventory row that should exist, from scratch.
    Used by both the scheduled Celery task (apps/inventory/tasks.py)
    and the `reconcile_inventory` management command, so there's a
    single definition of "correct" shared between the automatic and
    manual paths.

    Walks every DISTINCT (library, book) pair that currently has at
    least one book_copies row — not just pairs with an existing
    Inventory row — so a combination that has never been synced (its
    first copy added before this system existed, or a sync call that
    failed silently) still gets an inventory row created here.

    Returns the number of (library, book) pairs reconciled.
    """
    from apps.book_copies.models import BookCopy

    distinct_pairs = BookCopy.objects.values_list(
        "library_id", "book_id"
    ).distinct()

    reconciled = 0
    for library_id, book_id in distinct_pairs.iterator():
        sync_inventory(library_id, book_id)
        reconciled += 1

    return reconciled