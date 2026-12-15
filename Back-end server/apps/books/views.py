"""
books/views.py

Every view in this file follows the same overall pattern:
    1. Check permissions (who's allowed to call this endpoint at all)
    2. Build/narrow a queryset (which rows from `books` are relevant)
    3. Validate any input (via a serializer)
    4. Do the work (query, aggregate, write, etc.)
    5. Return a Response, which DRF turns into JSON for the client
"""

import csv
import io
import uuid

from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Max, Min, Q
from django.db.models.functions import Lower
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import generics, status
from rest_framework.filters import SearchFilter
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from core.exports import ExportViewMixin
from core.ordering import StableOrderingFilter
from core.permissions import IsAdminOrLibrarian, IsAdminUser

from .filters import BookFilter
from .models import Book
from .serializers import (
    BookBulkUpdateSerializer, BookImportRowSerializer, BookSerializer,
    isbn_conflict_error,
)

# Most rows one import file may contain (same as members). A bigger file
# is refused before anything is saved. Read through the module
# (views.MAX_IMPORT_ROWS) so tests can lower it.
MAX_IMPORT_ROWS = 5_000


class BookPagination(PageNumberPagination):
    """Caps every books list query at 50 rows per page."""

    page_size = 50
    max_page_size = 50


class BookSearchMixin:
    """
    The search / filter / sort setup, shared by the list and the export so
    the two always accept the same query parameters. That is what lets an
    export that is over the row limit be done in parts with the list's own
    filters, e.g. ?genre=poetry, ?publication_year_max=1950,
    ?created_at_after=2026-01-01&created_at_before=2026-06-30.
    """

    queryset = Book.objects.all()
    filter_backends = [SearchFilter, DjangoFilterBackend, StableOrderingFilter]

    # --- Search (?search=...) -------------------------------------------------
    # SearchFilter runs a case-insensitive "contains" (ILIKE '%term%')
    # match across every field listed here, OR'd together - i.e. a book
    # matches if ANY of these fields contains the search term.
    # Multiple words in the query (e.g. "?search=harry potter") are
    # ANDed against each other by default: each word must be found
    # SOMEWHERE across these fields (not necessarily in the same field).
    # sql/books_search_indexes.sql makes these searches use indexes.
    search_fields = ["title", "subtitle", "isbn_10", "isbn_13", "authors"]

    # --- Filter (?genre=..., ?publication_year_min=..., etc.) -------------------
    # Delegates to the BookFilter class we defined in filters.py.
    filterset_class = BookFilter

    # --- Sort (?ordering=title or ?ordering=-title for descending) -------------------
    # Only fields listed here are allowed to be sorted on - this is a
    # deliberate whitelist, since letting clients sort by ANY field
    # (via unrestricted raw field names) can leak information about
    # fields you didn't intend to expose that way.
    # StableOrderingFilter (core/ordering.py) adds book_id after the
    # requested field: catalogs have many books with the same title
    # (editions, "Poems"...), and without a tiebreaker such books could
    # swap places between page 1 and page 2, so one showed twice and
    # another never.
    ordering_fields = ["publication_year", "title", "created_at"]
    # Default sort applied when the client doesn't specify `?ordering=`.
    ordering = ["title"]


class BookListView(BookSearchMixin, generics.ListAPIView):
    """
    API endpoint for listing Book records - now with search, filter,
    and sort support layered on top of the plain listing.

    generics.ListAPIView handles GET requests and:
        1. Fetches the queryset defined below (every Book row, or a
           narrowed subset once filters are applied).
        2. Passes that queryset into the serializer with many=True
           (handled internally by DRF), which converts each Book
           instance into a JSON object.
        3. Wraps the result in a 200 OK response as a JSON array.

    HOW SEARCH / FILTER / SORT ALL FIT TOGETHER:
        `filter_backends` is a list of "queryset narrowing" strategies
        that DRF runs in order, each one further narrowing whatever the
        previous one produced. So a request like:

            GET /api/books/?search=potter&genre=Fantasy&ordering=-publication_year

        runs like this:
            1. SearchFilter narrows to books where "potter" appears in
               title/subtitle/authors/isbn_10/isbn_13
            2. DjangoFilterBackend (using BookFilter) further narrows
               to just genre="Fantasy" from what's left
            3. OrderingFilter sorts what's left by publication_year,
               descending
            4. Pagination slices the final sorted list into pages of 50

    SINGLE-FIELD vs MULTI-FIELD SEARCH:
        There are two different "search" tools available on this same
        endpoint, and it's worth knowing when each applies:

        - `?search=term` (SearchFilter): ONE term, OR'd across several
          fields at once. Use this when you don't know which field the
          term lives in - e.g. "?search=tolkien" might match either the
          `authors` or `description` field.

        - Field-specific params like `?title=`, `?authors=`, `?genre=`,
          `?isbn_13=`, etc. (BookFilter, in filters.py): each param
          targets exactly ONE named field. Supply just ONE of these for
          a simple single-field search (e.g. `?title=potter`), or
          SEVERAL at once for a more precise, narrowed-down search where
          every condition must match (e.g.
          `?title=potter&authors=rowling&genre=Fantasy`) - since
          django-filter combines every filter param supplied with AND,
          exactly like chaining .filter() calls in the ORM.

        Both tools can even be combined in the same request, since they
        run as separate backends in sequence: `?search=potter&genre=Fantasy`
        first OR-searches for "potter" across multiple fields, then
        narrows further to genre="Fantasy".
    """

    # WHO: admins AND librarians. Librarians need to find a book (and its
    # book_id) to add copies of it to their library; that is all they can
    # do with books. Every other endpoint in this file is admin-only. The
    # catalog is shared by all libraries (books have no library_id), so
    # there is nothing to scope per library here.
    permission_classes = [IsAdminOrLibrarian]
    serializer_class = BookSerializer
    pagination_class = BookPagination


class BookCreateView(generics.CreateAPIView):
    """POST /api/books/add/ -> create one book (admins only)."""

    permission_classes = [IsAdminUser]
    queryset = Book.objects.all()
    serializer_class = BookSerializer


class BookUpdateView(generics.UpdateAPIView):
    """PUT/PATCH /api/books/<book_id>/update/ -> edit one book (admins only)."""

    permission_classes = [IsAdminUser]
    queryset = Book.objects.all()
    serializer_class = BookSerializer
    # By default, DRF's UpdateAPIView looks up objects using `pk` as the
    # URL keyword argument. Our primary key column is `book_id`, so we
    # override both lookup_field (the model field to filter on) and
    # lookup_url_kwarg (the name of the URL parameter to read the value
    # from) to match.
    lookup_field = "book_id"
    lookup_url_kwarg = "book_id"


class BookStatsView(APIView):
    """
    GET /api/books/stats/  (admins only)

    Returns aggregate statistics about the whole `books` table. This is
    a plain APIView (not a generics.* view) because the response isn't
    "a list of Book objects" or "a single Book object" - it's a custom
    summary shape that doesn't map onto a serializer for the Book model
    at all.

    KEY CONCEPT - aggregate() vs annotate():
        - `.aggregate(...)` collapses an ENTIRE queryset down into ONE
          dict of summary values (e.g. one total count, one average).
        - `.annotate(...)` computes a value PER ROW (or per GROUP, when
          combined with `.values()` first) and returns a queryset, not
          a single dict.

    TWO QUERIES: every single number comes from ONE .aggregate() (the
    "missing" counts are COUNT(...) FILTER (WHERE ...), computed in the
    same pass over the table), plus one GROUP BY for the genres. The old
    version ran 6 queries, reading the whole table 6 times.
    """

    permission_classes = [IsAdminUser]

    # At most this many genres are listed (the most common first). Genre
    # is free text, so a messy catalog could otherwise return thousands.
    # books_by_genre_complete says whether the list was cut short.
    GENRE_LIMIT = 50

    def get(self, request):
        def missing(field):
            # "Missing" = NULL or empty text. New data stores blanks as
            # NULL (see serializers.OPTIONAL_TEXT_FIELDS), but older rows
            # may still hold "".
            return Count("book_id", filter=Q(**{f"{field}__isnull": True}) | Q(**{field: ""}))

        totals = Book.objects.aggregate(
            total_books=Count("book_id"),
            earliest_year=Min("publication_year"),
            latest_year=Max("publication_year"),
            average_year=Avg("publication_year"),
            missing_isbn_13=missing("isbn_13"),
            missing_isbn_10=missing("isbn_10"),
            missing_description=missing("description"),
        )

        # .values("genre") groups rows by genre; .annotate(count=...)
        # counts each group (SQL: GROUP BY genre). One extra row is
        # fetched only to know whether there were more than the limit.
        books_by_genre = list(
            Book.objects.values("genre")
            .annotate(count=Count("book_id"))
            .order_by("-count", "genre")[: self.GENRE_LIMIT + 1]
        )
        complete = len(books_by_genre) <= self.GENRE_LIMIT

        return Response(
            {
                "total_books": totals["total_books"],
                "publication_year": {
                    "earliest": totals["earliest_year"],
                    "latest": totals["latest_year"],
                    # round() since Avg() over integers returns a float
                    # with many decimal places.
                    "average": (
                        round(totals["average_year"], 1)
                        if totals["average_year"] is not None
                        else None
                    ),
                },
                "books_by_genre": books_by_genre[: self.GENRE_LIMIT],
                "books_by_genre_complete": complete,
                "data_completeness": {
                    "missing_isbn_13": totals["missing_isbn_13"],
                    "missing_isbn_10": totals["missing_isbn_10"],
                    "missing_description": totals["missing_description"],
                },
            }
        )


class BookExportView(ExportViewMixin, BookSearchMixin, generics.GenericAPIView):
    """
    GET /api/books/export/  (admins only) -> CSV (default) or ?format=json

    Accepts the same search / filter / ordering parameters as the list
    (BookSearchMixin), so you can export just part of the catalog.

    Built by core/exports.py (ExportViewMixin), like the loans, copies and
    members exports:
    - STREAMED: the old version wrote every row into an HttpResponse,
      which keeps the whole file in memory until the end (60,000 books
      with descriptions: 89 MB). Now rows are read 500 at a time and sent
      as they are written, so memory stays flat.
    - SAFE IN EXCEL: a cell starting with = + - @ gets a ' in front, so a
      title like =HYPERLINK(...) can't become a live formula.
    - SAME ROW LIMIT as every export (core.exports.MAX_EXPORT_ROWS). A
      bigger catalog is exported in parts using the filters, e.g. by
      ?created_at_after= / ?created_at_before= ranges, or by genre.
    """

    permission_classes = [IsAdminUser]
    serializer_class = BookSerializer

    # The CSV columns, in order (unchanged).
    EXPORT_FIELDS = [
        "book_id",
        "title",
        "subtitle",
        "authors",
        "publication_year",
        "genre",
        "description",
        "isbn_13",
        "isbn_10",
        "cover_image",
        "created_at",
    ]
    EXPORT_FILENAME = "books_export"

    def get(self, request, *args, **kwargs):
        return self.export(request)


class _IsbnTaken(Exception):
    """Raised by BookImportView._save(): see the loop in post()."""


def _title_author_key(title, authors):
    """
    The identity of a book that has no ISBN: its title and authors,
    ignoring upper/lower case and extra spaces, so "Dune / Frank Herbert"
    and "dune / FRANK  HERBERT" are the same book.
    """
    return (" ".join((title or "").split()).lower(), " ".join((authors or "").split()).lower())


class BookImportView(APIView):
    """
    POST /api/books/import/  (admins only)
    Content-Type: multipart/form-data
    Body: file=<a .csv file>

    Reads a CSV file (same column layout as the export; book_id and
    created_at are ignored) and creates a Book for every valid row that
    isn't already in the catalog. At most MAX_IMPORT_ROWS rows per file.

    WHICH ROWS ARE DUPLICATES (skipped, and listed in duplicate_rows):
      - A row WITH an ISBN: when a book with that ISBN-13 or ISBN-10
        already exists, or an earlier row of the file has it.
      - A row WITHOUT any ISBN: when a book with the same title and
        authors already exists (ignoring case and extra spaces), or an
        earlier row has them. A row that HAS an ISBN is never matched by
        title, because the same title with a different ISBN is a
        different edition.
    So importing the same file twice, or re-importing an export, adds
    nothing the second time.

    Invalid rows are skipped and reported in failed_rows; the valid rows
    are still saved. Response status: 201 if any book was created, 200 if
    the file only had duplicates, 400 if nothing could be created and
    some rows were invalid.

    HOW (and why it's fast): the old version saved row by row, 3 queries
    per row (two "ISBN taken?" checks and the INSERT): 1,000 rows took
    3,000 queries. Now:
      1. Each row is checked in Python (BookImportRowSerializer). No query.
      2. Duplicates: ONE query for the file's ISBNs, ONE for its titles.
      3. All new books are saved with one bulk_create, in one transaction.
    A handful of queries, however long the file.
    """

    permission_classes = [IsAdminUser]
    # MultiPartParser is what allows DRF to understand file uploads
    # (multipart/form-data) rather than only JSON request bodies.
    parser_classes = [MultiPartParser]

    # Columns we accept from the CSV. book_id and created_at are not
    # here: they are always generated by the server.
    IMPORTABLE_COLUMNS = [
        "title",
        "subtitle",
        "authors",
        "publication_year",
        "genre",
        "description",
        "isbn_13",
        "isbn_10",
        "cover_image",
    ]

    # How many times post() checks duplicates again if another request
    # saved one of our ISBNs just before our INSERT.
    MAX_ATTEMPTS = 5

    def post(self, request):
        uploaded_file = request.FILES.get("file")
        if uploaded_file is None:
            return Response(
                {"detail": "No file provided. Send it as form field 'file'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # "utf-8-sig" also removes the invisible BOM character that Excel
        # puts at the start of a CSV it saves (and our own export writes).
        decoded_text = uploaded_file.read().decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(decoded_text)))

        # Read through the module so tests can lower the limit.
        from apps.books import views as book_views
        if len(rows) > book_views.MAX_IMPORT_ROWS:
            return Response(
                {
                    "detail": (
                        f"This file has {len(rows)} rows; the limit is "
                        f"{book_views.MAX_IMPORT_ROWS}. Split it into smaller files."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        valid, failed_rows = self._validate_rows(rows)

        # Normally runs once. Runs again only if another request saved a
        # book with one of our ISBNs between our duplicate check and our
        # INSERT: the unique index refuses the INSERT, nothing is saved,
        # and checking again moves that row to duplicate_rows.
        for _ in range(self.MAX_ATTEMPTS):
            duplicate_rows = []
            new_books = self._find_duplicates(valid, duplicate_rows)
            try:
                created = self._save(new_books)
                break
            except _IsbnTaken:
                continue
        else:
            return Response(
                {"detail": "Books were being added at the same time. Please try again."},
                status=status.HTTP_409_CONFLICT,
            )

        if created:
            response_status = status.HTTP_201_CREATED
        elif failed_rows:
            response_status = status.HTTP_400_BAD_REQUEST
        else:
            response_status = status.HTTP_200_OK
        return Response(
            {
                "created_count": len(created),
                "duplicate_count": len(duplicate_rows),
                "duplicate_rows": duplicate_rows,
                "failed_count": len(failed_rows),
                "failed_rows": failed_rows,
            },
            status=response_status,
        )

    def _validate_rows(self, rows):
        """
        Step 1: each row through BookImportRowSerializer (the same rules
        as adding one book, without a query). enumerate(..., start=2)
        because row 1 is the header, so row numbers match what a
        spreadsheet shows. Returns ([(row number, data)], failed rows).
        """
        valid, failed_rows = [], []
        for row_number, row in enumerate(rows, start=2):
            # Only the columns we accept; an empty cell means "not given".
            row_data = {
                column: row.get(column) or None for column in self.IMPORTABLE_COLUMNS
            }
            serializer = BookImportRowSerializer(data=row_data)
            if serializer.is_valid():
                valid.append((row_number, serializer.validated_data))
            else:
                failed_rows.append({"row": row_number, "errors": serializer.errors})
        return valid, failed_rows

    @staticmethod
    def _find_duplicates(valid, duplicate_rows):
        """
        Step 2: drop the rows that are already in the catalog or appear
        earlier in the file (rules in the class docstring), adding them
        to `duplicate_rows`. Returns the data of the rows to create.

        Two queries for the whole file: which of its ISBNs exist, and
        which books have one of its titles (compared in lower case, then
        matched on title + authors here in Python).
        """
        isbn_13s = {data["isbn_13"] for _, data in valid if data.get("isbn_13")}
        isbn_10s = {data["isbn_10"] for _, data in valid if data.get("isbn_10")}
        seen_13, seen_10 = set(), set()
        if isbn_13s or isbn_10s:
            for isbn_13, isbn_10 in Book.objects.filter(
                Q(isbn_13__in=isbn_13s) | Q(isbn_10__in=isbn_10s)
            ).values_list("isbn_13", "isbn_10"):
                seen_13.add(isbn_13)
                seen_10.add(isbn_10)

        titles = {
            data["title"].lower()
            for _, data in valid
            if not data.get("isbn_13") and not data.get("isbn_10")
        }
        seen_keys = set()
        if titles:
            existing = (
                Book.objects.annotate(title_lower=Lower("title"))
                .filter(title_lower__in=titles)
                .values_list("title", "authors")
            )
            seen_keys = {_title_author_key(title, authors) for title, authors in existing}

        new_books = []
        for row_number, data in valid:
            isbn_13, isbn_10 = data.get("isbn_13"), data.get("isbn_10")
            key = _title_author_key(data["title"], data["authors"])
            if isbn_13 or isbn_10:
                if (isbn_13 and isbn_13 in seen_13) or (isbn_10 and isbn_10 in seen_10):
                    duplicate_rows.append({"row": row_number, "reason": "A book with this ISBN is already in the catalog or earlier in the file."})
                    continue
                seen_13.add(isbn_13)
                seen_10.add(isbn_10)
            else:
                if key in seen_keys:
                    duplicate_rows.append({"row": row_number, "reason": "A book with this title and author is already in the catalog or earlier in the file."})
                    continue
            # Remember every new book's title + authors, so a later row
            # WITHOUT an ISBN for the same book counts as a duplicate.
            seen_keys.add(key)
            new_books.append(data)
        return new_books

    @staticmethod
    def _save(new_books):
        """
        Step 3: one bulk_create for every new book, in one transaction,
        so either all of them are saved or none. If the unique index on
        an ISBN refuses the INSERT (another request saved that ISBN a
        moment ago), the transaction is undone and post() checks again.
        """
        if not new_books:
            return []
        books = [Book(book_id=uuid.uuid4(), **data) for data in new_books]
        try:
            with transaction.atomic():
                Book.objects.bulk_create(books)
        except IntegrityError as exc:
            if isbn_conflict_error(exc):
                raise _IsbnTaken() from exc
            raise
        return books


class BookBulkUpdateView(APIView):
    """
    PATCH /api/books/bulk-update/
    Body:
        {
            "book_ids": ["<uuid>", "<uuid>", ...],
            "genre": "Fantasy",          # optional
            "publication_year": 2015     # optional
        }

    Applies the SAME genre and/or publication_year to MULTIPLE books at
    once, identified by an explicit list of book_ids (admins only). At
    most 1,000 ids; the year must be in the same range as for one book
    (BookBulkUpdateSerializer).

    WHY .update() INSTEAD OF LOOPING + .save() PER BOOK:
        Book.objects.filter(...).update(**fields) issues ONE SQL UPDATE
        statement covering every matching row - much faster than
        fetching each Book instance in Python and calling .save() on
        each one individually (which would be N separate UPDATE
        statements for N books).

        The trade-off: .update() bypasses Model.save() entirely, so any
        custom save() logic, signals, or auto_now fields would NOT run.
        Our Book model doesn't have any of those complications, so
        .update() is the right tool here - but it's worth knowing this
        trade-off exists for future models that DO rely on save()-time
        logic.
    """

    permission_classes = [IsAdminUser]

    def patch(self, request):
        serializer = BookBulkUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        requested_ids = validated["book_ids"]

        # Build a dict of ONLY the fields that were actually supplied -
        # e.g. if the client only sent "genre", we must not accidentally
        # overwrite every matching book's publication_year with None.
        update_fields = {}
        if "genre" in validated:
            update_fields["genre"] = validated["genre"]
        if "publication_year" in validated:
            update_fields["publication_year"] = validated["publication_year"]

        matching_queryset = Book.objects.filter(book_id__in=requested_ids)

        # Figure out which of the requested IDs actually exist, so we
        # can tell the client if some were skipped (e.g. typo'd UUID,
        # already-deleted book) rather than silently ignoring them.
        found_ids = set(matching_queryset.values_list("book_id", flat=True))
        not_found_ids = [
            str(book_id) for book_id in requested_ids if book_id not in found_ids
        ]

        updated_count = matching_queryset.update(**update_fields)

        return Response(
            {
                "updated_count": updated_count,
                "not_found_ids": not_found_ids,
                "applied_fields": update_fields,
            },
            status=status.HTTP_200_OK,
        )