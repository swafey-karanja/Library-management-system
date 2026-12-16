"""
tests.py — borrow_transactions tests

WHAT'S HERE
-----------
Tests for BorrowReturnView (POST /api/borrow-transactions/<pk>/return/).
More views get their tests added here as each one is reviewed.

HOW THESE TESTS TOUCH THE DATABASE
----------------------------------
Every test class uses Django's `TestCase`. TestCase wraps each test in a
transaction and ROLLS IT BACK at the end, so nothing a test creates is
ever left in the database.

That matters in this project: core/settings.py points the TEST database
at the SAME database as the real one (`TEST: {"NAME": ..., "KEEPDB":
True}`), because the core tables are `managed = False` and Django can't
build them in a fresh test database. Rolled-back TestCase tests are safe
there. `TransactionTestCase` is NOT — it commits for real and then
flushes tables afterwards — so don't add one here unless the tests run
against a separate, throwaway database.

(The "two requests at the very same instant" race itself can only be
reproduced with real threads and real commits, i.e. a
TransactionTestCase. It was verified separately on a scratch Postgres.
The tests below guard the two things that make that race impossible: the
row lock in the SQL, and the "already returned" re-check.)

All values that must be unique in the real database (library names/codes,
barcodes, emails, membership numbers) are random, so a test can never
collide with real data.
"""

import re
import uuid
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.book_copies.models import BookCopy
from apps.books.models import Book
from apps.borrow_transactions import views as borrow_views
from apps.borrow_transactions.models import BorrowTransaction
from apps.borrow_transactions.views import (
    BorrowBatchCheckoutView,
    BorrowCheckoutView,
    BorrowReturnView,
    BorrowTransactionBulkUpdateView,
    BorrowTransactionStatisticsView,
    BorrowTransactionUpdateView,
)
from apps.inventory.models import Inventory
from apps.libraries.models import Library
from apps.members.models import Member
from apps.reservations.models import Reservation
from apps.users.models import User, UserRole


# ---------------------------------------------------------------------------
# Small factory helpers — build just enough data for a test.
# ---------------------------------------------------------------------------

def _uid():
    return uuid.uuid4().hex


def make_library():
    return Library.objects.create(
        library_code=_uid()[:10], name=f"Test Library {_uid()}", enabled_modules={}
    )


def make_librarian(library):
    user = User(
        library=library, name="Test Librarian", email=f"{_uid()}@test.example",
        role=UserRole.LIBRARIAN, password="not-used",
    )
    user.save()
    return user


def make_admin(library):
    """A system admin (not tied to one library's data: sees every library)."""
    user = User(
        library=library, name="Test Admin", email=f"{_uid()}@test.example",
        role=UserRole.ADMIN, password="not-used",
    )
    user.save()
    return user


def make_book():
    return Book.objects.create(title=f"Test Book {_uid()}", authors="Test Author")


def make_member(library, status="active"):
    # Each member gets its own random phone number: the database refuses
    # two members with the same phone in one library
    # (sql/member_contact_unique.sql), and many tests create several.
    return Member.objects.create(
        library=library, membership_no=_uid(), name="Test Member",
        email=f"{_uid()}@test.example",
        phone_number=f"07{uuid.uuid4().int % 10**8:08d}", status=status,
    )


def make_copy(library, book, status=BookCopy.STATUS_BORROWED, barcode=None):
    return BookCopy.objects.create(library=library, book=book, barcode=barcode or _uid(), status=status)


def make_loan(copy, member, days_ago=3, loan_days=14):
    borrowed_at = timezone.now() - timedelta(days=days_ago)
    return BorrowTransaction.objects.create(
        book_copy=copy, member=member,
        borrowed_at=borrowed_at, due_date=borrowed_at + timedelta(days=loan_days),
    )


def make_waiting_reservation(library, book, member, minutes_ago=10):
    return Reservation.objects.create(
        library=library, book=book, member=member,
        status=Reservation.STATUS_WAITING,
        reserved_at=timezone.now() - timedelta(minutes=minutes_ago),
    )


class BorrowReturnViewTests(TestCase):
    """POST /api/borrow-transactions/<pk>/return/"""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()
        self.member = make_member(self.library)
        self.copy = make_copy(self.library, self.book)        # currently 'checked_out'
        self.loan = make_loan(self.copy, self.member)

    def return_loan(self, body=None, user=None, pk=None):
        """Calls the view directly, as `user` (default: this library's librarian)."""
        request = APIRequestFactory().post("/unused/", body or {}, format="json")
        force_authenticate(request, user=user or self.librarian)
        return BorrowReturnView.as_view()(request, pk=pk or self.loan.pk)

    # -- normal behaviour ---------------------------------------------------

    def test_return_puts_copy_back_on_shelf_and_updates_inventory(self):
        response = self.return_loan()
        self.assertEqual(response.status_code, 200)

        self.loan.refresh_from_db()
        self.copy.refresh_from_db()
        self.assertEqual(self.loan.status, BorrowTransaction.STATUS_RETURNED)
        self.assertIsNotNone(self.loan.returned_at)
        self.assertEqual(self.loan.fine_amount, Decimal("0.00"))
        self.assertEqual(self.copy.status, BookCopy.STATUS_AVAILABLE)

        inventory = Inventory.objects.get(library=self.library, book=self.book)
        self.assertEqual(
            (inventory.total_copies, inventory.available_copies, inventory.borrowed_copies),
            (1, 1, 0),
        )

    def test_late_return_records_fine(self):
        # Borrowed 20 days ago for 14 days -> due 6 days ago -> 6 x 0.50.
        late_loan = make_loan(make_copy(self.library, self.book), self.member, days_ago=20)
        response = self.return_loan(pk=late_loan.pk)
        self.assertEqual(response.status_code, 200)
        late_loan.refresh_from_db()
        self.assertEqual(late_loan.fine_amount, Decimal("3.00"))

    def test_oldest_waiting_reservation_gets_the_copy(self):
        oldest = make_waiting_reservation(self.library, self.book, make_member(self.library), 20)
        newer = make_waiting_reservation(self.library, self.book, make_member(self.library), 10)

        self.assertEqual(self.return_loan().status_code, 200)

        oldest.refresh_from_db()
        newer.refresh_from_db()
        self.copy.refresh_from_db()
        self.assertEqual(oldest.status, Reservation.STATUS_RESERVED)
        self.assertEqual(oldest.book_copy_id, self.copy.pk)
        self.assertIsNotNone(oldest.expires_at)
        self.assertEqual(newer.status, Reservation.STATUS_WAITING)
        self.assertEqual(self.copy.status, BookCopy.STATUS_RESERVED)

    def test_damaged_copy_is_not_handed_to_a_waiting_member(self):
        waiting = make_waiting_reservation(self.library, self.book, make_member(self.library))

        self.assertEqual(self.return_loan({"condition": "damaged"}).status_code, 200)

        self.copy.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.STATUS_DAMAGED)
        self.assertEqual(self.copy.condition, BookCopy.CONDITION_DAMAGED)
        self.assertEqual(waiting.status, Reservation.STATUS_WAITING)

    def test_condition_is_saved_when_given(self):
        self.assertEqual(self.return_loan({"condition": "good"}).status_code, 200)
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.STATUS_AVAILABLE)
        self.assertEqual(self.copy.condition, BookCopy.CONDITION_GOOD)

    # -- the double-return protection (C1) ----------------------------------

    def test_returning_twice_is_rejected_and_does_not_reassign_the_copy(self):
        """
        The second request must fail cleanly AND must not run the
        "hand the copy to the next waiting member" step again — that was
        the bug: one physical copy ended up reserved for two people.
        """
        first = make_waiting_reservation(self.library, self.book, make_member(self.library), 20)
        second = make_waiting_reservation(self.library, self.book, make_member(self.library), 10)

        self.assertEqual(self.return_loan().status_code, 200)
        again = self.return_loan()

        self.assertEqual(again.status_code, 400)
        self.assertEqual(again.data["detail"], "This transaction has already been returned.")
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, Reservation.STATUS_RESERVED)
        self.assertEqual(second.status, Reservation.STATUS_WAITING)
        self.assertEqual(
            Reservation.objects.filter(book_copy=self.copy, status=Reservation.STATUS_RESERVED).count(), 1
        )

    def test_loan_and_copy_rows_are_locked_while_returning(self):
        """
        Guards the lock itself: if someone removes select_for_update()
        from the view, the double-return race comes back and nothing
        else would notice. Checks the SQL Postgres is actually sent.
        """
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.return_loan().status_code, 200)

        statements = [re.sub(r"\s+", " ", q["sql"]) for q in queries.captured_queries]
        self.assertTrue(
            any(
                s.startswith('SELECT') and 'FROM "borrow_transactions"' in s
                and s.endswith('FOR NO KEY UPDATE OF "borrow_transactions", "book_copies"')
                for s in statements
            ),
            "The loan/copy lookup must end with FOR NO KEY UPDATE OF \"borrow_transactions\", \"book_copies\"",
        )
        # The copy's status is written exactly once (no redundant second UPDATE).
        self.assertEqual(sum(1 for s in statements if s.startswith('UPDATE "book_copies"')), 1)

    # -- scoping and validation --------------------------------------------

    def test_librarian_from_another_library_gets_404_and_nothing_changes(self):
        outsider = make_librarian(make_library())
        response = self.return_loan(user=outsider)
        self.assertEqual(response.status_code, 404)

        self.loan.refresh_from_db()
        self.copy.refresh_from_db()
        self.assertIsNone(self.loan.returned_at)
        self.assertEqual(self.copy.status, BookCopy.STATUS_BORROWED)

    def test_unknown_transaction_id_is_404(self):
        self.assertEqual(self.return_loan(pk=uuid.uuid4()).status_code, 404)

    def test_invalid_condition_is_400_and_nothing_changes(self):
        response = self.return_loan({"condition": "not-a-condition"})
        self.assertEqual(response.status_code, 400)
        self.loan.refresh_from_db()
        self.assertIsNone(self.loan.returned_at)


# ---------------------------------------------------------------------------
# C3 — library isolation and the "only active members may borrow" rule
# ---------------------------------------------------------------------------

def _call(view_class, method, user, body=None, **url_kwargs):
    """Calls a view directly as `user` and returns the DRF response."""
    factory = APIRequestFactory()
    request = getattr(factory, method)("/unused/", body or {}, format="json")
    force_authenticate(request, user=user)
    return view_class.as_view()(request, **url_kwargs)


class CheckoutLibraryAndMemberRuleTests(TestCase):
    """POST /checkout/ and POST /batch-checkout/"""

    def setUp(self):
        self.library = make_library()
        self.other_library = make_library()
        self.librarian = make_librarian(self.library)
        self.admin = make_admin(self.library)
        self.book = make_book()
        self.copy = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        self.member = make_member(self.library)
        self.foreign_member = make_member(self.other_library)

    def checkout(self, member, user=None, copy=None):
        return _call(
            BorrowCheckoutView, "post", user or self.librarian,
            {"book_copy": str((copy or self.copy).pk), "member": str(member.pk)},
        )

    def batch_checkout(self, member, copies, user=None):
        return _call(
            BorrowBatchCheckoutView, "post", user or self.librarian,
            {"member": str(member.pk), "book_copies": [str(c.pk) for c in copies]},
        )

    def assert_nothing_borrowed(self, *copies):
        self.assertFalse(BorrowTransaction.objects.filter(book_copy__in=copies).exists())
        for copy in copies:
            copy.refresh_from_db()
            self.assertEqual(copy.status, BookCopy.STATUS_AVAILABLE)

    # -- single checkout ----------------------------------------------------

    def test_active_member_of_same_library_can_borrow(self):
        response = self.checkout(self.member)
        self.assertEqual(response.status_code, 201, response.data)
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.STATUS_BORROWED)

    def test_librarian_cannot_lend_to_a_member_of_another_library(self):
        response = self.checkout(self.foreign_member)
        self.assertEqual(response.status_code, 404)
        self.assert_nothing_borrowed(self.copy)

    def test_admin_cannot_mix_libraries_either(self):
        # Admins see every library, but a loan must still be one library's
        # copy going to that same library's member.
        response = self.checkout(self.foreign_member, user=self.admin)
        self.assertEqual(response.status_code, 400)
        self.assert_nothing_borrowed(self.copy)

    def test_inactive_member_cannot_borrow(self):
        inactive = make_member(self.library, status="inactive")
        response = self.checkout(inactive)
        self.assertEqual(response.status_code, 409)
        self.assert_nothing_borrowed(self.copy)

    # -- batch checkout -----------------------------------------------------

    def test_batch_for_active_member_of_same_library_works(self):
        second = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        response = self.batch_checkout(self.member, [self.copy, second])
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(BorrowTransaction.objects.filter(member=self.member).count(), 2)

    def test_batch_for_member_of_another_library_is_404(self):
        response = self.batch_checkout(self.foreign_member, [self.copy])
        self.assertEqual(response.status_code, 404)
        self.assert_nothing_borrowed(self.copy)

    def test_batch_admin_cannot_mix_libraries(self):
        response = self.batch_checkout(self.foreign_member, [self.copy], user=self.admin)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(len(response.data["errors"]), 1)
        self.assert_nothing_borrowed(self.copy)

    def test_batch_for_inactive_member_is_rejected(self):
        inactive = make_member(self.library, status="inactive")
        response = self.batch_checkout(inactive, [self.copy])
        self.assertEqual(response.status_code, 409)
        self.assert_nothing_borrowed(self.copy)


class UpdateAndStatisticsIsolationTests(TestCase):
    def setUp(self):
        self.library = make_library()
        self.other_library = make_library()
        self.librarian = make_librarian(self.library)
        self.admin = make_admin(self.library)
        self.book = make_book()
        self.copy = make_copy(self.library, self.book)
        self.member = make_member(self.library)
        self.loan = make_loan(self.copy, self.member)

    def test_update_cannot_move_a_loan_to_another_librarys_copy_or_member(self):
        foreign_copy = make_copy(self.other_library, make_book())
        foreign_member = make_member(self.other_library)
        new_due = (timezone.now() + timedelta(days=30)).isoformat()

        response = _call(
            BorrowTransactionUpdateView, "patch", self.librarian,
            {"book_copy": str(foreign_copy.pk), "member": str(foreign_member.pk), "due_date": new_due},
            pk=self.loan.pk,
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.loan.refresh_from_db()
        # book_copy / member are ignored (read-only); a normal field still updates.
        self.assertEqual(self.loan.book_copy_id, self.copy.pk)
        self.assertEqual(self.loan.member_id, self.member.pk)
        self.assertGreater(self.loan.due_date, timezone.now() + timedelta(days=29))

    def test_statistics_only_count_the_callers_own_library(self):
        # 1 loan already exists in self.library; add one more here and two elsewhere.
        make_loan(make_copy(self.library, self.book), self.member)
        other_member = make_member(self.other_library)
        other_book = make_book()
        make_loan(make_copy(self.other_library, other_book), other_member)
        make_loan(make_copy(self.other_library, other_book), other_member)

        as_librarian = _call(BorrowTransactionStatisticsView, "get", self.librarian)
        self.assertEqual(as_librarian.status_code, 200)
        self.assertEqual(as_librarian.data["total_transactions"], 2)
        self.assertEqual(as_librarian.data["currently_borrowed"], 2)
        self.assertEqual(as_librarian.data["by_status"]["active"], 2)

        # Admins still see everything (>= because a real database may hold other rows).
        as_admin = _call(BorrowTransactionStatisticsView, "get", self.admin)
        self.assertGreaterEqual(as_admin.data["total_transactions"], 4)


# ---------------------------------------------------------------------------
# C2 — librarian corrections (PATCH /<pk>/update/ and PATCH /bulk-update/)
# ---------------------------------------------------------------------------

def _sql(queries):
    """Captured SQL statements with whitespace collapsed, for easy matching."""
    return [re.sub(r"\s+", " ", q["sql"]) for q in queries.captured_queries]


def _updates_to(statements, table):
    return [s for s in statements if s.startswith(f'UPDATE "{table}"')]


class LoanCorrectionTests(TestCase):
    """PATCH /api/borrow-transactions/<pk>/update/"""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()
        self.member = make_member(self.library)
        self.copy = make_copy(self.library, self.book)          # 'checked_out'
        self.loan = make_loan(self.copy, self.member)           # active, due in ~11 days

    def update(self, body, pk=None, user=None):
        return _call(BorrowTransactionUpdateView, "patch", user or self.librarian, body, pk=pk or self.loan.pk)

    def reload(self):
        self.loan.refresh_from_db()
        self.copy.refresh_from_db()

    def mark_returned_in_db(self):
        """Puts the loan into the 'returned' state, with its copy back on the shelf."""
        BorrowTransaction.objects.filter(pk=self.loan.pk).update(
            status=BorrowTransaction.STATUS_RETURNED, returned_at=timezone.now()
        )
        BookCopy.objects.filter(pk=self.copy.pk).update(status=BookCopy.STATUS_AVAILABLE)

    # -- locking / what gets written ----------------------------------------

    def test_row_is_locked_and_only_the_sent_column_is_written(self):
        new_due = (timezone.now() + timedelta(days=30)).isoformat()
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.update({"due_date": new_due}).status_code, 200)
        statements = _sql(queries)

        self.assertTrue(
            any(s.endswith('FOR NO KEY UPDATE OF "borrow_transactions", "book_copies"') for s in statements),
            "the loan and its copy must be locked before they are changed",
        )
        updates = _updates_to(statements, "borrow_transactions")
        self.assertEqual(len(updates), 1)
        set_clause = re.search(r"SET (.*) WHERE", updates[0]).group(1)
        self.assertIn('"due_date"', set_clause)
        for untouched in ("status", "returned_at", "fine_amount", "member_id", "book_copy_id", "borrowed_at", "created_at"):
            self.assertNotIn(f'"{untouched}"', set_clause, f"{untouched} must not be rewritten")

    def test_request_that_changes_nothing_writes_nothing(self):
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.update({"status": "active"}).status_code, 200)
        statements = _sql(queries)
        self.assertEqual(_updates_to(statements, "borrow_transactions"), [])
        self.assertEqual(_updates_to(statements, "book_copies"), [])

    def test_a_fine_amount_cannot_be_edited(self):
        """fine_amount is read-only: sending it is ignored, never stored."""
        BorrowTransaction.objects.filter(pk=self.loan.pk).update(fine_amount=Decimal("2.50"))
        response = self.update({"fine_amount": "9.99"})
        self.assertEqual(response.status_code, 200)
        self.reload()
        self.assertEqual(self.loan.fine_amount, Decimal("2.50"))

    def test_waiving_changes_only_the_fine(self):
        BorrowTransaction.objects.filter(pk=self.loan.pk).update(fine_amount=Decimal("2.50"))
        self.assertEqual(self.update({"fine_waived": True}).status_code, 200)
        self.reload()
        self.assertTrue(self.loan.fine_waived)
        self.assertEqual(self.loan.fine_amount, Decimal("0.00"))
        self.assertEqual(self.loan.status, BorrowTransaction.STATUS_ACTIVE)
        self.assertEqual(self.copy.status, BookCopy.STATUS_BORROWED)

    # -- status changes and the copy ----------------------------------------

    def test_marking_returned_sets_date_fine_and_releases_copy(self):
        late = make_loan(make_copy(self.library, self.book), self.member, days_ago=20)   # 6 days late
        self.assertEqual(self.update({"status": "returned"}, pk=late.pk).status_code, 200)
        late.refresh_from_db()
        self.assertEqual(late.status, "returned")
        self.assertIsNotNone(late.returned_at)
        self.assertEqual(late.fine_amount, Decimal("3.00"))
        late.book_copy.refresh_from_db()
        self.assertEqual(late.book_copy.status, BookCopy.STATUS_AVAILABLE)

    def test_marking_returned_hands_copy_to_oldest_waiter(self):
        oldest = make_waiting_reservation(self.library, self.book, make_member(self.library), 20)
        newer = make_waiting_reservation(self.library, self.book, make_member(self.library), 10)
        self.assertEqual(self.update({"status": "returned"}).status_code, 200)
        oldest.refresh_from_db(); newer.refresh_from_db(); self.copy.refresh_from_db()
        self.assertEqual((oldest.status, newer.status, self.copy.status), ("reserved", "waiting", "reserved"))

    def test_marking_returned_leaves_a_copy_held_for_someone_else_alone(self):
        # The copy was already handed to another member's hold; this loan record
        # being corrected to 'returned' must not hand it out a second time.
        BookCopy.objects.filter(pk=self.copy.pk).update(status=BookCopy.STATUS_RESERVED)
        waiting = make_waiting_reservation(self.library, self.book, make_member(self.library))
        self.assertEqual(self.update({"status": "returned"}).status_code, 200)
        self.reload(); waiting.refresh_from_db()
        self.assertEqual(self.loan.status, "returned")
        self.assertEqual(self.copy.status, BookCopy.STATUS_RESERVED)
        self.assertEqual(waiting.status, Reservation.STATUS_WAITING)

    def test_marking_lost_marks_the_copy_lost(self):
        self.assertEqual(self.update({"status": "lost"}).status_code, 200)
        self.reload()
        self.assertEqual((self.loan.status, self.loan.returned_at, self.copy.status), ("lost", None, "lost"))

    def test_lost_loan_found_and_returned_puts_copy_back(self):
        self.update({"status": "lost"})
        self.assertEqual(self.update({"status": "returned"}).status_code, 200)
        self.reload()
        self.assertEqual((self.loan.status, self.copy.status), ("returned", "available"))

    def test_reopening_a_returned_loan_checks_the_copy_out_again(self):
        self.mark_returned_in_db()
        self.assertEqual(self.update({"status": "active"}).status_code, 200)
        self.reload()
        self.assertEqual((self.loan.status, self.loan.returned_at, self.copy.status), ("active", None, "checked_out"))

    def test_reopening_is_refused_when_the_copy_is_no_longer_available(self):
        self.mark_returned_in_db()
        BookCopy.objects.filter(pk=self.copy.pk).update(status=BookCopy.STATUS_RESERVED)
        self.assertEqual(self.update({"status": "active"}).status_code, 409)
        self.reload()
        self.assertEqual((self.loan.status, self.copy.status), ("returned", "reserved"))
        self.assertIsNotNone(self.loan.returned_at)

    def test_a_returned_loan_cannot_be_marked_lost(self):
        self.mark_returned_in_db()
        self.assertEqual(self.update({"status": "lost"}).status_code, 400)

    # -- status / returned_at must agree, dates must make sense --------------

    def test_returned_status_cannot_have_empty_returned_at(self):
        self.assertEqual(self.update({"status": "returned", "returned_at": None}).status_code, 400)
        self.reload()
        self.assertEqual(self.loan.status, "active")

    def test_returned_at_is_only_allowed_on_a_returned_loan(self):
        self.assertEqual(self.update({"returned_at": timezone.now().isoformat()}).status_code, 400)
        self.assertEqual(
            self.update({"status": "lost", "returned_at": timezone.now().isoformat()}).status_code, 400
        )

    def test_returned_at_before_borrowed_at_is_rejected(self):
        before = (self.loan.borrowed_at - timedelta(days=1)).isoformat()
        self.assertEqual(self.update({"status": "returned", "returned_at": before}).status_code, 400)

    def test_returned_at_in_the_future_is_rejected(self):
        later = (timezone.now() + timedelta(days=2)).isoformat()
        self.assertEqual(self.update({"status": "returned", "returned_at": later}).status_code, 400)

    def test_due_date_before_borrowed_at_is_rejected(self):
        before = (self.loan.borrowed_at - timedelta(days=1)).isoformat()
        self.assertEqual(self.update({"due_date": before}).status_code, 400)

    # -- scoping -------------------------------------------------------------

    def test_other_librarys_loan_is_404_and_unchanged(self):
        outsider = make_librarian(make_library())
        self.assertEqual(self.update({"status": "lost"}, user=outsider).status_code, 404)
        self.reload()
        self.assertEqual((self.loan.status, self.copy.status), ("active", "checked_out"))


class BulkCorrectionTests(TestCase):
    """PATCH /api/borrow-transactions/bulk-update/"""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()
        self.member = make_member(self.library)

    def new_loan(self):
        return make_loan(make_copy(self.library, self.book), self.member)

    def bulk(self, items, user=None):
        return _call(BorrowTransactionBulkUpdateView, "patch", user or self.librarian, items)

    def test_updates_every_item_syncs_copies_and_keeps_request_order(self):
        first, second = self.new_loan(), self.new_loan()
        response = self.bulk([
            {"id": str(second.pk), "status": "returned"},
            {"id": str(first.pk), "status": "lost"},
        ])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row["id"] for row in response.data], [str(second.pk), str(first.pk)])
        for loan in (first, second):
            loan.refresh_from_db(); loan.book_copy.refresh_from_db()
        self.assertEqual((second.status, second.book_copy.status), ("returned", "available"))
        self.assertEqual((first.status, first.book_copy.status), ("lost", "lost"))

    def test_is_all_or_nothing(self):
        good = self.new_loan()
        bad = self.new_loan()
        BorrowTransaction.objects.filter(pk=bad.pk).update(status="returned", returned_at=timezone.now())
        new_due = (timezone.now() + timedelta(days=40)).isoformat()

        response = self.bulk([
            {"id": str(good.pk), "due_date": new_due},
            {"id": str(bad.pk), "status": "lost"},          # a returned loan can't become lost
        ])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["id"], str(bad.pk))
        good.refresh_from_db()
        self.assertLess(good.due_date, timezone.now() + timedelta(days=20))   # first item rolled back

    def test_oversized_batch_is_rejected(self):
        limit = borrow_views.MAX_BULK_UPDATE_SIZE
        items = [{"id": str(uuid.uuid4()), "status": "lost"} for _ in range(limit + 1)]
        self.assertEqual(self.bulk(items).status_code, 400)

    def test_duplicate_ids_are_rejected(self):
        loan = self.new_loan()
        item = {"id": str(loan.pk), "status": "lost"}
        self.assertEqual(self.bulk([item, item]).status_code, 400)

    def test_unknown_or_other_library_ids_are_reported_missing(self):
        foreign = make_loan(make_copy(make_library(), make_book()), make_member(make_library()))
        response = self.bulk([{"id": str(foreign.pk), "status": "lost"}])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["missing_ids"], [str(foreign.pk)])

    def test_loans_are_locked_and_only_sent_columns_written(self):
        loans = [self.new_loan(), self.new_loan()]
        new_due = (timezone.now() + timedelta(days=30)).isoformat()
        with CaptureQueriesContext(connection) as queries:
            response = self.bulk([{"id": str(l.pk), "due_date": new_due} for l in loans])
        self.assertEqual(response.status_code, 200, response.data)
        statements = _sql(queries)
        self.assertTrue(any(s.endswith('FOR NO KEY UPDATE OF "borrow_transactions", "book_copies"') for s in statements))
        for update in _updates_to(statements, "borrow_transactions"):
            set_clause = re.search(r"SET (.*) WHERE", update).group(1)
            self.assertEqual(set_clause.count("="), 1, set_clause)
            self.assertIn('"due_date"', set_clause)

    def test_number_of_selects_does_not_grow_with_batch_size(self):
        """The response used to lazy-load member and book once per row (2 extra queries each)."""
        def selects_for(n):
            loans = [self.new_loan() for _ in range(n)]
            new_due = (timezone.now() + timedelta(days=30 + n)).isoformat()
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.bulk([{"id": str(l.pk), "due_date": new_due} for l in loans]).status_code, 200)
            return sum(1 for s in _sql(queries) if s.startswith("SELECT"))

        self.assertEqual(selects_for(2), selects_for(6))


# ---------------------------------------------------------------------------
# C4 — picking up a copy that is being held for a member
# ---------------------------------------------------------------------------

def make_hold(library, book, member, copy, expires_in=timedelta(days=2)):
    """A reservation that has been given a copy: status 'reserved'."""
    return Reservation.objects.create(
        library=library, book=book, member=member, book_copy=copy,
        status=Reservation.STATUS_RESERVED,
        reserved_at=timezone.now() - timedelta(hours=1),
        expires_at=timezone.now() + expires_in,
    )


class ReservedPickupTests(TestCase):
    """
    A copy that has been put on hold ('reserved') for a member must be
    borrowable BY THAT MEMBER (and nobody else), and borrowing it must
    close the hold.
    """

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()
        self.holder = make_member(self.library)
        self.other = make_member(self.library)
        self.copy = make_copy(self.library, self.book, status=BookCopy.STATUS_RESERVED)
        self.hold = make_hold(self.library, self.book, self.holder, self.copy)

    def checkout(self, member, copy=None):
        return _call(
            BorrowCheckoutView, "post", self.librarian,
            {"book_copy": str((copy or self.copy).pk), "member": str(member.pk)},
        )

    def batch(self, member, copies):
        return _call(
            BorrowBatchCheckoutView, "post", self.librarian,
            {"member": str(member.pk), "book_copies": [str(c.pk) for c in copies]},
        )

    def assert_hold_untouched(self):
        self.copy.refresh_from_db()
        self.hold.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.STATUS_RESERVED)
        self.assertEqual(self.hold.status, Reservation.STATUS_RESERVED)
        self.assertFalse(BorrowTransaction.objects.filter(book_copy=self.copy).exists())

    # -- single -------------------------------------------------------------

    def test_holder_can_pick_up_and_the_hold_is_closed(self):
        response = self.checkout(self.holder)
        self.assertEqual(response.status_code, 201, response.data)
        self.copy.refresh_from_db()
        self.hold.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.STATUS_BORROWED)
        self.assertEqual(self.hold.status, Reservation.STATUS_CHECKED_OUT)
        inv = Inventory.objects.get(library=self.library, book=self.book)
        self.assertEqual((inv.borrowed_copies, inv.reserved_copies), (1, 0))

    def test_someone_else_cannot_take_a_held_copy(self):
        response = self.checkout(self.other)
        self.assertEqual(response.status_code, 409)
        self.assert_hold_untouched()

    def test_expired_hold_cannot_be_picked_up(self):
        Reservation.objects.filter(pk=self.hold.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        response = self.checkout(self.holder)
        self.assertEqual(response.status_code, 409)
        self.assert_hold_untouched()

    def test_reserved_copy_with_no_hold_row_is_refused(self):
        Reservation.objects.filter(pk=self.hold.pk).update(status=Reservation.STATUS_CANCELLED)
        response = self.checkout(self.holder)
        self.assertEqual(response.status_code, 409)
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.STATUS_RESERVED)

    def test_other_states_are_still_refused(self):
        lost = make_copy(self.library, self.book, status=BookCopy.STATUS_LOST)
        self.assertEqual(self.checkout(self.holder, copy=lost).status_code, 400)  # serializer rejects it early

    def test_lock_is_taken_on_the_reservation_row(self):
        with CaptureQueriesContext(connection) as ctx:
            self.checkout(self.holder)
        locks = [q for q in _sql(ctx)
                 if 'FROM "reservations"' in q and "FOR NO KEY UPDATE" in q]
        self.assertTrue(locks, "reservation row must be locked when claiming a hold")

    # -- batch --------------------------------------------------------------

    def test_batch_mixes_a_pickup_and_a_shelf_copy(self):
        shelf = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        response = self.batch(self.holder, [self.copy, shelf])
        self.assertEqual(response.status_code, 201, response.data)
        self.copy.refresh_from_db(); shelf.refresh_from_db(); self.hold.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.STATUS_BORROWED)
        self.assertEqual(shelf.status, BookCopy.STATUS_BORROWED)
        self.assertEqual(self.hold.status, Reservation.STATUS_CHECKED_OUT)
        inv = Inventory.objects.get(library=self.library, book=self.book)
        self.assertEqual((inv.borrowed_copies, inv.reserved_copies), (2, 0))

    def test_batch_with_someone_elses_hold_is_all_or_nothing(self):
        shelf = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        response = self.batch(self.other, [shelf, self.copy])
        self.assertEqual(response.status_code, 409)
        self.assertEqual([e["book_copy"] for e in response.data["errors"]], [str(self.copy.pk)])
        shelf.refresh_from_db()
        self.assertEqual(shelf.status, BookCopy.STATUS_AVAILABLE)
        self.assert_hold_untouched()

    def test_batch_with_expired_hold_is_refused(self):
        Reservation.objects.filter(pk=self.hold.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        response = self.batch(self.holder, [self.copy])
        self.assertEqual(response.status_code, 409)
        self.assert_hold_untouched()


# ---------------------------------------------------------------------------
# C5 — a batch return is for ONE member
# ---------------------------------------------------------------------------

class BatchReturnOneMemberTests(TestCase):
    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()
        self.member_a = make_member(self.library)
        self.member_b = make_member(self.library)
        self.loan_a = make_loan(make_copy(self.library, self.book), self.member_a)
        self.loan_a2 = make_loan(make_copy(self.library, self.book), self.member_a)
        self.loan_b = make_loan(make_copy(self.library, self.book), self.member_b)

    def batch_return(self, *loans):
        from apps.borrow_transactions.views import BorrowBatchReturnView
        return _call(
            BorrowBatchReturnView, "post", self.librarian,
            {"transactions": [{"id": str(loan.pk)} for loan in loans]},
        )

    def test_one_members_stack_is_returned(self):
        response = self.batch_return(self.loan_a, self.loan_a2)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            BorrowTransaction.objects.filter(member=self.member_a, returned_at__isnull=False).count(), 2
        )

    def test_mixed_members_are_rejected_and_nothing_changes(self):
        response = self.batch_return(self.loan_a, self.loan_b)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(response.data["errors"]), 2)
        for loan in (self.loan_a, self.loan_b):
            loan.refresh_from_db()
            self.assertIsNone(loan.returned_at)
            loan.book_copy.refresh_from_db()
            self.assertEqual(loan.book_copy.status, BookCopy.STATUS_BORROWED)

    def test_return_email_task_sends_each_member_only_their_own_books(self):
        from unittest import mock
        from apps.notifications import tasks
        for loan in (self.loan_a, self.loan_b):
            loan.returned_at = timezone.now()
            loan.save(update_fields=["returned_at"])
        with mock.patch.object(tasks, "_send_email") as send:
            tasks.send_return_email.apply(args=[[str(self.loan_a.pk), str(self.loan_b.pk)]])
        sent = {c.kwargs["to_email"]: c.kwargs["context"]["books"] for c in send.call_args_list}
        self.assertEqual(set(sent), {self.member_a.email, self.member_b.email})
        self.assertEqual([b["barcode"] for b in sent[self.member_a.email]], [self.loan_a.book_copy.barcode])
        self.assertEqual([b["barcode"] for b in sent[self.member_b.email]], [self.loan_b.book_copy.barcode])


# ---------------------------------------------------------------------------
# H1 / H2 / H3 — inventory sync timing, lock scope, stranded reservations
# ---------------------------------------------------------------------------

class InventorySyncAfterCommitTests(TestCase):
    """
    The inventory row must be synced AFTER the view's atomic block, not
    inside it (otherwise its lock is held until the whole block commits).
    Inside a TestCase everything is already in one transaction, so we
    detect "inside the view's atomic block" by the savepoint depth.
    """

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.member = make_member(self.library)
        self.book = make_book()
        self.book2 = make_book()

    def record_sync_depths(self, call):
        from unittest import mock
        from apps.inventory import services as inv
        baseline = len(connection.savepoint_ids)
        depths, order = [], []
        real = inv.sync_inventory

        def spy(library_id, book_id):
            depths.append(len(connection.savepoint_ids) - baseline)
            order.append((str(library_id), str(book_id)))
            return real(library_id, book_id)

        with mock.patch.object(inv, "sync_inventory", spy):
            response = call()
        return response, depths, order

    def test_checkout_syncs_after_the_block(self):
        copy = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        response, depths, _ = self.record_sync_depths(lambda: _call(
            BorrowCheckoutView, "post", self.librarian,
            {"book_copy": str(copy.pk), "member": str(self.member.pk)}))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(depths and all(d == 0 for d in depths), depths)

    def test_return_syncs_after_the_block(self):
        loan = make_loan(make_copy(self.library, self.book), self.member)
        response, depths, _ = self.record_sync_depths(lambda: _call(
            BorrowReturnView, "post", self.librarian, {}, pk=loan.pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(depths and all(d == 0 for d in depths), depths)

    def test_batch_return_syncs_after_the_block_in_sorted_order(self):
        from apps.borrow_transactions.views import BorrowBatchReturnView
        loans = [make_loan(make_copy(self.library, b), self.member) for b in (self.book, self.book2, self.book)]
        response, depths, order = self.record_sync_depths(lambda: _call(
            BorrowBatchReturnView, "post", self.librarian,
            {"transactions": [{"id": str(l.pk)} for l in loans]}))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(all(d == 0 for d in depths), depths)
        self.assertEqual(order, sorted(order))
        self.assertEqual(len(order), 2)          # one sync per distinct title

    def test_batch_checkout_syncs_after_the_block_in_sorted_order(self):
        copies = [make_copy(self.library, b, status=BookCopy.STATUS_AVAILABLE) for b in (self.book, self.book2)]
        response, depths, order = self.record_sync_depths(lambda: _call(
            BorrowBatchCheckoutView, "post", self.librarian,
            {"member": str(self.member.pk), "book_copies": [str(c.pk) for c in copies]}))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(all(d == 0 for d in depths), depths)
        self.assertEqual(order, sorted(order))

    def test_inventory_counts_are_still_right(self):
        loan = make_loan(make_copy(self.library, self.book), self.member)
        _call(BorrowReturnView, "post", self.librarian, {}, pk=loan.pk)
        inv = Inventory.objects.get(library=self.library, book=self.book)
        self.assertEqual((inv.total_copies, inv.available_copies, inv.borrowed_copies), (1, 1, 0))


class ReturnReservationLockScopeTests(TestCase):
    """H2: handing a returned copy to a waiter must lock only the reservation row."""

    def test_only_the_reservation_row_is_locked(self):
        library = make_library(); librarian = make_librarian(library)
        book, member = make_book(), make_member(library)
        waiter = make_member(library)
        make_waiting_reservation(library, book, waiter)
        loan = make_loan(make_copy(library, book), member)
        with CaptureQueriesContext(connection) as ctx:
            response = _call(BorrowReturnView, "post", librarian, {}, pk=loan.pk)
        self.assertEqual(response.status_code, 200, response.data)
        locks = [q for q in _sql(ctx) if 'FROM "reservations"' in q and "FOR NO KEY UPDATE" in q]
        self.assertEqual(len(locks), 1)
        self.assertIn('OF "reservations"', locks[0])
        self.assertNotIn('JOIN', locks[0])


class StrandedReservationTests(TestCase):
    """H3: a waiting reservation and an available copy must never be left side by side."""

    def setUp(self):
        self.library = make_library()
        self.book = make_book()
        self.member = make_member(self.library)

    def test_fulfil_waiting_matches_oldest_first_and_syncs_inventory(self):
        from apps.reservations.services import fulfil_waiting
        old = make_waiting_reservation(self.library, self.book, self.member, minutes_ago=30)
        new = make_waiting_reservation(self.library, self.book, make_member(self.library), minutes_ago=5)
        copy = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        self.assertEqual(fulfil_waiting(self.library.pk, self.book.pk), 1)
        old.refresh_from_db(); new.refresh_from_db(); copy.refresh_from_db()
        self.assertEqual((old.status, old.book_copy_id), (Reservation.STATUS_RESERVED, copy.pk))
        self.assertEqual(new.status, Reservation.STATUS_WAITING)
        self.assertEqual(copy.status, BookCopy.STATUS_RESERVED)
        self.assertIsNotNone(old.expires_at)
        inv = Inventory.objects.get(library=self.library, book=self.book)
        self.assertEqual((inv.available_copies, inv.reserved_copies), (0, 1))

    def test_fulfil_waiting_with_nothing_to_match_does_nothing(self):
        from apps.reservations.services import fulfil_waiting
        make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        self.assertEqual(fulfil_waiting(self.library.pk, self.book.pk), 0)

    def test_reservation_created_just_after_a_copy_freed_up_is_rescued(self):
        """Simulates the race: create_reservation's availability check was stale."""
        from unittest import mock
        from apps.reservations import services
        copy = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        with mock.patch.object(services, "claim_available_copy", return_value=None), \
             mock.patch("apps.notifications.tasks.deliver_outbox_email.delay"), \
             mock.patch("apps.notifications.tasks.deliver_outbox_email.delay"), \
             self.captureOnCommitCallbacks(execute=True):
            reservation = services.create_reservation(self.library, self.book, self.member)
        reservation.refresh_from_db(); copy.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.STATUS_RESERVED)
        self.assertEqual(copy.status, BookCopy.STATUS_RESERVED)

    def test_return_registers_the_safety_pass_after_commit(self):
        """Simulates the race from the return side: the waiter was invisible at return time."""
        from unittest import mock
        librarian = make_librarian(self.library)
        loan = make_loan(make_copy(self.library, self.book), self.member)
        with mock.patch("apps.notifications.tasks.deliver_outbox_email.delay"), \
             self.captureOnCommitCallbacks(execute=False) as callbacks:
            _call(BorrowReturnView, "post", librarian, {}, pk=loan.pk)
        # A reservation that "committed meanwhile":
        waiter = make_waiting_reservation(self.library, self.book, make_member(self.library))
        with mock.patch("apps.notifications.tasks.deliver_outbox_email.delay"), \
             mock.patch("apps.notifications.tasks.deliver_outbox_email.delay"):
            for cb in callbacks:
                cb()
        waiter.refresh_from_db()
        self.assertEqual(waiter.status, Reservation.STATUS_RESERVED)


# ---------------------------------------------------------------------------
# H4 — the loan limit: counted under a member lock, lost loans don't count
# ---------------------------------------------------------------------------

class LoanLimitTests(TestCase):
    def setUp(self):
        self.library = make_library()
        Library.objects.filter(pk=self.library.pk).update(enabled_modules={"max_active_loans": 2})
        self.library.refresh_from_db()
        self.librarian = make_librarian(self.library)
        self.member = make_member(self.library)
        self.book = make_book()

    def shelf_copy(self):
        return make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)

    def checkout(self, copy):
        return _call(BorrowCheckoutView, "post", self.librarian,
                     {"book_copy": str(copy.pk), "member": str(self.member.pk)})

    def test_limit_is_enforced_for_single_checkout(self):
        for _ in range(2):
            self.assertEqual(self.checkout(self.shelf_copy()).status_code, 201)
        response = self.checkout(self.shelf_copy())
        self.assertEqual(response.status_code, 409)
        self.assertIn("limit", response.data["detail"])

    def test_limit_counts_the_whole_batch(self):
        copies = [self.shelf_copy() for _ in range(3)]
        response = _call(BorrowBatchCheckoutView, "post", self.librarian,
                         {"member": str(self.member.pk), "book_copies": [str(c.pk) for c in copies]})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(BorrowTransaction.objects.filter(member=self.member).exists())

    def test_a_lost_loan_does_not_count_towards_the_limit(self):
        lost = make_loan(make_copy(self.library, self.book, status=BookCopy.STATUS_LOST), self.member)
        BorrowTransaction.objects.filter(pk=lost.pk).update(status=BorrowTransaction.STATUS_LOST)
        make_loan(make_copy(self.library, self.book), self.member)           # 1 genuinely active
        self.assertEqual(self.checkout(self.shelf_copy()).status_code, 201)  # 2nd active: allowed
        self.assertEqual(self.checkout(self.shelf_copy()).status_code, 409)  # 3rd: refused

    def test_marking_a_loan_lost_frees_a_slot_immediately(self):
        loans = [make_loan(make_copy(self.library, self.book), self.member) for _ in range(2)]
        self.assertEqual(self.checkout(self.shelf_copy()).status_code, 409)
        BorrowTransaction.objects.filter(pk=loans[0].pk).update(status=BorrowTransaction.STATUS_LOST)
        self.assertEqual(self.checkout(self.shelf_copy()).status_code, 201)

    def test_member_row_is_locked_while_counting(self):
        copy = self.shelf_copy()
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.checkout(copy).status_code, 201)
        statements = _sql(ctx)
        lock_at = next(i for i, q in enumerate(statements)
                       if 'FROM "members"' in q and "FOR NO KEY UPDATE" in q)
        count_at = next(i for i, q in enumerate(statements) if "COUNT(" in q and "borrow_transactions" in q)
        self.assertLess(lock_at, count_at, "the member must be locked BEFORE the loans are counted")
        self.assertIn('OF "members"', statements[lock_at])   # never lock the library row too

    def test_batch_also_locks_the_member_first(self):
        copy = self.shelf_copy()
        with CaptureQueriesContext(connection) as ctx:
            response = _call(BorrowBatchCheckoutView, "post", self.librarian,
                             {"member": str(self.member.pk), "book_copies": [str(copy.pk)]})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue([q for q in _sql(ctx) if 'FROM "members"' in q and "FOR NO KEY UPDATE" in q])

# ---------------------------------------------------------------------------
# H6 — fine waivers, and the nightly fine refresh
# ---------------------------------------------------------------------------

def _late_loan(library, book, member, days_late, status=None):
    """An unreturned loan that is `days_late` whole days past due (plus a few hours)."""
    loan = make_loan(make_copy(library, book), member, days_ago=14 + days_late, loan_days=14)
    BorrowTransaction.objects.filter(pk=loan.pk).update(
        due_date=timezone.now() - timedelta(days=days_late, hours=3)
    )
    if status:
        BorrowTransaction.objects.filter(pk=loan.pk).update(status=status)
    loan.refresh_from_db()
    return loan


class FineWaiverTests(TestCase):
    """Waive / un-waive through the single and bulk update endpoints."""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.admin = make_admin(self.library)
        self.book = make_book()
        self.member = make_member(self.library)

    def update(self, loan, body, user=None):
        return _call(BorrowTransactionUpdateView, "patch", user or self.librarian, body, pk=loan.pk)

    def bulk(self, items, user=None):
        return _call(BorrowTransactionBulkUpdateView, "patch", user or self.librarian, items)

    def test_waive_sets_flag_and_zeroes_the_fine(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=4)
        BorrowTransaction.objects.filter(pk=loan.pk).update(fine_amount=Decimal("2.00"))
        self.assertEqual(self.update(loan, {"fine_waived": True}).status_code, 200)
        loan.refresh_from_db()
        self.assertEqual((loan.fine_waived, loan.fine_amount), (True, Decimal("0.00")))

    def test_unwaive_recalculates_an_open_loan_from_today(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=4)
        self.update(loan, {"fine_waived": True})
        self.assertEqual(self.update(loan, {"fine_waived": False}).status_code, 200)
        loan.refresh_from_db()
        self.assertFalse(loan.fine_waived)
        self.assertEqual(loan.fine_amount, Decimal("2.00"))      # 4 whole days x 0.50

    def test_unwaive_restores_a_returned_loans_original_fine(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=6)
        _call(BorrowReturnView, "post", self.librarian, {}, pk=loan.pk)
        loan.refresh_from_db()
        original = loan.fine_amount
        self.assertEqual(original, Decimal("3.00"))
        self.update(loan, {"fine_waived": True})
        loan.refresh_from_db()
        self.assertEqual(loan.fine_amount, Decimal("0.00"))
        self.update(loan, {"fine_waived": False})
        loan.refresh_from_db()
        self.assertEqual(loan.fine_amount, original)

    def test_admins_can_waive_and_unwaive_too(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=2)
        self.assertEqual(self.update(loan, {"fine_waived": True}, user=self.admin).status_code, 200)
        self.assertEqual(self.update(loan, {"fine_waived": False}, user=self.admin).status_code, 200)

    def test_a_waived_loan_returns_with_no_fine(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=8)
        self.update(loan, {"fine_waived": True})
        self.assertEqual(_call(BorrowReturnView, "post", self.librarian, {}, pk=loan.pk).status_code, 200)
        loan.refresh_from_db()
        self.assertEqual(loan.fine_amount, Decimal("0.00"))
        self.assertTrue(loan.fine_waived)

    def test_waived_loan_marked_returned_by_correction_keeps_zero(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=8)
        self.update(loan, {"fine_waived": True})
        self.update(loan, {"status": "returned"})
        loan.refresh_from_db()
        self.assertEqual(loan.fine_amount, Decimal("0.00"))

    def test_correcting_dates_on_a_waived_loan_keeps_zero(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=8)
        self.update(loan, {"fine_waived": True})
        self.update(loan, {"due_date": (timezone.now() - timedelta(days=30)).isoformat()})
        loan.refresh_from_db()
        self.assertEqual(loan.fine_amount, Decimal("0.00"))

    def test_waive_and_return_in_one_request(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=8)
        self.assertEqual(self.update(loan, {"fine_waived": True, "status": "returned"}).status_code, 200)
        loan.refresh_from_db()
        self.assertEqual((loan.status, loan.fine_amount, loan.fine_waived), ("returned", Decimal("0.00"), True))

    def test_waiving_writes_only_the_fine_columns(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=3)
        BorrowTransaction.objects.filter(pk=loan.pk).update(fine_amount=Decimal("1.50"))
        with CaptureQueriesContext(connection) as ctx:
            self.update(loan, {"fine_waived": True})
        updates = _updates_to(_sql(ctx), "borrow_transactions")
        self.assertEqual(len(updates), 1)
        self.assertNotIn('"status"', updates[0])
        self.assertNotIn('"due_date"', updates[0])

    def test_bulk_waive_and_unwaive(self):
        loans = [_late_loan(self.library, self.book, self.member, days_late=n) for n in (2, 4)]
        response = self.bulk([{"id": str(l.pk), "fine_waived": True} for l in loans])
        self.assertEqual(response.status_code, 200, response.data)
        for loan in loans:
            loan.refresh_from_db()
            self.assertEqual((loan.fine_waived, loan.fine_amount), (True, Decimal("0.00")))
        self.bulk([{"id": str(l.pk), "fine_waived": False} for l in loans])
        for loan, expected in zip(loans, ("1.00", "2.00")):
            loan.refresh_from_db()
            self.assertEqual((loan.fine_waived, loan.fine_amount), (False, Decimal(expected)))

    def test_bulk_cannot_set_an_amount(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=2)
        response = self.bulk([{"id": str(loan.pk), "fine_amount": "9.00"}])
        loan.refresh_from_db()
        self.assertEqual(loan.fine_amount, Decimal("0.00"))

    def test_another_librarys_loan_cannot_be_waived(self):
        other_library = make_library()
        other = _late_loan(other_library, self.book, make_member(other_library), days_late=3)
        response = self.update(other, {"fine_waived": True})
        self.assertEqual(response.status_code, 404)


class NightlyFineRefreshTests(TestCase):
    """refresh_overdue_fines(): the guarded UPDATE the nightly task runs."""

    def setUp(self):
        self.library = make_library()
        self.book = make_book()
        self.member = make_member(self.library)

    def refresh(self):
        from apps.borrow_transactions.fines import refresh_overdue_fines
        return refresh_overdue_fines()

    def test_matches_the_models_own_fine_arithmetic(self):
        loans = [_late_loan(self.library, self.book, self.member, days_late=n) for n in (1, 2, 7, 40)]
        self.assertEqual(self.refresh(), 4)
        for loan in loans:
            expected = BorrowTransaction.objects.get(pk=loan.pk).calculate_fine()
            loan.refresh_from_db()
            self.assertEqual(loan.fine_amount, expected)
            self.assertEqual(loan.status, BorrowTransaction.STATUS_OVERDUE)

    def test_loans_not_yet_due_are_untouched(self):
        loan = make_loan(make_copy(self.library, self.book), self.member)   # due in ~11 days
        self.assertEqual(self.refresh(), 0)
        loan.refresh_from_db()
        self.assertEqual((loan.status, loan.fine_amount), ("active", Decimal("0.00")))

    def test_a_waived_fine_survives_the_nightly_run(self):
        loan = _late_loan(self.library, self.book, self.member, days_late=5)
        BorrowTransaction.objects.filter(pk=loan.pk).update(fine_waived=True)
        self.refresh()
        loan.refresh_from_db()
        self.assertEqual(loan.fine_amount, Decimal("0.00"))
        self.assertEqual(loan.status, BorrowTransaction.STATUS_ACTIVE)      # not touched at all

    def test_returned_and_lost_loans_are_never_touched(self):
        returned = _late_loan(self.library, self.book, self.member, days_late=5)
        BorrowTransaction.objects.filter(pk=returned.pk).update(
            returned_at=timezone.now(), status="returned", fine_amount=Decimal("1.00"))
        lost = _late_loan(self.library, self.book, self.member, days_late=5, status="lost")
        self.assertEqual(self.refresh(), 0)
        returned.refresh_from_db(); lost.refresh_from_db()
        self.assertEqual(returned.fine_amount, Decimal("1.00"))
        self.assertEqual(lost.fine_amount, Decimal("0.00"))

    def test_second_run_changes_nothing(self):
        _late_loan(self.library, self.book, self.member, days_late=5)
        self.assertEqual(self.refresh(), 1)
        self.assertEqual(self.refresh(), 0)

    def test_one_statement_per_chunk_and_it_repeats_the_guards(self):
        for n in (2, 3):
            _late_loan(self.library, self.book, self.member, days_late=n)
        with CaptureQueriesContext(connection) as ctx:
            self.refresh()
        updates = _updates_to(_sql(ctx), "borrow_transactions")
        self.assertEqual(len(updates), 1)
        for guard in ('"returned_at" IS NULL', '"fine_waived"', '"due_date" <'):
            self.assertIn(guard, updates[0])

    def test_the_task_refreshes_fines_before_it_emails(self):
        from unittest import mock
        from apps.notifications import tasks
        loan = _late_loan(self.library, self.book, self.member, days_late=6)
        with mock.patch.object(tasks, "_send_email") as send:
            tasks.send_overdue_reminders()
        # Only this member's email: on the real database the job also
        # "emails" real overdue members (into the mock).
        mine = [c for c in send.call_args_list if c.kwargs["to_email"] == self.member.email]
        books = mine[0].kwargs["context"]["books"]
        self.assertEqual(books[0]["fine_amount"], Decimal("3.00"))
        loan.refresh_from_db()
        self.assertEqual((loan.fine_amount, loan.status), (Decimal("3.00"), "overdue"))


# ---------------------------------------------------------------------------
# H5 — a broker outage must not turn a committed action into an error
# ---------------------------------------------------------------------------

class BrokerOutageTests(TestCase):
    """
    Redis down after the commit: the action still succeeds (the hand-over
    error is logged, not raised), AND the email is not lost: its
    email_outbox row stays unsent for the every-minute job to send later.
    (Django's test helper logs to "django.test"; in production the same
    error goes to "django.db.backends.base".)
    """

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.member = make_member(self.library)
        self.book = make_book()

    def outage(self):
        from unittest import mock
        return mock.patch("apps.notifications.tasks.deliver_outbox_email.delay",
                          side_effect=ConnectionRefusedError("broker is down"))

    def assert_email_owed(self, task_name, first_arg):
        from apps.notifications.models import EmailOutbox
        row = EmailOutbox.objects.get(task_name=task_name, args__0=first_arg)
        self.assertIsNone(row.sent_at)
        self.assertIsNone(row.queued_at)      # never reached the queue -> retried first

    def test_checkout_survives_a_broker_outage(self):
        copy = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        with self.outage(), \
             self.assertLogs("django.test", level="ERROR"), \
             self.captureOnCommitCallbacks(execute=True):
            response = _call(BorrowCheckoutView, "post", self.librarian,
                             {"book_copy": str(copy.pk), "member": str(self.member.pk)})
        self.assertEqual(response.status_code, 201)
        loan = BorrowTransaction.objects.get(book_copy=copy)
        self.assert_email_owed("send_checkout_email", [str(loan.pk)])

    def test_return_survives_a_broker_outage(self):
        loan = make_loan(make_copy(self.library, self.book), self.member)
        with self.outage(), \
             self.assertLogs("django.test", level="ERROR"), \
             self.captureOnCommitCallbacks(execute=True):
            response = _call(BorrowReturnView, "post", self.librarian, {}, pk=loan.pk)
        self.assertEqual(response.status_code, 200)
        self.assert_email_owed("send_return_email", [str(loan.pk)])

    def test_update_email_survives_a_broker_outage(self):
        from apps.borrow_transactions.notifications import notify_update
        loan_id = uuid.uuid4()
        with self.outage(), \
             self.assertLogs("django.test", level="ERROR"), \
             self.captureOnCommitCallbacks(execute=True):
            notify_update(loan_id, {"status": "active"}, {"status": "lost"})
        self.assert_email_owed("send_update_email", str(loan_id))

    def test_reservation_emails_survive_a_broker_outage(self):
        from apps.reservations import notifications as rn
        for fn, task in (
            (rn.notify_reservation_created, "send_reservation_created_email"),
            (rn.notify_reservation_cancelled, "send_reservation_cancelled_email"),
            (rn.notify_reservation_ready, "send_reservation_ready_email"),
            (rn.notify_reservation_expired, "send_reservation_expired_email"),
        ):
            reservation_id = uuid.uuid4()
            with self.outage(), \
                 self.assertLogs("django.test", level="ERROR"), \
                 self.captureOnCommitCallbacks(execute=True):
                fn(reservation_id)
            self.assert_email_owed(task, str(reservation_id))

# ---------------------------------------------------------------------------
# R1 — one open loan per copy, enforced by the database
# ---------------------------------------------------------------------------
#
# These tests need the partial unique index from sql/one_open_loan_per_copy.sql.
# Your test settings point at the real database (KEEPDB), so run that SQL
# first or the tests that expect an IntegrityError / 409 will fail.

class OneOpenLoanPerCopyTests(TestCase):
    """
    The database refuses a second open (active/overdue, not returned) loan
    on one copy, and every view that could hit that rule answers 409
    instead of crashing with a 500.

    The "copy says available while a loan is still open" setups below are
    exactly the inconsistent states the index exists for: a manual copy
    edit, a direct SQL fix, an import. The normal flows never get there,
    because they refuse any copy that isn't 'available' or held.
    """

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()
        self.member = make_member(self.library)
        self.other_member = make_member(self.library)
        # A barcode that doesn't look like a UUID: the "scan to return"
        # lookup reads a UUID-shaped identifier as a copy id, and the
        # factory's default hex barcode would be taken for one.
        self.copy = make_copy(self.library, self.book, barcode="TEST-" + _uid()[:8])   # checked_out
        self.open_loan = make_loan(self.copy, self.member)

    def _copy_says_available(self):
        """The inconsistent state: an open loan, but the copy row says 'available'."""
        BookCopy.objects.filter(pk=self.copy.pk).update(status=BookCopy.STATUS_AVAILABLE)

    # -- the index itself ----------------------------------------------------

    def test_database_refuses_a_second_open_loan_on_the_same_copy(self):
        from django.db import IntegrityError, transaction
        # transaction.atomic() here is a savepoint, so the failed INSERT
        # does not poison the rest of the test.
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_loan(self.copy, self.other_member)

    def test_returned_and_lost_loans_do_not_block_a_new_loan(self):
        # A returned loan is history; a LOST loan is deliberately left out
        # of the index, because a lost copy can be found and lent again.
        BorrowTransaction.objects.filter(pk=self.open_loan.pk).update(status="lost")
        make_loan(self.copy, self.other_member)          # no error
        BorrowTransaction.objects.filter(book_copy=self.copy, status="active").update(
            status="returned", returned_at=timezone.now())
        make_loan(self.copy, self.member)                # no error

    # -- checkout ------------------------------------------------------------

    def test_checkout_answers_409_and_writes_nothing(self):
        self._copy_says_available()
        response = _call(BorrowCheckoutView, "post", self.librarian,
                         {"book_copy": str(self.copy.pk), "member": str(self.other_member.pk)})
        self.assertEqual(response.status_code, 409, getattr(response, "data", None))
        self.assertEqual(BorrowTransaction.objects.filter(book_copy=self.copy).count(), 1)
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.STATUS_AVAILABLE)     # rolled back

    def test_batch_checkout_answers_409_names_the_copy_and_writes_nothing(self):
        self._copy_says_available()
        good_copy = make_copy(self.library, self.book, status=BookCopy.STATUS_AVAILABLE)
        response = _call(BorrowBatchCheckoutView, "post", self.librarian, {
            "member": str(self.other_member.pk),
            "book_copies": [str(good_copy.pk), str(self.copy.pk)],
        })
        self.assertEqual(response.status_code, 409, getattr(response, "data", None))
        self.assertEqual([e["book_copy"] for e in response.data["errors"]], [str(self.copy.pk)])
        # All-or-nothing: the good copy was not lent either.
        self.assertFalse(BorrowTransaction.objects.filter(book_copy=good_copy).exists())
        good_copy.refresh_from_db()
        self.assertEqual(good_copy.status, BookCopy.STATUS_AVAILABLE)

    # -- corrections: re-opening a lost loan after the copy was lent again ----

    def _lost_loan_whose_copy_was_lent_again(self):
        """Loan A was lost; the copy turned up and is now out on loan B."""
        BorrowTransaction.objects.filter(pk=self.open_loan.pk).update(status="lost")
        lost = self.open_loan
        make_loan(self.copy, self.other_member)          # loan B; the copy stays checked_out
        return lost

    def test_reopening_a_lost_loan_whose_copy_is_lent_again_is_a_409(self):
        lost = self._lost_loan_whose_copy_was_lent_again()
        response = _call(BorrowTransactionUpdateView, "patch", self.librarian,
                         {"status": "active"}, pk=lost.pk)
        self.assertEqual(response.status_code, 409, getattr(response, "data", None))
        lost.refresh_from_db()
        self.assertEqual(lost.status, "lost")

    def test_bulk_reopening_it_is_a_409_naming_the_loan_and_nothing_changes(self):
        lost = self._lost_loan_whose_copy_was_lent_again()
        other_loan = make_loan(make_copy(self.library, self.book), self.member)
        new_due = (timezone.now() + timedelta(days=30)).isoformat()
        response = _call(BorrowTransactionBulkUpdateView, "patch", self.librarian, [
            {"id": str(other_loan.pk), "due_date": new_due},
            {"id": str(lost.pk), "status": "active"},
        ])
        self.assertEqual(response.status_code, 409, getattr(response, "data", None))
        self.assertEqual(response.data["id"], str(lost.pk))
        lost.refresh_from_db(); other_loan.refresh_from_db()
        self.assertEqual(lost.status, "lost")
        self.assertNotEqual(other_loan.due_date.isoformat(), new_due)     # rolled back too

    # -- the "scan to return" lookup -------------------------------------------

    def test_active_by_copy_returns_the_open_loan_not_the_lost_one(self):
        from apps.borrow_transactions.views import BorrowTransactionActiveByCopyView
        self._lost_loan_whose_copy_was_lent_again()
        open_loan = BorrowTransaction.objects.get(book_copy=self.copy, status="active")
        for identifier in (str(self.copy.pk), self.copy.barcode):
            response = _call(BorrowTransactionActiveByCopyView, "get", self.librarian,
                             identifier=identifier)
            self.assertEqual(response.status_code, 200, getattr(response, "data", None))
            self.assertEqual(response.data["id"], str(open_loan.pk))

    def test_active_by_copy_still_finds_a_lost_loan_when_it_is_the_only_one(self):
        from apps.borrow_transactions.views import BorrowTransactionActiveByCopyView
        BorrowTransaction.objects.filter(pk=self.open_loan.pk).update(status="lost")
        response = _call(BorrowTransactionActiveByCopyView, "get", self.librarian,
                         identifier=str(self.copy.pk))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], str(self.open_loan.pk))


# ---------------------------------------------------------------------------
# R2 — returned_at must make sense on the plain return endpoints
# ---------------------------------------------------------------------------

class ReturnedAtValidationTests(TestCase):
    """
    POST /<pk>/return/ and POST /batch-return/ used to accept ANY
    returned_at: before the loan was borrowed, or years in the future
    (a huge fine). They now apply the same two rules as the correction
    endpoints (corrections.check_returned_at).
    """

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()
        self.member = make_member(self.library)
        self.copy = make_copy(self.library, self.book)
        self.loan = make_loan(self.copy, self.member, days_ago=3)

    def return_loan(self, returned_at=None, loan=None):
        body = {} if returned_at is None else {"returned_at": returned_at.isoformat()}
        return _call(BorrowReturnView, "post", self.librarian, body, pk=(loan or self.loan).pk)

    def batch_return(self, loans, returned_at=None):
        from apps.borrow_transactions.views import BorrowBatchReturnView
        body = {"transactions": [{"id": str(l.pk)} for l in loans]}
        if returned_at is not None:
            body["returned_at"] = returned_at.isoformat()
        return _call(BorrowBatchReturnView, "post", self.librarian, body)

    def assert_still_out(self, *loans):
        for loan in loans:
            loan.refresh_from_db()
            self.assertIsNone(loan.returned_at)
            self.assertEqual(loan.status, "active")
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.STATUS_BORROWED)

    # -- single return ---------------------------------------------------------

    def test_before_borrowed_at_is_refused(self):
        response = self.return_loan(self.loan.borrowed_at - timedelta(minutes=1))
        self.assertEqual(response.status_code, 400)
        self.assertIn("before borrowed_at", str(response.data["detail"]))
        self.assert_still_out(self.loan)

    def test_in_the_future_is_refused(self):
        response = self.return_loan(timezone.now() + timedelta(days=365))
        self.assertEqual(response.status_code, 400)
        self.assertIn("future", str(response.data["detail"]))
        self.assert_still_out(self.loan)

    def test_just_inside_the_clock_tolerance_is_accepted(self):
        from apps.borrow_transactions.corrections import FUTURE_TOLERANCE
        response = self.return_loan(timezone.now() + FUTURE_TOLERANCE - timedelta(seconds=30))
        self.assertEqual(response.status_code, 200, response.data)

    def test_just_past_the_clock_tolerance_is_refused(self):
        from apps.borrow_transactions.corrections import FUTURE_TOLERANCE
        response = self.return_loan(timezone.now() + FUTURE_TOLERANCE + timedelta(minutes=1))
        self.assertEqual(response.status_code, 400)

    def test_exactly_at_borrowed_at_is_accepted(self):
        response = self.return_loan(self.loan.borrowed_at)
        self.assertEqual(response.status_code, 200, response.data)

    def test_omitted_means_now(self):
        before = timezone.now()
        self.assertEqual(self.return_loan().status_code, 200)
        self.loan.refresh_from_db()
        self.assertGreaterEqual(self.loan.returned_at, before)

    # -- batch return ----------------------------------------------------------

    def test_batch_names_each_loan_the_date_is_wrong_for_and_changes_nothing(self):
        # One shared returned_at; it is before the SECOND loan's borrowed_at only.
        newer = make_loan(make_copy(self.library, self.book), self.member, days_ago=1)
        returned_at = timezone.now() - timedelta(days=2)
        response = self.batch_return([self.loan, newer], returned_at)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual([e["id"] for e in response.data["errors"]], [str(newer.pk)])
        self.assert_still_out(self.loan, newer)

    def test_batch_in_the_future_is_refused(self):
        response = self.batch_return([self.loan], timezone.now() + timedelta(days=30))
        self.assertEqual(response.status_code, 400)
        self.assert_still_out(self.loan)

    def test_batch_with_a_valid_date_works(self):
        response = self.batch_return([self.loan], timezone.now() - timedelta(days=1))
        self.assertEqual(response.status_code, 200, response.data)

    def test_batch_already_returned_still_wins_as_a_409(self):
        # A loan that is already returned is a conflict with the current
        # state (409); that takes priority over a date problem (400).
        returned = make_loan(make_copy(self.library, self.book), self.member)
        BorrowTransaction.objects.filter(pk=returned.pk).update(
            returned_at=timezone.now(), status="returned")
        response = self.batch_return([self.loan, returned], timezone.now() + timedelta(days=30))
        self.assertEqual(response.status_code, 409)


# ---------------------------------------------------------------------------
# R4 — the statistics endpoint: right numbers, one query
# ---------------------------------------------------------------------------

class StatisticsTests(TestCase):
    """GET /api/borrow-transactions/statistics/"""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()
        self.member = make_member(self.library)

    def stats(self):
        response = _call(BorrowTransactionStatisticsView, "get", self.librarian)
        self.assertEqual(response.status_code, 200)
        return response.data

    def loan(self, status="active", days_late=None, returned=False):
        """A loan in the given state. days_late=None -> not due yet."""
        copy = make_copy(self.library, self.book)
        if days_late is None:
            loan = make_loan(copy, self.member)                       # due in ~11 days
        else:
            loan = make_loan(copy, self.member, days_ago=14 + days_late)
        fields = {"status": status}
        if returned:
            fields["returned_at"] = timezone.now()
        BorrowTransaction.objects.filter(pk=loan.pk).update(**fields)
        return loan

    def test_numbers_for_every_kind_of_loan(self):
        self.loan("active")                                  # out, not due yet
        self.loan("overdue", days_late=3)                    # out, flagged overdue by the nightly job
        self.loan("active", days_late=1)                     # out, late, nightly job hasn't run yet
        self.loan("lost", days_late=10)                      # lost: not "borrowed", not "overdue"
        self.loan("returned", days_late=5, returned=True)    # returned late: history only

        data = self.stats()
        self.assertEqual(data["total_transactions"], 5)
        self.assertEqual(data["by_status"], {"active": 2, "returned": 1, "overdue": 1, "lost": 1})
        # Lost loans stop counting as borrowed (same rule as the loan limit).
        self.assertEqual(data["currently_borrowed"], 3)
        # Overdue is decided from due_date vs now, not from the nightly flag,
        # so the late 'active' loan counts too; the lost one does not.
        self.assertEqual(data["currently_overdue"], 2)

    def test_empty_library_gives_zeros_for_every_status(self):
        data = self.stats()
        self.assertEqual(data["total_transactions"], 0)
        self.assertEqual(data["by_status"], {"active": 0, "returned": 0, "overdue": 0, "lost": 0})
        self.assertEqual((data["currently_borrowed"], data["currently_overdue"]), (0, 0))

    def test_one_query_however_many_loans(self):
        def queries_for(n):
            for i in range(n):
                self.loan("active", days_late=i % 3 or None)
            with CaptureQueriesContext(connection) as ctx:
                self.stats()
            return [q for q in _sql(ctx) if "borrow_transactions" in q]

        self.assertEqual(len(queries_for(2)), 1)
        self.assertEqual(len(queries_for(20)), 1)


# ---------------------------------------------------------------------------
# R5 — the export streams, is safe to open in Excel, and has a row cap
# ---------------------------------------------------------------------------

class ExportTests(TestCase):
    """GET /api/borrow-transactions/export/?format=csv|json"""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()
        self.member = make_member(self.library)

    def export(self, **params):
        from apps.borrow_transactions.views import BorrowTransactionExportView
        request = APIRequestFactory().get("/unused/", params)
        force_authenticate(request, user=self.librarian)
        return BorrowTransactionExportView.as_view()(request)

    @staticmethod
    def body(response):
        """The whole body of a streamed response, as text."""
        return b"".join(
            part if isinstance(part, bytes) else part.encode() for part in response.streaming_content
        ).decode("utf-8")

    def csv_rows(self, response):
        import csv as csv_module
        import io
        text = self.body(response)
        self.assertTrue(text.startswith("﻿"), "CSV must start with a UTF-8 BOM for Excel")
        return list(csv_module.reader(io.StringIO(text[1:])))

    def test_csv_downloads_with_a_header_and_one_row_per_loan(self):
        loans = [make_loan(make_copy(self.library, self.book), self.member) for _ in range(3)]
        response = self.export(format="csv")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.streaming)
        rows = self.csv_rows(response)
        self.assertEqual(rows[0][0], "id")
        self.assertEqual(sorted(r[0] for r in rows[1:]), sorted(str(l.pk) for l in loans))

    def test_cells_that_look_like_formulas_are_neutralised(self):
        Member.objects.filter(pk=self.member.pk).update(name='=HYPERLINK("http://evil","x")')
        make_loan(make_copy(self.library, self.book), self.member)
        rows = self.csv_rows(self.export(format="csv"))
        name = rows[1][rows[0].index("member_name")]
        self.assertEqual(name, "'" + '=HYPERLINK("http://evil","x")')

    def test_json_streams_a_valid_array(self):
        import json
        make_loan(make_copy(self.library, self.book), self.member)
        make_loan(make_copy(self.library, self.book), self.member)
        response = self.export(format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.streaming)
        data = json.loads(self.body(response))
        self.assertEqual(len(data), 2)
        self.assertIn("fine_waived", data[0])

    def test_unknown_format_is_a_400_not_a_404(self):
        self.assertEqual(self.export(format="xlsx").status_code, 400)

    def test_number_of_queries_does_not_grow_with_rows(self):
        def queries_for(n):
            for _ in range(n):
                make_loan(make_copy(self.library, self.book), self.member)
            with CaptureQueriesContext(connection) as ctx:
                self.body(self.export(format="csv"))
            return len(ctx.captured_queries)

        self.assertEqual(queries_for(2), queries_for(10))

    def test_too_many_rows_is_refused_before_anything_is_sent(self):
        from unittest import mock
        from core import exports
        for _ in range(3):
            make_loan(make_copy(self.library, self.book), self.member)
        with mock.patch.object(exports, "MAX_EXPORT_ROWS", 2):
            response = self.export(format="csv")
        self.assertEqual(response.status_code, 400)
        self.assertIn("filter", str(response.data["detail"]).lower())

    def test_only_the_callers_library_is_exported(self):
        other = make_library()
        make_loan(make_copy(other, self.book), make_member(other))
        mine = make_loan(make_copy(self.library, self.book), self.member)
        rows = self.csv_rows(self.export(format="csv"))
        self.assertEqual([r[0] for r in rows[1:]], [str(mine.pk)])


# ---------------------------------------------------------------------------
# R7 — loan period and fine rate per library
# ---------------------------------------------------------------------------
#
# Each library may set, in its enabled_modules JSON:
#     "loan_period_days": 7        (whole days, 1..365)
#     "fine_per_day": "1.00"       (money, 0..1000, at most 2 decimals; a
#                                    JSON number like 1 or 0.75 also works)
# A missing or invalid value falls back to the old constants (14 days,
# 0.50 a day). See apps/libraries/policy.py.

def make_library_with(**settings):
    library = make_library()
    library.enabled_modules = settings
    library.save(update_fields=["enabled_modules"])
    return library


class LoanPolicyReadingTests(TestCase):
    """apps.libraries.policy: reading the settings, with safe fallbacks."""

    def test_defaults_when_nothing_is_set(self):
        from apps.libraries import policy
        for modules in ({}, None, {"loan_period_days": None}):
            library = Library(enabled_modules=modules)
            self.assertEqual(policy.loan_period_days(library), 14)
            self.assertEqual(policy.fine_per_day(library), Decimal("0.50"))
        self.assertEqual(policy.loan_period_days(None), 14)

    def test_reads_valid_values(self):
        from apps.libraries import policy
        library = Library(enabled_modules={"loan_period_days": 7, "fine_per_day": "1.25"})
        self.assertEqual(policy.loan_period_days(library), 7)
        self.assertEqual(policy.fine_per_day(library), Decimal("1.25"))
        self.assertEqual(policy.fine_per_day(Library(enabled_modules={"fine_per_day": 2})), Decimal("2.00"))

    def test_invalid_values_fall_back_instead_of_crashing(self):
        # e.g. set by hand in SQL, bypassing the API's validation.
        from apps.libraries import policy
        for bad in (0, -3, "seven", True, 9999, 2.5):
            self.assertEqual(policy.loan_period_days(Library(enabled_modules={"loan_period_days": bad})), 14)
        for bad in (-1, "abc", True, "0.123", "NaN", 5000):
            self.assertEqual(policy.fine_per_day(Library(enabled_modules={"fine_per_day": bad})), Decimal("0.50"))


class LoanPolicyValidationTests(TestCase):
    """The libraries API refuses bad values, so they never get stored."""

    def errors_for(self, modules):
        from apps.libraries.serializers import LibrarySerializer
        serializer = LibrarySerializer(data={"enabled_modules": modules}, partial=True)
        serializer.is_valid()
        return serializer.errors.get("enabled_modules")

    def test_good_values_pass(self):
        self.assertIsNone(self.errors_for({"loan_period_days": 21, "fine_per_day": "0.75", "max_active_loans": 8}))
        self.assertIsNone(self.errors_for({"fine_per_day": 1}))
        self.assertIsNone(self.errors_for({"members": True}))       # other keys untouched

    def test_bad_values_are_refused_with_the_key_named(self):
        for modules, key in [
            ({"loan_period_days": 0}, "loan_period_days"),
            ({"loan_period_days": "14"}, "loan_period_days"),
            ({"loan_period_days": True}, "loan_period_days"),
            ({"fine_per_day": -1}, "fine_per_day"),
            ({"fine_per_day": "0.123"}, "fine_per_day"),
            ({"fine_per_day": "abc"}, "fine_per_day"),
            ({"max_active_loans": 0}, "max_active_loans"),
        ]:
            with self.subTest(modules=modules):
                errors = self.errors_for(modules)
                self.assertIsNotNone(errors)
                self.assertIn(key, str(errors))


class PerLibraryLoanRulesTests(TestCase):
    """Two libraries with different rules, through every path that uses them."""

    def setUp(self):
        self.strict = make_library_with(loan_period_days=7, fine_per_day="1.00")
        self.default = make_library_with()
        self.book = make_book()

    def librarian_member_copy(self, library, copy_status=BookCopy.STATUS_AVAILABLE):
        return make_librarian(library), make_member(library), make_copy(library, self.book, status=copy_status)

    def late_loan(self, library, days_late):
        """An unreturned loan `days_late` whole days past due (plus a few hours)."""
        return _late_loan(library, self.book, make_member(library), days_late)

    def test_checkout_uses_the_librarys_loan_period(self):
        for library, days in ((self.strict, 7), (self.default, 14)):
            librarian, member, copy = self.librarian_member_copy(library)
            response = _call(BorrowCheckoutView, "post", librarian,
                             {"book_copy": str(copy.pk), "member": str(member.pk)})
            self.assertEqual(response.status_code, 201, response.data)
            loan = BorrowTransaction.objects.get(pk=response.data["id"])
            self.assertEqual(loan.due_date - loan.borrowed_at, timedelta(days=days))

    def test_batch_checkout_uses_the_librarys_loan_period(self):
        librarian, member, copy = self.librarian_member_copy(self.strict)
        second = make_copy(self.strict, self.book, status=BookCopy.STATUS_AVAILABLE)
        response = _call(BorrowBatchCheckoutView, "post", librarian,
                         {"member": str(member.pk), "book_copies": [str(copy.pk), str(second.pk)]})
        self.assertEqual(response.status_code, 201, response.data)
        for loan in BorrowTransaction.objects.filter(member=member):
            self.assertEqual(loan.due_date - loan.borrowed_at, timedelta(days=7))

    def test_an_explicit_due_date_still_wins(self):
        librarian, member, copy = self.librarian_member_copy(self.strict)
        due = timezone.now() + timedelta(days=30)
        response = _call(BorrowCheckoutView, "post", librarian,
                         {"book_copy": str(copy.pk), "member": str(member.pk), "due_date": due.isoformat()})
        self.assertEqual(response.status_code, 201, response.data)
        loan = BorrowTransaction.objects.get(pk=response.data["id"])
        self.assertAlmostEqual(loan.due_date.timestamp(), due.timestamp(), delta=1)

    def test_return_charges_the_librarys_rate(self):
        for library, expected in ((self.strict, Decimal("3.00")), (self.default, Decimal("1.50"))):
            loan = self.late_loan(library, days_late=3)
            response = _call(BorrowReturnView, "post", make_librarian(library), {}, pk=loan.pk)
            self.assertEqual(response.status_code, 200, response.data)
            loan.refresh_from_db()
            self.assertEqual(loan.fine_amount, expected)

    def test_batch_return_charges_the_librarys_rate(self):
        from apps.borrow_transactions.views import BorrowBatchReturnView
        member = make_member(self.strict)
        loans = [_late_loan(self.strict, self.book, member, days_late=2) for _ in range(2)]
        response = _call(BorrowBatchReturnView, "post", make_librarian(self.strict),
                         {"transactions": [{"id": str(l.pk)} for l in loans]})
        self.assertEqual(response.status_code, 200, response.data)
        for loan in loans:
            loan.refresh_from_db()
            self.assertEqual(loan.fine_amount, Decimal("2.00"))

    def test_unwaiving_recalculates_with_the_librarys_rate(self):
        loan = self.late_loan(self.strict, days_late=4)
        librarian = make_librarian(self.strict)
        _call(BorrowTransactionUpdateView, "patch", librarian, {"fine_waived": True}, pk=loan.pk)
        _call(BorrowTransactionUpdateView, "patch", librarian, {"fine_waived": False}, pk=loan.pk)
        loan.refresh_from_db()
        self.assertEqual(loan.fine_amount, Decimal("4.00"))

    def test_nightly_refresh_uses_each_librarys_rate_and_matches_calculate_fine(self):
        from apps.borrow_transactions.fines import refresh_overdue_fines
        strict_loan = self.late_loan(self.strict, days_late=4)
        default_loan = self.late_loan(self.default, days_late=4)
        self.assertEqual(refresh_overdue_fines(), 2)
        for loan, expected in ((strict_loan, Decimal("4.00")), (default_loan, Decimal("2.00"))):
            loan.refresh_from_db()
            self.assertEqual(loan.fine_amount, expected)
            # The SQL arithmetic and the Python arithmetic must agree.
            self.assertEqual(BorrowTransaction.objects.get(pk=loan.pk).calculate_fine(), expected)
        self.assertEqual(refresh_overdue_fines(), 0)       # second run: nothing to change

    def test_batch_return_queries_do_not_grow_with_the_batch(self):
        from apps.borrow_transactions.views import BorrowBatchReturnView

        def queries_for(n):
            member = make_member(self.strict)
            loans = [_late_loan(self.strict, self.book, member, days_late=1) for _ in range(n)]
            with CaptureQueriesContext(connection) as ctx:
                _call(BorrowBatchReturnView, "post", make_librarian(self.strict),
                      {"transactions": [{"id": str(l.pk)} for l in loans]})
            return sum(1 for q in _sql(ctx) if 'FROM "library"' in q)

        # Reading the library's fine rate must not cost one query per loan.
        self.assertEqual(queries_for(2), queries_for(5))
