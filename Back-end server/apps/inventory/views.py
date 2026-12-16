import uuid

from rest_framework import generics
from rest_framework.exceptions import ValidationError
from django.db.models import Q

from core.permissions import IsAdminOrLibrarian, scope_queryset_to_library

from .models import Inventory
from .serializers import InventoryListSerializer
from .pagination import InventoryPagination


# ---------------------------------------------------------------------------
# INVENTORY LIST VIEW
# GET /api/inventory/   → inventory rows, paginated (max 100/page)
#
# ACCESS RULES:
#   - Only admins and librarians (IsAdminOrLibrarian).
#   - Admins see every library's rows; librarians only their own library's
#     (scope_queryset_to_library, the same helper every other app uses).
#
# QUERY PARAMETERS (all optional, combinable):
#   ?search=dickens     book title, authors or ISBN contains the text
#                       (several words: each must match one of them)
#   ?book_id=<uuid>     one book (e.g. "how many copies of this do we have?")
#   ?library_id=<uuid>  admins only: one library (ignored for librarians,
#                       who only ever see their own)
#   ?page=, ?page_size= see pagination.py
#
# SORTED BY book title (then library name), which is how a person scans
# a stock list. Before, rows came in id order, which looks random.
# ---------------------------------------------------------------------------
class InventoryListView(generics.ListAPIView):
    serializer_class = InventoryListSerializer
    pagination_class = InventoryPagination
    permission_classes = [IsAdminOrLibrarian]

    # ?search= is matched (case-insensitive "contains") against these
    # fields of the book; see _matching_book_ids().
    SEARCH_FIELDS = ["title", "authors", "isbn_13", "isbn_10"]

    def get_queryset(self):
        """
        Runs on every request, so it can scope to the logged-in user.
        """
        # select_related: load each row's book and library in the same
        # query (a JOIN), see the serializer's note on N+1 queries.
        queryset = scope_queryset_to_library(
            Inventory.objects.select_related("book", "library"), self.request.user
        )

        search = self.request.query_params.get("search", "").strip()
        if search:
            queryset = queryset.filter(book_id__in=self._matching_book_ids(search))

        book_id = self._uuid_param("book_id")
        if book_id:
            queryset = queryset.filter(book_id=book_id)

        library_id = self._uuid_param("library_id")
        if library_id and self.request.user.is_admin:
            queryset = queryset.filter(library_id=library_id)

        # Title, then library name, then id: the id makes the order fully
        # fixed, so paging never skips or repeats a row.
        return queryset.order_by("book__title", "library__name", "id")

    def _matching_book_ids(self, search):
        """
        Ids of the books matching ?search=, as a plain list (one query).

        Every word must appear in at least one of SEARCH_FIELDS, the same
        rule as DRF's ?search= on the books list ("dickens 1859" = books
        mentioning both).

        WHY A SEPARATE QUERY, NOT A JOIN: done as one query (inventory JOIN
        books WHERE title LIKE ... ORDER BY title LIMIT 100), Postgres
        expects many matches and walks ALL books in title order, testing
        each one: 190 ms on 60,000 books for a search that matched one
        row. Asked on its own, the books table answers from its trigram
        indexes (sql/books_search_indexes.sql) in a few ms, and the
        inventory rows of those books are then found by book_id.
        """
        from apps.books.models import Book

        condition = Q()
        for word in search.split():
            any_field = Q()
            for field in self.SEARCH_FIELDS:
                any_field |= Q(**{f"{field}__icontains": word})
            condition &= any_field
        return list(Book.objects.filter(condition).values_list("pk", flat=True))

    def _uuid_param(self, name):
        """?name= as a UUID, None if absent; a non-UUID value is a 400."""
        value = self.request.query_params.get(name)
        if not value:
            return None
        try:
            return uuid.UUID(value)
        except ValueError:
            raise ValidationError({name: "Must be a valid id."})
