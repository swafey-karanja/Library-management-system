"""
tests.py - notifications tests

Rollback-safe TestCase only: the test database is the real database
(KEEPDB), and TestCase undoes everything a test creates. Emails are never
really sent: _send_email is replaced by a mock that records each call.

THE REAL DATABASE MAY HOLD REAL LOANS
-------------------------------------
The jobs scan every loan, so on the real database they also "email" real
overdue members (into the mock; nothing is sent, and the fine refresh is
rolled back). That is why every assertion looks only at the calls for the
test's OWN members (calls_to), never at "was _send_email called at all".

HOW "DAYS PASSING" IS SIMULATED
-------------------------------
The overdue task decides everything from timezone.now(). The tests patch
django.utils.timezone.now to return "due date + N days", so a whole month
of nightly runs can be played in one test without waiting.
"""
import uuid
from datetime import timedelta
from unittest import mock

from django.conf import settings

from django.test import TestCase
from django.utils import timezone

from apps.borrow_transactions.models import BorrowTransaction
# Factory helpers only (no test classes), so nothing is collected twice.
from apps.borrow_transactions.tests import make_book, make_copy, make_library, make_loan, make_member

from . import tasks
from .models import NotificationLog


def calls_to(send, *members):
    """The mocked _send_email calls addressed to these members only."""
    emails = {member.email for member in members}
    return [c for c in send.call_args_list if c.kwargs["to_email"] in emails]


def _loan_due_at(library, book, member, due_date, status=None):
    loan = make_loan(make_copy(library, book), member)
    fields = {"due_date": due_date}
    if status:
        fields["status"] = status
    BorrowTransaction.objects.filter(pk=loan.pk).update(**fields)
    loan.refresh_from_db()
    return loan


class OverdueReminderStepTests(TestCase):
    def test_steps(self):
        expected = {0: None, 1: 1, 2: 1, 3: 3, 6: 3, 7: 7, 13: 7, 14: 14, 20: 14, 21: 21, 200: 196}
        for days_late, step in expected.items():
            self.assertEqual(tasks.overdue_reminder_step(days_late), step, days_late)


class OverdueReminderScheduleTests(TestCase):
    def setUp(self):
        self.library = make_library()
        self.book = make_book()
        self.member = make_member(self.library)
        # Due at a fixed time, a little in the past so the rows are valid.
        self.due = (timezone.now() - timedelta(days=60)).replace(hour=15, minute=0, second=0, microsecond=0)

    def run_on_day(self, day):
        """Run the nightly task as if it were 07:00 on the given day after the due date."""
        fake_now = self.due + timedelta(days=day, hours=16)   # 15:00 + 16 h = 07:00 next morning
        with mock.patch("django.utils.timezone.now", return_value=fake_now), \
             mock.patch.object(tasks, "_send_email") as send:
            tasks.send_overdue_reminders()
        return calls_to(send, self.member)

    def days_emailed(self, days):
        return [day for day in days if self.run_on_day(day)]

    def test_day_1_3_7_then_weekly_over_a_month(self):
        _loan_due_at(self.library, self.book, self.member, self.due)
        # 07:00 on "day d" is d whole days late (+16 h), so the emails land
        # on days 1, 3, 7, 14, 21 and 28 - six emails, not thirty.
        self.assertEqual(self.days_emailed(range(0, 31)), [1, 3, 7, 14, 21, 28])

    def test_a_second_run_on_the_same_day_sends_nothing(self):
        _loan_due_at(self.library, self.book, self.member, self.due)
        self.assertTrue(self.run_on_day(3))
        self.assertFalse(self.run_on_day(3))

    def test_a_missed_run_is_caught_up_once(self):
        _loan_due_at(self.library, self.book, self.member, self.due)
        self.assertTrue(self.run_on_day(1))
        # The job was down on day 3; day 4 sends the day-3 reminder...
        self.assertTrue(self.run_on_day(4))
        # ...and day 5 and 6 send nothing more.
        self.assertFalse(self.run_on_day(5))
        self.assertFalse(self.run_on_day(6))

    def test_several_missed_steps_send_one_email_not_a_burst(self):
        _loan_due_at(self.library, self.book, self.member, self.due)
        calls = self.run_on_day(16)            # nothing ever sent; steps 1, 3, 7, 14 all passed
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].kwargs["context"]["books"][0]["days_overdue"], 16)

    def test_rows_from_the_old_daily_version_mean_no_extra_email(self):
        loan = _loan_due_at(self.library, self.book, self.member, self.due)
        # The old version logged one row per day with sent_for_date = that day.
        for day in range(1, 11):
            NotificationLog.objects.create(
                borrow_transaction_id=loan.pk, notification_type=NotificationLog.TYPE_OVERDUE,
                sent_for_date=(self.due + timedelta(days=day, hours=16)).date(),
            )
        self.assertFalse(self.run_on_day(10))   # step 7 already covered by an old row
        self.assertTrue(self.run_on_day(14))    # the next step still goes out

    def test_only_the_loans_due_a_reminder_are_listed(self):
        a = _loan_due_at(self.library, self.book, self.member, self.due)
        _loan_due_at(self.library, self.book, self.member, self.due + timedelta(days=1))
        self.run_on_day(1)                       # a: day 1 -> sent; b: day 0 -> nothing
        calls = self.run_on_day(2)               # a: still step 1 (sent); b: day 1 -> sent
        books = calls[0].kwargs["context"]["books"]
        self.assertEqual(len(books), 1)
        self.assertNotEqual(books[0]["barcode"], a.book_copy.barcode)


class LostLoanEmailTests(TestCase):
    def setUp(self):
        self.library = make_library()
        self.book = make_book()
        self.member = make_member(self.library)

    def test_a_lost_loan_gets_no_overdue_email(self):
        _loan_due_at(self.library, self.book, self.member,
                     timezone.now() - timedelta(days=5, hours=2), status=BorrowTransaction.STATUS_LOST)
        with mock.patch.object(tasks, "_send_email") as send:
            tasks.send_overdue_reminders()
        self.assertEqual(calls_to(send, self.member), [])

    def test_a_lost_loan_gets_no_due_soon_email(self):
        _loan_due_at(self.library, self.book, self.member,
                     timezone.now() + timedelta(hours=24), status=BorrowTransaction.STATUS_LOST)
        with mock.patch.object(tasks, "_send_email") as send:
            tasks.send_due_soon_reminders()
        self.assertEqual(calls_to(send, self.member), [])

    def test_lost_loans_are_left_out_but_the_members_other_late_book_is_still_sent(self):
        late = _loan_due_at(self.library, self.book, self.member, timezone.now() - timedelta(days=1, hours=2))
        _loan_due_at(self.library, self.book, self.member,
                     timezone.now() - timedelta(days=1, hours=2), status=BorrowTransaction.STATUS_LOST)
        with mock.patch.object(tasks, "_send_email") as send:
            tasks.send_overdue_reminders()
        books = calls_to(send, self.member)[0].kwargs["context"]["books"]
        self.assertEqual([b["barcode"] for b in books], [late.book_copy.barcode])

    def test_an_active_loan_due_soon_is_still_reminded(self):
        _loan_due_at(self.library, self.book, self.member, timezone.now() + timedelta(hours=24))
        with mock.patch.object(tasks, "_send_email") as send:
            tasks.send_due_soon_reminders()
        self.assertEqual(len(calls_to(send, self.member)), 1)


class SingleRunTests(TestCase):
    """
    single_run(): a second copy of a job must skip, not email everyone again.
    "Another copy is running" is played by a SECOND database connection
    holding the job's lock. It only takes a lock and writes nothing, so it
    is safe on the real database.
    """

    def setUp(self):
        self.library = make_library()
        self.book = make_book()
        self.member = make_member(self.library)
        _loan_due_at(self.library, self.book, self.member, timezone.now() - timedelta(days=1, hours=2))

    def other_connection_holding(self, job_name):
        import zlib
        from django.db import connections
        other = connections.create_connection("default")
        key = zlib.crc32(f"notifications.{job_name}".encode())
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(%s)", [key])
        self.addCleanup(other.close)       # closing the connection releases its lock
        return other

    def test_a_second_copy_skips_while_the_first_is_running(self):
        self.other_connection_holding("overdue")
        with mock.patch.object(tasks, "_send_email") as send:
            tasks.send_overdue_reminders()
        send.assert_not_called()

    def test_a_different_job_is_not_blocked(self):
        self.other_connection_holding("due_soon")
        with mock.patch.object(tasks, "_send_email") as send:
            tasks.send_overdue_reminders()
        self.assertEqual(len(calls_to(send, self.member)), 1)

    def test_the_lock_is_released_after_a_run(self):
        with mock.patch.object(tasks, "_send_email"):
            tasks.send_overdue_reminders()
        import zlib
        from django.db import connections
        other = connections.create_connection("default")
        self.addCleanup(other.close)
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [zlib.crc32(b"notifications.overdue")])
            self.assertTrue(cursor.fetchone()[0])


class EmailTextTests(TestCase):
    """What the member actually reads: plain text unescaped, times in Nairobi."""

    def render_checkout(self, title, name, borrowed_at):
        from django.core import mail
        tasks._send_email(
            subject="s", template_base="checkout", to_email="m@test.example",
            context={"member": {"name": name},
                     "books": [{"title": title, "barcode": "BC1", "borrowed_at": borrowed_at,
                                "due_date": borrowed_at + timedelta(days=14)}]},
        )
        message = mail.outbox[-1]
        return message.body, message.alternatives[0][0]

    def test_plain_text_is_not_html_escaped(self):
        text, html = self.render_checkout("Pride & Prejudice <2nd ed>", "O'Brien", timezone.now())
        self.assertIn("Pride & Prejudice <2nd ed>", text)
        self.assertIn("Hi O'Brien,", text)
        # The HTML part must still be escaped (a title can't inject markup).
        self.assertIn("Pride &amp; Prejudice &lt;2nd ed&gt;", html)

    def test_times_are_shown_in_nairobi_time(self):
        from datetime import datetime, timezone as dt_tz
        borrowed = datetime(2026, 5, 30, 8, 36, tzinfo=dt_tz.utc)
        text, html = self.render_checkout("A Book", "Ann", borrowed)
        self.assertIn("30 May 2026, 11:36 AM EAT", text)
        self.assertIn("30 May 2026, 11:36 AM EAT", html)
        # Rendering must not leave Nairobi switched on for the rest of the worker.
        self.assertEqual(timezone.get_current_timezone_name(), "UTC")

    def test_loan_update_email_shows_nairobi_time(self):
        from datetime import datetime, timezone as dt_tz
        from apps.borrow_transactions import notifications as loan_notifications
        with mock.patch.object(tasks.deliver_outbox_email, "delay"), \
             self.captureOnCommitCallbacks(execute=True):
            loan_notifications.notify_update(
                "00000000-0000-0000-0000-000000000001",
                {"due_date": datetime(2026, 5, 30, 8, 36, tzinfo=dt_tz.utc)},
                {"due_date": datetime(2026, 6, 6, 21, 0, tzinfo=dt_tz.utc)},
            )
        from .models import EmailOutbox
        row = EmailOutbox.objects.get(task_name="send_update_email",
                                      args__0="00000000-0000-0000-0000-000000000001")
        changes = row.args[1]
        self.assertEqual(changes["due_date"], {"old": "30 May 2026, 11:36 AM EAT",
                                               "new": "07 June 2026, 12:00 AM EAT"})


class MemberBatchTests(TestCase):
    """Loans are loaded a few members at a time; each member still gets ONE email."""

    def test_each_member_gets_one_email_with_all_their_books(self):
        library, book = make_library(), make_book()
        members = [make_member(library) for _ in range(5)]
        for member in members:
            for _ in range(2):
                _loan_due_at(library, book, member, timezone.now() - timedelta(days=1, hours=2))
        with mock.patch.object(tasks, "MEMBER_BATCH_SIZE", 2), \
             mock.patch.object(tasks, "_send_email") as send:
            tasks.send_overdue_reminders()
        mine = calls_to(send, *members)
        sent = {c.kwargs["to_email"]: len(c.kwargs["context"]["books"]) for c in mine}
        self.assertEqual(sent, {m.email: 2 for m in members})
        self.assertEqual(len(mine), 5)


class LogCleanupTests(TestCase):
    """delete_old_notification_logs(): rows older than 90 days go, newer ones stay."""

    def make_row(self, days_ago):
        row = NotificationLog.objects.create(
            borrow_transaction_id=uuid.uuid4(), notification_type=NotificationLog.TYPE_OVERDUE,
            sent_for_date=timezone.now().date() - timedelta(days=days_ago),
        )
        # sent_at is auto_now_add, so it is set after the insert.
        NotificationLog.objects.filter(pk=row.pk).update(sent_at=timezone.now() - timedelta(days=days_ago))
        return row.pk

    def test_old_rows_are_deleted_in_chunks_and_recent_rows_kept(self):
        old = [self.make_row(days) for days in (91, 120, 400)]
        recent = [self.make_row(days) for days in (0, 30, 89)]
        with mock.patch.object(tasks, "LOG_DELETE_CHUNK", 2):     # 3 old rows -> 2 chunks
            deleted = tasks.delete_old_notification_logs()
        self.assertGreaterEqual(deleted, 3)    # >= : the real database may hold old rows too
        self.assertFalse(NotificationLog.objects.filter(pk__in=old).exists())
        self.assertEqual(NotificationLog.objects.filter(pk__in=recent).count(), 3)


class SentLogTests(TestCase):
    """_SentLog: rows are written in groups, and what is waiting is written even on an error."""

    def row(self):
        return NotificationLog(borrow_transaction_id=uuid.uuid4(),
                               notification_type=NotificationLog.TYPE_OVERDUE,
                               sent_for_date=timezone.now().date())

    def test_writes_in_groups_and_the_rest_when_the_job_fails(self):
        rows = [self.row() for _ in range(3)]
        ids = [r.borrow_transaction_id for r in rows]
        mine = NotificationLog.objects.filter(borrow_transaction_id__in=ids)
        with mock.patch.object(tasks, "LOG_FLUSH_EVERY", 2):
            with self.assertRaises(RuntimeError):
                with tasks._SentLog() as sent_log:
                    sent_log.add(rows[:2])
                    self.assertEqual(mine.count(), 2)         # a full group is written at once
                    sent_log.add(rows[2:])
                    self.assertEqual(mine.count(), 2)         # one row waiting
                    raise RuntimeError("the job stopped half way")
        self.assertEqual(mine.count(), 3)                     # ...and written on the way out

    def test_overdue_job_writes_one_insert_not_one_per_member(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        library, book = make_library(), make_book()
        for _ in range(5):
            _loan_due_at(library, book, make_member(library), timezone.now() - timedelta(days=1, hours=2))
        rows_before = NotificationLog.objects.count()
        with mock.patch.object(tasks, "_send_email"), CaptureQueriesContext(connection) as ctx:
            tasks.send_overdue_reminders()
        inserts = [q for q in ctx.captured_queries if q["sql"].startswith('INSERT INTO "notification_log"')]
        # One per 200 rows. Real overdue loans on the real database can add
        # more rows, so allow for them: never one INSERT per member.
        rows = NotificationLog.objects.count() - rows_before      # rows this run wrote
        self.assertGreaterEqual(rows, 5)
        self.assertLessEqual(len(inserts), rows // tasks.LOG_FLUSH_EVERY + 1)


class LibraryAndCurrencyTests(TestCase):
    """Emails say which library wrote them and show amounts in KES."""

    def setUp(self):
        self.library = make_library()
        self.book = make_book()
        self.member = make_member(self.library)

    def my_email(self):
        from django.core import mail
        return [m for m in mail.outbox if m.to == [self.member.email]][-1]

    def test_return_email_has_library_name_and_kes(self):
        from decimal import Decimal
        loan = _loan_due_at(self.library, self.book, self.member, timezone.now() - timedelta(days=3))
        BorrowTransaction.objects.filter(pk=loan.pk).update(
            returned_at=timezone.now(), status="returned", fine_amount=Decimal("1250.00"))
        tasks.send_return_email.apply(args=[[str(loan.pk)]])
        message = self.my_email()
        self.assertEqual(message.from_email, f"{self.library.name} <{settings.RESEND_FROM_EMAIL}>")
        self.assertIn("Fine: KES 1,250.00", message.body)
        self.assertIn("Total fines from this return: KES 1,250.00", message.body)
        self.assertIn(self.library.name, message.body)
        self.assertIn("KES 1,250.00", message.alternatives[0][0])

    def test_a_library_name_cannot_break_the_from_header(self):
        from types import SimpleNamespace
        sender = tasks._sender(SimpleNamespace(name='Bad\r\nBcc: x@evil.test, "Lib"'))
        self.assertNotIn("\n", sender)
        self.assertTrue(sender.endswith(f"<{settings.RESEND_FROM_EMAIL}>"))

    def test_update_email_shows_fine_in_kes(self):
        loan = _loan_due_at(self.library, self.book, self.member, timezone.now() - timedelta(days=3))
        with mock.patch.object(tasks, "_send_email") as send:
            tasks.send_update_email.apply(args=[str(loan.pk), {"fine_amount": {"old": "1.50", "new": "0.00"}}])
        change = send.call_args.kwargs["context"]["changes"][0]
        self.assertEqual((change["old"], change["new"]), ("KES 1.50", "KES 0.00"))
        self.assertEqual(send.call_args.kwargs["library"], self.library)


class ReservationReminderTests(TestCase):
    def setUp(self):
        from apps.borrow_transactions.tests import make_hold
        self.library = make_library()
        self.book = make_book()
        self.member = make_member(self.library)
        self.make_hold = lambda expires_in: make_hold(
            self.library, self.book, self.member, make_copy(self.library, self.book), expires_in=expires_in)

    def run_reminders(self):
        with mock.patch.object(tasks, "_send_email") as send:
            tasks.send_reservation_reminders()
        return calls_to(send, self.member)

    def test_no_reminder_on_the_day_the_book_became_ready(self):
        from apps.reservations.models import Reservation
        self.make_hold(timedelta(days=Reservation.HOLD_PERIOD_DAYS) - timedelta(minutes=1))   # ready a minute ago
        self.assertEqual(self.run_reminders(), [])

    def test_reminder_from_the_next_day_once_a_day(self):
        from apps.reservations.models import Reservation
        self.make_hold(timedelta(days=Reservation.HOLD_PERIOD_DAYS - 1, hours=-1))   # ready yesterday
        calls = self.run_reminders()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].kwargs["library"], self.library)
        self.assertEqual(self.run_reminders(), [])        # second run the same day: nothing


class EmailOutboxTests(TestCase):
    """
    The email outbox (outbox.py): an email is remembered in the same
    transaction as the change, survives Redis being down, and is sent once.
    Redis is never touched: deliver_outbox_email.delay is replaced by a
    mock (or by one that raises, to play "Redis is down").
    """

    def setUp(self):
        self.library = make_library()
        self.book = make_book()
        self.member = make_member(self.library)
        self.loan = _loan_due_at(self.library, self.book, self.member, timezone.now() + timedelta(days=7))

    def queue_checkout(self, redis_down=False):
        from django.db import transaction
        from .outbox import queue_email
        effect = ConnectionRefusedError("redis is down") if redis_down else None
        with mock.patch.object(tasks.deliver_outbox_email, "delay", side_effect=effect) as delay, \
             self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                row = queue_email("send_checkout_email", [str(self.loan.pk)])
        row.refresh_from_db()
        return row, delay

    def test_normal_path_queues_right_after_commit(self):
        row, delay = self.queue_checkout()
        delay.assert_called_once_with(str(row.pk))
        self.assertIsNotNone(row.queued_at)
        self.assertIsNone(row.sent_at)

    def test_a_rolled_back_change_leaves_no_email(self):
        from django.db import transaction
        from .models import EmailOutbox
        from .outbox import queue_email
        with mock.patch.object(tasks.deliver_outbox_email, "delay") as delay, \
             self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    row = queue_email("send_checkout_email", [str(self.loan.pk)])
                    raise RuntimeError("the checkout failed")
            except RuntimeError:
                pass
        self.assertFalse(EmailOutbox.objects.filter(pk=row.pk).exists())
        delay.assert_not_called()

    def test_redis_outage_email_is_sent_when_redis_is_back(self):
        from django.core import mail
        from .outbox import FIRST_RETRY_AFTER, requeue_unsent
        with self.assertLogs("django.test", level="ERROR"):        # the hand-over error, logged
            row, _ = self.queue_checkout(redis_down=True)
        self.assertIsNone(row.queued_at)

        # The every-minute job, too early: nothing yet (the fast path gets 2 minutes).
        with mock.patch.object(tasks.deliver_outbox_email, "delay") as delay:
            requeue_unsent(now=timezone.now())
        self.assertNotIn(mock.call(str(row.pk)), delay.call_args_list)

        # Still down 3 minutes later: the job stops quietly, the row waits.
        later = timezone.now() + FIRST_RETRY_AFTER + timedelta(minutes=1)
        with mock.patch.object(tasks.deliver_outbox_email, "delay", side_effect=ConnectionRefusedError()):
            requeue_unsent(now=later)
        row.refresh_from_db()
        self.assertIsNone(row.queued_at)

        # Redis is back: the job queues it, and the worker sends it.
        with mock.patch.object(tasks.deliver_outbox_email, "delay",
                               side_effect=lambda row_id: tasks.deliver_outbox_email(row_id)):
            requeue_unsent(now=later)
        row.refresh_from_db()
        self.assertIsNotNone(row.sent_at)
        sent = [m for m in mail.outbox if m.to == [self.member.email]]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].subject, "You've checked out a book")

    def test_delivering_the_same_row_twice_sends_one_email(self):
        from django.core import mail
        row, _ = self.queue_checkout()
        self.assertEqual(tasks.deliver_outbox_email(str(row.pk)), "sent")
        self.assertEqual(tasks.deliver_outbox_email(str(row.pk)), "skipped")
        self.assertEqual(len([m for m in mail.outbox if m.to == [self.member.email]]), 1)

    def test_a_failed_send_is_retried_later_then_given_up(self):
        from .outbox import MAX_ATTEMPTS, RETRY_AFTER, due_for_requeue
        row, _ = self.queue_checkout()
        with mock.patch.object(tasks, "_send_email", side_effect=RuntimeError("resend is down")):
            self.assertEqual(tasks.deliver_outbox_email(str(row.pk)), "failed")
        row.refresh_from_db()
        self.assertEqual((row.attempts, row.sent_at), (1, None))
        self.assertIn("resend is down", row.last_error)
        # Not again straight away; again after RETRY_AFTER x attempts.
        self.assertFalse(due_for_requeue(row, row.queued_at + RETRY_AFTER - timedelta(seconds=1)))
        self.assertTrue(due_for_requeue(row, row.queued_at + RETRY_AFTER))
        row.attempts = MAX_ATTEMPTS
        self.assertFalse(due_for_requeue(row, row.queued_at + timedelta(days=1)))   # gave up

    def test_only_known_email_tasks_are_accepted(self):
        from .outbox import queue_email
        with self.assertRaises(ValueError):
            queue_email("delete_old_notification_logs")

    def test_old_rows_are_cleaned_up_nightly(self):
        from .models import EmailOutbox
        from .outbox import MAX_ATTEMPTS, delete_old_rows
        now = timezone.now()
        old_sent = EmailOutbox.objects.create(task_name="send_checkout_email", args=[[]],
                                              sent_at=now - timedelta(days=31))
        new_sent = EmailOutbox.objects.create(task_name="send_checkout_email", args=[[]],
                                              sent_at=now - timedelta(days=5))
        unsent = EmailOutbox.objects.create(task_name="send_checkout_email", args=[[]],
                                            created_at=now - timedelta(days=200))   # still owed: kept
        gave_up = EmailOutbox.objects.create(task_name="send_checkout_email", args=[[]], attempts=MAX_ATTEMPTS,
                                             created_at=now - timedelta(days=91))
        delete_old_rows(now)
        left = set(EmailOutbox.objects.filter(pk__in=[old_sent.pk, new_sent.pk, unsent.pk, gave_up.pk])
                   .values_list("pk", flat=True))
        self.assertEqual(left, {new_sent.pk, unsent.pk})

    def test_a_real_checkout_saves_its_email_row(self):
        from apps.borrow_transactions.tests import _call, make_librarian
        from apps.borrow_transactions.views import BorrowCheckoutView
        from apps.book_copies.models import BookCopy
        from .models import EmailOutbox
        copy = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        with mock.patch.object(tasks.deliver_outbox_email, "delay") as delay, \
             self.captureOnCommitCallbacks(execute=True):
            response = _call(BorrowCheckoutView, "post", make_librarian(self.library),
                             {"book_copy": str(copy.pk), "member": str(self.member.pk)})
        self.assertEqual(response.status_code, 201)
        loan = BorrowTransaction.objects.get(book_copy=copy)
        row = EmailOutbox.objects.get(task_name="send_checkout_email", args=[[str(loan.pk)]])
        delay.assert_called_once_with(str(row.pk))
