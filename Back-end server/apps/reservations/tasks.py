import logging

from celery import shared_task
from django.utils import timezone

from .models import Reservation
from .services import close_reservation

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