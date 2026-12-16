"""
apps/notifications/outbox.py

The "outbox": member emails can no longer be lost when Redis (the Celery
queue) is down.

THE OLD WAY, AND WHAT WENT WRONG
--------------------------------
    view saves the loan -> COMMIT -> on_commit: send_checkout_email.delay(ids)

.delay() puts a job on Redis. If Redis was down at that moment, .delay()
raised, the error was logged (robust=True, so the librarian still got a
success), and the email was gone: nothing anywhere remembered it was owed.

THE NEW WAY
-----------
    view saves the loan + an EmailOutbox row   -> COMMIT (both, or neither)
    on_commit: deliver_outbox_email.delay(row id)   (fast path, as before)
    worker: lock the row, send the email, mark it sent_at
    every minute: requeue_unsent_emails() hands any row that is still
                  unsent to the queue again (Redis was down, the worker
                  crashed, Resend failed, ...)

So the email is remembered by the DATABASE, in the same transaction as
the loan. Redis can be down for an hour: when it is back, the next
every-minute run queues everything that was missed.

WHY THE DELIVERY CAN'T SEND THE SAME ROW TWICE (normally)
---------------------------------------------------------
deliver() locks the row with SELECT ... FOR UPDATE SKIP LOCKED and only
continues if sent_at is still NULL. A second delivery of the same row
(the every-minute job re-queued it while the first was still running)
either finds it locked and skips, or finds sent_at set and stops.

THE ONE CASE THAT CAN STILL SEND TWICE
--------------------------------------
Resend accepts the email, then the worker dies before the "sent" mark is
committed. The row still says unsent, so it is sent again later. That is
the accepted trade-off: a rare duplicate instead of a silent loss.

RETRIES
-------
A failed delivery (Resend down, a bug) increases `attempts` and keeps the
error in `last_error`. The every-minute job tries again after
RETRY_AFTER x attempts (5, 10, 15 ... minutes), and gives up after
MAX_ATTEMPTS (about 4 1/2 hours in all), logging an ERROR. Given-up rows
stay visible in /admin/ (Email Outbox) with their last error.
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone

logger = logging.getLogger(__name__)

# Only these email tasks can be stored and run from the outbox. A name
# not in this list is refused when saving and when delivering, so a row
# can never make the worker run some other task.
OUTBOX_TASKS = (
    "send_checkout_email",
    "send_return_email",
    "send_update_email",
    "send_reservation_created_email",
    "send_reservation_cancelled_email",
    "send_reservation_ready_email",
    "send_reservation_expired_email",
)

# A row that has not been sent this long after it was created (or last
# queued) is handed to the queue again. Long enough that the normal
# fast path (seconds) always wins; short enough that a Redis outage costs
# members only a few minutes.
FIRST_RETRY_AFTER = timedelta(minutes=2)
RETRY_AFTER = timedelta(minutes=5)
MAX_ATTEMPTS = 10
# At most this many rows per every-minute run (the rest wait a minute).
REQUEUE_BATCH = 500
# Sent rows are deleted after this long by the nightly cleanup, given-up
# rows after GAVE_UP_KEEP_DAYS (kept longer so someone can look at them).
SENT_KEEP_DAYS = 30
GAVE_UP_KEEP_DAYS = 90


def _task(task_name):
    from . import tasks
    if task_name not in OUTBOX_TASKS:
        raise ValueError(f"{task_name!r} is not an outbox email task")
    return getattr(tasks, task_name)


def queue_email(task_name, *args):
    """
    Remember an email and send it once the caller's transaction commits.
    Call it where you used to call `transaction.on_commit(lambda:
    send_x.delay(...))` - INSIDE the transaction that saves the change, so
    the row is saved (or rolled back) together with it.

    `args` must be JSON values (ids as strings, plain dicts), exactly what
    the task took before.
    """
    from .models import EmailOutbox

    _task(task_name)                                  # refuse unknown names early
    row = EmailOutbox.objects.create(task_name=task_name, args=list(args))
    # robust=True: if Redis is down, Django logs the error and carries on;
    # the committed loan stays committed and the row stays unsent, so the
    # every-minute job picks it up later. Nothing is lost any more.
    transaction.on_commit(lambda: hand_to_queue(row.pk), robust=True)
    return row


def hand_to_queue(row_id):
    """
    Put one row's delivery job on the Celery queue and note when. Raises
    if Redis is down (the caller decides what to do: on_commit logs it,
    the every-minute job stops for this run).
    """
    from .models import EmailOutbox
    from .tasks import deliver_outbox_email

    deliver_outbox_email.delay(str(row_id))
    # Only after .delay() succeeded: queued_at NULL means "never reached
    # the queue", which the every-minute job retries soonest.
    EmailOutbox.objects.filter(pk=row_id).update(queued_at=timezone.now())


def deliver(row_id):
    """
    Runs in the worker: send one outbox email, at most once. Returns
    "sent", "skipped" (already sent, or another worker has it right now)
    or "failed".
    """
    from .models import EmailOutbox

    try:
        with transaction.atomic():
            row = (
                EmailOutbox.objects.select_for_update(skip_locked=True)
                .filter(pk=row_id, sent_at__isnull=True)
                .first()
            )
            if row is None:
                return "skipped"
            # Calling the task object runs its body right here, in this
            # worker (no second trip through Redis). If the email fails,
            # the task's own self.retry() just re-raises the error when
            # called this way, so it lands in the except below; retries
            # are the outbox's job now.
            _task(row.task_name)(*row.args)
            row.sent_at = timezone.now()
            row.save(update_fields=["sent_at"])
        return "sent"
    except Exception as exc:
        # The atomic block was rolled back (the row lock is released and
        # sent_at is still NULL). Record the failure in a separate write.
        EmailOutbox.objects.filter(pk=row_id).update(
            attempts=F("attempts") + 1, last_error=f"{type(exc).__name__}: {exc}"[:2000],
        )
        attempts = EmailOutbox.objects.filter(pk=row_id).values_list("attempts", flat=True).first()
        if attempts is not None and attempts >= MAX_ATTEMPTS:
            logger.error("email outbox %s gave up after %s attempts: %s", row_id, attempts, exc)
        else:
            logger.warning("email outbox %s failed (attempt %s), will retry: %s", row_id, attempts, exc)
        return "failed"


def due_for_requeue(row, now):
    """
    Is this unsent row due to be handed to the queue again?
      - never reached the queue (queued_at NULL): FIRST_RETRY_AFTER after
        it was created (the fast path normally sends it within seconds);
      - queued but no failure yet: FIRST_RETRY_AFTER after queuing (the
        job was lost, e.g. a worker crashed before running it);
      - failed N times: RETRY_AFTER x N after the last queuing.
    """
    if row.attempts >= MAX_ATTEMPTS:
        return False
    if row.queued_at is None:
        return row.created_at <= now - FIRST_RETRY_AFTER
    wait = FIRST_RETRY_AFTER if row.attempts == 0 else RETRY_AFTER * row.attempts
    return row.queued_at <= now - wait


def requeue_unsent(now=None):
    """
    The every-minute job's work. Returns how many rows were handed to the
    queue. Unsent rows are normally a handful; the partial index
    idx_email_outbox_unsent finds them without reading sent rows.
    """
    from .models import EmailOutbox

    now = now or timezone.now()
    candidates = list(
        EmailOutbox.objects.filter(
            sent_at__isnull=True,
            attempts__lt=MAX_ATTEMPTS,
            created_at__lte=now - FIRST_RETRY_AFTER,
        ).order_by("created_at")[:REQUEUE_BATCH]
    )
    queued = 0
    for row in candidates:
        if not due_for_requeue(row, now):
            continue
        try:
            hand_to_queue(row.pk)
        except Exception:
            # Redis is (still) down: every other row would fail the same
            # way, so stop here and try again next minute.
            logger.warning("email outbox: queue still unreachable, %s row(s) wait for the next run",
                           len(candidates) - queued)
            break
        queued += 1
    if queued:
        logger.warning("email outbox: re-queued %s unsent email(s)", queued)
    return queued


def delete_old_rows(now=None):
    """Nightly: drop sent rows after SENT_KEEP_DAYS, given-up rows after GAVE_UP_KEEP_DAYS."""
    from .models import EmailOutbox

    now = now or timezone.now()
    sent, _ = EmailOutbox.objects.filter(sent_at__lt=now - timedelta(days=SENT_KEEP_DAYS)).delete()
    gave_up, _ = EmailOutbox.objects.filter(
        sent_at__isnull=True, attempts__gte=MAX_ATTEMPTS,
        created_at__lt=now - timedelta(days=GAVE_UP_KEEP_DAYS),
    ).delete()
    return sent + gave_up
