"""
apps/notifications/models.py

A tiny, Django-managed table (unlike borrow_transactions/book_copies/etc,
which map onto your existing hand-written SQL schema) used purely to
track which scheduled reminder emails have already been sent, so the
periodic scan tasks in tasks.py never send the same reminder twice.

WHY A SEPARATE TABLE INSTEAD OF A COLUMN ON borrow_transactions:
borrow_transactions is `managed = False` - it maps onto SQL you wrote
by hand, and Django won't generate migrations for it. Adding tracking
columns there would mean hand-writing another ALTER TABLE. Keeping
this bookkeeping in its own Django-managed table avoids touching that
schema at all, and keeps "did we email about this yet" entirely inside
the notifications app, where it belongs.

HOW THE DEDUPE WORKS FOR BOTH REMINDER TYPES:
Both reminder types use the exact same (transaction, type, date) shape,
just with different meaning for `sent_for_date`:
  - due_soon: sent_for_date is always the transaction's OWN due_date
    (a fixed calendar day). Since a loan has exactly one due_date,
    this means a due_soon reminder can only ever be logged once per
    transaction, period - which is exactly the "send this once"
    behavior we want.
  - overdue: sent_for_date is the date the loan reached its current
    reminder STEP (due date + 1, 3 or 7 days, then every 7 days - see
    overdue_reminder_step in tasks.py). Each step has one date, so each
    step can be logged, and therefore emailed, only once.
    (Before 2026-12-16 it was "today", which meant one email per day for
    as long as the loan stayed overdue. Old rows keep that meaning.)
The unique constraint below enforces this at the database level too,
not just in application logic - so even if two scan runs somehow
overlapped, only one of them could successfully log a given entry
(the other's bulk_create(ignore_conflicts=True) just silently no-ops
for that row).
"""
import uuid

from django.db import models
from django.utils import timezone


class NotificationLog(models.Model):
    TYPE_DUE_SOON = "due_soon"
    TYPE_OVERDUE = "overdue"
    TYPE_RESERVATION_REMINDER = "reservation_reminder"  # NEW

    TYPE_CHOICES = [
        (TYPE_DUE_SOON, "Due Soon"),
        (TYPE_OVERDUE, "Overdue"),
        (TYPE_RESERVATION_REMINDER, "Reservation Reminder"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # CHANGED: null=True, blank=True — a row now logs EITHER a
    # borrow_transaction reminder OR a reservation reminder, never both.
    #
    # No db_index=True on this field or on reservation_id: the unique
    # constraints below start with these columns, so Postgres already
    # uses them to look a loan/reservation up (migration 0003 dropped the
    # extra indexes; see sql/notification_log_indexes.sql).
    borrow_transaction_id = models.UUIDField(null=True, blank=True)

    # NEW — same "plain UUIDField, not a real FK" reasoning as
    # borrow_transaction_id: keeps this app decoupled from importing
    # reservations models at load time.
    reservation_id = models.UUIDField(null=True, blank=True)

    notification_type = models.CharField(max_length=30, choices=TYPE_CHOICES)
    sent_for_date = models.DateField()
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "notification_log"
        constraints = [
            # Split into two CONDITIONAL unique constraints instead of
            # one combined one — a reservation-reminder row has
            # borrow_transaction_id=NULL, and Postgres treats NULL as
            # distinct from any other NULL in a plain unique
            # constraint anyway, but being explicit here makes the
            # intent clear rather than relying on that NULL quirk.
            models.UniqueConstraint(
                fields=["borrow_transaction_id", "notification_type", "sent_for_date"],
                name="uniq_notification_per_transaction_type_date",
                condition=models.Q(borrow_transaction_id__isnull=False),
            ),
            models.UniqueConstraint(
                fields=["reservation_id", "notification_type", "sent_for_date"],
                name="uniq_notification_per_reservation_type_date",
                condition=models.Q(reservation_id__isnull=False),
            ),
        ]
        verbose_name = "Notification Log Entry"
        verbose_name_plural = "Notification Log Entries"

    def __str__(self):
        target = self.borrow_transaction_id or self.reservation_id
        return f"{self.notification_type} for {target} on {self.sent_for_date}"

class EmailOutbox(models.Model):
    """
    One row per member email that has to go out (checkout, return, loan
    update, and the four reservation emails). Saved IN THE SAME DATABASE
    TRANSACTION as the change the email is about, so "the loan was saved"
    and "its email is remembered" can never come apart.

    WHY THIS TABLE EXISTS
    ---------------------
    Before, the email was handed to Redis (the Celery queue) only after
    the commit, and if Redis was down at that moment the email was lost
    for good: the error was logged and nothing remembered it. Now the row
    is the memory. A delivery job marks it sent; until then, the
    every-minute job (requeue_unsent_emails in outbox.py) keeps handing
    it to the queue again. See apps/notifications/outbox.py for the flow.

    Like notification_log this table is managed by Django (migration 0004);
    its SQL is also written down in sql/email_outbox.sql.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Which email task to run, by its function name in tasks.py (only the
    # names in outbox.OUTBOX_TASKS are accepted), and the JSON arguments
    # it is called with - the same ids/strings the task always took.
    task_name = models.CharField(max_length=60)
    args = models.JSONField(default=list)

    created_at = models.DateTimeField(default=timezone.now)
    # Last time it was handed to the queue. NULL = never (the hand-over
    # after the commit failed, e.g. Redis was down).
    queued_at = models.DateTimeField(null=True, blank=True)
    # Set by the delivery job once the email went out. NULL = still owed.
    sent_at = models.DateTimeField(null=True, blank=True)
    # Failed delivery attempts so far, and the last error, for the admin
    # page. After outbox.MAX_ATTEMPTS failures the row is left alone.
    attempts = models.IntegerField(default=0)
    last_error = models.TextField(blank=True, default="")

    class Meta:
        db_table = "email_outbox"
        indexes = [
            # The every-minute job only ever looks at UNSENT rows. A
            # partial index holds just those (normally a handful), so the
            # lookup stays instant however many sent rows pile up.
            models.Index(
                fields=["created_at"], name="idx_email_outbox_unsent",
                condition=models.Q(sent_at__isnull=True),
            ),
        ]
        verbose_name = "Email Outbox Entry"
        verbose_name_plural = "Email Outbox"

    def __str__(self):
        state = "sent" if self.sent_at else f"unsent, {self.attempts} failed attempt(s)"
        return f"{self.task_name} ({state})"
