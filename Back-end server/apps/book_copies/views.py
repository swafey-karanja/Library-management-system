"""
views.py — BookCopy CRUD-ish views

  1. BookCopyListView    — GET  /api/book-copies/  (search, filter, order, paginate)
  2. BookCopyCreateView  — POST /api/book-copies/create/
  3. BookCopyUpdateView  — PUT/PATCH /api/book-copies/<pk>/update/
  4. BookCopyBulkUpdateView — PATCH /api/book-copies/bulk-update/

LIBRARY SCOPING — WORKED EXAMPLE
---------------------------------
This file demonstrates BOTH ways of using core/permissions.py's
scoping tools, since this app happens to have both kinds of view:

  A) Generic views with a get_queryset() (ListView, DetailView,
     UpdateView, ExportView) -> just add LibraryScopedQuerysetMixin to
     the class bases. One line, nothing else changes. It overrides
     get_queryset() for you, and everything built on top of
     get_queryset() (pagination, filtering, get_object()'s 404 lookup)
     is automatically scoped as a result.

  B) Plain APIViews with hand-written queries (BulkUpdateView,
     StatisticsView) -> call scope_queryset_to_library() yourself,
     right where the queryset is built, since there's no
     get_queryset() for a mixin to hook into.

  C) Writes (CreateView, ImportView) are a THIRD case worth noticing:
     there's no existing queryset to filter at all — you're
     validating a library_id that just arrived in the request body.
     Scoping here means checking get_user_library_id(request.user)
     against what was submitted, and rejecting the mismatch, rather
     than filtering anything.
"""
import csv
import io
import uuid

from django.db import IntegrityError, transaction
from datetime import timedelta
from django.db.models import Count, Q
from django.utils import timezone

from rest_framework import generics, status
from rest_framework.views import APIView
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination
from rest_framework.filters import SearchFilter
from core.ordering import StableOrderingFilter  # issue 5: id tiebreaker, see core/ordering.py
from collections import defaultdict
from rest_framework.generics import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.parsers import MultiPartParser
from apps.libraries.models import Library
from apps.books.models import Book
from .barcode import build_prefix, format_barcode, highest_sequence
from .bulk import bulk_update_grouped_by_fields

from core.permissions import (
    LibraryScopedQuerysetMixin,
    scope_queryset_to_library,
    get_user_library_id, IsAdminOrLibrarian,
)

from .models import BookCopy
from .serializers import (
    BookCopySerializer,
    BookCopyBulkUpdateItemSerializer,
    BookCopyCreateSpecSerializer,
    BookCopyImportRowSerializer,
)
from .filters import BookCopyFilter
from core.exports import ExportViewMixin
from .services import initial_status_error, manual_status_error
# sync_inventory_pairs, NOT sync_inventory_many / sync_inventory_for_copy:
# every view here syncs AFTER its own transaction has committed. At that
# point the copies are saved for good, so a failed sync must not turn the
# request into a 500 (the client would think nothing was saved and retry,
# creating the copies twice). sync_inventory_pairs logs the failure
# instead, and the nightly reconcile job repairs the counts.
# sync_inventory_batch does the same for MANY books in a few queries (one
# batched recount instead of ~8 queries per book); the views that touch
# many books at once (create, bulk update, import) use it.
from apps.inventory.services import sync_inventory_batch, sync_inventory_pairs

# What ?search= matches against (list AND export, so both stay the same).
# Each word must appear somewhere in at least one of these ("contains",
# case-insensitive). The library NAME was removed on purpose: a librarian
# only ever sees their own library's copies, so it matched all of them or
# none, and an admin picks a library with ?library=<id> (indexed) instead.
# It also cost a JOIN to the library table on every search.
COPY_SEARCH_FIELDS = ['barcode', 'book__title', 'shelf_location']

# The only columns a bulk-update request may touch.
BULK_UPDATABLE_FIELDS = ('status', 'condition', 'shelf_location', 'acquired_at')
# Total rows across the whole request (after quantity expansion), not
# just the number of items in the array.
MAX_TOTAL_COPIES_PER_REQUEST = 500


class BookCopyPagination(PageNumberPagination):
    """?page= / ?page_size= (client-overridable, capped by max_page_size)."""
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


class BookCopyListView(LibraryScopedQuerysetMixin, generics.ListAPIView):
    """
    GET /api/book-copies/

    - ?search=term            -> OR across search_fields
    - ?search=term1 term2     -> AND across terms (space-separated)
    - ?status=&condition=&library=&book_name=  -> filters, ANDed (see filters.py)
    - ?ordering=acquired_at | -acquired_at | created_at | -created_at
    All combinable, e.g. ?search=potter&status=available&ordering=-acquired_at&page=2

    LIBRARY SCOPING (pattern A): LibraryScopedQuerysetMixin is listed
    FIRST in the base classes, so its get_queryset() override runs
    before ListAPIView's own filtering/pagination machinery uses it.
    `library_lookup` isn't set below because BookCopy has a direct
    `library` FK — the mixin's default ('library_id') is already
    correct here. A librarian only ever sees/paginates through their
    own library's copies; admins see every library's.
    """

    permission_classes = [IsAdminOrLibrarian]

    # select_related avoids N+1 queries when the serializer reads
    # library_name / book_title.
    queryset = BookCopy.objects.select_related('library', 'book').all()

    serializer_class = BookCopySerializer
    pagination_class = BookCopyPagination

    # StableOrderingFilter adds the copy's id after whatever sort is used,
    # so copies with the same date keep one fixed order and paging never
    # repeats or skips one (see core/ordering.py).
    filter_backends = [DjangoFilterBackend, SearchFilter, StableOrderingFilter]
    filterset_class = BookCopyFilter
    search_fields = COPY_SEARCH_FIELDS
    ordering_fields = ['acquired_at', 'created_at']
    # Newest first; becomes ORDER BY created_at DESC, id DESC. The index
    # in sql/book_copies_list_indexes.sql matches exactly this order.
    ordering = ['-created_at']


class BookCopyDetailView(LibraryScopedQuerysetMixin, generics.RetrieveAPIView):
    """
    GET /api/book-copies/<identifier>/

    <identifier> is EITHER a copy's UUID or its barcode — same endpoint
    either way. This is what a "scan a barcode" screen calls: scan ->
    GET this URL with the scanned string -> prefill the screen.

    Both are unique columns, so either lookup is a single indexed
    query — no meaningful cost difference between the two paths.

    LIBRARY SCOPING (pattern A, worth noticing specifically here):
    get_object() below calls self.get_queryset() itself, and that's
    STILL the mixin's scoped version — Python's method resolution
    order means self.get_queryset() always finds the mixin's override,
    no matter which method calls it. So a librarian scanning another
    library's barcode gets a clean 404 (get_object_or_404 finds
    nothing in the scoped queryset) rather than someone else's copy
    details, with no extra code needed in get_object() itself.
    """

    permission_classes = [IsAdminOrLibrarian]

    queryset = BookCopy.objects.select_related('library', 'book').all()
    serializer_class = BookCopySerializer

    def get_object(self):
        identifier = self.kwargs['identifier']
        queryset = self.filter_queryset(self.get_queryset())

        # Not a UUID (e.g. "9780132350884-MAIN-0001") -> it can only be a
        # barcode: one query.
        #
        # UUID-shaped -> it is USUALLY a copy id, but a custom barcode can
        # also look like a UUID (e.g. labels printed by an older system).
        # The old code only tried the id, so such a barcode could never be
        # scanned (404). Now: try the id first, then the barcode. Both are
        # unique, indexed lookups, and the second one only runs when the
        # first finds nothing. Both use the SCOPED queryset, so another
        # library's copy is still a 404.
        try:
            uuid.UUID(identifier)
            looks_like_id = True
        except ValueError:
            looks_like_id = False

        obj = queryset.filter(pk=identifier).first() if looks_like_id else None
        if obj is None:
            obj = get_object_or_404(queryset, barcode=identifier)
        self.check_object_permissions(self.request, obj)
        return obj


def _next_free_sequences(prefixes, library_pks):
    """
    {prefix: next free sequence number} for every barcode prefix, with
    ONE query.

    Fetches every barcode in the involved libraries that starts with any
    of the prefixes (WHERE library_id IN (...) AND (barcode LIKE 'p1-%'
    OR barcode LIKE 'p2-%' ...)), then groups them by prefix in Python.
    A generated barcode is '<prefix>-<NNNN>', so everything before the
    LAST '-' is its prefix. highest_sequence() then ignores anything that
    isn't '<prefix>-<digits>' (custom barcodes), exactly as before.
    """
    if not prefixes:
        return {}
    matches_any_prefix = Q()
    for prefix in prefixes:
        matches_any_prefix |= Q(barcode__startswith=f'{prefix}-')
    barcodes_by_prefix = defaultdict(list)
    for barcode in (
        BookCopy.objects
        .filter(library_id__in=library_pks)
        .filter(matches_any_prefix)
        .values_list('barcode', flat=True)
    ):
        barcodes_by_prefix[barcode.rsplit('-', 1)[0]].append(barcode)
    return {
        prefix: highest_sequence(barcodes_by_prefix.get(prefix, ()), prefix) + 1
        for prefix in prefixes
    }


class BookCopyCreateView(APIView):
    """
    POST /api/book-copies/add/

    Body: one spec object, or an array of specs:
        {"library": "<uuid>", "book": "<uuid>", "quantity": 5}
        {"library": "<uuid>", "book": "<uuid>", "barcode": "MY-CUSTOM-1"}

    HOW BARCODES ARE CHOSEN
    -----------------------
    * A spec with an explicit `barcode` (only allowed when quantity is
      1) uses exactly that barcode.
    * Otherwise barcodes are generated as
      '<ISBN-or-slug>-<LIBRARY_CODE>-<NNNN>', continuing from the
      HIGHEST sequence already used for that prefix (see barcode.py
      for why "highest + 1" and not "count + 1").

    HOW IT STAYS SAFE UNDER CONCURRENCY
    -----------------------------------
    Two requests creating copies for the same library at the same
    moment could both read "highest = 5" and both try to insert
    "-0006". To prevent that, every Library row involved is LOCKED
    inside a transaction, so the second request waits until the first
    has committed and then sees the updated numbers.

    The lock is on the Library row (owned by ONE tenant), never on the
    shared Book row, so different libraries never wait on each other.
    """

    permission_classes = [IsAdminOrLibrarian]

    def post(self, request, *args, **kwargs):
        is_batch_request = isinstance(request.data, list)
        specs_data = request.data if is_batch_request else [request.data]

        if len(specs_data) == 0:
            return Response(
                {'detail': 'The array must contain at least one item.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        spec_serializer = BookCopyCreateSpecSerializer(data=specs_data, many=True)
        spec_serializer.is_valid(raise_exception=True)
        specs = spec_serializer.validated_data

        # ---- Do the libraries and books exist? ONE query each. ----
        # The serializer only checks that `library`/`book` are well-formed
        # UUIDs. It used to use PrimaryKeyRelatedField, which runs one
        # SELECT per item and per field: 200 queries for 100 items. Here
        # every id is looked up at once (in_bulk = WHERE pk IN (...)), and
        # a missing one gets the SAME per-item 400 error as before.
        libraries_by_pk = Library.objects.in_bulk({spec['library'] for spec in specs})
        books_by_pk = Book.objects.in_bulk({spec['book'] for spec in specs})
        item_errors = []
        for spec in specs:
            errors = {}
            for field, found in (('library', libraries_by_pk), ('book', books_by_pk)):
                if spec[field] not in found:
                    errors[field] = [f'Invalid pk "{spec[field]}" - object does not exist.']
            item_errors.append(errors)
        if any(item_errors):
            return Response(item_errors, status=status.HTTP_400_BAD_REQUEST)
        # From here on spec['library'] / spec['book'] are model objects,
        # exactly as PrimaryKeyRelatedField used to provide them.
        for spec in specs:
            spec['library'] = libraries_by_pk[spec['library']]
            spec['book'] = books_by_pk[spec['book']]

        # ---- Library scoping (pattern C): a librarian may only create
        # copies for their own library. Admins (None) may use any. ----
        requesting_user_library_id = get_user_library_id(request.user)
        if requesting_user_library_id is not None:
            mismatched_specs = [
                spec for spec in specs
                if spec['library'].library_id != requesting_user_library_id
            ]
            if mismatched_specs:
                return Response(
                    {'detail': 'You can only create book copies for your own library.'},
                    status=status.HTTP_403_FORBIDDEN,
                )

        total_requested = sum(spec['quantity'] for spec in specs)
        if total_requested > MAX_TOTAL_COPIES_PER_REQUEST:
            return Response(
                {
                    'detail': (
                        f'Cannot create more than {MAX_TOTAL_COPIES_PER_REQUEST} '
                        f'book copies in a single request (requested {total_requested}).'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ---- Explicit barcodes: check them up front. ----
        # An empty string means "no barcode given" (auto-generate).
        explicit_barcodes = [spec['barcode'] for spec in specs if spec.get('barcode')]

        if len(explicit_barcodes) != len(set(explicit_barcodes)):
            return Response(
                {'detail': 'The same barcode appears more than once in the request.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if explicit_barcodes:
            # ONE query for all of them. Deliberately NOT library-scoped:
            # barcodes are unique across the whole system, so a barcode
            # used by ANY library is unavailable.
            already_used = sorted(
                BookCopy.objects
                .filter(barcode__in=explicit_barcodes)
                .values_list('barcode', flat=True)
            )
            if already_used:
                return Response(
                    {
                        'detail': 'One or more barcodes are already in use.',
                        'barcodes': already_used,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        library_pks = sorted({spec['library'].pk for spec in specs})

        try:
            with transaction.atomic():
                # Lock every involved Library row in a fixed order
                # (sorted by pk) so two overlapping requests can never
                # deadlock by grabbing the same rows in opposite orders.
                #
                # no_key=True -> "FOR NO KEY UPDATE" instead of "FOR
                # UPDATE". Two creators for the SAME library still wait
                # for each other, but unrelated inserts that merely
                # reference this library (a new member, an inventory
                # row, ...) are NOT blocked. Plain FOR UPDATE blocks
                # those too, because Postgres foreign-key checks take a
                # weak lock on the parent row.
                #
                # Use the freshly locked rows (not the copies read
                # during validation) so `code` is current.
                locked_libraries = {
                    library.pk: library
                    for library in (
                        Library.objects
                        .select_for_update(no_key=True)
                        .filter(pk__in=library_pks)
                        .order_by('pk')
                    )
                }

                # Next free sequence number per prefix. Keyed by PREFIX
                # (not by book) so two different books that happen to
                # share a prefix draw from ONE counter. Worked out for
                # every prefix in the request with ONE query (it used to
                # be one query per prefix), AFTER the library locks
                # above, so no other creator can add numbers meanwhile.
                def prefix_for(spec):
                    book = spec['book']
                    return build_prefix(
                        isbn=book.isbn_13 or book.isbn_10,
                        title=book.title,
                        # The Library field is `library_code` (there is no
                        # `code`). This used to read library.code, which
                        # crashed every create without a typed barcode
                        # with a 500 (see AutoBarcodeTests).
                        library_code=locked_libraries[spec['library'].pk].library_code,
                    )

                next_sequence_by_prefix = _next_free_sequences(
                    {prefix_for(spec) for spec in specs if not spec.get('barcode')},
                    library_pks,
                )
                new_copies = []

                for spec in specs:
                    library = locked_libraries[spec['library'].pk]
                    book = spec['book']

                    # Fields the caller may set; anything omitted falls
                    # back to the model default (available / new).
                    shared_fields = {
                        field: spec[field]
                        for field in ('status', 'condition', 'shelf_location')
                        if field in spec
                    }
                    # bulk_create skips save(), so acquired_at must be
                    # set explicitly here.
                    acquired_at = spec.get('acquired_at') or timezone.now()

                    # -- Explicit barcode: use it as-is, consume no number.
                    if spec.get('barcode'):
                        new_copies.append(BookCopy(
                            library=library, book=book,
                            barcode=spec['barcode'],
                            acquired_at=acquired_at, **shared_fields,
                        ))
                        continue

                    # -- Auto-generated barcodes.
                    prefix = prefix_for(spec)

                    for _ in range(spec['quantity']):
                        sequence = next_sequence_by_prefix[prefix]
                        next_sequence_by_prefix[prefix] = sequence + 1
                        new_copies.append(BookCopy(
                            library=library, book=book,
                            barcode=format_barcode(prefix, sequence),
                            acquired_at=acquired_at, **shared_fields,
                        ))

                # ONE INSERT for every copy in the request.
                BookCopy.objects.bulk_create(new_copies)

        except IntegrityError:
            # Backstop: the checks above make a barcode clash very
            # unlikely, but if something else slipped a conflicting
            # barcode in (e.g. a direct SQL insert), answer with a
            # clean error instead of a 500. The transaction has already
            # rolled back, so nothing was saved.
            return Response(
                {'detail': 'A barcode conflict occurred. Nothing was created; please retry.'},
                status=status.HTTP_409_CONFLICT,
            )

        # ---- Sync inventory for every (library, book) pair this
        # request touched. Deliberately OUTSIDE the transaction.atomic()
        # block above: sync_inventory() opens its own atomic block per
        # pair (see inventory/services.py), and nesting it inside the
        # Library-row lock we just released would mean holding that
        # lock longer than necessary. Running it after commit also
        # means a slow inventory sync can never make the Library-row
        # lock (which blocks other creators for this library) last any
        # longer than the INSERT itself did.
        #
        # A set() collapses e.g. "50 copies of the same book" down to
        # ONE sync call instead of 50 identical ones.
        touched_pairs = {(copy.library_id, copy.book_id) for copy in new_copies}
        # One batched recount for every book (logs, never raises).
        sync_inventory_batch(touched_pairs)

        # `new_copies` already hold their library and book objects, so
        # serializing them triggers no extra queries.
        response_serializer = BookCopySerializer(new_copies, many=True)

        if not is_batch_request and len(new_copies) == 1:
            return Response(response_serializer.data[0], status=status.HTTP_201_CREATED)

        return Response(response_serializer.data, status=status.HTTP_201_CREATED)


class BookCopyUpdateSerializer(BookCopySerializer):
    """
    Used only by BookCopyUpdateView (PUT/PATCH on a single copy).

    Same fields as BookCopySerializer, but `library`, `book` and
    `barcode` are additionally read-only here:

    - `library` must stay fixed after creation. A barcode bakes in
      the owning library's code (see barcode.py), so silently moving
      a copy to another library through this endpoint would leave a
      barcode that lies about which library the copy belongs to.
      Transferring a copy between libraries should be a deliberate
      operation of its own, not a side effect of an ordinary update.
    - `book` must stay fixed for the same reason: the barcode also
      encodes the ORIGINAL book's ISBN/title slug.
    - `barcode` must stay fixed once created. `BookCopy.save()` no
      longer auto-generates one (see models.py), so leaving this
      writable would let `PATCH {"barcode": ""}` silently save an
      empty barcode, and an arbitrary new value could collide with
      the sequence numbers the create/import views hand out.
    """

    class Meta(BookCopySerializer.Meta):
        read_only_fields = BookCopySerializer.Meta.read_only_fields + [
            'library', 'book', 'barcode',
        ]


class BookCopyUpdateView(LibraryScopedQuerysetMixin, generics.UpdateAPIView):
    """
    PUT (full) / PATCH (partial) /api/book-copies/<pk>/update/

    LIBRARY SCOPING (pattern A): the mixin scopes the queryset — a
    librarian PATCHing another library's <pk> gets a 404 (the row
    isn't in their scoped queryset), never a chance to edit it.

    `library`, `book` and `barcode` are read-only on this endpoint —
    see BookCopyUpdateSerializer above for why.
    """

    permission_classes = [IsAdminOrLibrarian]
    queryset = BookCopy.objects.all()
    serializer_class = BookCopyUpdateSerializer
    lookup_field = 'pk'

    def perform_update(self, serializer):
        """
        Writes ONLY the columns whose value actually changed, on a row
        locked for this request.

        WHAT THE OLD CODE DID WRONG: serializer.save() rewrites EVERY
        column from the copy it loaded at the start of the request. If a
        checkout or return changed the copy's status in the meantime, a
        PATCH that only meant to change shelf_location wrote the OLD
        status back, undoing that change (e.g. a copy out on loan
        showing as 'available').

        WHAT THIS DOES:
          1. Lock the row (FOR NO KEY UPDATE OF "book_copies": only this
             row, and the weaker lock that doesn't block loans or
             reservations that merely point at it).
          2. Compare the request's values with the FRESHLY LOCKED row
             and save(update_fields=...) only the ones that differ. If
             nothing differs, nothing is written at all.
          3. Sync inventory AFTER the commit, and only if `status`
             changed (the counts depend on nothing else), so the
             title's inventory row is not locked together with this one.
        """
        wanted = serializer.validated_data  # only the fields the request sent

        with transaction.atomic():
            copy = (
                BookCopy.objects.select_for_update(of=('self',), no_key=True)
                .get(pk=serializer.instance.pk)
            )
            changed = [field for field, value in wanted.items() if getattr(copy, field) != value]

            # R3: is this status change allowed BY HAND? Checked against
            # the LOCKED row, so a checkout that committed a moment ago is
            # seen. 409 (conflict with the copy's current state); nothing
            # has been written yet, so leaving the block just commits an
            # empty transaction.
            if 'status' in changed:
                error = manual_status_error(copy.status, wanted['status'])
                if error:
                    exception = APIException(error)
                    exception.status_code = status.HTTP_409_CONFLICT
                    raise exception

            for field in changed:
                setattr(copy, field, wanted[field])
            if changed:
                copy.save(update_fields=changed)

        # DRF builds the response from serializer.instance, so point it
        # at the row we actually wrote (it includes any concurrent change
        # we deliberately did not overwrite).
        serializer.instance = copy

        if 'status' in changed:
            # The change is already committed; a failed sync is logged,
            # not answered with a 500 (see the import at the top).
            sync_inventory_pairs({(copy.library_id, copy.book_id)})


MAX_BULK_UPDATE_SIZE = 1000


class BookCopyBulkUpdateView(APIView):
    """
    PATCH /api/book-copies/bulk-update/

    Updates many rows at once, restricted to status/condition/
    shelf_location/acquired_at. APIView (not a generic view) since the
    request body is a LIST of {id, ...fields} rather than one <pk>.

    Body: [{"id": "<uuid>", "status": "borrowed"}, ...]

    LIBRARY SCOPING (pattern B): a plain APIView has no get_queryset()
    for LibraryScopedQuerysetMixin to hook into, so
    scope_queryset_to_library() is called directly, right where the
    queryset is built below. Because the lookup happens BEFORE the
    "missing ids" check, a librarian who lists another library's copy
    id gets the same "not found" response as a genuinely bad id —
    scoping and validation share one error path, rather than leaking
    "that id exists, just not for you" through a different message.

    EFFICIENCY: the actual UPDATE is done with bulk_update() instead of
    a per-row save() loop, collapsing up to N individual UPDATE
    statements into a small, fixed number of batched statements.

    AVOIDING LOST UPDATES: bulk_update() writes *every* field listed
    in `fields=` for *every* row it's given — not just the fields that
    changed. An earlier version of this view worked around that by
    backfilling each row's untouched fields with their *current*
    value before calling bulk_update(). That has a race condition: if
    another request changes one of those "untouched" fields between
    this view reading the row and its bulk_update() call firing (e.g.
    a member checks the copy out, flipping `status`), that change is
    silently overwritten — even though this request never touched
    `status`.

    Instead, rows are grouped by exactly WHICH fields they changed
    (see bulk.py), and one bulk_update() call is issued per group,
    naming only that group's fields. A field this request never
    touched can then never appear in ANY bulk_update() call, so it can
    never be overwritten — regardless of what changes concurrently.

    NOTE: bulk_update() does NOT call Model.save() and does NOT fire
    pre_save / post_save signals. If anything downstream listens for
    BookCopy saves (audit logs, cache invalidation, denormalized
    counters), it must be triggered manually after the call.
    """

    permission_classes = [IsAdminOrLibrarian]

    def patch(self, request, *args, **kwargs):
        # ---- 1. Cheap guard: reject oversized batches up front. ----
        if len(request.data) > MAX_BULK_UPDATE_SIZE:
            return Response(
                {
                    'detail': (
                        f'Batch too large. Max is '
                        f'{MAX_BULK_UPDATE_SIZE} items per request.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ---- 2. Validate each item's shape. ----
        # Only the four allowed fields exist on the serializer, so
        # nothing else can sneak through.
        item_serializer = BookCopyBulkUpdateItemSerializer(
            data=request.data, many=True
        )
        item_serializer.is_valid(raise_exception=True)
        items = item_serializer.validated_data

        # ---- 3. Reject duplicate ids outright rather than guessing. ----
        requested_ids = [item['id'] for item in items]
        if len(requested_ids) != len(set(requested_ids)):
            return Response(
                {'detail': 'Duplicate id values found in the request body.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        rows_to_write = []
        with transaction.atomic():
            # ---- 4. One query for all rows, scoped to the requester's
            # library (untouched for admins), LOCKED — then check every id
            # actually matched.
            #
            # CHANGED (R3): the rows used to be read WITHOUT a lock, before
            # the transaction. The status check below must see the copy's
            # CURRENT status (a checkout may have just committed), so the
            # rows are now locked first: FOR NO KEY UPDATE OF "book_copies"
            # (only these rows, and the weaker lock that doesn't block
            # loans/reservations that merely point at them), ORDER BY id
            # so two bulk requests always lock in the same order and can't
            # deadlock.
            # select_related: the response below shows library_name and
            # book_title for every copy. Without it, Django fetched each
            # copy's library and book separately when the serializer asked
            # for them: 2 extra queries per copy (2,000 for 1,000 copies,
            # about 1 s). With it they come in this same query (a JOIN).
            # of=('self',) still locks ONLY the book_copies rows; the
            # joined library and book rows are just read.
            existing_copies = scope_queryset_to_library(
                BookCopy.objects
                .select_related('library', 'book')
                .select_for_update(of=('self',), no_key=True)
                .filter(id__in=requested_ids)
                .order_by('pk'),
                request.user,
            )
            copies_by_id = {copy.id: copy for copy in existing_copies}

            missing_ids = set(requested_ids) - set(copies_by_id.keys())
            if missing_ids:
                return Response(
                    {
                        'detail': 'One or more book copies were not found.',
                        'missing_ids': [str(missing_id) for missing_id in missing_ids],
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # ---- 4b. R3: is every status change allowed BY HAND? ----
            # All-or-nothing, like the rest of this endpoint: one refused
            # item refuses the batch, and every refused item is listed so
            # the screen can show them all at once. Nothing written yet.
            status_errors = []
            for item in items:
                if 'status' not in item:
                    continue
                error = manual_status_error(copies_by_id[item['id']].status, item['status'])
                if error:
                    status_errors.append({'id': str(item['id']), 'error': error})
            if status_errors:
                return Response(
                    {
                        'detail': 'One or more copies cannot be changed. Nothing was changed.',
                        'errors': status_errors,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            # ---- 5. Apply only the CHANGED fields in memory, then flush. ----
        # atomic() = all-or-nothing if something goes wrong mid-batch.
        #
        # Each row's untouched fields are left completely alone — not
        # read, not reassigned. `touched_fields` records exactly which
        # attributes this row is changing, so bulk_update_grouped_by_
        # fields() can group rows by that signature and never write a
        # field this request didn't ask to change (see bulk.py).
            for item in items:
                copy = copies_by_id[item['id']]
                touched_fields = set(BULK_UPDATABLE_FIELDS) & item.keys()
                # Re-sending the current status is allowed but is not a
                # change: don't write it, and don't sync inventory for it.
                if 'status' in touched_fields and item['status'] == copy.status:
                    touched_fields.discard('status')

                for field_name in touched_fields:
                    setattr(copy, field_name, item[field_name])

                rows_to_write.append((copy, touched_fields))

            bulk_update_grouped_by_fields(BookCopy, rows_to_write)

        # ---- 6. Sync inventory for pairs whose STATUS actually changed. ----
        # total/available/borrowed/reserved only depend on `status`, so
        # a request that only touched e.g. shelf_location needs no sync
        # at all. Outside transaction.atomic() for the same reason as
        # the create view: sync_inventory() manages its own per-pair
        # transaction and shouldn't extend how long this view's locks
        # (implicit, from the UPDATE statements above) are held.
        touched_pairs = {
            (copy.library_id, copy.book_id)
            for copy, touched_fields in rows_to_write
            if 'status' in touched_fields
        }
        sync_inventory_batch(touched_pairs)  # batched; logs, never raises

        # ---- 7. Serialize the in-memory objects we just updated. ----
        response_serializer = BookCopySerializer(
            copies_by_id.values(), many=True
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)


class BookCopyExportView(ExportViewMixin, LibraryScopedQuerysetMixin, generics.GenericAPIView):
    """
    GET /api/book-copies/export/?format=csv|json

    Reuses the list endpoint's filtering/search/ordering, e.g.:
        ?status=available&library=<uuid>&format=csv

    LIBRARY SCOPING (pattern A): the mixin scopes get_queryset(), and
    export() calls self.get_queryset() via filter_queryset() same as
    ListAPIView does internally — so a librarian's CSV/JSON export only
    ever contains their own library's copies, admins get every library's.

    CHANGED (R5): the streaming, the formula guard, the BOM and the
    `?format=` fix used to live in this class. They moved, unchanged, to
    core/exports.py (ExportViewMixin) so the borrow export shares them,
    and the shared code adds a row cap. The unused _EchoBuffer and
    _write_row leftovers were removed with them.

    Because the response is streamed, a mid-stream failure cannot be
    turned into a clean error response — the client has already received
    earlier chunks. Acceptable trade-off for a read-only export.
    """

    permission_classes = [IsAdminOrLibrarian]

    queryset = BookCopy.objects.select_related('library', 'book').all()
    serializer_class = BookCopySerializer

    filter_backends = [DjangoFilterBackend, SearchFilter, StableOrderingFilter]
    filterset_class = BookCopyFilter
    search_fields = COPY_SEARCH_FIELDS
    ordering_fields = ['acquired_at', 'created_at']
    ordering = ['-created_at']

    # Explicit column set/order for the exported file, kept stable
    # even if the serializer's fields change later.
    EXPORT_FIELDS = [
        'id', 'library', 'library_name', 'book', 'book_title',
        'barcode', 'status', 'condition', 'shelf_location',
        'acquired_at', 'created_at',
    ]
    EXPORT_FILENAME = 'book_copies_export'

    def get(self, request, *args, **kwargs):
        return self.export(request)


MAX_IMPORT_ROWS = 10_000
MAX_IMPORT_FILE_BYTES = 10 * 1024 * 1024  # 10 MB


class _ImportRaced(Exception):
    """
    Raised inside the import's transaction when a copy's status changed
    between the import's first (unlocked) check and its write. Raising
    rolls the whole import back; the view answers 409 "please retry".
    """


class BookCopyImportView(APIView):
    """
    POST /api/book-copies/import/ — CSV upload (multipart/form-data,
    field "file"). Required columns: library, book, barcode. Optional:
    status, condition, shelf_location, acquired_at.

    Upsert by barcode: existing row -> update, unmatched -> create.
    Best-effort: a bad row is reported in `errors` and skipped; it does
    NOT stop the good rows from being saved.

    THE FIVE PHASES (everything is batched — no per-row queries)
      1. Parse + validate every row in Python (no database).
      2. One lookup for the barcodes that already exist.
      3. One lookup each for the libraries and books mentioned.
      4. Sort the valid rows into "create" and "update" lists.
      5. Write everything in ONE transaction.

    LIBRARY SCOPING (patterns B + C together):
      B) the "does this barcode already exist" lookup is scoped, so a
         librarian's CSV can't silently edit another library's copy.
      C) on CREATE, the row's own `library` column is validated
         against the requester's library.

    A row is reported as an error (instead of crashing the request) if:
      - a value is invalid (unknown status, bad date, too long, ...)
      - the same barcode appears earlier in the same CSV
      - the library or book doesn't exist
      - a librarian names a library other than their own
      - a NEW barcode is already used by a copy the librarian can't see
        (barcodes are unique across ALL libraries)
      - an EXISTING barcode's row names a different library or book than
        the copy has (a copy's library and book are permanent)

    If a concurrent request changes the data between our checks and our
    write (rare), the whole import is rolled back and answered with
    409 so the caller can safely retry.
    """

    permission_classes = [IsAdminOrLibrarian]

    parser_classes = [MultiPartParser]

    REQUIRED_COLUMNS = ('library', 'book', 'barcode')
    # Columns applied on create/update if present and non-empty.
    OPTIONAL_COLUMNS = ('status', 'condition', 'shelf_location', 'acquired_at')

    @staticmethod
    def _flatten_errors(serializer_errors):
        """DRF reports {'status': [ErrorDetail(...), ...]}. Flatten each
        list to a single readable string: {'status': '...'}."""
        return {
            field: ' '.join(str(message) for message in messages)
            for field, messages in serializer_errors.items()
        }

    def post(self, request, *args, **kwargs):
        uploaded_file = request.FILES.get('file')
        if uploaded_file is None:
            return Response(
                {'detail': "No file uploaded. Send it as multipart/form-data under the key 'file'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not uploaded_file.name.lower().endswith('.csv'):
            return Response(
                {'detail': 'Only .csv files are supported.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if uploaded_file.size > MAX_IMPORT_FILE_BYTES:
            return Response(
                {
                    'detail': (
                        f'File too large. Max is '
                        f'{MAX_IMPORT_FILE_BYTES // (1024 * 1024)} MB.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # utf-8-sig strips a BOM if present (common with Excel exports).
        try:
            decoded_content = uploaded_file.read().decode('utf-8-sig')
        except UnicodeDecodeError:
            return Response(
                {'detail': 'File must be UTF-8 encoded.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        reader = csv.DictReader(io.StringIO(decoded_content))

        missing_columns = set(self.REQUIRED_COLUMNS) - set(reader.fieldnames or [])
        if missing_columns:
            return Response(
                {'detail': f'CSV is missing required column(s): {sorted(missing_columns)}'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_rows = list(reader)
        if len(raw_rows) > MAX_IMPORT_ROWS:
            return Response(
                {
                    'detail': (
                        f'CSV has too many rows ({len(raw_rows)}). '
                        f'Max is {MAX_IMPORT_ROWS}.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        requesting_user_library_id = get_user_library_id(request.user)
        errors = []

        # ------------------------------------------------------------------
        # PHASE 1: Validate every row in Python. No database access yet.
        # ------------------------------------------------------------------
        # Row numbers start at 2 (row 1 is the header) so error messages
        # match the line numbers the user sees in their spreadsheet.
        parsed_rows = []
        seen_barcodes = set()

        for row_number, row in enumerate(raw_rows, start=2):
            # Keep only NON-EMPTY cells. For optional columns a blank
            # cell means "leave unchanged", so it must not be validated
            # or written.
            cleaned = {}
            for column in self.REQUIRED_COLUMNS + self.OPTIONAL_COLUMNS:
                value = (row.get(column) or '').strip()
                if value:
                    cleaned[column] = value

            row_serializer = BookCopyImportRowSerializer(data=cleaned)
            if not row_serializer.is_valid():
                errors.append({
                    'row': row_number,
                    'barcode': cleaned.get('barcode'),
                    'errors': self._flatten_errors(row_serializer.errors),
                })
                continue

            # validated_data holds REAL Python types now (UUID objects,
            # timezone-aware datetimes), not raw strings.
            data = row_serializer.validated_data
            barcode = data['barcode']

            # The same barcode twice in one file would make the second
            # INSERT violate the unique constraint and sink the whole
            # batch, so catch it here for creates AND updates alike.
            if barcode in seen_barcodes:
                errors.append({
                    'row': row_number,
                    'barcode': barcode,
                    'errors': {'barcode': 'Duplicate barcode in CSV.'},
                })
                continue
            seen_barcodes.add(barcode)

            parsed_rows.append({'row_number': row_number, 'data': data})

        # ------------------------------------------------------------------
        # PHASE 2: Which barcodes already exist?
        # ------------------------------------------------------------------
        all_barcodes = [parsed['data']['barcode'] for parsed in parsed_rows]

        # (a) Copies this user is ALLOWED to see/edit -> update candidates.
        existing_by_barcode = {
            copy.barcode: copy
            # select_related: phase 4 names the copy's real library and
            # book in an error message when a row disagrees with them,
            # and this avoids one extra query per such row.
            for copy in scope_queryset_to_library(
                BookCopy.objects.select_related('library', 'book')
                .filter(barcode__in=all_barcodes),
                request.user,
            )
        }

        # (b) Barcodes that exist but BELONG TO ANOTHER LIBRARY. A
        # librarian can't update those, and can't create them either
        # (barcodes are unique system-wide). Without this check the
        # INSERT would violate the unique constraint and fail the whole
        # import. Only barcodes not already found in (a) need checking,
        # and admins can see everything so they skip this entirely.
        # This query is deliberately NOT scoped; we only read barcode
        # strings from it, never the other library's data.
        taken_by_another_library = set()
        if requesting_user_library_id is not None:
            unseen_barcodes = [b for b in all_barcodes if b not in existing_by_barcode]
            if unseen_barcodes:
                taken_by_another_library = set(
                    BookCopy.objects
                    .filter(barcode__in=unseen_barcodes)
                    .values_list('barcode', flat=True)
                )

        # ------------------------------------------------------------------
        # PHASE 3: ONE lookup each for libraries and books.
        # ------------------------------------------------------------------
        # The serializer already turned these cells into UUID objects, so
        # they match the model's primary keys directly (this also removes
        # a subtle bug where an UPPERCASE uuid string would never have
        # matched the lowercase str(pk) used as a dictionary key before).
        libraries_by_id = {
            library.pk: library
            for library in Library.objects.filter(
                pk__in={parsed['data']['library'] for parsed in parsed_rows}
            )
        }
        books_by_id = {
            book.pk: book
            for book in Book.objects.filter(
                pk__in={parsed['data']['book'] for parsed in parsed_rows}
            )
        }

        # ------------------------------------------------------------------
        # PHASE 4: Sort valid rows into creates and updates (in memory).
        # ------------------------------------------------------------------
        to_create = []
        to_update = []

        for parsed in parsed_rows:
            row_number = parsed['row_number']
            data = parsed['data']
            barcode = data['barcode']

            library = libraries_by_id.get(data['library'])
            if library is None:
                errors.append({
                    'row': row_number, 'barcode': barcode,
                    'errors': {'library': 'Library not found.'},
                })
                continue

            book = books_by_id.get(data['book'])
            if book is None:
                errors.append({
                    'row': row_number, 'barcode': barcode,
                    'errors': {'book': 'Book not found.'},
                })
                continue

            existing_copy = existing_by_barcode.get(barcode)

            if existing_copy:
                # UPDATE. Scoping (pattern B) was already enforced by the
                # scoped lookup in phase 2: a librarian's dictionary only
                # contains their own library's copies.
                #
                # The row's `library` and `book` cells must AGREE with the
                # copy. A copy's library and book are permanent (see the
                # trigger in sql/book_copy_identity_lock.sql), so a row
                # that disagrees can't mean "move it": it is a mistake in
                # the file (wrong barcode, or wrong id pasted). This used
                # to be silently ignored and the row counted as "updated",
                # which hid the mistake; now it is a row error and the copy
                # is left untouched. Naming the copy's real library/book is
                # safe: the requester can already see this copy (scoped
                # lookup above). Comparing ids read without a lock is safe
                # too, because these two columns can never change.
                identity_errors = {}
                if existing_copy.library_id != library.pk:
                    identity_errors['library'] = (
                        f'This barcode belongs to a copy in library '
                        f'{existing_copy.library.library_code}. A copy cannot '
                        f'move to another library.'
                    )
                if existing_copy.book_id != book.pk:
                    identity_errors['book'] = (
                        f'This barcode belongs to a copy of '
                        f'"{existing_copy.book.title}". A copy cannot change '
                        f'to another book.'
                    )
                if identity_errors:
                    errors.append({
                        'row': row_number, 'barcode': barcode,
                        'errors': identity_errors,
                    })
                    continue

                # Only columns PRESENT in this row are set, and only
                # those are recorded as touched. Nothing here reads or
                # relies on an untouched column's current value, so a
                # concurrent change to a column this row didn't mention
                # can never be clobbered when this gets written — see
                # bulk.py for why that matters.
                touched_columns = set(self.OPTIONAL_COLUMNS) & data.keys()

                # R3: a status change must be allowed BY HAND. Re-sending
                # the current status (e.g. an export imported back
                # unchanged) is fine, but it isn't a change: drop it so it
                # is neither written nor triggers an inventory sync. This
                # check uses the UNLOCKED read from phase 2; phase 5
                # checks again on the locked rows.
                if 'status' in touched_columns:
                    if data['status'] == existing_copy.status:
                        touched_columns.discard('status')
                    else:
                        error = manual_status_error(existing_copy.status, data['status'])
                        if error:
                            errors.append({
                                'row': row_number, 'barcode': barcode,
                                'errors': {'status': error},
                            })
                            continue

                for column in touched_columns:
                    setattr(existing_copy, column, data[column])
                to_update.append((existing_copy, touched_columns))
                continue

            # CREATE. First, scoping (pattern C).
            if (
                requesting_user_library_id is not None
                and str(library.pk) != str(requesting_user_library_id)
            ):
                errors.append({
                    'row': row_number, 'barcode': barcode,
                    'errors': {'library': 'You can only import copies for your own library.'},
                })
                continue

            if barcode in taken_by_another_library:
                errors.append({
                    'row': row_number, 'barcode': barcode,
                    'errors': {'barcode': 'This barcode is already in use.'},
                })
                continue

            # R3: a brand-new copy has no loan and no hold, so it can't
            # start 'checked_out' or 'reserved'.
            if 'status' in data:
                error = initial_status_error(data['status'])
                if error:
                    errors.append({
                        'row': row_number, 'barcode': barcode,
                        'errors': {'status': error},
                    })
                    continue

            create_fields = {'library': library, 'book': book, 'barcode': barcode}
            for column in self.OPTIONAL_COLUMNS:
                if column in data:
                    create_fields[column] = data[column]

            # bulk_create skips Model.save(), so default acquired_at here.
            create_fields.setdefault('acquired_at', timezone.now())

            to_create.append(BookCopy(**create_fields))

        # ------------------------------------------------------------------
        # PHASE 5: Write everything inside ONE transaction.
        # ------------------------------------------------------------------
        created_count = 0
        updated_count = 0

        if to_create or to_update:
            involved_library_pks = sorted(
                {copy.library_id for copy in to_create}
                | {copy.library_id for copy, _touched in to_update}
            )
            try:
                with transaction.atomic():
                    # Lock the involved Library rows in a fixed order
                    # (sorted by pk -> no deadlocks). no_key=True is the
                    # lighter "FOR NO KEY UPDATE" lock: concurrent imports
                    # into the same library still queue up, but unrelated
                    # inserts that reference the library aren't blocked
                    # (see BookCopyCreateView for the full explanation).
                    list(
                        Library.objects
                        .select_for_update(no_key=True)
                        .filter(pk__in=involved_library_pks)
                        .order_by('pk')
                    )

                    # R3, second check: phase 4 judged the status
                    # changes from an UNLOCKED read. Lock the copies whose
                    # status this import changes (ORDER BY id: fixed lock
                    # order) and re-check against their current status. If
                    # a checkout or reservation changed one in between, the
                    # change may no longer be allowed: roll everything
                    # back and answer 409, like the barcode race below, so
                    # the caller simply retries (and then gets a normal
                    # per-row error for that copy).
                    status_changes = {
                        copy.pk: copy.status
                        for copy, touched in to_update if 'status' in touched
                    }
                    if status_changes:
                        current_statuses = dict(
                            BookCopy.objects
                            .select_for_update(of=('self',), no_key=True)
                            .filter(pk__in=status_changes)
                            .order_by('pk')
                            .values_list('pk', 'status')
                        )
                        for copy_pk, new_status in status_changes.items():
                            if manual_status_error(current_statuses.get(copy_pk), new_status):
                                raise _ImportRaced()

                    if to_create:
                        BookCopy.objects.bulk_create(to_create)
                        created_count = len(to_create)

                    if to_update:
                        # Grouped by which fields each row actually
                        # changed, so an untouched field is never
                        # written back — see bulk.py.
                        bulk_update_grouped_by_fields(BookCopy, to_update)
                        updated_count = len(to_update)

            except (IntegrityError, _ImportRaced):
                # Someone else created one of these barcodes between our
                # check in phase 2 and our INSERT, or changed the status of
                # a copy this import changes (see the R3 re-check above).
                # The transaction rolled back, so nothing was saved and a
                # retry is safe.
                return Response(
                    {
                        'detail': (
                            'The import conflicted with a concurrent change. '
                            'Nothing was saved; please retry.'
                        )
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            # ---- Sync inventory. Outside the transaction above for the
            # same reason as the other views: each sync_inventory() call
            # manages its own short transaction and shouldn't extend how
            # long the Library-row locks above are held.
            #
            # Every created copy changes a count (a brand-new copy is
            # always +1 to total and to whichever status it starts in),
            # so all of `to_create`'s pairs need a sync. An updated copy
            # only needs one if its `status` was among the columns this
            # CSV row actually touched.
            touched_pairs = {(copy.library_id, copy.book_id) for copy in to_create}
            touched_pairs |= {
                (copy.library_id, copy.book_id)
                for copy, touched_fields in to_update
                if 'status' in touched_fields
            }
            sync_inventory_batch(touched_pairs)  # batched; logs, never raises

        return Response(
            {
                'created': created_count,
                'updated': updated_count,
                'error_count': len(errors),
                'errors': errors,
            },
            status=status.HTTP_200_OK,
        )


class BookCopyStatisticsView(APIView):
    """
        Returns counts/breakdowns, not individual rows.
        GET /api/book-copies/stats/ — dashboard-style aggregate numbers,
        computed in the database (not by looping over rows in Python).

        LIBRARY SCOPING (pattern B): the base queryset is scoped once,
        at the very top, and every breakdown below (by_status,
        by_condition, by_library, the 30-day count, the missing-shelf
        count) is computed FROM that already-scoped queryset — so
        nothing past this first line needs to know or care about
        scoping. For a librarian, `by_library` naturally comes back as
        a single entry (their own); for an admin, every library shows.
    """

    permission_classes = [IsAdminOrLibrarian]

    def get(self, request, *args, **kwargs):
        queryset = scope_queryset_to_library(BookCopy.objects.all(), request.user)

        # timezone.now() (not datetime.now()) respects USE_TZ settings.
        thirty_days_ago = timezone.now() - timedelta(days=30)

        # ONE pass over the copies for every single-number answer.
        # Each Count(..., filter=Q(...)) becomes "COUNT(id) FILTER (WHERE
        # ...)" in SQL: Postgres reads each row once and adds it to every
        # counter whose condition it meets. This used to be 5 separate
        # queries (total, by status, by condition, last 30 days, missing
        # shelf), i.e. 5 passes over the same rows.
        counters = {'total_copies': Count('id')}
        for value, _label in BookCopy.STATUS_CHOICES:
            counters[f'status__{value}'] = Count('id', filter=Q(status=value))
        for value, _label in BookCopy.CONDITION_CHOICES:
            counters[f'condition__{value}'] = Count('id', filter=Q(condition=value))
        counters['copies_acquired_last_30_days'] = Count(
            'id', filter=Q(acquired_at__gte=thirty_days_ago)
        )
        # Q lets us OR two conditions (null or empty string).
        counters['copies_missing_shelf_location'] = Count(
            'id', filter=Q(shelf_location__isnull=True) | Q(shelf_location__exact='')
        )
        totals = queryset.aggregate(**counters)

        # Every status / condition is listed, with 0 when there are none,
        # so the frontend doesn't have to guess "missing" vs "zero".
        by_status = {
            value: totals[f'status__{value}'] for value, _label in BookCopy.STATUS_CHOICES
        }
        by_condition = {
            value: totals[f'condition__{value}'] for value, _label in BookCopy.CONDITION_CHOICES
        }

        # The second (and last) query: a list with one entry per library,
        # so it can't be part of the single-number pass above. Only
        # libraries with at least one copy show up, sorted by count desc.
        library_breakdown = (
            queryset
            .values('library__library_id', 'library__name')
            .annotate(count=Count('id'))
            .order_by('-count')
        )
        by_library = [
            {
                'library_id': row['library__library_id'],
                'library_name': row['library__name'],
                'count': row['count'],
            }
            for row in library_breakdown
        ]

        data = {
            'total_copies': totals['total_copies'],
            'by_status': by_status,
            'by_condition': by_condition,
            'by_library': by_library,
            'copies_acquired_last_30_days': totals['copies_acquired_last_30_days'],
            'copies_missing_shelf_location': totals['copies_missing_shelf_location'],
        }

        return Response(data)