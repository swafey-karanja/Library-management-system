import logging

from celery import shared_task
from django.utils import timezone

from .models import Reservation
from .services import close_reservation, find_stranded_pairs, fulfil_waiting

logger = logging.getLogger(__name__)


@shared_task(name='reservations.expire_reservations')
def expire_reservations():
    """
    Finds every reservation still in 'reserved' status (a copy WAS
    assigned, member notified) whose expires_at has passed, and
    expires it.

    CHANGED from the original version: the freed copy is now handed to
    the NEXT waiting reservation for the same book, if one exists —
    via assign_or_release_book_copy(), the SAME function the return
    flow uses. Without this, an expired hold would just sit at
    'available' indefinitely even if other members are waiting, since
    this copy isn't "out on loan" — nothing would trigger fulfillment
    for it again until some unrelated future return.
    """
    now = timezone.now()

    # Only the ids: each reservation is then locked, re-checked and closed
    # on its own by close_reservation() (see its docstring for the race
    # this fixes: a pickup that lands between this list and the write).
    expired_ids = list(
        Reservation.objects.filter(status=Reservation.STATUS_RESERVED, expires_at__lt=now)
        .order_by('pk')
        .values_list('pk', flat=True)
    )
    if not expired_ids:
        return 'No reservations to expire.'

    expired_count = 0
    for reservation_id in expired_ids:
        try:
            closed = close_reservation(
                reservation_id, Reservation.STATUS_EXPIRED, expired_before=now
            )
        except Exception:
            # One bad row must not stop the rest of the night's batch.
            logger.exception('expire_reservations failed for reservation %s', reservation_id)
            continue
        if closed is not None:
            expired_count += 1

    return f'Successfully expired {expired_count} reservation(s).'


@shared_task(name='reservations.heal_stranded_reservations')
def heal_stranded_reservations():
    """
    Runs every 15 minutes (see CELERY_BEAT_SCHEDULE). Finds titles where
    a member is still 'waiting' although a copy of that title is
    'available' in the same library, and hands those copies out with
    fulfil_waiting() - the same function returns and new reservations
    use. Returns a short summary.

    HOW A RESERVATION GETS STUCK
    ----------------------------
    Returns, expired holds and new reservations call fulfil_waiting()
    AFTER their own commit (services._fulfil_after_commit). That call is
    `robust=True`: if it fails (database restart, lock timeout, a bug),
    the error is only LOGGED, so the already-saved return is not turned
    into a 500. Nothing tried again: the member waited, the copy sat on
    the shelf, until some unrelated return of the same title happened to
    trigger fulfilment. This job is the "try again" for all of them.

    WHY THIS IS SAFE TO RUN AT ANY TIME
    -----------------------------------
    fulfil_waiting() locks the copies and then the reservations, in the
    same order as every other flow, and re-reads them under the lock. If
    a return is handing out the same copy at the same moment, one of the
    two waits for the other and then finds nothing left to do. Running
    this job twice at once is harmless for the same reason. A healthy
    system finds 0 pairs, so a run normally costs one small query.

    WHY 15 MINUTES: a stuck member should not wait long, and the check is
    cheap. Measured on 500,000 copies with 5,000 waiting reservations:
    15-50 ms and one query when nothing is stuck. Healing costs about
    40 ms per stuck title (200 stuck titles: 7.8 s), but that only
    happens after failures.
    """
    pairs = find_stranded_pairs()
    if not pairs:
        return 'No stranded reservations.'

    healed = 0
    failed = 0
    for library_id, book_id in pairs:
        try:
            healed += fulfil_waiting(library_id, book_id)
        except Exception:
            # One bad title must not stop the rest; the next run retries it.
            failed += 1
            logger.exception('heal_stranded_reservations failed for %s/%s', library_id, book_id)

    if healed:
        # A WARNING, not info: every healed reservation means some
        # after-commit step failed earlier. Worth a look in the logs.
        logger.warning(
            'heal_stranded_reservations: handed copies to %s waiting reservation(s) across %s title(s)',
            healed, len(pairs),
        )
    return f'Healed {healed} reservation(s) across {len(pairs)} title(s); {failed} failed.'
