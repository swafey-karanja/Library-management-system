"""
apps/reservations/notifications.py

Thin glue between reservations (views.py, services.py) and the Celery
tasks in apps.notifications.tasks — same role and pattern as
borrow_transactions/notifications.py. Nothing in reservations imports
Celery or the task module directly except through here.
"""
from apps.notifications.outbox import queue_email

# Every reservation email goes through the email outbox: a row saved in
# the caller's transaction, sent after the commit, and re-sent by the
# every-minute job if Redis was down. See apps/notifications/outbox.py and
# the note in apps/borrow_transactions/notifications.py.


def notify_reservation_created(reservation_id):
    queue_email("send_reservation_created_email", str(reservation_id))


def notify_reservation_cancelled(reservation_id):
    queue_email("send_reservation_cancelled_email", str(reservation_id))


def notify_reservation_ready(reservation_id):
    queue_email("send_reservation_ready_email", str(reservation_id))


def notify_reservation_expired(reservation_id):
    queue_email("send_reservation_expired_email", str(reservation_id))
