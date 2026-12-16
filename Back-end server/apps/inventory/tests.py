"""
Tests for the inventory counts.

Plain TestCase only: each test runs inside a transaction that is rolled
back at the end, so nothing written here survives, even though the test
database is the real one (KEEPDB). Never use TransactionTestCase here.
"""
import uuid

from django.db import connection
from django.test import TestCase

from apps.book_copies.models import BookCopy
from apps.borrow_transactions.tests import make_book, make_copy, make_library
from apps.inventory.models import Inventory
from apps.inventory.services import sync_inventory, sync_inventory_batch


class UniqueRuleTests(TestCase):
    def test_database_has_one_row_per_library_and_book(self):
        """
        Fails until sql/inventory_unique.sql has been run: without that
        unique index, adding or importing copies can't update the counts
        quickly, and duplicate rows can appear.
        """
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT 1
                FROM pg_index i
                JOIN pg_class t ON t.oid = i.indrelid
                WHERE t.relname = 'inventory' AND i.indisunique AND i.indisvalid
                  AND (SELECT array_agg(a.attname::text ORDER BY a.attname)
                       FROM pg_attribute a
                       WHERE a.attrelid = t.oid AND a.attnum = ANY(i.indkey))
                      = ARRAY['book_id', 'library_id']
            """)
            self.assertIsNotNone(
                cursor.fetchone(),
                "inventory has no unique index on (library_id, book_id): run sql/inventory_unique.sql",
            )


class CountTests(TestCase):
    def setUp(self):
        self.library = make_library()
        self.book = make_book()

    def copies(self, *statuses):
        for status in statuses:
            make_copy(self.library, self.book, status=status)

    def row(self):
        inventory = Inventory.objects.get(library=self.library, book=self.book)
        return (inventory.total_copies, inventory.available_copies,
                inventory.borrowed_copies, inventory.reserved_copies)

    def test_single_sync_counts_every_status(self):
        self.copies(BookCopy.STATUS_AVAILABLE, BookCopy.STATUS_AVAILABLE,
                    BookCopy.STATUS_BORROWED, BookCopy.STATUS_RESERVED)
        sync_inventory(self.library.pk, self.book.pk)
        self.assertEqual(self.row(), (4, 2, 1, 1))

    def test_batched_sync_creates_then_updates_the_row(self):
        # Before the unique index existed on the real database, this
        # batched upsert was refused and the row was never written.
        self.copies(BookCopy.STATUS_AVAILABLE)
        sync_inventory_batch([(self.library.pk, self.book.pk)])
        self.assertEqual(self.row(), (1, 1, 0, 0))
        self.copies(BookCopy.STATUS_BORROWED)
        sync_inventory_batch([(self.library.pk, self.book.pk)])
        self.assertEqual(self.row(), (2, 1, 1, 0))
        self.assertEqual(Inventory.objects.filter(library=self.library, book=self.book).count(), 1)

    def test_sync_after_the_last_copy_is_gone_gives_zeros(self):
        self.copies(BookCopy.STATUS_AVAILABLE)
        sync_inventory(self.library.pk, self.book.pk)
        BookCopy.objects.filter(library=self.library, book=self.book).delete()
        sync_inventory(self.library.pk, self.book.pk)
        self.assertEqual(self.row(), (0, 0, 0, 0))


# ---------------------------------------------------------------------------
# Issue 3: the nightly repair job
# ---------------------------------------------------------------------------
from unittest import mock

from apps.inventory import services
from apps.inventory.services import reconcile_all_inventory


class ReconcileTests(TestCase):
    def setUp(self):
        self.library = make_library()
        self.books = [make_book() for _ in range(3)]
        for book in self.books:
            make_copy(self.library, book, status=BookCopy.STATUS_AVAILABLE)

    def counts(self, book):
        return Inventory.objects.filter(library=self.library, book=book).values_list(
            "total_copies", "available_copies").first()

    def test_creates_missing_rows_and_fixes_wrong_ones(self):
        Inventory.objects.create(library=self.library, book=self.books[0], total_copies=9, available_copies=9)
        recounted, failed = reconcile_all_inventory()
        self.assertEqual(failed, 0)
        self.assertGreaterEqual(recounted, 3)
        for book in self.books:
            self.assertEqual(self.counts(book), (1, 1))

    def test_row_whose_copies_are_gone_goes_back_to_zero(self):
        orphan = make_book()
        Inventory.objects.create(library=self.library, book=orphan, total_copies=4, available_copies=4)
        reconcile_all_inventory()
        self.assertEqual(self.counts(orphan), (0, 0))

    def test_one_failing_chunk_does_not_stop_the_rest(self):
        real_chunk = services._sync_inventory_chunk
        calls = []

        def first_chunk_fails(chunk, *args):
            calls.append(len(chunk))
            if len(calls) == 1:
                raise RuntimeError("database hiccup")
            return real_chunk(chunk, *args)

        with mock.patch.object(services, "RECONCILE_CHUNK_SIZE", 1), \
                mock.patch.object(services, "_sync_inventory_chunk", side_effect=first_chunk_fails), \
                self.assertLogs("apps.inventory.services", level="ERROR"):
            recounted, failed = reconcile_all_inventory()
        self.assertEqual(failed, 1)
        self.assertEqual(len(calls), recounted + failed)


# ---------------------------------------------------------------------------
# Issue 4: the list shows what each row is, with filters, sorted by title
# ---------------------------------------------------------------------------
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.books.models import Book
from apps.borrow_transactions.tests import make_admin, make_librarian
from apps.inventory.views import InventoryListView


def list_inventory(user, query=""):
    request = APIRequestFactory().get("/" + query)
    force_authenticate(request, user=user)
    return InventoryListView.as_view()(request)


class InventoryListTests(TestCase):
    def setUp(self):
        self.library = make_library()
        self.other_library = make_library()
        self.admin = make_admin(self.library)
        self.librarian = make_librarian(self.library)
        tag = uuid.uuid4().hex[:8]
        self.tag = tag
        self.zebra = Book.objects.create(title=f"Zebra {tag}", authors="Ann Author")
        self.apple = Book.objects.create(title=f"Apple {tag}", authors="Bob Writer")
        for library in (self.library, self.other_library):
            for book in (self.zebra, self.apple):
                make_copy(library, book, status=BookCopy.STATUS_AVAILABLE)
                sync_inventory(library.pk, book.pk)

    def rows(self, user, query):
        response = list_inventory(user, query)
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        return response.data["results"]

    def test_rows_say_which_book_and_library(self):
        row = self.rows(self.librarian, f"?search={self.tag}")[0]
        self.assertEqual(row["book_title"], f"Apple {self.tag}")
        self.assertEqual(row["book_authors"], "Bob Writer")
        self.assertEqual(row["library_name"], self.library.name)
        self.assertEqual(row["library_code"], self.library.library_code)

    def test_sorted_by_title(self):
        titles = [r["book_title"] for r in self.rows(self.librarian, f"?search={self.tag}")]
        self.assertEqual(titles, [f"Apple {self.tag}", f"Zebra {self.tag}"])

    def test_librarian_sees_only_their_library(self):
        rows = self.rows(self.librarian, f"?search={self.tag}&library_id={self.other_library.pk}")
        self.assertEqual({r["library_id"] for r in rows}, {self.library.pk})

    def test_admin_sees_all_or_one_library(self):
        self.assertEqual(len(self.rows(self.admin, f"?search={self.tag}")), 4)
        rows = self.rows(self.admin, f"?search={self.tag}&library_id={self.other_library.pk}")
        self.assertEqual({r["library_id"] for r in rows}, {self.other_library.pk})

    def test_filter_by_book_and_search_by_author(self):
        rows = self.rows(self.librarian, f"?book_id={self.zebra.pk}")
        self.assertEqual([r["book_id"] for r in rows], [self.zebra.pk])
        rows = self.rows(self.librarian, f"?search={self.tag}%20ann")
        self.assertEqual([r["book_title"] for r in rows], [f"Zebra {self.tag}"])

    def test_bad_id_is_400(self):
        self.assertEqual(list_inventory(self.admin, "?book_id=nope").status_code, 400)

    def test_query_count_does_not_grow_with_rows(self):
        with self.assertNumQueries(2):  # count + one page (books and libraries joined)
            list_inventory(self.librarian)
