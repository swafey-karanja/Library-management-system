from rest_framework import serializers
from .models import Inventory


# ---------------------------------------------------------------------------
# INVENTORY LIST SERIALIZER
# ---------------------------------------------------------------------------
# Read-only: formats Inventory rows for GET /api/inventory/.
#
# Each row also carries what a person needs to read it: the book's title,
# authors and ISBNs, and the library's name and code. Before, a row had
# only book_id and library_id, so a screen had to make one more request
# per row to show which book it was.
#
# The `source="book.title"` fields follow the foreign key to the related
# row. That is only cheap because the view loads books and libraries in
# the SAME query (select_related); without it, every row would cost two
# extra queries (the classic "N+1 queries" problem).
class InventoryListSerializer(serializers.ModelSerializer):
    book_title = serializers.CharField(source="book.title", read_only=True)
    book_authors = serializers.CharField(source="book.authors", read_only=True)
    book_isbn_13 = serializers.CharField(source="book.isbn_13", read_only=True)
    book_isbn_10 = serializers.CharField(source="book.isbn_10", read_only=True)
    library_name = serializers.CharField(source="library.name", read_only=True)
    library_code = serializers.CharField(source="library.library_code", read_only=True)

    class Meta:
        model = Inventory
        fields = [
            "id",
            "library_id",
            "library_name",
            "library_code",
            "book_id",
            "book_title",
            "book_authors",
            "book_isbn_13",
            "book_isbn_10",
            "total_copies",
            "available_copies",
            "borrowed_copies",
            "reserved_copies",
            "updated_at",
        ]
        read_only_fields = fields
