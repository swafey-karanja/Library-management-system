"""
apps/notifications/tasks.py

Celery tasks for member email notifications tied to borrow transactions
(checkout, return, and librarian corrections).

WHY TASKS TAKE ONLY IDS/PRIMITIVES, NEVER MODEL INSTANCES:
Celery serializes task arguments (JSON by default) to put them on the
broker. A Django model instance either can't survive that trip, or -
worse - "survives" as a stale snapshot of whatever it looked like at
the moment .delay() was called, which may not match the DB by the time
a worker actually picks the task up. So every task below accepts only
UUIDs (as strings) and plain dicts, and re-fetches whatever it needs
from the DB itself when it runs.

WHY ONE TASK CALL COVERS A WHOLE CHECKOUT/RETURN BATCH:
BorrowBatchCheckoutView and BorrowBatchReturnView always operate on ONE
member at a time (see their serializers - `member` is a single field,
`book_copies`/`transactions` is the list). So "all transactions from
one request" and "all transactions for one member, in one email" are
the same grouping - no need to split by member inside these tasks.

Register this app with your Celery config as normal (CELERY_APP.autodiscover_tasks()
picking up apps.notifications, or an explicit include) - not shown here
since that's already set up in your project.
"""
import logging
import zlib
from contextlib import contextmanager
from decimal import Decimal
from email.utils import formataddr

from celery import shared_task
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from collections import defaultdict
from datetime import timedelta

from django.db import connection
from django.utils import timezone

logger = logging.getLogger(__name__)

# How far ahead of due_date to send the "due soon" reminder.
DUE_SOON_LEAD_HOURS = 24

# The due-soon scan runs every DUE_SOON_SCAN_INTERVAL_HOURS (see the
# Celery Beat schedule in settings.py — keep these two numbers in
# sync if you ever change the schedule). The candidate window below
# is made TWICE as wide as a single scan interval on purpose: it
# spans two intervals' worth of time around the 24h mark, so that if
# one scheduled run is ever missed (worker restart, broker hiccup,
# etc), the very next run still catches every transaction that
# should have been reminded. NotificationLog's unique constraint
# guarantees this redundancy never causes a duplicate send — only
# acts as a backstop against a missed one.
DUE_SOON_SCAN_INTERVAL_HOURS = 6

# Which loans may get a reminder at all. A LOST loan is left out on
# purpose (decided 2026-12-16): the book is gone, so "please return it
# before it is due" or "please return it to avoid further charges" is
# wrong, and the fine job already stopped charging it (fines.py skips
# 'lost' too). Returned loans are left out by `returned_at__isnull=True`.
# A list of the statuses we DO want, rather than "everything except
# lost", so a status added later is not emailed until someone decides it
# should be.
REMINDABLE_STATUSES = ["active", "overdue"]

# When an overdue reminder goes out, counted in whole days late (the same
# count the fine uses): on day 1, day 3 and day 7, then once a week (day
# 14, 21, 28, ...) for as long as the book stays out. Before this, a loan
# got an email EVERY day with no end (200 days late = 200 emails), which
# trains members to ignore them and makes Resend treat us as a spammer.
OVERDUE_FIRST_REMINDER_DAYS = (1, 3, 7)
OVERDUE_WEEKLY_EVERY_DAYS = 7


def overdue_reminder_step(days_late):
    """
    The latest reminder step a loan `days_late` days overdue has reached,
    or None before day 1. Examples: 1 -> 1, 2 -> 1, 3 -> 3, 6 -> 3,
    7 -> 7, 13 -> 7, 14 -> 14, 20 -> 14, 21 -> 21.

    WHY "LATEST STEP REACHED" AND NOT "IS TODAY A REMINDER DAY":
    if the job is down on day 3 (worker restart, server off), a check for
    "days_late == 3" would silently skip that reminder forever. Asking
    "which step has the loan reached, and was THAT step emailed?" means
    the next run (day 4) still sends the day-3 reminder, once. If several
    steps were missed, only the latest one is sent, never a burst.
    """
    if days_late < OVERDUE_FIRST_REMINDER_DAYS[0]:
        return None
    last_fixed = OVERDUE_FIRST_REMINDER_DAYS[-1]
    if days_late >= last_fixed:
        # Weekly after the last fixed day: 7, 14, 21, ...
        return last_fixed + (days_late - last_fixed) // OVERDUE_WEEKLY_EVERY_DAYS * OVERDUE_WEEKLY_EVERY_DAYS
    return max(day for day in OVERDUE_FIRST_REMINDER_DAYS if day <= days_late)

# The scheduled jobs load loans in groups of this many MEMBERS (all of a
# member's loans together, so each member still gets ONE email). Bounds
# the job's memory: before, every matching loan was loaded at once with
# its member, copy and book (30,000 overdue loans = about 150 MB).
MEMBER_BATCH_SIZE = 500

# Log rows are written in groups of this many instead of one INSERT per
# member (5,000 members used to mean 5,000 INSERTs). See _SentLog.
LOG_FLUSH_EVERY = 200

# How long notification_log rows are kept (decided 2026-12-16). Nothing
# reads a row older than this: the overdue job looks 8 days back, the
# reservation reminder looks at today, and a due-soon row is written about
# a day before its due date. Without a cleanup the table grew forever
# (one row per overdue loan per day under the old daily emails).
LOG_RETENTION_DAYS = 90
LOG_DELETE_CHUNK = 10_000


def email_time_zone():
    """
    The time zone dates and times are written in, in every email:
    settings.LIBRARY_TIME_ZONE (Africa/Nairobi, decided 2026-12-16).

    WHY NOT JUST CHANGE settings.TIME_ZONE:
    TIME_ZONE also decides how the REST API writes datetimes (the
    frontend expects UTC, see the comment in settings.py) and how
    `__date` lookups in queries are cut. Changing it would change
    behaviour all over the project. Emails only need a different
    DISPLAY zone, so they switch zone just while rendering.
    """
    return getattr(settings, "LIBRARY_TIME_ZONE", "Africa/Nairobi")


def timezone_for_emails():
    """email_time_zone() as a tzinfo object, for timezone.localtime()."""
    from zoneinfo import ZoneInfo
    return ZoneInfo(email_time_zone())


def email_currency():
    """The currency every amount in an email is shown in (KES, decided 2026-12-16)."""
    return getattr(settings, "LIBRARY_CURRENCY", "KES")


def _sender(library):
    """
    The From header: the library's name as the display name, in front of
    our one sending address, e.g.  "Westlands Library" <noreply@...>.
    Members see which library wrote to them before they open the email.

    WHY NOT THE LIBRARY'S OWN ADDRESS: Resend only sends from domains we
    have verified, so the address part stays RESEND_FROM_EMAIL; only the
    display name changes. formataddr() quotes the name correctly (a name
    with a comma or quote can't break the header), and the split/join
    removes any line break, which Django would otherwise refuse as a
    header injection attempt.
    """
    if library is None:
        return settings.RESEND_FROM_EMAIL
    return formataddr((" ".join(library.name.split()), settings.RESEND_FROM_EMAIL))


def _send_email(subject, template_base, context, to_email, library=None):
    """
    Renders templates/notifications/{template_base}.txt and .html and
    sends a multipart email (HTML with a plain-text fallback for
    clients/spam filters that prefer it).

    `library` is the member's library: its name goes in the From header
    and in the sign-off of every template ({{ library.name }}). Every
    template also gets {{ currency }} for amounts. Both are added here,
    in one place, so no task can forget them.

    timezone.override() makes Nairobi the "current" time zone while the
    templates render, so the |date filter turns the UTC times stored in
    the database into Nairobi times (a 08:36 UTC due time shows as
    11:36 AM EAT). It switches back as soon as the block ends, so nothing
    else running in this worker is affected.
    """
    context = {**context, "library": library, "currency": email_currency()}
    with timezone.override(email_time_zone()):
        text_body = render_to_string(f"notifications/{template_base}.txt", context)
        html_body = render_to_string(f"notifications/{template_base}.html", context)

    message = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=_sender(library),
        to=[to_email],
    )
    message.attach_alternative(html_body, "text/html")
    message.send(fail_silently=False)


class _SentLog:
    """
    Collects NotificationLog rows for emails that were sent and writes
    them LOG_FLUSH_EVERY at a time, in one INSERT each, instead of one
    INSERT per member. Use it as:

        with _SentLog() as sent_log:
            ... send an email ...
            sent_log.add([NotificationLog(...), ...])

    Leaving the `with` block writes whatever is still waiting, EVEN IF the
    job stops on an error half way, so a crash in the middle no longer
    means everyone already emailed gets the same email again on the next
    run. (The old reservation reminder wrote all its rows only at the
    very end.)

    THE ONE TRADE-OFF: if the worker process is killed outright (power
    cut, kill -9), Python never reaches the end of the `with` block, and
    up to LOG_FLUSH_EVERY - 1 rows are lost: those members get that
    reminder again on the next run. Writing after every member avoided
    that but cost one INSERT each; 200 is a small, bounded risk.
    """

    def __init__(self):
        self.rows = []

    def add(self, rows):
        self.rows.extend(rows)
        if len(self.rows) >= LOG_FLUSH_EVERY:
            self.flush()

    def flush(self):
        from .models import NotificationLog
        if self.rows:
            # ignore_conflicts: belt-and-braces, the unique constraint
            # already makes a second row for the same thing impossible.
            NotificationLog.objects.bulk_create(self.rows, ignore_conflicts=True)
            self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.flush()
        return False      # never hide the error that stopped the job


@contextmanager
def single_run(job_name):
    """
    Lets only ONE copy of a scheduled job run at a time, across every
    worker and server that shares this database. Use it as:

        with single_run("overdue") as got_it:
            if not got_it:
                return          # another copy is already running

    WHY THIS IS NEEDED:
    every reminder job works as "read what was already sent -> send ->
    write the log row". If two copies run at the same time (two Celery
    Beat processes by mistake, someone starting the job by hand while the
    nightly run is still going, ...), both read "not sent yet" before
    either writes its log row, so BOTH send. Measured on the test
    database: two due-soon runs one second apart emailed 1,845 of 1,922
    members twice. The unique constraint on notification_log only stops
    the second LOG ROW, not the second EMAIL.

    HOW IT WORKS:
    pg_try_advisory_lock(key) is a Postgres lock on a plain number, not on
    a table or row; it blocks nothing else in the database. The first
    caller gets it, any other caller gets `false` straight away (no
    waiting) and skips its run. The lock belongs to this database
    connection, so if the worker crashes, the connection closes and
    Postgres releases the lock by itself - a crash can never leave a job
    blocked forever.

    The key is a number made from the job's name (crc32), so each job has
    its own lock: the overdue job never stops a due-soon job.

    NOTE: this needs a normal (session) database connection. If a
    connection pooler in "transaction" mode (e.g. PgBouncer) is ever put
    in front of Postgres, session-level advisory locks stop working.
    """
    key = zlib.crc32(f"notifications.{job_name}".encode())
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
        got_it = cursor.fetchone()[0]
    if not got_it:
        logger.warning("%s reminders: another run is still going, skipping this one", job_name)
        yield False
        return
    try:
        yield True
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [key])


def _member_batches(loan_ids_by_member):
    """
    Splits {member_id: [loan ids]} into lists of loan ids covering at most
    MEMBER_BATCH_SIZE members each. A member's loans are never split
    across two batches, so each member still gets exactly one email.
    Members are sorted so every run walks them in the same order.
    """
    member_ids = sorted(loan_ids_by_member, key=str)
    for start in range(0, len(member_ids), MEMBER_BATCH_SIZE):
        yield [
            loan_id
            for member_id in member_ids[start:start + MEMBER_BATCH_SIZE]
            for loan_id in loan_ids_by_member[member_id]
        ]


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_checkout_email(self, transaction_ids):
    """
    transaction_ids: list of BorrowTransaction UUIDs (strings). One
    item for a single checkout, several for a batch checkout - all
    assumed to belong to the same member (see module docstring).
    """
    from apps.borrow_transactions.models import BorrowTransaction

    transactions = list(
        BorrowTransaction.objects.select_related("member__library", "book_copy", "book_copy__book")
        .filter(id__in=transaction_ids)
    )
    if not transactions:
        logger.warning("send_checkout_email: no transactions found for ids %s", transaction_ids)
        return

    member = transactions[0].member
    if not member.email:
        logger.info("send_checkout_email: member %s has no email on file, skipping", member.member_id)
        return

    books = [
        {
            "title": txn.book_copy.book.title,
            "barcode": txn.book_copy.barcode,
            "borrowed_at": txn.borrowed_at,
            "due_date": txn.due_date,
        }
        for txn in transactions
    ]

    subject = "You've checked out a book" if len(books) == 1 else f"You've checked out {len(books)} books"

    try:
        _send_email(
            subject=subject,
            template_base="checkout",
            context={"member": member, "books": books},
            to_email=member.email,
            library=member.library,
        )
    except Exception as exc:
        logger.exception("send_checkout_email failed for member %s", member.member_id)
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_return_email(self, transaction_ids):
    """Same shape as send_checkout_email - see its docstring."""
    from apps.borrow_transactions.models import BorrowTransaction

    transactions = list(
        BorrowTransaction.objects.select_related("member__library", "book_copy", "book_copy__book")
        .filter(id__in=transaction_ids)
    )
    if not transactions:
        logger.warning("send_return_email: no transactions found for ids %s", transaction_ids)
        return

    # One email PER MEMBER. The views only ever send one member's loans
    # at a time, but grouping here means a mixed list could never put one
    # member's titles and fines into another member's email.
    by_member = {}
    for txn in transactions:
        by_member.setdefault(txn.member_id, []).append(txn)

    for member_transactions in by_member.values():
        member = member_transactions[0].member
        if not member.email:
            logger.info("send_return_email: member %s has no email on file, skipping", member.member_id)
            continue

        books = [
            {
                "title": txn.book_copy.book.title,
                "barcode": txn.book_copy.barcode,
                "returned_at": txn.returned_at,
                "fine_amount": txn.fine_amount,
            }
            for txn in member_transactions
        ]
        total_fines = sum((book["fine_amount"] for book in books), Decimal("0.00"))

        subject = "You've returned a book" if len(books) == 1 else f"You've returned {len(books)} books"

        try:
            _send_email(
                subject=subject,
                template_base="return",
                context={"member": member, "books": books, "total_fines": total_fines},
                to_email=member.email,
                library=member.library,
            )
        except Exception as exc:
            logger.exception("send_return_email failed for member %s", member.member_id)
            raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_update_email(self, transaction_id, changes):
    """
    transaction_id: a single BorrowTransaction UUID (string) - one task
    call per transaction, even during a bulk-update, since a single
    bulk-update request can touch several DIFFERENT members' loans at
    once (unlike checkout/return, which are always one member per
    request) - there's no shared "batch" grouping to exploit here.

    changes: dict of {field_name: {"old": ..., "new": ...}}, already
    computed and stringified by the caller in
    apps/borrow_transactions/notifications.py - only fields that
    actually changed are included.
    """
    from apps.borrow_transactions.models import BorrowTransaction

    if not changes:
        return

    try:
        txn = BorrowTransaction.objects.select_related(
            "member__library", "book_copy", "book_copy__book"
        ).get(id=transaction_id)
    except BorrowTransaction.DoesNotExist:
        logger.warning("send_update_email: transaction %s no longer exists", transaction_id)
        return

    member = txn.member
    if not member.email:
        logger.info("send_update_email: member %s has no email on file, skipping", member.member_id)
        return

    # Human-friendly labels for the fields we allow notifying on -
    # kept here (not in the view) since it's purely a presentation
    # concern for this email.
    field_labels = {
        "due_date": "Due date",
        "returned_at": "Returned date",
        "status": "Status",
        "fine_amount": "Fine amount",
    }
    def _readable(field, value):
        # The caller already turned every value into a string. A fine
        # amount just gets the currency in front: "3.00" -> "KES 3.00".
        if field == "fine_amount" and value not in (None, ""):
            return f"{email_currency()} {value}"
        return value

    readable_changes = [
        {
            "label": field_labels.get(field, field),
            "old": _readable(field, diff["old"]),
            "new": _readable(field, diff["new"]),
        }
        for field, diff in changes.items()
    ]

    try:
        _send_email(
            subject="An update was made to your loan",
            template_base="transaction_update",
            context={
                "member": member,
                "book_title": txn.book_copy.book.title,
                "barcode": txn.book_copy.barcode,
                "changes": readable_changes,
            },
            to_email=member.email,
            library=member.library,
        )
    except Exception as exc:
        logger.exception("send_update_email failed for transaction %s", transaction_id)
        raise self.retry(exc=exc)

@shared_task
def send_due_soon_reminders():
    """
    Runs every 6 hours (see CELERY_BEAT_SCHEDULE). Finds active loans
    due in roughly the next 24-30 hours that haven't already been
    reminded about, groups them by member, and sends ONE email per
    member listing everything due soon.

    Only one copy runs at a time (single_run), and the loans are loaded
    in member batches (see send_overdue_reminders for both).
    """
    with single_run("due_soon") as got_it:
        if got_it:
            _send_due_soon_reminders()


def _send_due_soon_reminders():
    from apps.borrow_transactions.models import BorrowTransaction
    from .models import NotificationLog

    now = timezone.now()
    window_start = now + timedelta(hours=DUE_SOON_LEAD_HOURS - DUE_SOON_SCAN_INTERVAL_HOURS)
    window_end = now + timedelta(hours=DUE_SOON_LEAD_HOURS + DUE_SOON_SCAN_INTERVAL_HOURS)
    still_due_soon = dict(
        returned_at__isnull=True,
        status__in=REMINDABLE_STATUSES,     # never remind about a lost loan
        due_date__gte=window_start,
        due_date__lt=window_end,
    )

    # Step 1: only three small values per loan (no member/copy/book yet).
    candidates = list(
        BorrowTransaction.objects.filter(**still_due_soon)
        .order_by()
        .values_list("id", "member_id", "due_date")
    )
    if not candidates:
        return

    # One query to find everything already sent, instead of one query
    # per candidate (N+1).
    already_sent = set(
        NotificationLog.objects.filter(
            notification_type=NotificationLog.TYPE_DUE_SOON,
            borrow_transaction_id__in=[loan_id for loan_id, _, _ in candidates],
        ).values_list("borrow_transaction_id", "sent_for_date")
    )
    pending_by_member = defaultdict(list)
    for loan_id, member_id, due_date in candidates:
        if (loan_id, due_date.date()) not in already_sent:
            pending_by_member[member_id].append(loan_id)

    # Step 2: load the full rows (member, copy, book) one member batch at
    # a time. The filter is repeated, so a loan returned in the meantime
    # simply drops out.
    with _SentLog() as sent_log:
        _due_soon_batches(pending_by_member, still_due_soon, sent_log)


def _due_soon_batches(pending_by_member, still_due_soon, sent_log):
    from apps.borrow_transactions.models import BorrowTransaction
    from .models import NotificationLog

    for loan_ids in _member_batches(pending_by_member):
        by_member = defaultdict(list)
        for txn in (
            BorrowTransaction.objects.select_related("member__library", "book_copy", "book_copy__book")
            .filter(id__in=loan_ids, **still_due_soon)
            .order_by("due_date")
        ):
            by_member[txn.member_id].append(txn)

        for member_id, txns in by_member.items():
            member = txns[0].member
            if not member.email:
                logger.info("send_due_soon_reminders: member %s has no email on file, skipping", member_id)
                continue

            books = [
                {
                    "title": txn.book_copy.book.title,
                    "barcode": txn.book_copy.barcode,
                    "due_date": txn.due_date,
                }
                for txn in txns
            ]
            subject = (
                "A book is due soon" if len(books) == 1
                else f"{len(books)} books are due soon"
            )

            try:
                _send_email(
                    subject=subject,
                    template_base="due_soon",
                    context={"member": member, "books": books},
                    to_email=member.email,
                    library=member.library,
                )
            except Exception:
                # Don't let one member's send failure stop the rest of the
                # batch, and DON'T log these as sent — leaving them
                # unlogged means the NEXT scan run simply picks these
                # transactions back up and retries them naturally, no
                # separate retry mechanism needed.
                logger.exception("send_due_soon_reminders failed for member %s", member_id)
                continue

            sent_log.add([
                NotificationLog(
                    borrow_transaction_id=txn.id,
                    notification_type=NotificationLog.TYPE_DUE_SOON,
                    sent_for_date=txn.due_date.date(),
                )
                for txn in txns
            ])


@shared_task
def send_overdue_reminders():
    """
    Runs once daily (see CELERY_BEAT_SCHEDULE). First brings the fine
    (and the 'active' -> 'overdue' status) of every overdue loan up to
    date with refresh_overdue_fines(), THEN reads the overdue loans, keeps
    only those that have reached a NEW reminder step (day 1, 3, 7, then
    weekly - see overdue_reminder_step), groups them by member, and sends
    one "these books are overdue" email per member.

    WHAT THE OLD VERSION DID WRONG
    ------------------------------
    1. It loaded the overdue loans, computed each fine in Python and wrote
       them all back with bulk_update(). A loan returned, or a fine waived,
       between that read and that write was overwritten with the stale
       "still overdue" fine (e.g. a 0.50 final fine became 3.00). The
       refresh now happens in ONE guarded UPDATE per chunk inside the
       database (see apps/borrow_transactions/fines.py for why that is
       safe), and this task only READS afterwards to build the emails.
    2. It emailed every overdue loan every day, forever, and that
       included LOST loans ("return it to avoid further charges" for a
       book that is gone). Lost loans are now skipped, and reminders are
       spaced out.

    HOW "ALREADY SENT" WORKS NOW
    ----------------------------
    Each reminder step has its own calendar date: the date the loan
    reached it (due date + N days). That date goes into NotificationLog's
    sent_for_date, so the existing unique constraint (loan, type, date)
    means "this step was emailed" - the step can be logged only once, no
    matter how many times the job runs. No new column or table needed.
    Rows written by the old daily version use the same field with "the
    day it was sent", and since that version sent every day, the step's
    date is already among them: switching over sends no extra email.

    ONE RUN AT A TIME, IN MEMBER BATCHES
    ------------------------------------
    single_run() makes a second copy of this job skip instead of emailing
    everyone again. And the job first reads only (id, member, due date)
    for every overdue loan, then loads the full rows (member, copy, book)
    for MEMBER_BATCH_SIZE members at a time, so memory no longer grows
    with the whole backlog.
    """
    with single_run("overdue") as got_it:
        if got_it:
            _send_overdue_reminders()


def _send_overdue_reminders():
    from apps.borrow_transactions.fines import refresh_overdue_fines
    from apps.borrow_transactions.models import BorrowTransaction
    from .models import NotificationLog

    now = timezone.now()
    today = now.date()

    # Step 1: update fines and statuses in the database. Same `now` as
    # the query below, so both steps agree on which loans are overdue.
    refresh_overdue_fines(now)

    # Step 2: read the loans AFTER the refresh, so the fine in each email
    # is the one that was just stored. Lost loans are left out
    # (REMINDABLE_STATUSES). Only three small values per loan here.
    still_overdue = dict(returned_at__isnull=True, status__in=REMINDABLE_STATUSES, due_date__lt=now)
    overdue_loans = list(
        BorrowTransaction.objects.filter(**still_overdue)
        .order_by()
        .values_list("id", "member_id", "due_date")
    )
    if not overdue_loans:
        return

    # Step 3: which reminder step has each loan reached, and on what date?
    # Days late is counted from the SAME `now` for every loan (not the
    # model's days_overdue property, which reads the clock again on each
    # call), and the same way as the fine: whole days, rounded down.
    reached = {}   # loan id -> (days_late, step_date)
    member_of = {}
    for loan_id, member_id, due_date in overdue_loans:
        step = overdue_reminder_step((now - due_date).days)
        if step is not None:
            reached[loan_id] = ((now - due_date).days, (due_date + timedelta(days=step)).date())
            member_of[loan_id] = member_id

    # A step's date is never more than a week back (the longest gap
    # between steps), so only the last 8 days of log rows can matter.
    # Without this lower bound the lookup would read every daily row the
    # old version ever wrote for these loans.
    already_sent = set(
        NotificationLog.objects.filter(
            notification_type=NotificationLog.TYPE_OVERDUE,
            sent_for_date__gte=today - timedelta(days=OVERDUE_WEEKLY_EVERY_DAYS + 1),
            borrow_transaction_id__in=list(reached),
        ).values_list("borrow_transaction_id", "sent_for_date")
    )
    pending_by_member = defaultdict(list)
    for loan_id, (_, step_date) in reached.items():
        if (loan_id, step_date) not in already_sent:
            pending_by_member[member_of[loan_id]].append(loan_id)

    # Step 4: load the full rows one member batch at a time, and email.
    with _SentLog() as sent_log:
        _overdue_batches(pending_by_member, still_overdue, reached, sent_log)


def _overdue_batches(pending_by_member, still_overdue, reached, sent_log):
    from apps.borrow_transactions.models import BorrowTransaction

    # The filter is repeated, so a loan returned (or marked lost) since
    # step 2 drops out instead of being emailed.
    for loan_ids in _member_batches(pending_by_member):
        by_member = defaultdict(list)
        for txn in (
            BorrowTransaction.objects.select_related("member__library", "book_copy", "book_copy__book")
            .filter(id__in=loan_ids, **still_overdue)
            .order_by("due_date")
        ):
            by_member[txn.member_id].append(txn)

        for txns in by_member.values():
            _email_member_overdue(txns, reached, sent_log)


def _email_member_overdue(txns, reached, sent_log):
    """One member's overdue email, then the log rows for its loans."""
    member = txns[0].member
    if not member.email:
        logger.info("send_overdue_reminders: member %s has no email on file, skipping", member.member_id)
        return

    books = [
        {
            "title": txn.book_copy.book.title,
            "barcode": txn.book_copy.barcode,
            "due_date": txn.due_date,
            "days_overdue": reached[txn.id][0],
            "fine_amount": txn.fine_amount,
        }
        for txn in txns
    ]
    total_fines = sum((book["fine_amount"] for book in books), Decimal("0.00"))
    subject = (
        "A book is overdue" if len(books) == 1
        else f"{len(books)} books are overdue"
    )

    try:
        _send_email(
            subject=subject,
            template_base="overdue",
            context={"member": member, "books": books, "total_fines": total_fines},
            to_email=member.email,
            library=member.library,
        )
    except Exception:
        # Not logged, so tomorrow's run sends this step again.
        logger.exception("send_overdue_reminders failed for member %s", member.member_id)
        return

    from .models import NotificationLog
    sent_log.add([
        NotificationLog(
            borrow_transaction_id=txn.id,
            notification_type=NotificationLog.TYPE_OVERDUE,
            sent_for_date=reached[txn.id][1],   # the step's date, not today
        )
        for txn in txns
    ])


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_reservation_created_email(self, reservation_id):
    """One reservation per call — fired once, right after creation."""
    from apps.reservations.models import Reservation

    try:
        reservation = Reservation.objects.select_related('member', 'book', 'library').get(id=reservation_id)
    except Reservation.DoesNotExist:
        logger.warning("send_reservation_created_email: reservation %s no longer exists", reservation_id)
        return

    member = reservation.member
    if not member.email:
        logger.info("send_reservation_created_email: member %s has no email on file, skipping", member.member_id)
        return

    try:
        _send_email(
            subject="Your reservation has been placed",
            template_base="reservation_created",
            context={"member": member, "book_title": reservation.book.title},
            to_email=member.email,
            library=reservation.library,
        )
    except Exception as exc:
        logger.exception("send_reservation_created_email failed for reservation %s", reservation_id)
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_reservation_cancelled_email(self, reservation_id):
    from apps.reservations.models import Reservation

    try:
        reservation = Reservation.objects.select_related('member', 'book', 'library').get(id=reservation_id)
    except Reservation.DoesNotExist:
        logger.warning("send_reservation_cancelled_email: reservation %s no longer exists", reservation_id)
        return

    member = reservation.member
    if not member.email:
        logger.info("send_reservation_cancelled_email: member %s has no email on file, skipping", member.member_id)
        return

    try:
        _send_email(
            subject="Your reservation has been cancelled",
            template_base="reservation_cancelled",
            context={"member": member, "book_title": reservation.book.title},
            to_email=member.email,
            library=reservation.library,
        )
    except Exception as exc:
        logger.exception("send_reservation_cancelled_email failed for reservation %s", reservation_id)
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_reservation_ready_email(self, reservation_id):
    """Fired once, at the moment a copy is assigned to the reservation."""
    from apps.reservations.models import Reservation

    try:
        reservation = Reservation.objects.select_related('member', 'book', 'library').get(id=reservation_id)
    except Reservation.DoesNotExist:
        logger.warning("send_reservation_ready_email: reservation %s no longer exists", reservation_id)
        return

    member = reservation.member
    if not member.email:
        logger.info("send_reservation_ready_email: member %s has no email on file, skipping", member.member_id)
        return

    if not reservation.expires_at:
        logger.warning("send_reservation_ready_email: reservation %s has no expires_at set", reservation_id)
        return

    try:
        _send_email(
            subject="Your reserved book is ready for collection",
            template_base="reservation_ready",
            context={
                "member": member,
                "book_title": reservation.book.title,
                "reservation_expiry_date": reservation.expires_at,
            },
            to_email=member.email,
            library=reservation.library,
        )
    except Exception as exc:
        logger.exception("send_reservation_ready_email failed for reservation %s", reservation_id)
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_reservation_expired_email(self, reservation_id):
    from apps.reservations.models import Reservation

    try:
        reservation = Reservation.objects.select_related('member', 'book', 'library').get(id=reservation_id)
    except Reservation.DoesNotExist:
        logger.warning("send_reservation_expired_email: reservation %s no longer exists", reservation_id)
        return

    member = reservation.member
    if not member.email:
        logger.info("send_reservation_expired_email: member %s has no email on file, skipping", member.member_id)
        return

    try:
        _send_email(
            subject="Your reservation has expired",
            template_base="reservation_expired",
            context={"member": member, "book_title": reservation.book.title},
            to_email=member.email,
            library=reservation.library,
        )
    except Exception as exc:
        logger.exception("send_reservation_expired_email failed for reservation %s", reservation_id)
        raise self.retry(exc=exc)


@shared_task
def send_reservation_reminders():
    """
    Runs once daily (see CELERY_BEAT_SCHEDULE). Finds every reservation
    currently 'reserved' (copy assigned, awaiting pickup) that hasn't
    expired yet, and reminds the member. Deduped via NotificationLog's
    new reservation_id field, same shape/reasoning as
    send_due_soon_reminders/send_overdue_reminders above — a Beat
    misfire/retry within the same day can't double-send, and
    single_run() stops two copies running at the same time.
    """
    with single_run("reservation") as got_it:
        if not got_it:
            return "Another run is still going; skipped."
        return _send_reservation_reminders()


def _send_reservation_reminders():
    from apps.reservations.models import Reservation
    from .models import NotificationLog

    now = timezone.now()
    today = now.date()

    pending_reservations = list(
        Reservation.objects.select_related('member', 'book', 'library').filter(
            status=Reservation.STATUS_RESERVED,
            expires_at__gte=now,
        )
    )
    if not pending_reservations:
        return 'No pending reservations to remind.'

    # NOT ON THE DAY THE BOOK BECAME READY: the member got the "your book
    # is ready" email then, so a reminder the same day is just noise.
    # There is no "ready at" column, but a hold always starts with
    # expires_at = (moment it became ready) + HOLD_PERIOD_DAYS (see
    # reservations/services.py), so we can work it back. "Same day" is
    # judged in Nairobi time, the day the member lives in.
    local_today = timezone.localtime(now, timezone_for_emails()).date()
    hold = timedelta(days=Reservation.HOLD_PERIOD_DAYS)
    pending_reservations = [
        r for r in pending_reservations
        if timezone.localtime(r.expires_at - hold, timezone_for_emails()).date() < local_today
    ]

    already_sent = set(
        NotificationLog.objects.filter(
            notification_type=NotificationLog.TYPE_RESERVATION_REMINDER,
            sent_for_date=today,
            reservation_id__in=[r.id for r in pending_reservations],
        ).values_list('reservation_id', flat=True)
    )
    pending = [r for r in pending_reservations if r.id not in already_sent]
    if not pending:
        return 'No pending reservations to remind.'

    sent_count = 0
    # Rows are written in groups as we go (and whatever is left when the
    # loop ends or fails), not all at the very end: a crash half way no
    # longer means everyone already emailed is emailed again.
    with _SentLog() as sent_log:
        for reservation in pending:
            member = reservation.member
            if not member.email:
                logger.info("send_reservation_reminders: member %s has no email on file, skipping", member.member_id)
                continue

            try:
                _send_email(
                    subject="Reminder: your reserved book is waiting for collection",
                    template_base="reservation_reminder",
                    context={
                        "member": member,
                        "book_title": reservation.book.title,
                        "reservation_expiry_date": reservation.expires_at,
                    },
                    to_email=member.email,
                    library=reservation.library,
                )
            except Exception:
                logger.exception("send_reservation_reminders failed for reservation %s", reservation.id)
                continue

            sent_log.add([NotificationLog(
                reservation_id=reservation.id,
                notification_type=NotificationLog.TYPE_RESERVATION_REMINDER,
                sent_for_date=today,
            )])
            sent_count += 1

    return f"Sent {sent_count} reservation reminder email(s)."


@shared_task(name="notifications.delete_old_notification_logs")
def delete_old_notification_logs():
    """
    Runs nightly (see CELERY_BEAT_SCHEDULE). Deletes notification_log rows
    older than LOG_RETENTION_DAYS (90), so the table stops growing forever.
    Returns how many rows were deleted.

    WHY IN CHUNKS: one DELETE of a year's rows would hold its locks and
    write a large amount of WAL in one go. LOG_DELETE_CHUNK rows per
    statement keeps each step short; every chunk is its own small
    transaction (autocommit), so a crash half way keeps what was done.
    Measured on 320,000 rows: finding one chunk of 10,000 old rows takes
    about 3 ms.

    Safe to run any time: no job reads rows this old (see
    LOG_RETENTION_DAYS), and single_run() keeps two cleanups from racing.
    """
    from .models import NotificationLog

    cutoff = timezone.now() - timedelta(days=LOG_RETENTION_DAYS)
    deleted = 0
    with single_run("log_cleanup") as got_it:
        if not got_it:
            return 0
        while True:
            ids = list(
                NotificationLog.objects.filter(sent_at__lt=cutoff)
                .values_list("id", flat=True)[:LOG_DELETE_CHUNK]
            )
            if not ids:
                break
            count, _ = NotificationLog.objects.filter(id__in=ids).delete()
            deleted += count
    if deleted:
        logger.info("delete_old_notification_logs: deleted %s rows older than %s days", deleted, LOG_RETENTION_DAYS)

    # Same nightly run: old email_outbox rows (sent ones after 30 days,
    # given-up ones after 90). See outbox.delete_old_rows.
    from .outbox import delete_old_rows
    outbox_deleted = delete_old_rows()
    if outbox_deleted:
        logger.info("delete_old_notification_logs: deleted %s old email_outbox rows", outbox_deleted)
    return deleted


# ---------------------------------------------------------------------------
# Email outbox (see outbox.py for the whole design)
# ---------------------------------------------------------------------------

@shared_task(name="notifications.deliver_outbox_email")
def deliver_outbox_email(outbox_id):
    """Send one EmailOutbox row, at most once. Queued after the commit, and by requeue_unsent_emails."""
    from .outbox import deliver
    return deliver(outbox_id)


@shared_task(name="notifications.requeue_unsent_emails")
def requeue_unsent_emails():
    """
    Runs every minute (see CELERY_BEAT_SCHEDULE). Hands every email that
    is still unsent (Redis was down after the commit, a worker crashed, or
    Resend failed) to the queue again. Normally finds nothing.

    If Redis itself is down, Celery Beat cannot start this job either;
    the first run after Redis comes back catches up on everything.
    """
    from .outbox import requeue_unsent
    return requeue_unsent()
