"""
books/serializers.py

BookSerializer checks and saves one book (create and update).
BookImportRowSerializer checks one row of an import file.
BookBulkUpdateSerializer checks a bulk-update request.
"""
import re
import uuid

from django.core.validators import URLValidator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

from .models import Book

# Most book ids one bulk update may name (same limit as members and copies).
MAX_BULK_UPDATE_IDS = 1000

# Oldest publication year accepted. Year 1 rather than, say, 1450 (the
# printing press) so old manuscripts can still be catalogued; what this
# really stops is nonsense such as -5 or 0.
MIN_PUBLICATION_YEAR = 1

# Optional text columns. An empty or all-spaces value is stored as NULL,
# never as "", so "is this missing?" has one answer (IS NULL). Before,
# the API stored "" and the import stored NULL for the same thing, and
# the stats only counted the NULLs as missing.
OPTIONAL_TEXT_FIELDS = ("subtitle", "genre", "description", "cover_image")


def validate_publication_year(year):
    """
    Shared by BookSerializer and BookBulkUpdateSerializer. The latest year
    allowed is NEXT year, so a book announced for next year can already
    be catalogued; anything later is almost certainly a typo.
    """
    if year is None:
        return year
    latest = timezone.now().year + 1
    if not MIN_PUBLICATION_YEAR <= year <= latest:
        raise serializers.ValidationError(
            f"Publication year must be between {MIN_PUBLICATION_YEAR} and {latest}."
        )
    return year


def clean_isbn_13(value):
    """
    "978-3-16-148410-0" -> "9783161484100". Hyphens and spaces are how
    ISBNs are usually printed and copied; the column holds the 13 digits
    only. Blank -> None (see OPTIONAL_TEXT_FIELDS for why).
    """
    if not value or not value.strip():
        return None
    cleaned = re.sub(r"[^0-9]", "", value)
    if len(cleaned) != 13:
        raise serializers.ValidationError(
            f"ISBN-13 must contain exactly 13 digits (got {len(cleaned)}: '{cleaned}')."
        )
    return cleaned


def clean_isbn_10(value):
    """
    Same as clean_isbn_13 for the 10-character form, whose last character
    may be the letter X ("0-439-42089-x" -> "043942089X"). Upper-cased so
    "x" and "X" are the same ISBN, both in the duplicate check and in the
    database's unique index.
    """
    if not value or not value.strip():
        return None
    cleaned = re.sub(r"[^0-9Xx]", "", value).upper()
    if len(cleaned) != 10:
        raise serializers.ValidationError(
            f"ISBN-10 must contain exactly 10 characters (got {len(cleaned)}: '{cleaned}')."
        )
    return cleaned


ISBN_TAKEN = {
    "isbn_13": "A book with this ISBN-13 already exists.",
    "isbn_10": "A book with this ISBN-10 already exists.",
}


def isbn_conflict_error(exc):
    """
    If the IntegrityError `exc` came from the unique rule on isbn_13 or
    isbn_10, return the matching 400 ValidationError; otherwise None.

    Postgres names the constraint that failed, and the driver exposes it
    as exc.__cause__.diag.constraint_name. Postgres' default names
    (books_isbn_13_key, books_isbn_10_key) contain the column name, so
    the name tells us which field to blame.
    """
    diag = getattr(exc.__cause__, "diag", None)
    name = getattr(diag, "constraint_name", None) or ""
    for field, message in ISBN_TAKEN.items():
        if field in name:
            return serializers.ValidationError({field: [message]})
    return None


class BookSerializer(serializers.ModelSerializer):
    """
    Serializer for the Book model (create, update, list, export).

    WHY THE ISBN FIELDS ARE DECLARED BY HAND:
    A ModelSerializer builds each field from the model. For isbn_13 that
    meant max_length=13 and a UniqueValidator, and BOTH ran on the value
    exactly as typed, BEFORE validate_isbn_13() could clean it:
      - "978-3-16-148410-0" (17 characters) failed max_length, so the
        hyphen clean-up never ran: hyphenated ISBNs were always refused.
      - "043942089x" passed the duplicate check (the database holds
        "043942089X"), was then upper-cased, and the INSERT hit the
        unique index: a 500 error.
    Declaring the fields here replaces the generated ones: a looser
    length limit for the raw input, no automatic UniqueValidator. The
    value is cleaned first (validate_isbn_*) and the duplicate check runs
    on the CLEANED value (_check_isbns_are_free, from validate()).
    """

    isbn_13 = serializers.CharField(
        max_length=30, required=False, allow_null=True, allow_blank=True
    )
    isbn_10 = serializers.CharField(
        max_length=30, required=False, allow_null=True, allow_blank=True
    )

    class Meta:
        model = Book
        fields = [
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
        read_only_fields = ["book_id", "created_at"]

    # --- one field at a time -------------------------------------------------
    # DRF calls validate_<field name>() for each field that was sent,
    # after that field's basic checks (type, length) pass.

    def validate_isbn_13(self, value):
        return clean_isbn_13(value)

    def validate_isbn_10(self, value):
        return clean_isbn_10(value)

    def validate_publication_year(self, value):
        return validate_publication_year(value)

    def validate_cover_image(self, value):
        """
        Only http:// and https:// links. The frontend will put this value
        in an <img src> or a link; a "javascript:..." value there is a
        classic way to run someone else's code in the admin's browser.
        """
        if not value or not value.strip():
            return None
        value = value.strip()
        try:
            URLValidator(schemes=["http", "https"])(value)
        except Exception:
            raise serializers.ValidationError("Cover image must be an http:// or https:// link.")
        return value

    def validate_title(self, value):
        return value.strip()

    def validate_authors(self, value):
        return value.strip()

    # --- all fields together -------------------------------------------------

    def validate(self, attrs):
        for field in OPTIONAL_TEXT_FIELDS:
            value = attrs.get(field)
            if isinstance(value, str):
                attrs[field] = value.strip() or None
        self._check_isbns_are_free(attrs)
        return attrs

    def _check_isbns_are_free(self, attrs):
        """
        One query: does another book already have this (cleaned) ISBN-13
        or ISBN-10? On update, the book itself doesn't count, so saving a
        book with its own ISBN unchanged is fine.

        This gives a clear 400 in the normal case. Two requests with the
        same ISBN at the same moment can both pass it; the database's
        unique index stops the second, and create()/update() turn that
        into the same 400 (isbn_conflict_error).
        """
        wanted = {f: attrs[f] for f in ("isbn_13", "isbn_10") if attrs.get(f)}
        if not wanted:
            return
        clashes = Book.objects.filter(
            Q(isbn_13=wanted.get("isbn_13", "-")) | Q(isbn_10=wanted.get("isbn_10", "-"))
        )
        if self.instance is not None:
            clashes = clashes.exclude(pk=self.instance.pk)
        errors = {}
        for isbn_13, isbn_10 in clashes.values_list("isbn_13", "isbn_10"):
            if "isbn_13" in wanted and isbn_13 == wanted["isbn_13"]:
                errors["isbn_13"] = [ISBN_TAKEN["isbn_13"]]
            if "isbn_10" in wanted and isbn_10 == wanted["isbn_10"]:
                errors["isbn_10"] = [ISBN_TAKEN["isbn_10"]]
        if errors:
            raise serializers.ValidationError(errors)

    # --- saving ----------------------------------------------------------------

    def create(self, validated_data):
        """
        book_id is generated here in Python (uuid4, the same kind of id
        Postgres' gen_random_uuid() makes), so every book created through
        the API gets an id without depending on the database default.

        transaction.atomic() makes the INSERT a savepoint, so if the
        unique index refuses it the error is undone cleanly and turned
        into a 400 below, without breaking any transaction around it.
        """
        validated_data["book_id"] = uuid.uuid4()
        try:
            with transaction.atomic():
                return Book.objects.create(**validated_data)
        except IntegrityError as exc:
            conflict = isbn_conflict_error(exc)
            if conflict:
                raise conflict from exc
            raise

    def update(self, instance, validated_data):
        """
        Sets each field that was sent and keeps the rest (this is what
        makes PATCH, a partial update, work). book_id and created_at are
        read-only, so they are never in validated_data.
        """
        for field, value in validated_data.items():
            setattr(instance, field, value)
        try:
            with transaction.atomic():
                instance.save()
        except IntegrityError as exc:
            conflict = isbn_conflict_error(exc)
            if conflict:
                raise conflict from exc
            raise
        return instance


class BookImportRowSerializer(BookSerializer):
    """
    Checks ONE row of an import file: every rule of BookSerializer except
    the duplicate-ISBN query, which BookImportView runs once for the whole
    file instead of once per row. So checking a row makes no query.
    """

    def _check_isbns_are_free(self, attrs):
        return None


class BookBulkUpdateSerializer(serializers.Serializer):
    """
    NOT a ModelSerializer: it checks a REQUEST, "set these books' genre
    and/or publication_year", not one Book.

    Expected request body:
        {
            "book_ids": ["<uuid>", "<uuid>", ...],   # 1 to MAX_BULK_UPDATE_IDS
            "genre": "Fantasy",            # optional
            "publication_year": 2015       # optional
        }
    """

    # ListField checks the input is a list and that every item passes the
    # inner field (here: is a UUID, otherwise a 400 naming the bad item).
    book_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, allow_empty=False
    )
    genre = serializers.CharField(max_length=100, required=False, allow_null=True, allow_blank=True)
    publication_year = serializers.IntegerField(required=False, allow_null=True)

    def validate_book_ids(self, value):
        # Read through the module so tests can lower the limit.
        from apps.books import serializers as book_serializers
        if len(value) > book_serializers.MAX_BULK_UPDATE_IDS:
            raise serializers.ValidationError(
                f"At most {book_serializers.MAX_BULK_UPDATE_IDS} book_ids per request."
            )
        return value

    def validate_genre(self, value):
        # Same rule as single books: blank means "no genre" (NULL).
        if isinstance(value, str):
            return value.strip() or None
        return value

    def validate_publication_year(self, value):
        return validate_publication_year(value)

    def validate(self, data):
        """
        Runs after every field passed its own checks, with all of them:
        the place for a rule about SEVERAL fields, here "at least one of
        genre / publication_year must be sent".
        """
        if "genre" not in data and "publication_year" not in data:
            raise serializers.ValidationError(
                "Provide at least one of 'genre' or 'publication_year' to update."
            )
        return data
