"""
book_copies/tests.py

R3 — which copy statuses staff may set BY HAND.

Decision (2026-12-14): a wrong copy status is fixed through its LOAN (the
loan correction endpoint, which keeps loan and copy in step), never by
editing the copy. So the copy endpoints may only move a copy between the
"shelf" statuses: available, damaged, lost, unavailable. 'checked_out' and
'reserved' are set only by the checkout and reservation flows, and a copy
in one of those two states can't be moved out of it by hand. The rules live
in book_copies/services.py (manual_status_error / initial_status_error).

The factory helpers are reused from apps.borrow_transactions.tests so there
is one definition of them. Rollback-safe TestCases only (no
TransactionTestCase: your test settings point at the real database).
"""
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.book_copies.models import BookCopy
from apps.book_copies.views import (
    BookCopyBulkUpdateView, BookCopyCreateView, BookCopyImportView, BookCopyUpdateView,
)
from apps.borrow_transactions.tests import (
    _call, _sql, _uid, make_book, make_copy, make_librarian, make_library,
)
from apps.inventory.models import Inventory

AVAILABLE = BookCopy.STATUS_AVAILABLE
BORROWED = BookCopy.STATUS_BORROWED        # 'checked_out'
RESERVED = BookCopy.STATUS_RESERVED
DAMAGED = BookCopy.STATUS_DAMAGED
LOST = BookCopy.STATUS_LOST
UNAVAILABLE = BookCopy.STATUS_UNAVAILABLE


class _Base(TestCase):
    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.book = make_book()

    def copy_in(self, copy_status):
        return make_copy(self.library, self.book, status=copy_status)

    def status_of(self, copy):
        copy.refresh_from_db()
        return copy.status


class SingleUpdateStatusRulesTests(_Base):
    """PATCH /api/book-copies/<pk>/update/"""

    def patch(self, copy, body):
        return _call(BookCopyUpdateView, "patch", self.librarian, body, pk=copy.pk)

    def test_allowed_manual_changes(self):
        for old, new in [(AVAILABLE, DAMAGED), (DAMAGED, AVAILABLE), (AVAILABLE, LOST),
                         (LOST, AVAILABLE), (AVAILABLE, UNAVAILABLE), (DAMAGED, LOST)]:
            with self.subTest(old=old, new=new):
                copy = self.copy_in(old)
                response = self.patch(copy, {"status": new})
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(self.status_of(copy), new)

    def test_cannot_set_checked_out_or_reserved_by_hand(self):
        for new in (BORROWED, RESERVED):
            with self.subTest(new=new):
                copy = self.copy_in(AVAILABLE)
                response = self.patch(copy, {"status": new})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(self.status_of(copy), AVAILABLE)

    def test_cannot_move_a_copy_out_of_checked_out_or_reserved_by_hand(self):
        for old in (BORROWED, RESERVED):
            for new in (AVAILABLE, DAMAGED, LOST):
                with self.subTest(old=old, new=new):
                    copy = self.copy_in(old)
                    response = self.patch(copy, {"status": new})
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(self.status_of(copy), old)

    def test_resending_the_current_status_is_fine(self):
        # e.g. a form that always sends every field back.
        copy = self.copy_in(BORROWED)
        response = self.patch(copy, {"status": BORROWED, "shelf_location": "C-3"})
        self.assertEqual(response.status_code, 200, response.data)
        copy.refresh_from_db()
        self.assertEqual((copy.status, copy.shelf_location), (BORROWED, "C-3"))

    def test_other_fields_of_a_checked_out_copy_can_still_be_edited(self):
        copy = self.copy_in(BORROWED)
        self.assertEqual(self.patch(copy, {"shelf_location": "D-1"}).status_code, 200)

    def test_an_allowed_change_still_syncs_inventory(self):
        copy = self.copy_in(AVAILABLE)
        self.patch(copy, {"status": DAMAGED})
        inv = Inventory.objects.get(library=self.library, book=self.book)
        self.assertEqual(inv.available_copies, 0)


class BulkUpdateStatusRulesTests(_Base):
    """PATCH /api/book-copies/bulk-update/"""

    def bulk(self, items):
        return _call(BookCopyBulkUpdateView, "patch", self.librarian, items)

    def test_one_forbidden_item_refuses_the_whole_batch(self):
        fine = self.copy_in(AVAILABLE)
        out_on_loan = self.copy_in(BORROWED)
        response = self.bulk([
            {"id": str(fine.pk), "status": DAMAGED},
            {"id": str(out_on_loan.pk), "status": AVAILABLE},
        ])
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual([e["id"] for e in response.data["errors"]], [str(out_on_loan.pk)])
        self.assertEqual(self.status_of(fine), AVAILABLE)          # nothing written
        self.assertEqual(self.status_of(out_on_loan), BORROWED)

    def test_allowed_batch_works_and_syncs_inventory(self):
        a, b = self.copy_in(AVAILABLE), self.copy_in(DAMAGED)
        response = self.bulk([{"id": str(a.pk), "status": LOST}, {"id": str(b.pk), "status": AVAILABLE}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((self.status_of(a), self.status_of(b)), (LOST, AVAILABLE))
        inv = Inventory.objects.get(library=self.library, book=self.book)
        self.assertEqual(inv.available_copies, 1)

    def test_rows_are_locked_before_the_status_is_checked(self):
        copy = self.copy_in(AVAILABLE)
        with CaptureQueriesContext(connection) as ctx:
            self.bulk([{"id": str(copy.pk), "status": DAMAGED}])
        self.assertTrue([q for q in _sql(ctx)
                         if 'FROM "book_copies"' in q and 'FOR NO KEY UPDATE OF "book_copies"' in q])

    def test_resending_the_current_status_is_fine(self):
        copy = self.copy_in(RESERVED)
        response = self.bulk([{"id": str(copy.pk), "status": RESERVED, "shelf_location": "E-2"}])
        self.assertEqual(response.status_code, 200, response.data)


class CreateStatusRulesTests(_Base):
    """POST /api/book-copies/add/"""

    def create(self, **spec):
        body = {"library": str(self.library.pk), "book": str(self.book.pk), **spec}
        return _call(BookCopyCreateView, "post", self.librarian, body)

    def test_a_new_copy_cannot_start_checked_out_or_reserved(self):
        for new in (BORROWED, RESERVED):
            with self.subTest(new=new):
                response = self.create(status=new, barcode="NEW-" + _uid()[:10])
                self.assertEqual(response.status_code, 400)
        self.assertFalse(BookCopy.objects.filter(library=self.library).exists())

    def test_a_new_copy_can_start_damaged(self):
        response = self.create(status=DAMAGED, barcode="NEW-" + _uid()[:10])
        self.assertEqual(response.status_code, 201, response.data)


class ImportStatusRulesTests(_Base):
    """POST /api/book-copies/import/ (best effort: bad rows are reported, good rows saved)"""

    def import_csv(self, rows):
        lines = ["library,book,barcode,status"] + [
            f"{self.library.pk},{self.book.pk},{barcode},{copy_status}" for barcode, copy_status in rows
        ]
        upload = SimpleUploadedFile("copies.csv", "\n".join(lines).encode(), content_type="text/csv")
        request = APIRequestFactory().post("/unused/", {"file": upload}, format="multipart")
        force_authenticate(request, user=self.librarian)
        return BookCopyImportView.as_view()(request)

    def test_forbidden_rows_are_reported_and_the_rest_are_saved(self):
        out_on_loan = self.copy_in(BORROWED)
        shelf_copy = self.copy_in(AVAILABLE)
        new_barcode = "IMP-" + _uid()[:10]
        response = self.import_csv([
            (out_on_loan.barcode, AVAILABLE),     # update: forbidden
            (shelf_copy.barcode, DAMAGED),        # update: allowed
            (new_barcode, RESERVED),              # create: forbidden start
        ])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["updated"], 1)
        self.assertEqual(response.data["created"], 0)
        self.assertEqual(sorted(e["barcode"] for e in response.data["errors"]),
                         sorted([out_on_loan.barcode, new_barcode]))
        self.assertEqual(self.status_of(out_on_loan), BORROWED)
        self.assertEqual(self.status_of(shelf_copy), DAMAGED)
        self.assertFalse(BookCopy.objects.filter(barcode=new_barcode).exists())

    def test_reimporting_an_export_unchanged_is_fine(self):
        # An export of a checked-out copy says 'checked_out'; importing that
        # file back must not be refused for repeating the current status.
        out_on_loan = self.copy_in(BORROWED)
        response = self.import_csv([(out_on_loan.barcode, BORROWED)])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["error_count"], 0)
        self.assertEqual(self.status_of(out_on_loan), BORROWED)


class ExportRowCapTests(_Base):
    """R5: the book-copy export shares the borrow export's helpers and row cap."""

    def export(self, **params):
        from apps.book_copies.views import BookCopyExportView
        request = APIRequestFactory().get("/unused/", params)
        force_authenticate(request, user=self.librarian)
        return BookCopyExportView.as_view()(request)

    def test_too_many_rows_is_refused(self):
        from unittest import mock
        from core import exports
        for _ in range(3):
            self.copy_in(AVAILABLE)
        with mock.patch.object(exports, "MAX_EXPORT_ROWS", 2):
            self.assertEqual(self.export(format="csv").status_code, 400)

    def test_csv_still_streams_with_bom_and_guard(self):
        copy = self.copy_in(AVAILABLE)
        BookCopy.objects.filter(pk=copy.pk).update(shelf_location="@SUM(A1)")
        response = self.export(format="csv")
        self.assertEqual(response.status_code, 200)
        text = b"".join(p if isinstance(p, bytes) else p.encode() for p in response.streaming_content).decode()
        self.assertTrue(text.startswith("﻿"))
        self.assertIn("'@SUM(A1)", text)


class CopyIdentityIsPermanentTests(_Base):
    """
    A copy's library, book and barcode can never change once it exists.
    Enforced by the database trigger in sql/book_copy_identity_lock.sql,
    so it also holds for direct SQL, not only for the API.

    NOTE: these tests need that SQL to have been run on the database the
    tests use (your settings point the test database at the real one).
    """

    def assert_refused(self, **change):
        from django.db import DatabaseError, transaction
        copy = self.copy_in(AVAILABLE)
        # atomic() = a savepoint, so the refused UPDATE doesn't break the
        # rest of the test's transaction.
        with self.assertRaises(DatabaseError) as raised, transaction.atomic():
            BookCopy.objects.filter(pk=copy.pk).update(**change)
        self.assertIn("cannot be changed", str(raised.exception))
        return copy

    def test_library_cannot_change(self):
        copy = self.assert_refused(library=make_library())
        copy.refresh_from_db()
        self.assertEqual(copy.library_id, self.library.pk)

    def test_book_cannot_change(self):
        self.assert_refused(book=make_book())

    def test_barcode_cannot_change(self):
        self.assert_refused(barcode="NEW-" + _uid()[:10])

    def test_everything_else_still_changes_freely(self):
        copy = self.copy_in(AVAILABLE)
        BookCopy.objects.filter(pk=copy.pk).update(status=DAMAGED, shelf_location="Z-9")
        copy.refresh_from_db()
        self.assertEqual((copy.status, copy.shelf_location), (DAMAGED, "Z-9"))

    def test_a_full_save_with_the_same_values_is_fine(self):
        # save() without update_fields rewrites every column, including
        # library/book/barcode with their CURRENT values: that must pass.
        copy = self.copy_in(AVAILABLE)
        copy.condition = BookCopy.CONDITION_DAMAGED
        copy.save()
