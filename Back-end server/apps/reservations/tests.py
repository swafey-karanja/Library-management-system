"""
reservations/tests.py — tests for closing a reservation (cancel / expire) and
for the book-copy edit that must not undo a concurrent status change.

The factory helpers (make_library, make_copy, ...) are reused from
apps.borrow_transactions.tests so there is one definition of them.

These are rollback-safe TestCases (no TransactionTestCase: your settings point
the test database at the real one). The real concurrency tests (threads) are in
the scratch harness, not in the repo.
"""
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.book_copies.models import BookCopy
from apps.borrow_transactions.models import BorrowTransaction
from apps.borrow_transactions.tests import (
    _call, _sql, make_book, make_copy, make_hold, make_librarian, make_library, make_member,
    make_waiting_reservation, BorrowCheckoutView,
)
from apps.inventory.models import Inventory
from apps.reservations import tasks
from apps.reservations.models import Reservation
from apps.reservations.views import ReservationCancelView

NOTIFY = [
    "apps.notifications.tasks.deliver_outbox_email.delay",
    "apps.notifications.tasks.deliver_outbox_email.delay",
    "apps.notifications.tasks.deliver_outbox_email.delay",
    "apps.notifications.tasks.deliver_outbox_email.delay",
]


class _Base(TestCase):
    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()
        self.holder = make_member(self.library)
        self.copy = make_copy(self.library, self.book, status=BookCopy.STATUS_RESERVED)
        self.hold = make_hold(self.library, self.book, self.holder, self.copy)
        patches = [mock.patch(n) for n in NOTIFY]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def cancel(self, reservation=None):
        return _call(ReservationCancelView, "post", self.librarian, {}, pk=(reservation or self.hold).pk)

    def reload(self):
        self.copy.refresh_from_db()
        self.hold.refresh_from_db()


class CancelReservationTests(_Base):
    def test_cancelling_a_hold_puts_the_copy_back_on_the_shelf(self):
        self.assertEqual(self.cancel().status_code, 200)
        self.reload()
        self.assertEqual(self.hold.status, Reservation.STATUS_CANCELLED)
        self.assertEqual(self.copy.status, BookCopy.STATUS_AVAILABLE)
        inv = Inventory.objects.get(library=self.library, book=self.book)
        self.assertEqual((inv.available_copies, inv.reserved_copies), (1, 0))

    def test_cancelling_a_hold_hands_the_copy_to_the_next_waiting_member(self):
        waiter = make_waiting_reservation(self.library, self.book, make_member(self.library))
        self.assertEqual(self.cancel().status_code, 200)
        waiter.refresh_from_db(); self.copy.refresh_from_db()
        self.assertEqual((waiter.status, waiter.book_copy_id), (Reservation.STATUS_RESERVED, self.copy.pk))
        self.assertEqual(self.copy.status, BookCopy.STATUS_RESERVED)

    def test_cancelling_a_waiting_reservation_touches_no_copy(self):
        waiting = make_waiting_reservation(self.library, self.book, make_member(self.library))
        self.assertEqual(self.cancel(waiting).status_code, 200)
        waiting.refresh_from_db(); self.copy.refresh_from_db()
        self.assertEqual(waiting.status, Reservation.STATUS_CANCELLED)
        self.assertEqual(self.copy.status, BookCopy.STATUS_RESERVED)      # still the other hold's copy

    def test_a_picked_up_hold_cannot_be_cancelled_and_its_copy_stays_out(self):
        _call(BorrowCheckoutView, "post", self.librarian,
              {"book_copy": str(self.copy.pk), "member": str(self.holder.pk)})
        response = self.cancel()
        self.assertEqual(response.status_code, 400)
        self.reload()
        self.assertEqual(self.hold.status, Reservation.STATUS_CHECKED_OUT)
        self.assertEqual(self.copy.status, BookCopy.STATUS_BORROWED)

    def test_a_copy_marked_lost_is_not_put_back_on_the_shelf(self):
        BookCopy.objects.filter(pk=self.copy.pk).update(status=BookCopy.STATUS_LOST)
        self.assertEqual(self.cancel().status_code, 200)
        self.reload()
        self.assertEqual(self.hold.status, Reservation.STATUS_CANCELLED)
        self.assertEqual(self.copy.status, BookCopy.STATUS_LOST)

    def test_locks_the_copy_before_the_reservation_and_only_those_rows(self):
        with CaptureQueriesContext(connection) as ctx:
            self.cancel()
        locks = [q for q in _sql(ctx) if "FOR NO KEY UPDATE" in q]
        copy_at = next(i for i, q in enumerate(locks) if 'FROM "book_copies"' in q)
        res_at = next(i for i, q in enumerate(locks) if 'FROM "reservations"' in q and "OF" in q)
        self.assertLess(copy_at, res_at)
        self.assertNotIn("JOIN", locks[res_at])

    def test_another_librarys_reservation_is_a_404(self):
        other = make_library()
        foreign = make_waiting_reservation(other, self.book, make_member(other))
        self.assertEqual(self.cancel(foreign).status_code, 404)


class ExpireReservationTests(_Base):
    def expire_now(self, **update):
        Reservation.objects.filter(pk=self.hold.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1), **update)
        return tasks.expire_reservations()

    def test_an_expired_hold_frees_its_copy(self):
        self.assertIn("1 reservation", self.expire_now())
        self.reload()
        self.assertEqual(self.hold.status, Reservation.STATUS_EXPIRED)
        self.assertEqual(self.copy.status, BookCopy.STATUS_AVAILABLE)

    def test_an_expired_hold_hands_the_copy_to_the_next_waiter(self):
        waiter = make_waiting_reservation(self.library, self.book, make_member(self.library))
        self.expire_now()
        waiter.refresh_from_db()
        self.assertEqual(waiter.status, Reservation.STATUS_RESERVED)

    def test_holds_that_have_not_expired_are_left_alone(self):
        self.assertEqual(tasks.expire_reservations(), "No reservations to expire.")
        self.reload()
        self.assertEqual(self.hold.status, Reservation.STATUS_RESERVED)

    def test_a_hold_that_was_picked_up_is_not_expired(self):
        # The pickup committed after the task listed the hold, but before it locked it.
        Reservation.objects.filter(pk=self.hold.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        BookCopy.objects.filter(pk=self.copy.pk).update(status=BookCopy.STATUS_BORROWED)
        real = tasks.close_reservation

        def pickup_lands_first(reservation_id, new_status, expired_before=None):
            Reservation.objects.filter(pk=reservation_id).update(status=Reservation.STATUS_CHECKED_OUT)
            return real(reservation_id, new_status, expired_before=expired_before)

        with mock.patch.object(tasks, "close_reservation", pickup_lands_first):
            self.assertIn("0 reservation", tasks.expire_reservations())
        self.reload()
        self.assertEqual(self.hold.status, Reservation.STATUS_CHECKED_OUT)
        self.assertEqual(self.copy.status, BookCopy.STATUS_BORROWED)

    def test_one_failing_reservation_does_not_stop_the_batch(self):
        second_copy = make_copy(self.library, self.book, status=BookCopy.STATUS_RESERVED)
        second = make_hold(self.library, self.book, make_member(self.library), second_copy)
        Reservation.objects.filter(pk__in=[self.hold.pk, second.pk]).update(
            expires_at=timezone.now() - timedelta(minutes=1))
        real = tasks.close_reservation
        calls = []

        def flaky(reservation_id, *args, **kwargs):
            calls.append(reservation_id)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return real(reservation_id, *args, **kwargs)

        with mock.patch.object(tasks, "close_reservation", flaky), self.assertLogs(tasks.logger, "ERROR"):
            self.assertIn("1 reservation", tasks.expire_reservations())


class BookCopyEditDoesNotUndoStatusTests(TestCase):
    """H7: editing a copy's shelf location must write only that column."""

    def setUp(self):
        from apps.book_copies.views import BookCopyUpdateView
        self.view = BookCopyUpdateView
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.copy = make_copy(self.library, make_book(), status=BookCopy.STATUS_AVAILABLE)

    def patch(self, body, user=None):
        return _call(self.view, "patch", user or self.librarian, body, pk=self.copy.pk)

    def test_updates_only_the_changed_column_under_a_lock(self):
        with CaptureQueriesContext(connection) as ctx:
            response = self.patch({"shelf_location": "B-12"})
        self.assertEqual(response.status_code, 200, response.data)
        statements = _sql(ctx)
        updates = [q for q in statements if q.startswith('UPDATE "book_copies"')]
        self.assertEqual(len(updates), 1)
        self.assertNotIn('"status"', updates[0])
        self.assertTrue([q for q in statements if 'FROM "book_copies"' in q and "FOR NO KEY UPDATE OF" in q])
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.shelf_location, "B-12")

    def test_a_status_change_still_works_and_syncs_inventory(self):
        self.assertEqual(self.patch({"status": "damaged"}).status_code, 200)
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.STATUS_DAMAGED)
        inv = Inventory.objects.get(library=self.library, book=self.copy.book)
        self.assertEqual(inv.available_copies, 0)

    def test_sending_the_same_value_writes_nothing(self):
        with CaptureQueriesContext(connection) as ctx:
            self.patch({"status": "available"})
        self.assertFalse([q for q in _sql(ctx) if q.startswith('UPDATE "book_copies"')])

    def test_another_librarys_copy_is_a_404(self):
        other = make_library()
        foreign = make_copy(other, make_book(), status=BookCopy.STATUS_AVAILABLE)
        response = _call(self.view, "patch", self.librarian, {"shelf_location": "X"}, pk=foreign.pk)
        self.assertEqual(response.status_code, 404)


class HealStrandedReservationTests(TestCase):
    """
    heal_stranded_reservations(): the periodic "try again" for a fulfilment
    that failed after a commit. On the real database the job may also heal
    REAL stuck reservations inside the test; that is rolled back, so the
    assertions only look at this test's own rows.
    """

    def setUp(self):
        self.library = make_library()
        self.book = make_book()
        self.member = make_member(self.library)
        for name in NOTIFY:
            patcher = mock.patch(name)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_return_whose_fulfilment_failed_is_healed(self):
        """
        The real way it gets stuck: the member's reservation commits just
        after the return looked for waiters (so the return shelves the
        copy), and the return's after-commit fulfil_waiting() then fails.
        """
        from apps.borrow_transactions.tests import make_loan
        from apps.borrow_transactions.views import BorrowReturnView
        from apps.reservations import services
        librarian = make_librarian(self.library)
        loan = make_loan(make_copy(self.library, self.book), make_member(self.library))

        with mock.patch("apps.notifications.tasks.deliver_outbox_email.delay"), \
             self.captureOnCommitCallbacks(execute=False) as after_commit:
            response = _call(BorrowReturnView, "post", librarian, {}, pk=loan.pk)
        self.assertEqual(response.status_code, 200)
        waiter = make_waiting_reservation(self.library, self.book, self.member)   # "committed meanwhile"

        # The return's after-commit work runs, and fulfil_waiting fails
        # (robust=True would only log this in production).
        with mock.patch.object(services, "fulfil_waiting", side_effect=RuntimeError("database hiccup")), \
             mock.patch("apps.notifications.tasks.deliver_outbox_email.delay"):
            for callback in after_commit:
                try:
                    callback()
                except RuntimeError:
                    pass

        loan.book_copy.refresh_from_db(); waiter.refresh_from_db()
        self.assertEqual(waiter.status, Reservation.STATUS_WAITING)              # stuck...
        self.assertEqual(loan.book_copy.status, BookCopy.STATUS_AVAILABLE)       # ...next to a free copy
        self.assertIn((self.library.pk, self.book.pk), services.find_stranded_pairs())

        tasks.heal_stranded_reservations()
        waiter.refresh_from_db(); loan.book_copy.refresh_from_db()
        self.assertEqual((waiter.status, waiter.book_copy_id), (Reservation.STATUS_RESERVED, loan.book_copy.pk))
        self.assertEqual(loan.book_copy.status, BookCopy.STATUS_RESERVED)
        self.assertNotIn((self.library.pk, self.book.pk), services.find_stranded_pairs())

    def test_stuck_pair_is_healed_oldest_first(self):
        old = make_waiting_reservation(self.library, self.book, self.member, minutes_ago=60)
        new = make_waiting_reservation(self.library, self.book, make_member(self.library), minutes_ago=5)
        copy = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        tasks.heal_stranded_reservations()
        old.refresh_from_db(); new.refresh_from_db(); copy.refresh_from_db()
        self.assertEqual((old.status, old.book_copy_id), (Reservation.STATUS_RESERVED, copy.pk))
        self.assertEqual(new.status, Reservation.STATUS_WAITING)      # one copy, one reservation
        inv = Inventory.objects.get(library=self.library, book=self.book)
        self.assertEqual((inv.available_copies, inv.reserved_copies), (0, 1))

    def test_a_copy_in_another_library_is_not_a_match(self):
        from apps.reservations.services import find_stranded_pairs
        waiter = make_waiting_reservation(self.library, self.book, self.member)
        make_copy(make_library(), self.book, status=BookCopy.STATUS_AVAILABLE)
        self.assertNotIn((self.library.pk, self.book.pk), find_stranded_pairs())
        tasks.heal_stranded_reservations()
        waiter.refresh_from_db()
        self.assertEqual(waiter.status, Reservation.STATUS_WAITING)

    def test_one_failing_title_does_not_stop_the_others(self):
        from apps.reservations import services
        book2 = make_book()
        first = make_waiting_reservation(self.library, self.book, self.member)
        second = make_waiting_reservation(self.library, book2, make_member(self.library))
        make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        make_copy(self.library, book2, status=BookCopy.STATUS_AVAILABLE)
        real = services.fulfil_waiting

        def flaky(library_id, book_id):
            if book_id == self.book.pk:
                raise RuntimeError("this title fails")
            return real(library_id, book_id)

        with mock.patch.object(tasks, "fulfil_waiting", side_effect=flaky):
            tasks.heal_stranded_reservations()
        first.refresh_from_db(); second.refresh_from_db()
        self.assertEqual(first.status, Reservation.STATUS_WAITING)     # retried on the next run
        self.assertEqual(second.status, Reservation.STATUS_RESERVED)

    def test_the_check_is_one_query_when_nothing_is_stuck(self):
        from apps.reservations.services import find_stranded_pairs
        with CaptureQueriesContext(connection) as ctx:
            find_stranded_pairs()
        self.assertEqual(len(ctx.captured_queries), 1)
        self.assertIn("EXISTS", ctx.captured_queries[0]["sql"])


# ---------------------------------------------------------------------------
# GET /api/reservations/?book= / ?member= / ?book_copy=
# ---------------------------------------------------------------------------
from apps.borrow_transactions.tests import make_admin  # noqa: E402
from apps.reservations.views import (  # noqa: E402
    ReservationListCreateView, MEMBER_INACTIVE_MESSAGE, MEMBER_NOT_FOUND,
)
from apps.libraries.models import LIBRARY_INACTIVE_MESSAGE  # noqa: E402


def _list(user, **params):
    """GET the reservations list as `user` with query parameters."""
    request = APIRequestFactory().get("/unused/", params)
    force_authenticate(request, user=user)
    return ReservationListCreateView.as_view()(request)


class ReservationListFilterTests(_Base):
    """
    ?book= and ?member= used to answer 500: the filters looked up
    "book__id" / "member__id", but those models' primary keys are named
    book_id / member_id. These tests fail on the old code with FieldError.
    """

    def setUp(self):
        super().setUp()
        self.other_book = make_book()
        make_copy(self.library, self.other_book, status=BookCopy.STATUS_BORROWED)
        self.other_member = make_member(self.library)
        self.other = make_waiting_reservation(self.library, self.other_book, self.other_member)

    def ids(self, response):
        self.assertEqual(response.status_code, 200)
        return {row["id"] for row in response.data["results"]}

    def test_filter_by_book(self):
        self.assertEqual(self.ids(_list(self.librarian, book=str(self.book.pk))), {str(self.hold.pk)})

    def test_filter_by_member(self):
        self.assertEqual(self.ids(_list(self.librarian, member=str(self.other_member.pk))), {str(self.other.pk)})

    def test_filter_by_book_copy(self):
        self.assertEqual(self.ids(_list(self.librarian, book_copy=str(self.copy.pk))), {str(self.hold.pk)})

    def test_filters_combine(self):
        self.assertEqual(self.ids(_list(self.librarian, book=str(self.book.pk), member=str(self.other_member.pk))), set())

    def test_filter_needs_no_join(self):
        # The filter is on this table's own column, not through books/members.
        with CaptureQueriesContext(connection) as ctx:
            _list(self.librarian, book=str(self.book.pk))
        count_sql = next(q for q in _sql(ctx) if "COUNT(" in q and 'FROM "reservations"' in q)
        self.assertIn('"reservations"."book_id" =', count_sql)
        self.assertNotIn('"books"', count_sql)

    def test_not_a_uuid_is_a_400(self):
        self.assertEqual(_list(self.librarian, book="not-an-id").status_code, 400)


# ---------------------------------------------------------------------------
# POST /api/reservations/: who the reservation may be for
# ---------------------------------------------------------------------------
class ReservationCreateMemberRuleTests(_Base):
    """
    The member used to be any member in the database: a librarian could
    reserve for another library's member, and inactive members could
    reserve. The reservation must also be filed in the member's library.
    """

    def setUp(self):
        super().setUp()
        self.new_book = make_book()
        make_copy(self.library, self.new_book, status=BookCopy.STATUS_AVAILABLE)

    def create(self, user, member, book=None):
        return _call(ReservationListCreateView, "post", user,
                     {"book": str((book or self.new_book).pk), "member": str(member.pk)})

    def test_own_active_member_is_created(self):
        member = make_member(self.library)
        response = self.create(self.librarian, member)
        self.assertEqual(response.status_code, 201)
        reservation = Reservation.objects.get(pk=response.data["id"])
        self.assertEqual(reservation.library_id, self.library.pk)
        self.assertEqual(reservation.status, Reservation.STATUS_RESERVED)

    def test_member_of_another_library_is_refused_like_an_unknown_id(self):
        other = make_library()
        foreign = make_member(other)
        before = Reservation.objects.count()
        response = self.create(self.librarian, foreign)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"member": [MEMBER_NOT_FOUND]})
        self.assertEqual(Reservation.objects.count(), before)

    def test_inactive_member_is_a_409(self):
        member = make_member(self.library, status="inactive")
        before = Reservation.objects.count()
        response = self.create(self.librarian, member)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["detail"], MEMBER_INACTIVE_MESSAGE)
        self.assertEqual(Reservation.objects.count(), before)

    def test_inactive_library_is_a_409(self):
        member = make_member(self.library)
        self.library.status = "inactive"
        self.library.save(update_fields=["status"])
        admin = make_admin(make_library())   # a librarian of an inactive library can't log in anyway
        response = self.create(admin, member)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["detail"], LIBRARY_INACTIVE_MESSAGE)

    def test_admin_reservation_is_filed_in_the_members_library(self):
        admin = make_admin(make_library())
        member = make_member(self.library)
        response = self.create(admin, member)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Reservation.objects.get(pk=response.data["id"]).library_id, self.library.pk)

    def test_admin_still_needs_the_book_in_the_members_library(self):
        admin = make_admin(make_library())
        member = make_member(self.library)
        response = self.create(admin, member, book=make_book())
        self.assertEqual(response.status_code, 400)
        self.assertIn("book", response.data)
