"""
Tests for the books app.

Plain TestCase only: each test runs inside a transaction that is rolled
back at the end, so nothing written here survives, even though the test
database is the real one (KEEPDB). Never use TransactionTestCase here.
"""
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.http import StreamingHttpResponse
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.books.models import Book
from apps.books.serializers import BookSerializer
from apps.books.views import (
    BookBulkUpdateView, BookCreateView, BookExportView, BookImportView,
    BookListView, BookStatsView, BookUpdateView,
)
from apps.borrow_transactions.tests import (
    _call, _uid, make_admin, make_book, make_librarian, make_library,
)


def _get(view, user, query=""):
    request = APIRequestFactory().get("/unused/" + query)
    force_authenticate(request, user=user)
    return view.as_view()(request)


def _import(user, csv_text):
    data = {"file": SimpleUploadedFile("books.csv", csv_text.encode("utf-8"))}
    request = APIRequestFactory().post("/unused/", data, format="multipart")
    force_authenticate(request, user=user)
    return BookImportView.as_view()(request)


def _body(response):
    return b"".join(response.streaming_content).decode("utf-8-sig")


class BookTestCase(TestCase):
    def setUp(self):
        self.library = make_library()
        self.admin = make_admin(self.library)
        self.librarian = make_librarian(self.library)

    def create(self, **fields):
        body = {"title": f"Book {_uid()}", "authors": "Some Author"}
        body.update(fields)
        return _call(BookCreateView, "post", self.admin, body)


class LibrarianAccessTests(BookTestCase):
    """Issue 1: librarians may look books up (to add copies), nothing else."""

    def test_librarian_can_list_and_search(self):
        make_book()
        self.assertEqual(_get(BookListView, self.librarian).status_code, 200)
        self.assertEqual(_get(BookListView, self.librarian, "?search=test").status_code, 200)

    def test_librarian_cannot_change_or_export_anything(self):
        book = make_book()
        self.assertEqual(
            _call(BookCreateView, "post", self.librarian, {"title": "T", "authors": "A"}).status_code, 403)
        self.assertEqual(
            _call(BookUpdateView, "patch", self.librarian, {"title": "X"}, book_id=book.pk).status_code, 403)
        self.assertEqual(
            _call(BookBulkUpdateView, "patch", self.librarian,
                  {"book_ids": [str(book.pk)], "genre": "X"}).status_code, 403)
        self.assertEqual(_get(BookStatsView, self.librarian).status_code, 403)
        self.assertEqual(_get(BookExportView, self.librarian).status_code, 403)
        self.assertEqual(_import(self.librarian, "title,authors\nT,A\n").status_code, 403)


class IsbnTests(BookTestCase):
    """Issues 2 and 3: ISBNs are cleaned first, then checked; never a 500."""

    def test_hyphenated_isbns_are_accepted_and_stored_as_digits(self):
        response = self.create(isbn_13="978-3-16-148410-0", isbn_10="0-439-42089-x")

        self.assertEqual(response.status_code, 201, response.data)
        book = Book.objects.get(pk=response.data["book_id"])
        self.assertEqual((book.isbn_13, book.isbn_10), ("9783161484100", "043942089X"))

    def test_duplicate_isbn_10_with_lowercase_x_is_a_400(self):
        self.create(isbn_10="043942089X")
        response = self.create(isbn_10="043942089x")

        self.assertEqual(response.status_code, 400)
        self.assertIn("isbn_10", response.data)

    def test_duplicate_isbn_13_written_with_hyphens_is_a_400(self):
        self.create(isbn_13="9783161484100")
        response = self.create(isbn_13="978-3-16-148410-0")

        self.assertEqual(response.status_code, 400)
        self.assertIn("isbn_13", response.data)

    def test_update_to_a_taken_isbn_is_a_400_but_keeping_your_own_is_fine(self):
        self.create(isbn_13="9783161484100")
        other = Book.objects.get(pk=self.create(isbn_13="9780306406157").data["book_id"])

        taken = _call(BookUpdateView, "patch", self.admin, {"isbn_13": "978-3-16-148410-0"}, book_id=other.pk)
        own = _call(BookUpdateView, "patch", self.admin, {"isbn_13": "978-0-306-40615-7", "title": "New"}, book_id=other.pk)

        self.assertEqual(taken.status_code, 400)
        self.assertEqual(own.status_code, 200, own.data)

    def test_race_caught_by_the_database_is_a_400(self):
        # Switch off the app's own duplicate query, as if two requests
        # checked at the same moment: the unique index still refuses.
        self.create(isbn_13="9783161484100")
        with mock.patch.object(BookSerializer, "_check_isbns_are_free", lambda self, attrs: None):
            response = self.create(isbn_13="9783161484100")

        self.assertEqual(response.status_code, 400)
        self.assertIn("isbn_13", response.data)

    def test_blank_isbns_are_stored_as_empty(self):
        first = self.create(isbn_13="", isbn_10="")
        second = self.create(isbn_13="", isbn_10="")

        self.assertEqual(second.status_code, 201, second.data)
        book = Book.objects.get(pk=first.data["book_id"])
        self.assertIsNone(book.isbn_13)
        self.assertIsNone(book.isbn_10)


class FieldRulesTests(BookTestCase):
    """Issues 7, 8 and 10: blanks, year range, cover links."""

    def test_blank_optional_text_is_stored_as_empty(self):
        response = self.create(description="   ", subtitle="", genre="")

        book = Book.objects.get(pk=response.data["book_id"])
        self.assertEqual((book.description, book.subtitle, book.genre), (None, None, None))

    def test_publication_year_must_be_sensible(self):
        self.assertEqual(self.create(publication_year=-5).status_code, 400)
        self.assertEqual(self.create(publication_year=99999).status_code, 400)
        self.assertEqual(self.create(publication_year=1851).status_code, 201)

    def test_bulk_update_checks_the_year_too(self):
        book = make_book()
        response = _call(BookBulkUpdateView, "patch", self.admin,
                         {"book_ids": [str(book.pk)], "publication_year": -5})
        self.assertEqual(response.status_code, 400)

    def test_bulk_update_has_an_id_limit(self):
        with mock.patch("apps.books.serializers.MAX_BULK_UPDATE_IDS", 2):
            response = _call(BookBulkUpdateView, "patch", self.admin,
                             {"book_ids": [str(make_book().pk) for _ in range(3)], "genre": "X"})
        self.assertEqual(response.status_code, 400)

    def test_cover_image_must_be_a_web_link(self):
        self.assertEqual(self.create(cover_image="javascript:alert(1)").status_code, 400)
        self.assertEqual(self.create(cover_image="https://covers.example/a.jpg").status_code, 201)


class ExportTests(BookTestCase):
    """Issue 4: streamed, safe in Excel, same limit and filters."""

    def test_streamed_with_formula_cells_made_safe(self):
        Book.objects.create(title='=HYPERLINK("http://evil","x")', authors="A")
        response = _get(BookExportView, self.admin)

        self.assertIsInstance(response, StreamingHttpResponse)
        body = _body(response)
        self.assertTrue(body.startswith("book_id,title,subtitle,authors,"))
        self.assertIn("'=HYPERLINK", body)

    def test_over_the_limit_is_refused_and_filters_split_the_export(self):
        for genre in ("Poetry", "Poetry", "Drama"):
            Book.objects.create(title=f"B {_uid()}", authors="A", genre=genre)
        with mock.patch("core.exports.MAX_EXPORT_ROWS", 2):
            everything = _get(BookExportView, self.admin)
            drama = _get(BookExportView, self.admin, "?genre=drama")

        self.assertEqual(everything.status_code, 400)
        self.assertEqual(drama.status_code, 200)
        self.assertEqual(len(_body(drama).strip().splitlines()), 2)  # header + 1


class ImportTests(BookTestCase):
    """Issue 5: batched, no duplicates, limited."""

    @staticmethod
    def csv(count, prefix):
        lines = ["title,authors,isbn_13"]
        lines += [f"{prefix} {n},Author,979{abs(hash(prefix)) % 1000:03d}{n:07d}" for n in range(count)]
        return "\n".join(lines) + "\n"

    def test_query_count_does_not_grow_with_the_file(self):
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(_import(self.admin, self.csv(3, "small")).status_code, 201)
        with CaptureQueriesContext(connection) as big:
            self.assertEqual(_import(self.admin, self.csv(40, "big")).status_code, 201)

        self.assertEqual(len(small), len(big))

    def test_importing_the_same_file_twice_adds_nothing_the_second_time(self):
        csv_text = (
            "title,authors,isbn_13\n"
            "Dune,Frank Herbert,\n"
            "Emma,Jane Austen,9780141439587\n"
        )
        first = _import(self.admin, csv_text)
        second = _import(self.admin, csv_text)

        self.assertEqual(first.data["created_count"], 2)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["created_count"], 0)
        self.assertEqual([d["row"] for d in second.data["duplicate_rows"]], [2, 3])
        self.assertEqual(Book.objects.filter(title="Dune").count(), 1)

    def test_isbn_duplicates_are_found_after_cleaning(self):
        self.create(isbn_10="043942089X")
        csv_text = "title,authors,isbn_10\nHP,JKR,0-439-42089-x\n"

        response = _import(self.admin, csv_text)

        self.assertEqual(response.data["created_count"], 0)
        self.assertEqual(response.data["duplicate_count"], 1)

    def test_title_and_author_match_only_counts_without_an_isbn(self):
        Book.objects.create(title="Dune", authors="Frank Herbert", isbn_13="9780441013593")
        csv_text = (
            "title,authors,isbn_13\n"
            "dune,FRANK  HERBERT,\n"                  # no ISBN, same title+author: duplicate
            "Dune,Frank Herbert,9780340960196\n"     # has its own ISBN: a different edition
            "Dune,Brian Herbert,\n"                  # different author: new
            "Dune Messiah,Frank Herbert,\n"          # different title: new
        )
        response = _import(self.admin, csv_text)

        self.assertEqual(response.data["created_count"], 3, response.data)
        self.assertEqual([d["row"] for d in response.data["duplicate_rows"]], [2])

    def test_duplicates_inside_the_file_keep_the_first(self):
        csv_text = (
            "title,authors,isbn_13\n"
            "A,B,9780306406157\n"
            "Other,B,978-0-306-40615-7\n"
            "Same,Person,\n"
            "same,person,\n"
        )
        response = _import(self.admin, csv_text)

        self.assertEqual(response.data["created_count"], 2)
        self.assertEqual([d["row"] for d in response.data["duplicate_rows"]], [3, 5])

    def test_bad_rows_are_reported_and_good_rows_saved(self):
        csv_text = "title,authors,publication_year\n,No Title,2000\nGood,Author,-5\nFine,Author,2001\n"
        response = _import(self.admin, csv_text)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["created_count"], 1)
        self.assertEqual([f["row"] for f in response.data["failed_rows"]], [2, 3])

    def test_file_over_the_row_limit_is_refused(self):
        with mock.patch("apps.books.views.MAX_IMPORT_ROWS", 2):
            response = _import(self.admin, self.csv(3, "cap"))

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Book.objects.filter(title__startswith="cap ").exists())

    def test_race_on_an_isbn_reports_the_row_and_saves_the_rest(self):
        Book.objects.create(title="Taken", authors="A", isbn_13="9780306406157")
        real_check = BookImportView._find_duplicates
        calls = []

        def first_check_misses(valid, duplicates):
            calls.append(1)
            if len(calls) == 1:
                return [data for _, data in valid]
            return real_check(valid, duplicates)

        csv_text = "title,authors,isbn_13\nClash,B,9780306406157\nFine,B,\n"
        with mock.patch.object(BookImportView, "_find_duplicates", staticmethod(first_check_misses)):
            response = _import(self.admin, csv_text)

        self.assertEqual(response.data["created_count"], 1, response.data)
        self.assertEqual([d["row"] for d in response.data["duplicate_rows"]], [2])


class ListAndStatsTests(BookTestCase):
    """Issues 6 and 7."""

    def test_list_sorts_by_id_after_the_title(self):
        make_book()
        with CaptureQueriesContext(connection) as queries:
            _get(BookListView, self.admin)
        select = [q["sql"] for q in queries if "ORDER BY" in q["sql"]][-1]
        self.assertIn('ORDER BY "books"."title" ASC, "books"."book_id" ASC', select)

    def test_stats_in_two_queries_counting_blanks_as_missing(self):
        Book.objects.create(title="A", authors="X", description="", genre="Poetry")
        Book.objects.create(title="B", authors="X", description=None, genre="Poetry")
        with CaptureQueriesContext(connection) as queries:
            response = _get(BookStatsView, self.admin)

        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(queries), 2)
        self.assertGreaterEqual(response.data["data_completeness"]["missing_description"], 2)
        self.assertIn("books_by_genre_complete", response.data)
