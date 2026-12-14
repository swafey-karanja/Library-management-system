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
    "apps.reservations.notifications.send_reservation_cancelled_email.delay",
    "apps.reservations.notifications.send_reservation_expired_email.delay",
    "apps.reservations.notifications.send_reservation_ready_email.delay",
    "apps.borrow_transactions.notifications.send_checkout_email.delay",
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