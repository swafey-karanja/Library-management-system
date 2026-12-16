"""
apps/borrow_transactions/notifications.py

Thin glue between borrow_transactions/views.py and the Celery tasks in
apps.notifications.tasks. views.py only ever calls the three functions
below - it never imports Celery or the task module directly. That
keeps two concerns separate:
  - views.py:        WHEN a notification should fire, and what data
                      is available to build it from.
  - this module:      HOW that gets scheduled (the email outbox, see below),
                      and what "changed" means for update emails.
  - notifications/tasks.py: HOW the email itself gets rendered/sent.

If the notification strategy changes later (e.g. which fields trigger
an update email, or swapping Celery for something else), this is the
one file to touch - views.py doesn't change.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from django.utils import timezone

from apps.notifications.outbox import queue_email
from apps.notifications.tasks import email_time_zone


# HOW THESE EMAILS ARE SENT: THE OUTBOX
# -------------------------------------
# Each notify_* below calls queue_email() (apps/notifications/outbox.py).
# That saves an email_outbox row INSIDE the view's transaction - so the
# loan and "this member is owed an email" are committed together - and
# hands the job to Celery (Redis) after the commit.
#
# Before, only the hand-over existed: if Redis was down at that moment
# the error was logged (robust=True, so the librarian still saw success)
# and the email was lost for good. Now the hand-over is still robust, but
# the row stays "unsent" and the every-minute job requeue_unsent_emails
# sends it once Redis is back.

# Fields worth emailing a member about when a librarian corrects a
# transaction via BorrowTransactionUpdateView / BorrowTransactionBulkUpdateView.
# Deliberately doesn't include every writable field - e.g. book_copy/member
# reassignment isn't email-worthy the same way a due_date or fine change is,
# and isn't bulk-editable anyway (see BULK_UPDATABLE_FIELDS in serializers.py).
NOTIFIABLE_FIELDS = ("due_date", "returned_at", "status", "fine_amount")


def notify_checkout(transaction_ids):
    """
    transaction_ids: iterable of BorrowTransaction ids (UUID objects or
    strings), all belonging to the SAME member - true for both
    BorrowCheckoutView (one id) and BorrowBatchCheckoutView (several).
    """
    ids = [str(pk) for pk in transaction_ids]
    if ids:
        queue_email("send_checkout_email", ids)


def notify_return(transaction_ids):
    """Same contract as notify_checkout - see its docstring."""
    ids = [str(pk) for pk in transaction_ids]
    if ids:
        queue_email("send_return_email", ids)


def notify_update(transaction_id, before, after):
    """
    before / after: dicts of {field_name: value} for the fields in
    NOTIFIABLE_FIELDS, captured by the caller immediately before and
    after a save. Only fields whose value actually changed are
    included in the email - e.g. a PATCH that only touches due_date
    won't mention status even though it was "in" the update request.

    Values are converted to strings before being handed to the task,
    since Decimal/datetime/None need to survive a JSON round-trip
    through the Celery broker.
    """
    changes = {
        field: {"old": before.get(field), "new": after.get(field)}
        for field in NOTIFIABLE_FIELDS
        if before.get(field) != after.get(field)
    }
    if not changes:
        return

    # due_date/returned_at are datetimes and get a human-readable format;
    # everything else (status, fine_amount) just gets str()'d as before.
    DATETIME_FIELDS = {"due_date", "returned_at"}

    def _format_value(field, value):
        if value is None:
            return None
        if field in DATETIME_FIELDS and isinstance(value, datetime):
            # Stored in UTC; members read Nairobi time (the same zone the
            # email templates use, see email_time_zone()). %Z adds "EAT".
            local = timezone.localtime(value, ZoneInfo(email_time_zone()))
            return local.strftime("%d %B %Y, %I:%M %p %Z")
        return str(value)

    serializable_changes = {
        field: {
            "old": _format_value(field, diff["old"]),
            "new": _format_value(field, diff["new"]),
        }
        for field, diff in changes.items()
    }

    queue_email("send_update_email", str(transaction_id), serializable_changes)