"""
fines.py — the nightly "refresh the fines on overdue loans" job's logic.

The Celery task send_overdue_reminders (apps/notifications/tasks.py) calls
refresh_overdue_fines() before it builds its emails. It lives HERE, next
to the model, because "what is a loan's fine" is a borrow_transactions
rule.

WHAT THE OLD VERSION DID WRONG
------------------------------
It loaded every overdue loan into Python, computed each fine, and wrote
them back with bulk_update(). Between the read and the write nothing
protected the rows, so:
  - a loan returned in that gap had its final fine overwritten with a
    "still overdue" number computed from before the return;
  - a librarian's waiver (fine 0) was overwritten the next night;
  - the write named every row it had read, even ones that no longer
    qualified.

WHAT THIS VERSION DOES
----------------------
ONE UPDATE statement per chunk, and the rules are in the statement's own
WHERE clause. Postgres re-checks the WHERE clause on a row AFTER it has
waited for any other transaction that was changing that row (this is how
READ COMMITTED treats UPDATE). So:
  - a return that commits first -> the row no longer matches
    (returned_at is set) -> the nightly job skips it;
  - a waiver that commits first -> fine_waived is true -> skipped;
  - the job's fine arithmetic runs in the database, so there is no
    Python copy of the row that can go stale.
No locks are taken by hand and no row is rewritten if its values would
not change.

PER-LIBRARY FINE RATES (R7)
---------------------------
Each library may set its own "fine_per_day" (apps/libraries/policy.py).
The job therefore runs ONE PASS PER LIBRARY that has overdue loans: the
rate is read and checked in Python (a bad value in the JSON falls back to
the default instead of breaking the night's run), then used as a plain
value in that library's UPDATE statements. The design above is unchanged:
every UPDATE still repeats the rules in its WHERE clause.
"""
from django.db.models import (
    Case, DateTimeField, DecimalField, DurationField, ExpressionWrapper, F, Q, Value, When,
)
from django.db.models.functions import Cast, Extract, Floor
from django.utils import timezone

from apps.libraries import policy
from apps.libraries.models import Library

from .models import BorrowTransaction

# How many loans one UPDATE statement may touch. Bounds how long any
# row lock is held (a return of one of these loans waits at most for
# one chunk, not for the whole night's job).
CHUNK_SIZE = 1000

_MONEY = DecimalField(max_digits=10, decimal_places=2)


def _fine_expression(now, rate):
    """
    The SQL version of BorrowTransaction.calculate_fine() for an UNRETURNED
    loan: whole days late (rounded down, like timedelta.days) times the
    library's per-day `rate`. Must stay in step with days_overdue /
    calculate_fine().
    """
    late = ExpressionWrapper(
        Value(now, output_field=DateTimeField()) - F('due_date'),
        output_field=DurationField(),
    )
    whole_days = Floor(Extract(late, 'epoch') / 86400)
    return Cast(whole_days, _MONEY) * Value(rate, output_field=_MONEY)


def _still_qualifies(now):
    """The rules for 'this loan's fine may be refreshed tonight'."""
    return Q(
        returned_at__isnull=True,                    # not returned
        fine_waived=False,                           # not waived
        status__in=[BorrowTransaction.STATUS_ACTIVE, BorrowTransaction.STATUS_OVERDUE],  # not lost
        due_date__lt=now,                            # actually overdue
    )


def refresh_overdue_fines(now=None):
    """
    Brings the fine of every overdue, unreturned, unwaived loan up to
    date, at ITS LIBRARY's rate, and flips status 'active' -> 'overdue'
    (nothing else sets 'overdue'). Returns the number of loans changed.

    Safe to run more than once a day, concurrently with returns and with
    waivers, and after a crash half way (it just carries on).
    """
    now = now or timezone.now()

    # Step 0: which libraries have loans that may need a refresh? One
    # small query. .order_by() clears the model's default ordering
    # (-borrowed_at), which would otherwise be added to the SELECT and
    # break DISTINCT.
    library_ids = list(
        BorrowTransaction.objects
        .filter(_still_qualifies(now))
        .order_by()
        .values_list('book_copy__library_id', flat=True)
        .distinct()
    )
    rates = {
        library.pk: policy.fine_per_day(library)
        for library in Library.objects.filter(pk__in=library_ids)
    }

    changed = 0
    # Libraries in a fixed order, so two overlapping runs walk the same way.
    for library_id in sorted(library_ids, key=str):
        rate = rates.get(library_id, policy.DEFAULT_FINE_PER_DAY)
        changed += _refresh_library(library_id, rate, now)
    return changed


def _refresh_library(library_id, rate, now):
    """One library's pass of refresh_overdue_fines(), at that library's rate."""
    fine = _fine_expression(now, rate)

    # Only loans whose stored values would actually change are touched.
    needs_change = Q(status=BorrowTransaction.STATUS_ACTIVE) | ~Q(fine_amount=fine)

    # Step 1: which loans? (ids only — cheap, and it is fine if this list
    # is slightly stale: the UPDATE below re-checks every rule per row.)
    ids = list(
        BorrowTransaction.objects
        .filter(_still_qualifies(now), book_copy__library_id=library_id)
        .filter(needs_change)
        .order_by('pk')
        .values_list('pk', flat=True)
    )

    # Step 2: update in chunks, in primary-key order (so two overlapping
    # runs can never deadlock each other). The WHERE clause repeats the
    # rules; that repetition is what makes this safe. (A loan never
    # changes library, so the library filter needn't be repeated.)
    changed = 0
    for start in range(0, len(ids), CHUNK_SIZE):
        chunk = ids[start:start + CHUNK_SIZE]
        changed += (
            BorrowTransaction.objects
            .filter(pk__in=chunk)
            .filter(_still_qualifies(now))
            .update(
                fine_amount=fine,
                status=Case(
                    When(status=BorrowTransaction.STATUS_ACTIVE, then=Value(BorrowTransaction.STATUS_OVERDUE)),
                    default=F('status'),
                ),
            )
        )
    return changed
