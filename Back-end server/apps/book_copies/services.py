"""
apps/book_copies/services.py

Shared helper for changing a book_copy's status. Centralizes the
"change status -> save -> keep inventory in sync" sequence that was
previously duplicated by hand across every call site in
borrow_transactions and reservations that flips a copy's status —
same "explicit call into a services.py" convention already
established by apps/reservations/services.py.

NOT used by the book_copies app's OWN views (create / update /
bulk-update / CSV import). Those don't fit this helper's shape:
  - create doesn't change an EXISTING copy's status at all
  - bulk-update and CSV import touch several possibly-unrelated
    fields per row via a generic setattr()/serializer, not a
    dedicated status change
  - the single-item update view goes through DRF's serializer.save(),
    not a direct attribute assignment
Those views sync the inventory themselves, after their transaction,
with sync_inventory_pairs() / sync_inventory_batch() (see
apps/inventory/services.py).
"""
from apps.inventory.services import sync_inventory_for_copy

from .models import BookCopy


def set_copy_status(book_copy, new_status, sync=True):
    """
    Sets book_copy.status, saves ONLY that field, and — by default —
    immediately syncs the matching inventory row. Returns book_copy.

    sync=False exists for exactly one situation: a caller looping
    over MULTIPLE, possibly different, copies that wants to dedupe
    the inventory sync itself afterwards with sync_inventory_pairs()
    instead of syncing once per copy (see BorrowBatchCheckoutView).
    Every other call site should leave sync=True (the default) and
    not have to think about it at all.
    """
    book_copy.status = new_status
    book_copy.save(update_fields=["status"])
    if sync:
        sync_inventory_for_copy(book_copy)
    return book_copy

# ---------------------------------------------------------------------------
# Which statuses staff may set BY HAND (R3)
# ---------------------------------------------------------------------------
#
# A copy's status must always agree with its loans and reservations:
# 'checked_out' means "there is an open loan for this copy", 'reserved'
# means "a hold is keeping this copy for one member". Those two are set
# ONLY by the flows that create or close that loan or hold (checkout,
# return, reservation pickup / cancel / expiry), which change the copy and
# the loan/hold together, under the same locks.
#
# The copy endpoints (update, bulk-update, create, CSV import) used to let
# staff write ANY status. Setting a checked-out copy to 'available' left
# an open loan pointing at a copy on the shelf; the next checkout then lent
# it twice. Setting 'reserved' by hand gave a copy a hold that no
# reservation knows about, so nobody could ever pick it up.
#
# The rule (decided with the library owner): staff fix a wrong copy status
# through its LOAN, with the loan correction endpoint
# (PATCH /api/borrow-transactions/<pk>/update/), which updates the copy
# safely. By hand, a copy may only move between the "shelf" statuses below.
# There is no admin override.
#
# set_copy_status() above is NOT subject to these rules: it is what the
# loan and reservation flows themselves use.

# Statuses a person may set by hand, from and to each other in any direction.
MANUAL_STATUSES = frozenset({
    BookCopy.STATUS_AVAILABLE,
    BookCopy.STATUS_DAMAGED,
    BookCopy.STATUS_LOST,
    BookCopy.STATUS_UNAVAILABLE,
})

# Statuses only the loan / reservation flows may set or clear, with the
# message that tells staff what to do instead.
FLOW_ONLY_STATUSES = {
    BookCopy.STATUS_BORROWED: (
        'out on loan. Return the loan, or correct it with '
        'PATCH /api/borrow-transactions/<id>/update/, and the copy will follow'
    ),
    BookCopy.STATUS_RESERVED: (
        'held for a reservation. Cancel the reservation, or check the copy '
        'out to the member it is held for, and the copy will follow'
    ),
}


def manual_status_error(current_status, new_status):
    """
    May a person change a copy from `current_status` to `new_status` by
    hand? Returns None if yes, or a message saying why not and what to do
    instead.

    Re-sending the CURRENT status is always fine (it changes nothing). A
    form that sends every field back, or a CSV export imported again
    unchanged, must not be refused for it.

    Pure function (no database access): the callers pass the status of
    the row they have LOCKED, so the answer can't be out of date by the
    time they write.
    """
    if new_status == current_status:
        return None
    if current_status in FLOW_ONLY_STATUSES:
        return f"This copy can't be changed by hand: it is {FLOW_ONLY_STATUSES[current_status]}."
    if new_status in FLOW_ONLY_STATUSES:
        return (
            f"'{new_status}' can't be set by hand. It is set when a copy is "
            f"{'checked out' if new_status == BookCopy.STATUS_BORROWED else 'put on hold for a reservation'}."
        )
    if new_status not in MANUAL_STATUSES:
        return f"'{new_status}' is not a status that can be set by hand."
    return None


def initial_status_error(new_status):
    """
    May a NEW copy start in `new_status`? A brand-new copy has no loan and
    no hold, so it can't start 'checked_out' or 'reserved'. Returns None or
    a message.
    """
    if new_status in MANUAL_STATUSES:
        return None
    return (
        f"A new copy can't start as '{new_status}'. Use one of: "
        f"{', '.join(sorted(MANUAL_STATUSES))}."
    )
