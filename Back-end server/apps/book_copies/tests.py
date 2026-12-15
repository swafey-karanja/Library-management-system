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


class AutoBarcodeTests(_Base):
    """
    POST /api/book-copies/add/ WITHOUT a barcode: the view builds one as
    <ISBN or title slug>-<library code>-<number> (see barcode.py).

    WHY THESE TESTS EXIST: every older create test sent a barcode by
    hand, so the "build a barcode" branch never ran in a test. That hid
    a crash: the view read `library.code`, but the Library field is
    `library_code`, so every create without a barcode (including any
    `quantity` > 1) answered 500.
    """

    def create(self, **spec):
        body = {"library": str(self.library.pk), "book": str(self.book.pk), **spec}
        return _call(BookCopyCreateView, "post", self.librarian, body)

    def barcodes(self):
        return sorted(
            BookCopy.objects.filter(library=self.library, book=self.book)
            .values_list("barcode", flat=True)
        )

    def test_one_copy_without_a_barcode_gets_number_0001(self):
        self.book.isbn_13 = "9780132350884"
        self.book.save(update_fields=["isbn_13"])

        response = self.create()

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.barcodes(), [f"9780132350884-{self.library.library_code}-0001"])

    def test_quantity_gives_consecutive_numbers(self):
        self.book.isbn_13 = "9780132350884"
        self.book.save(update_fields=["isbn_13"])

        response = self.create(quantity=3)

        self.assertEqual(response.status_code, 201, response.data)
        prefix = f"9780132350884-{self.library.library_code}"
        self.assertEqual(self.barcodes(), [f"{prefix}-0001", f"{prefix}-0002", f"{prefix}-0003"])

    def test_numbering_continues_after_the_highest_existing_copy(self):
        self.book.isbn_13 = "9780132350884"
        self.book.save(update_fields=["isbn_13"])
        prefix = f"9780132350884-{self.library.library_code}"
        make_copy(self.library, self.book, barcode=f"{prefix}-0007")

        response = self.create(quantity=2)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.barcodes(), [f"{prefix}-0007", f"{prefix}-0008", f"{prefix}-0009"])

    def test_a_book_without_isbn_uses_its_title(self):
        # make_book() gives no ISBN, so the prefix starts with the first
        # 8 letters/digits of the title, upper-cased ("TESTBOOK").
        response = self.create()

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.barcodes(), [f"TESTBOOK-{self.library.library_code}-0001"])


class InventorySyncFailureTests(_Base):
    """
    Issue 1: every view here updates the inventory counts AFTER its own
    transaction has committed. If that update fails, the copies ARE
    saved, so the client must get a normal answer, not a 500 (which
    would make them retry and create the copies a second time). The
    failure is logged and the nightly reconcile job repairs the counts.
    """

    def broken_sync(self):
        # Break BOTH recount paths: the one-by-one one (single update) and
        # the batched one (create, bulk update, import).
        from contextlib import ExitStack
        from unittest import mock
        stack = ExitStack()
        for target in ("apps.inventory.services.sync_inventory",
                       "apps.inventory.services._sync_inventory_chunk"):
            stack.enter_context(mock.patch(target, side_effect=RuntimeError("database hiccup")))
        return stack

    def test_create_still_answers_201_and_keeps_the_copies(self):
        body = {"library": str(self.library.pk), "book": str(self.book.pk), "quantity": 2}
        with self.broken_sync(), self.assertLogs("apps.inventory.services", "ERROR"):
            response = _call(BookCopyCreateView, "post", self.librarian, body)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(BookCopy.objects.filter(library=self.library, book=self.book).count(), 2)

    def test_single_update_still_answers_200(self):
        copy = self.copy_in(AVAILABLE)
        with self.broken_sync(), self.assertLogs("apps.inventory.services", "ERROR"):
            response = _call(BookCopyUpdateView, "patch", self.librarian, {"status": DAMAGED}, pk=copy.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.status_of(copy), DAMAGED)

    def test_bulk_update_still_answers_200(self):
        copy = self.copy_in(AVAILABLE)
        with self.broken_sync(), self.assertLogs("apps.inventory.services", "ERROR"):
            response = _call(BookCopyBulkUpdateView, "patch", self.librarian,
                             [{"id": str(copy.pk), "status": DAMAGED}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.status_of(copy), DAMAGED)

    def test_import_still_answers_200(self):
        barcode = "IMP-" + _uid()[:10]
        upload = SimpleUploadedFile(
            "copies.csv",
            f"library,book,barcode\n{self.library.pk},{self.book.pk},{barcode}".encode(),
            content_type="text/csv",
        )
        request = APIRequestFactory().post("/unused/", {"file": upload}, format="multipart")
        force_authenticate(request, user=self.librarian)
        with self.broken_sync(), self.assertLogs("apps.inventory.services", "ERROR"):
            response = BookCopyImportView.as_view()(request)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(BookCopy.objects.filter(barcode=barcode).exists())


class ExportSerializerReuseTests(_Base):
    """
    Issue 2: the export must set up its serializer ONCE, not once per
    row. Setting one up (working out its fields from the model) is the
    expensive part; per row it was 15x slower. get_fields() runs exactly
    once per serializer set-up, so counting its calls counts set-ups.
    """

    def export(self, **params):
        from apps.book_copies.views import BookCopyExportView
        request = APIRequestFactory().get("/unused/", params)
        force_authenticate(request, user=self.librarian)
        response = BookCopyExportView.as_view()(request)
        return b"".join(p if isinstance(p, bytes) else p.encode() for p in response.streaming_content)

    def count_setups(self, **params):
        from unittest import mock
        from apps.book_copies.serializers import BookCopySerializer
        original = BookCopySerializer.get_fields
        calls = []

        def counting(serializer):
            calls.append(1)
            return original(serializer)

        with mock.patch.object(BookCopySerializer, "get_fields", counting):
            self.export(**params)
        return len(calls)

    def test_serializer_is_set_up_once_for_any_number_of_rows(self):
        for _ in range(5):
            self.copy_in(AVAILABLE)
        self.assertEqual(self.count_setups(format="csv"), 1)
        self.assertEqual(self.count_setups(format="json"), 1)

    def test_json_rows_match_the_normal_serializer_output(self):
        import json
        from apps.book_copies.serializers import BookCopySerializer
        copy = self.copy_in(AVAILABLE)
        exported = json.loads(self.export(format="json"))
        expected = json.loads(json.dumps(BookCopySerializer(copy).data, default=str))
        self.assertEqual(exported, [expected])


class BulkUpdateQueryCountTests(_Base):
    """
    Issue 3: the bulk-update response shows library_name and book_title.
    They must come in the locking query (select_related), not one query
    per copy, so the number of queries does not grow with the batch.
    """

    def queries_for(self, n):
        copies = [self.copy_in(AVAILABLE) for _ in range(n)]
        body = [{"id": str(c.pk), "shelf_location": "Z-1"} for c in copies]
        with CaptureQueriesContext(connection) as ctx:
            response = _call(BookCopyBulkUpdateView, "patch", self.librarian, body)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({row["book_title"] for row in response.data}, {self.book.title})
        return len(ctx.captured_queries)

    def test_query_count_does_not_grow_with_the_batch(self):
        self.assertEqual(self.queries_for(2), self.queries_for(10))


class ImportIdentityMismatchTests(_Base):
    """
    Issue 4: a CSV row whose barcode matches an existing copy, but whose
    `library` or `book` cell names something else. A copy's library and
    book are permanent, so the row can't mean "move it". It is almost
    certainly a mistake in the file (a wrong barcode or a wrong id), so
    it is reported for that row instead of being silently ignored and
    counted as "updated".
    """

    def import_rows(self, rows):
        lines = ["library,book,barcode,shelf_location"] + [
            f"{library_id},{book_id},{barcode},{shelf}" for library_id, book_id, barcode, shelf in rows
        ]
        upload = SimpleUploadedFile("copies.csv", "\n".join(lines).encode(), content_type="text/csv")
        request = APIRequestFactory().post("/unused/", {"file": upload}, format="multipart")
        force_authenticate(request, user=self.librarian)
        return BookCopyImportView.as_view()(request)

    def shelf_of(self, copy):
        copy.refresh_from_db()
        return copy.shelf_location

    def test_a_row_naming_another_book_is_an_error(self):
        copy = self.copy_in(AVAILABLE)
        other_book = make_book()
        response = self.import_rows([(self.library.pk, other_book.pk, copy.barcode, "X-1")])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["updated"], 0)
        self.assertEqual(response.data["error_count"], 1)
        self.assertIn("book", response.data["errors"][0]["errors"])
        self.assertNotEqual(self.shelf_of(copy), "X-1")          # nothing written

    def test_a_row_naming_another_library_is_an_error(self):
        # Admin, so the barcode lookup is not scoped and the copy IS found.
        from apps.borrow_transactions.tests import make_admin
        self.librarian = make_admin(self.library)
        copy = self.copy_in(AVAILABLE)
        other_library = make_library()
        response = self.import_rows([(other_library.pk, self.book.pk, copy.barcode, "X-2")])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["updated"], 0)
        self.assertIn("library", response.data["errors"][0]["errors"])
        self.assertNotEqual(self.shelf_of(copy), "X-2")

    def test_a_matching_row_still_updates(self):
        copy = self.copy_in(AVAILABLE)
        response = self.import_rows([(self.library.pk, self.book.pk, copy.barcode, "X-3")])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data["updated"], response.data["error_count"]), (1, 0))
        self.assertEqual(self.shelf_of(copy), "X-3")

    def test_one_bad_row_does_not_stop_the_good_ones(self):
        good, bad = self.copy_in(AVAILABLE), self.copy_in(AVAILABLE)
        response = self.import_rows([
            (self.library.pk, self.book.pk, good.barcode, "X-4"),
            (self.library.pk, make_book().pk, bad.barcode, "X-5"),
        ])
        self.assertEqual((response.data["updated"], response.data["error_count"]), (1, 1))
        self.assertEqual(response.data["errors"][0]["barcode"], bad.barcode)
        self.assertEqual(self.shelf_of(good), "X-4")


class ListOrderTiebreakerTests(_Base):
    """
    Issue 5: pages must never repeat or skip a copy. Sorting only by a
    date leaves copies with the SAME date in no fixed order, and
    Postgres may return them differently for page 1 and page 2. Every
    sort therefore ends with the copy's id as a tiebreaker.
    """

    def order_by_clause(self, view_class, **params):
        request = APIRequestFactory().get("/unused/", params)
        force_authenticate(request, user=self.librarian)
        with CaptureQueriesContext(connection) as ctx:
            response = view_class.as_view()(request)
            if getattr(response, "streaming", False):
                b"".join(p if isinstance(p, bytes) else p.encode() for p in response.streaming_content)
        selects = [q for q in _sql(ctx) if 'FROM "book_copies"' in q and "ORDER BY" in q]
        self.assertTrue(selects, "no ordered SELECT captured")
        return selects[-1].split("ORDER BY", 1)[1]

    def test_default_list_order_ends_with_id(self):
        from apps.book_copies.views import BookCopyListView
        self.copy_in(AVAILABLE)
        clause = self.order_by_clause(BookCopyListView)
        self.assertIn('"book_copies"."created_at" DESC, "book_copies"."id" DESC', clause)

    def test_chosen_order_also_ends_with_id(self):
        from apps.book_copies.views import BookCopyListView
        self.copy_in(AVAILABLE)
        clause = self.order_by_clause(BookCopyListView, ordering="acquired_at")
        self.assertIn('"book_copies"."acquired_at" ASC, "book_copies"."id" ASC', clause)

    def test_export_uses_the_same_order(self):
        from apps.book_copies.views import BookCopyExportView
        self.copy_in(AVAILABLE)
        clause = self.order_by_clause(BookCopyExportView, format="csv")
        self.assertIn('"book_copies"."created_at" DESC, "book_copies"."id" DESC', clause)

    def test_copies_with_the_same_date_appear_exactly_once_across_pages(self):
        from apps.book_copies.views import BookCopyListView
        copies = [self.copy_in(AVAILABLE) for _ in range(5)]
        BookCopy.objects.filter(pk__in=[c.pk for c in copies]).update(created_at="2026-01-01T00:00:00Z")
        seen = []
        for page in (1, 2, 3):
            request = APIRequestFactory().get("/unused/", {"page": page, "page_size": 2})
            force_authenticate(request, user=self.librarian)
            seen += [row["id"] for row in BookCopyListView.as_view()(request).data["results"]]
        self.assertEqual(sorted(seen), sorted(str(c.pk) for c in copies))


class CreateManyBooksQueryCountTests(_Base):
    """
    Issue 7: adding copies of many different books must not cost extra
    queries per book. Libraries and books are checked with one query
    each, the next barcode numbers come from one query, and the
    inventory is recounted with one batched statement.
    """

    def create(self, body):
        return _call(BookCopyCreateView, "post", self.librarian, body)

    def queries_for(self, n_books):
        books = [make_book() for _ in range(n_books)]
        body = [{"library": str(self.library.pk), "book": str(b.pk), "quantity": 2} for b in books]
        with CaptureQueriesContext(connection) as ctx:
            response = self.create(body)
        self.assertEqual(response.status_code, 201, response.data)
        return len(ctx.captured_queries)

    def test_query_count_does_not_grow_with_the_number_of_books(self):
        self.assertEqual(self.queries_for(2), self.queries_for(12))

    def test_inventory_counts_are_correct_for_every_book(self):
        books = [make_book() for _ in range(3)]
        make_copy(self.library, books[0], status=BORROWED)        # one already out on loan
        body = [{"library": str(self.library.pk), "book": str(b.pk), "quantity": q}
                for b, q in zip(books, (2, 3, 1))]
        self.assertEqual(self.create(body).status_code, 201)
        got = {
            inv.book_id: (inv.total_copies, inv.available_copies, inv.borrowed_copies)
            for inv in Inventory.objects.filter(library=self.library)
        }
        self.assertEqual(got, {books[0].pk: (3, 2, 1), books[1].pk: (3, 3, 0), books[2].pk: (1, 1, 0)})

    def test_unknown_library_or_book_is_still_a_400_for_that_item(self):
        import uuid
        missing = str(uuid.uuid4())
        response = self.create([
            {"library": str(self.library.pk), "book": str(self.book.pk)},
            {"library": str(self.library.pk), "book": missing},
            {"library": missing, "book": str(self.book.pk)},
        ])
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data[0], {})
        self.assertEqual(response.data[1], {"book": [f'Invalid pk "{missing}" - object does not exist.']})
        self.assertEqual(response.data[2], {"library": [f'Invalid pk "{missing}" - object does not exist.']})
        self.assertFalse(BookCopy.objects.filter(library=self.library).exists())

    def test_numbering_is_still_per_book_when_many_books_are_added(self):
        a, b = make_book(), make_book()
        a.isbn_13, b.isbn_13 = "9780000000017", "9780000000024"
        a.save(update_fields=["isbn_13"]); b.save(update_fields=["isbn_13"])
        code = self.library.library_code
        make_copy(self.library, a, barcode=f"9780000000017-{code}-0004")
        self.create([{"library": str(self.library.pk), "book": str(a.pk), "quantity": 2},
                     {"library": str(self.library.pk), "book": str(b.pk), "quantity": 1}])
        self.assertEqual(
            sorted(BookCopy.objects.filter(library=self.library).values_list("barcode", flat=True)),
            [f"9780000000017-{code}-0004", f"9780000000017-{code}-0005",
             f"9780000000017-{code}-0006", f"9780000000024-{code}-0001"],
        )


class InventoryBatchSyncTests(_Base):
    """Issue 7: the batched recount gives the same numbers as the one-by-one one."""

    def test_repairs_wrong_counts_and_creates_missing_rows(self):
        from apps.inventory.services import sync_inventory_batch
        other = make_book()
        for s in (AVAILABLE, AVAILABLE, BORROWED, RESERVED):
            make_copy(self.library, self.book, status=s)
        make_copy(self.library, other, status=AVAILABLE)
        Inventory.objects.update_or_create(
            library=self.library, book=self.book,
            defaults=dict(total_copies=99, available_copies=99, borrowed_copies=0, reserved_copies=0),
        )
        Inventory.objects.filter(library=self.library, book=other).delete()

        with CaptureQueriesContext(connection) as ctx:
            sync_inventory_batch({(self.library.pk, self.book.pk), (self.library.pk, other.pk)})

        self.assertLessEqual(len(ctx.captured_queries), 5)
        got = {
            inv.book_id: (inv.total_copies, inv.available_copies, inv.borrowed_copies, inv.reserved_copies)
            for inv in Inventory.objects.filter(library=self.library)
        }
        self.assertEqual(got, {self.book.pk: (4, 2, 1, 1), other.pk: (1, 1, 0, 0)})

    def test_a_failure_is_logged_not_raised(self):
        from unittest import mock
        from apps.inventory.services import sync_inventory_batch
        with mock.patch("apps.inventory.services.Inventory.objects.bulk_create",
                        side_effect=RuntimeError("database hiccup")), \
                self.assertLogs("apps.inventory.services", "ERROR"):
            sync_inventory_batch({(self.library.pk, self.book.pk)})


class DetailLookupTests(_Base):
    """
    Issue 8: GET /api/book-copies/<identifier>/ takes an id OR a barcode.
    A barcode that happens to look like an id (UUID-shaped) must still
    be found by barcode.
    """

    def get(self, identifier, user=None):
        from apps.book_copies.views import BookCopyDetailView
        request = APIRequestFactory().get("/unused/")
        force_authenticate(request, user=user or self.librarian)
        return BookCopyDetailView.as_view()(request, identifier=identifier)

    def test_uuid_shaped_barcode_is_found(self):
        import uuid
        barcode = str(uuid.uuid4())
        copy = make_copy(self.library, self.book, barcode=barcode)
        response = self.get(barcode)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], str(copy.pk))

    def test_lookup_by_id_and_by_normal_barcode_still_work(self):
        copy = make_copy(self.library, self.book, barcode="LIB-" + _uid()[:10])
        self.assertEqual(self.get(str(copy.pk)).data["id"], str(copy.pk))
        self.assertEqual(self.get(copy.barcode).data["id"], str(copy.pk))

    def test_another_librarys_copy_is_still_404(self):
        import uuid
        other_library = make_library()
        barcode = str(uuid.uuid4())
        make_copy(other_library, self.book, barcode=barcode)
        self.assertEqual(self.get(barcode).status_code, 404)


class StatisticsQueryTests(_Base):
    """Issue 9: same numbers as before, in 2 queries instead of 6."""

    def stats(self):
        from apps.book_copies.views import BookCopyStatisticsView
        request = APIRequestFactory().get("/unused/")
        force_authenticate(request, user=self.librarian)
        return BookCopyStatisticsView.as_view()(request)

    def test_numbers_and_query_count(self):
        from datetime import timedelta
        from django.utils import timezone
        a = self.copy_in(AVAILABLE)
        self.copy_in(BORROWED)
        c = self.copy_in(LOST)
        BookCopy.objects.filter(pk=a.pk).update(shelf_location="A-1", acquired_at=timezone.now() - timedelta(days=90))
        BookCopy.objects.filter(pk=c.pk).update(shelf_location="", condition=BookCopy.CONDITION_POOR)
        make_copy(make_library(), self.book, status=AVAILABLE)    # another library: not counted

        with CaptureQueriesContext(connection) as ctx:
            data = self.stats().data
        self.assertEqual(len(ctx.captured_queries), 2)
        self.assertEqual(data["total_copies"], 3)
        self.assertEqual(data["by_status"], {
            "available": 1, "checked_out": 1, "reserved": 0, "lost": 1, "damaged": 0, "unavailable": 0,
        })
        self.assertEqual(data["by_condition"], {"new": 2, "good": 0, "fair": 0, "poor": 1, "damaged": 0})
        self.assertEqual(data["by_library"], [
            {"library_id": self.library.pk, "library_name": self.library.name, "count": 3},
        ])
        self.assertEqual(data["copies_acquired_last_30_days"], 2)
        self.assertEqual(data["copies_missing_shelf_location"], 2)


class SearchFieldsTests(_Base):
    """
    ?search= matches barcode, book title and shelf location, but NOT the
    library name (a librarian's copies all share one library, so it
    matched everything or nothing; admins use ?library=<id>).
    """

    def search(self, term):
        from apps.book_copies.views import BookCopyListView
        request = APIRequestFactory().get("/unused/", {"search": term})
        force_authenticate(request, user=self.librarian)
        return {row["id"] for row in BookCopyListView.as_view()(request).data["results"]}

    def test_library_name_is_not_searched(self):
        self.copy_in(AVAILABLE)
        self.assertEqual(self.search(self.library.name), set())

    def test_title_barcode_and_shelf_still_are(self):
        copy = make_copy(self.library, self.book, barcode="SRCH-" + _uid()[:8])
        BookCopy.objects.filter(pk=copy.pk).update(shelf_location="Annex-Q7")
        for term in (self.book.title, copy.barcode, "annex-q7"):
            with self.subTest(term=term):
                self.assertEqual(self.search(term), {str(copy.pk)})
