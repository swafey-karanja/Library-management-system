"""
apps/inventory/services.py

Keeps the `inventory` table (per-library, per-book aggregate counts)
in sync with the real source of truth: individual rows in
`book_copies`. This implements the HYBRID strategy chosen for this
app:

  1. sync_inventory_pairs() (a few titles) and sync_inventory_batch()
     (many titles, a few queries in total) are called EXPLICITLY, AFTER
     the transaction of any book_copies write that could change the
     counts — checkout, return, create, bulk-update, CSV import,
     reservation claim/release. (sync_inventory_for_copy() is used by
     set_copy_status() in apps/book_copies/services.py.) This keeps numbers correct
     in real time for the overwhelming majority of requests, matching
     the same "explicit call, not a signal" convention already used by
     apps/reservations/services.py.

  2. reconcile_all_inventory(), run every night by the Celery task in
     apps/inventory/tasks.py, recomputes EVERY inventory row from
     scratch. It's the safety net for what explicit calls can miss: a
     sync that failed after its request had committed (only logged),
     and rows changed directly in the database. (There is no management
     command for it; to run it by hand:
         python manage.py shell -c "from apps.inventory.services import reconcile_all_inventory; print(reconcile_all_inventory())"
     )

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
from django.db import ProgrammingError, transaction
from django.db.models import Count, Q

from .models import Inventory
import logging

logger = logging.getLogger(__name__)


def _lock_single_row(library_id, book_id):
    """
    Lock and return THE inventory row of (library, book), creating it if
    there is none. Call inside transaction.atomic().

    WHY NOT JUST get_or_create()
    The table had no unique rule on (library_id, book_id) until
    sql/inventory_unique.sql, so two requests at the same moment could
    each create a row. get_or_create() then raised MultipleObjectsReturned
    on EVERY later sync of that title, so its counts froze for good. Here,
    if a pair has more than one row, the extra rows are deleted (they hold
    only counts, which the caller recomputes from book_copies anyway), so
    the title repairs itself on its next sync.

    Once the SQL file has been run there can't be duplicates any more, and
    if two requests race to create the first row, the database refuses
    the second INSERT; get_or_create() notices that and returns the row
    the other request created.
    """
    rows = list(
        Inventory.objects.select_for_update()
        .filter(library_id=library_id, book_id=book_id)
        .order_by("id")
    )
    if not rows:
        inventory, _created = Inventory.objects.get_or_create(
            library_id=library_id, book_id=book_id
        )
        return Inventory.objects.select_for_update().get(pk=inventory.pk)
    keep, extra = rows[0], rows[1:]
    if extra:
        logger.warning(
            "inventory: %d duplicate row(s) for library=%s book=%s removed "
            "(run sql/inventory_unique.sql to prevent this)",
            len(extra), library_id, book_id,
        )
        Inventory.objects.filter(pk__in=[row.pk for row in extra]).delete()
    return keep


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
        inventory = _lock_single_row(library_id, book_id)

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
    failed = 0
    for library_id, book_id in sorted(pairs, key=lambda pair: (str(pair[0]), str(pair[1]))):
        try:
            sync_inventory(library_id, book_id)
        except Exception:
            logger.exception("inventory sync failed for library=%s book=%s", library_id, book_id)
            failed += 1
    return failed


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


def sync_inventory_batch(pairs, chunk_size=BATCH_SYNC_CHUNK_SIZE):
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
         uq_inventory_library_book unique index (sql/inventory_unique.sql).
         If it is missing, Postgres refuses the upsert; then this falls
         back to recounting the chunk one pair at a time (slower, but the
         counts are still right) and logs a warning saying so.

    The numbers are RECOMPUTED from book_copies, never adjusted by a
    delta, so this is as self-healing as sync_inventory(). A pair with
    no copies gets a row of zeros, like sync_inventory() gives it.

    Returns how many pairs could NOT be recounted (0 when all went well).
    """
    from apps.book_copies.models import BookCopy
    from django.utils import timezone

    failed = 0
    ordered = sorted(set(pairs), key=lambda pair: (str(pair[0]), str(pair[1])))
    for start in range(0, len(ordered), chunk_size):
        chunk = ordered[start:start + chunk_size]
        try:
            _sync_inventory_chunk(chunk, BookCopy, timezone.now())
        except ProgrammingError:
            # "there is no unique or exclusion constraint matching the ON
            # CONFLICT specification": the unique index isn't there yet.
            # Before, this was only logged and the counts were simply not
            # updated. Now the chunk is recounted pair by pair instead.
            logger.warning(
                "inventory: batched recount needs the unique index from "
                "sql/inventory_unique.sql; recounting %d pair(s) one by one",
                len(chunk),
            )
            failed += sync_inventory_pairs(chunk)
        except Exception:
            # Logged, and the loop carries on with the next chunk: one bad
            # chunk must not stop the rest from being recounted.
            logger.exception("batched inventory sync failed for %d pairs", len(chunk))
            failed += len(chunk)
    return failed


def _pairs_filter(pairs):
    """
    A filter matching exactly these (library, book) pairs, written as
        (library_id = L1 AND book_id IN (...)) OR (library_id = L2 AND ...)
    i.e. one condition per LIBRARY, not one per pair.

    Why: the old form, one "(library_id = L AND book_id = B)" per pair
    OR'ed together, gets slow to plan and run as the list grows (200
    pairs: ~75 ms per chunk). Pairs come sorted by library, so a chunk
    usually spans one or two libraries, and "library_id = L AND book_id
    IN (...)" is answered straight from the (library_id, book_id ...)
    indexes on book_copies and inventory.
    """
    books_by_library = {}
    for library_id, book_id in pairs:
        books_by_library.setdefault(library_id, []).append(book_id)
    condition = Q()
    for library_id, book_ids in books_by_library.items():
        condition |= Q(library_id=library_id, book_id__in=book_ids)
    return condition


def _sync_inventory_chunk(chunk, BookCopy, now):
    """One chunk of sync_inventory_batch(): lock, count, upsert."""
    in_chunk = _pairs_filter(chunk)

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


# The nightly job recounts in bigger chunks than a request does: it runs
# when the library is quiet, and fewer chunks means fewer round trips.
RECONCILE_CHUNK_SIZE = 1000


def reconcile_all_inventory():
    """
    Recomputes EVERY inventory row, from scratch, from book_copies.
    Used by the nightly Celery task (apps/inventory/tasks.py).

    Which pairs: every (library, book) that has at least one copy (so a
    pair that was never synced gets its row), PLUS every pair that has an
    inventory row (so a row whose copies are all gone goes back to zeros
    instead of showing old numbers forever).

    HOW (and why it changed): before, this called sync_inventory() once
    per pair, about 4.5 queries each: on a test copy with 60,000 titles
    and 500,000 copies that was ~5 minutes and ~270,000 queries. It also
    had no error handling, so the FIRST pair that failed (for example a
    duplicate inventory row) ended the whole night's repair. Now it uses
    the batched recount: per chunk of RECONCILE_CHUNK_SIZE pairs, one lock
    query, one grouped count and one upsert, each chunk its own short
    transaction; a chunk that fails is logged and the job carries on.

    Returns (pairs recounted, pairs that failed).
    """
    from apps.book_copies.models import BookCopy

    pairs = set(BookCopy.objects.values_list("library_id", "book_id").distinct())
    pairs.update(Inventory.objects.values_list("library_id", "book_id"))

    failed = sync_inventory_batch(pairs, chunk_size=RECONCILE_CHUNK_SIZE)
    return len(pairs) - failed, failed
