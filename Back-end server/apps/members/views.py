import csv
import logging
import uuid
import hashlib
from datetime import timedelta
from functools import partial

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.db.models.functions import Lower
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import generics, filters, status as http_status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Member, MemberActivationToken, Status, Gender, MembershipType
from .serializers import (
    ACTIVATION_ONLY_BY_EMAIL,
    MemberSerializer, MemberActivationSerializer, contact_conflict_error,
    reserve_membership_numbers,
    MemberExportSerializer, MemberImportRowSerializer,
)
from .filters import MemberFilter
from .tasks import send_member_welcome_email_task, send_member_active_email_task
from apps.libraries.models import LIBRARY_INACTIVE_MESSAGE, Library
from core.exports import ExportViewMixin
from core.ordering import StableOrderingFilter
from core.permissions import (
    # IsAdminUser,
    IsAdminOrLibrarian,
    # IsSameUserOrAdmin,
    # IsSameUserOrAdminOrLibrarian,
)


def scoped_members_for(user):
    """
    Shared isolation rule, reused by list/statistics/export so they
    can never drift out of sync with each other:
    admins see all members, everyone else sees only their own library's.
    """
    if user.is_admin:
        return Member.objects.all()
    return Member.objects.filter(library_id=user.library_id)


class MemberPagination(PageNumberPagination):
    """Caps every members list query at 30 rows per page."""

    page_size = 30
    max_page_size = 30


class MemberListView(generics.ListAPIView):
    """
    GET /members/ -> list members.
    GET /members/?search=jane -> quick search: matches "jane" against
        name, membership_no, email, OR phone_number (single term).
    GET /members/?name=jane&email=doe -> advanced search: filters on
        specific fields, combined with AND. Any of name, membership_no,
        email, phone_number can be used together this way.
    GET /members/?membership_type=student&gender=female&status=active
        &created_at_after=2026-01-01&created_at_before=2026-06-01
        -> exact-match filters, combinable with the above.
    GET /members/?ordering=name or ?ordering=-created_at -> sort
        ("-" prefix means descending).

    Isolation: a librarian/admin only sees members belonging to their
    own library. Only an admin can see members across all libraries.
    Enforced in get_queryset() rather than trusting client input.
    """

    serializer_class = MemberSerializer
    permission_classes = [IsAdminOrLibrarian]
    pagination_class = MemberPagination

    # Backends run in order, each narrowing/reordering what the previous
    # one returned. All three operate on top of get_queryset(), so
    # isolation is never bypassed by search/filter/ordering params.
    # StableOrderingFilter (core/ordering.py) = DRF's OrderingFilter plus
    # a tiebreak on the primary key, so members with the same created_at
    # (an import saves many at once) keep one fixed order across pages.
    filter_backends = [filters.SearchFilter, DjangoFilterBackend, StableOrderingFilter]
    search_fields = ["name", "membership_no", "email", "phone_number"]
    filterset_class = MemberFilter

    # Fields a client is allowed to sort by. Whitelisted explicitly so a
    # client can't sort by a field we don't want exposed for ordering.
    ordering_fields = ["name", "membership_no", "created_at"]
    ordering = ["created_at"]  # default order when ?ordering= isn't given

    def get_queryset(self):
        queryset = scoped_members_for(self.request.user)

        # Default to active members only, unless the client explicitly
        # asked for a status. DjangoFilterBackend overrides this if
        # ?status= is present in the request. ?needs_resend= also turns
        # the default off: it is about inactive members, so hiding them
        # first would always give an empty list.
        params = self.request.query_params
        if "status" not in params and "needs_resend" not in params:
            queryset = queryset.filter(status=Status.ACTIVE)

        return queryset


logger = logging.getLogger(__name__)


def _create_activation_link(member):
    """
    Saves a new activation link (MemberActivationToken) for `member` and
    returns the confirmation URL to email them. Used by MemberCreateView
    and ResendMemberActivationView. Call it inside the same transaction
    as any other write it belongs with, and queue the email AFTER that
    transaction (see _queue_task).
    """
    # If this member already had an unused token from a previous call
    # (e.g. this is a resend), invalidate it first so only the newest
    # link actually works — otherwise an old, previously-emailed link
    # would still be valid alongside the new one.
    MemberActivationToken.objects.filter(member=member, is_used=False).update(
        is_used=True
    )

    token, confirmation_url = _build_activation(member)
    token.save()
    return confirmation_url


def _queue_task(task, *args):
    """
    Puts a Celery task on the queue with `.delay(*args)`. Returns True if
    it was queued, False if the queue could not be reached.

    `.delay(...)` — NOT calling the task function directly — is what puts
    the job on the Celery broker (Redis) instead of running it inline; a
    separate worker process picks it up and sends the real email. Only
    plain strings are passed — see the "why IDs, not model instances"
    note in tasks.py.

    WHY THIS CATCHES ERRORS: `.delay()` talks to Redis over the network.
    If Redis is down it raises (kombu's OperationalError, or a plain
    connection error, depending on where it fails). Every caller has
    already SAVED its work by the time it queues the email, so letting
    that error escape turned a successful save into a 500: the librarian
    saw "failed", tried again, and got "this email already exists".
    Here the error is logged in full (logger.exception keeps the stack
    trace, so it still shows up in the server logs) and the caller
    decides what to tell the user. It catches Exception, not one class,
    because the email is never worth failing a saved request over.

    Once the job IS on the queue, the worker retries a failed send by
    itself (max_retries=3 in tasks.py). This only covers the step of
    getting the job onto the queue.
    """
    try:
        task.delay(*args)
        return True
    except Exception:
        logger.exception("Could not queue %s for %s", task.name, args[:1])
        return False


def _build_activation(member):
    """
    Builds (does NOT save) a new MemberActivationToken for `member`, and
    the confirmation link to email them. Returns (token, confirmation_url).

    Not saving here is what lets MemberImportView save the tokens of a
    whole file with one bulk_create instead of one INSERT per member.
    """
    # uuid4() generates a cryptographically random 128-bit value — this is
    # the raw token that goes out in the email link. We never store this
    # raw value in the database (see the token_hash comment below).
    raw_token = str(uuid.uuid4())

    # SHA-256 hash of the raw token. If our database were ever leaked,
    # an attacker holding only these hashes couldn't reconstruct the raw
    # tokens (hashing is one-way), so they couldn't activate any accounts.
    # This is the exact same principle as never storing plaintext passwords.
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

    token = MemberActivationToken(
        member=member,
        token_hash=token_hash,
        # 24 hours gives the member a reasonable window to check their
        # inbox without the link staying open indefinitely.
        expires_at=timezone.now() + timedelta(hours=24),
    )

    # Build the confirmation URL the FRONTEND is responsible for handling.
    # The frontend reads uid + token from the querystring and POSTs them
    # to /api/v1/members/activate/ (MemberActivationView below) — the
    # backend never renders this page itself.
    frontend_url = settings.FRONTEND_URL.rstrip("/")
    confirmation_url = (
        f"{frontend_url}/members/confirm"
        f"?uid={member.member_id}"
        f"&token={raw_token}"
    )

    return token, confirmation_url


class MemberCreateView(generics.CreateAPIView):
    """
    POST /members/create/ -> create a member (membership_no auto-generated).

    The member is always created with status "inactive" (enforced in
    MemberSerializer.create(), not here) and a welcome/confirmation email
    is fired immediately after the row is saved.
    """

    queryset = Member.objects.all()
    serializer_class = MemberSerializer
    permission_classes = [IsAdminOrLibrarian]

    def perform_create(self, serializer):
        """
        `perform_create()` is a hook CreateAPIView calls internally, right
        where it would normally just do `serializer.save()`. Overriding it
        (instead of overriding the whole `create()`/`post()` method) means
        we get to run extra code immediately after the Member is saved,
        while still letting DRF handle building the 201 response for us.

        `serializer.save()` returns the model instance that was just
        created — we capture it here so we know exactly who to email.

        Library check: the client sends `library` in the body, and the
        serializer only checks that the library exists, not that this
        user is allowed to add members to it. Without this check a
        librarian of library A could create members in library B (and
        an activation email would go out in B's name). So a non-admin
        may only create members in their own library. Admins are not
        tied to one library, so they may pick any.

        The check runs *before* `serializer.save()`, so a refused request
        writes nothing and sends no email. By this point DRF has already
        run validation, so `validated_data["library"]` is a real Library
        object. 403 (not 400) because the data is valid; the user just
        isn't allowed to do this, the same answer book_copies gives.
        """
        user = self.request.user
        library = serializer.validated_data["library"]
        if not user.is_admin and library.pk != user.library_id:
            raise PermissionDenied("You can only create members for your own library.")
        # A closed (inactive) library takes no new members (Library.is_open).
        if not library.is_open:
            raise ValidationError({"library": [LIBRARY_INACTIVE_MESSAGE]})

        # The member and their activation link are saved together: if
        # either fails, neither is kept. The email is queued only after
        # that transaction has finished (committed), so the worker never
        # looks for a member that isn't saved yet.
        with transaction.atomic():
            member = serializer.save()
            confirmation_url = _create_activation_link(member)

        # Remembered for create() below, which adds it to the response.
        self.activation_email_queued = _queue_task(
            send_member_welcome_email_task, str(member.member_id), confirmation_url
        )

    def create(self, request, *args, **kwargs):
        """
        Same as CreateAPIView.create(), plus one field in the 201
        response: "activation_email" is "queued" or "not_sent". The
        member is created either way; "not_sent" means the email queue
        was down, so the frontend can say "use Resend activation".
        """
        response = super().create(request, *args, **kwargs)
        response.data["activation_email"] = (
            "queued" if self.activation_email_queued else "not_sent"
        )
        return response


class MemberUpdateView(generics.UpdateAPIView):
    """
    PUT/PATCH /members/<uuid:member_id>/update/ -> update a member.

    UpdateAPIView supports both PUT (replace all writable fields, so
    every non-read-only field must be sent) and PATCH (partial update,
    only send the fields you want to change). PATCH is normally what
    a frontend "edit member" form would use.

    member_id/created_at/membership_no stay read-only (see the
    serializer's Meta.read_only_fields), so they're protected from
    being changed here without any extra code. `library` can be sent
    but never changed (see MemberSerializer.validate_library).

    Library isolation: UpdateAPIView finds the member to edit with
    `get_object()`, which searches inside `get_queryset()`. With a plain
    `queryset = Member.objects.all()` that search covered every library,
    so a librarian who knew (or guessed) another library's member id
    could edit that member. Returning the scoped queryset instead means
    another library's member is simply not found: the librarian gets
    404, exactly as if the id did not exist, so the answer doesn't even
    confirm the id is real. Admins still see every library.
    """

    serializer_class = MemberSerializer
    permission_classes = [IsAdminOrLibrarian]
    lookup_field = "member_id"
    lookup_url_kwarg = "member_id"

    def get_queryset(self):
        return scoped_members_for(self.request.user)


# Most member ids one bulk update may name (same as book copies).
MAX_BULK_UPDATE_IDS = 1000


class MemberBulkUpdateView(APIView):
    """
    PATCH /members/bulk-update/ -> update status, gender, and/or
    membership_type on multiple members in one request. Only these
    three "choice" columns are supported (not name, email, etc — bulk
    editing free-text fields to the same value rarely makes sense).

    Body:
        {
            "member_ids": ["uuid1", "uuid2", ...],
            "status": "inactive",          # optional, "inactive" only
            "gender": "male",              # optional
            "membership_type": "student"   # optional
        }
    At least one of status/gender/membership_type is required.

    status can only be set to "inactive". A member becomes active ONLY by
    confirming the link in their activation email (MemberActivationView);
    staff reactivate someone by sending them a new link
    (resend-activation), never by setting the status themselves.

    member_ids must all be UUIDs (400 listing the bad ones otherwise) and
    at most MAX_BULK_UPDATE_IDS of them.

    Isolation: uses scoped_members_for(), so member_ids belonging to
    another library are silently excluded from the update rather than
    erroring — this avoids leaking which IDs exist in other libraries.
    """

    permission_classes = [IsAdminOrLibrarian]

    # Field name -> set of valid values, built from each model's choices.
    # status: only INACTIVE, see the docstring.
    ALLOWED_FIELDS = {
        "status": {Status.INACTIVE},
        "gender": {value for value, _ in Gender.CHOICES},
        "membership_type": {value for value, _ in MembershipType.CHOICES},
    }

    def patch(self, request, *args, **kwargs):
        member_ids = request.data.get("member_ids")
        if not member_ids or not isinstance(member_ids, list):
            return Response(
                {"detail": "member_ids must be a non-empty list."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        # At most MAX_BULK_UPDATE_IDS ids per request, the same limit the
        # book copies bulk update has. Read through the module so tests
        # can lower it.
        from apps.members import views as member_views
        if len(member_ids) > member_views.MAX_BULK_UPDATE_IDS:
            return Response(
                {"detail": f"At most {member_views.MAX_BULK_UPDATE_IDS} member_ids per request."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        # Every id must be a UUID. Before, a bad one reached the database
        # query and Django raised a ValidationError there, which nothing
        # caught: a 500. Checking first gives a 400 naming the bad ids.
        bad_ids = []
        for member_id in member_ids:
            try:
                uuid.UUID(str(member_id))
            except ValueError:
                bad_ids.append(member_id)
        if bad_ids:
            return Response(
                {"detail": "These member_ids are not valid ids.", "invalid_ids": bad_ids},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        updates = {}
        for field, valid_values in self.ALLOWED_FIELDS.items():
            if field not in request.data:
                continue
            value = request.data[field]
            if field == "status" and value == Status.ACTIVE:
                return Response(
                    {"status": ACTIVATION_ONLY_BY_EMAIL},
                    status=http_status.HTTP_400_BAD_REQUEST,
                )
            if value not in valid_values:
                return Response(
                    {"detail": f"Invalid value for {field}: {value!r}. Valid: {sorted(valid_values)}"},
                    status=http_status.HTTP_400_BAD_REQUEST,
                )
            updates[field] = value

        if not updates:
            return Response(
                {"detail": "Provide at least one of: status, gender, membership_type."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        queryset = scoped_members_for(request.user).filter(member_id__in=member_ids)
        updated_count = queryset.update(**updates)

        return Response({"updated_count": updated_count, "fields_updated": updates})


class MemberStatisticsView(APIView):
    """
    GET /members/statistics/ -> aggregate counts, scoped the same way
    as MemberListView (admin = all libraries, otherwise own library only).

    Response shape:
        {
            "total_members": 128,
            "by_status": {"active": 120, "inactive": 8},
            "by_gender": {"male": 60, "female": 68},
            "by_membership_type": {"student": 40, "normal": 88}
        }

    Every choice is always listed, with 0 when no member has it, so a
    chart on the frontend always gets the same keys.

    ONE QUERY: each number is a COUNT with a FILTER, all computed in a
    single pass over the members, e.g.
        SELECT COUNT(*),
               COUNT(*) FILTER (WHERE status = 'active'),
               COUNT(*) FILTER (WHERE status = 'inactive'),
               COUNT(*) FILTER (WHERE gender = 'male'), ...
        FROM members WHERE library_id = ...
    The old version ran 4 queries (a total, then one GROUP BY per
    field), so Postgres read the same members 4 times.
    """

    # The fields broken down in the response, with their choices.
    BREAKDOWNS = {
        "by_status": ("status", Status.CHOICES),
        "by_gender": ("gender", Gender.CHOICES),
        "by_membership_type": ("membership_type", MembershipType.CHOICES),
    }

    permission_classes = [IsAdminOrLibrarian]

    def get(self, request):
        queryset = scoped_members_for(request.user)

        # Build every COUNT first, then run them all with ONE aggregate().
        # Each count gets a short made-up name (c0, c1, ...); `wanted`
        # remembers which response key and choice each name belongs to.
        counts = {"total": Count("member_id")}
        wanted = []
        for key, (field, choices) in self.BREAKDOWNS.items():
            for value, _label in choices:
                name = f"c{len(wanted)}"
                counts[name] = Count("member_id", filter=Q(**{field: value}))
                wanted.append((key, value, name))

        result = queryset.aggregate(**counts)

        data = {"total_members": result["total"]}
        for key in self.BREAKDOWNS:
            data[key] = {}
        for key, value, name in wanted:
            data[key][value] = result[name]
        return Response(data)


class MemberExportView(ExportViewMixin, generics.GenericAPIView):
    """
    GET /members/export/ -> download members as CSV (default) or JSON
    (?format=json).

    Reuses the exact same search/filter/ordering setup as MemberListView
    so a client can export a filtered subset (e.g.
    /members/export/?membership_type=student), but without pagination,
    since an export should return every matching row, not one page.

    The download itself is built by core/exports.py (ExportViewMixin),
    the same code the loans and book copies exports use. See that file's
    docstring for the details. In short:

    - STREAMED: the old version wrote every row into an HttpResponse
      before sending anything, so the whole file sat in the server's
      memory (about 110 MB for 200,000 members). Now rows are read from
      the database 500 at a time and sent as they are written, so memory
      stays at one chunk however big the export is.
    - SAFE IN EXCEL: a cell starting with = + - @ is prefixed with ' so a
      member named =HYPERLINK(...) can't become a live formula in the
      librarian's spreadsheet.
    - CAPPED: more than exports.MAX_EXPORT_ROWS rows is refused with a 400
      asking for a filter, checked with one COUNT before streaming starts.
    """

    permission_classes = [IsAdminOrLibrarian]
    serializer_class = MemberExportSerializer
    # StableOrderingFilter (core/ordering.py) = DRF's OrderingFilter plus
    # a tiebreak on the primary key, so members with the same created_at
    # (an import saves many at once) keep one fixed order across pages.
    filter_backends = [filters.SearchFilter, DjangoFilterBackend, StableOrderingFilter]
    search_fields = ["name", "membership_no", "email", "phone_number"]
    filterset_class = MemberFilter
    ordering_fields = ["name", "membership_no", "created_at"]
    ordering = ["created_at"]

    # The CSV columns, in order (same columns as before).
    EXPORT_FIELDS = [
        "member_id", "library_id", "membership_no", "name", "email",
        "phone_number", "address", "gender", "membership_type",
        "status", "created_at",
    ]
    EXPORT_FILENAME = "members_export"

    def get_queryset(self):
        return scoped_members_for(self.request.user)

    def get(self, request, *args, **kwargs):
        return self.export(request)


# Most rows one import file may contain. Above this the whole file is
# refused before anything is saved. Read through the module
# (views.MAX_IMPORT_ROWS) so tests can lower it.
MAX_IMPORT_ROWS = 5_000


class MemberImportView(APIView):
    """
    POST /members/import/ -> bulk-create members from an uploaded CSV.

    Send as multipart/form-data with:
        - file: the CSV (header row required)
        - library_id: required if the requesting user is an admin
          (admins aren't tied to one library, so we can't infer it).
          Non-admins always import into their own library; library_id
          is ignored for them.

    CSV header should include "name" at minimum. Optional columns:
    email, phone_number, address, gender, membership_type. Any
    "membership_no" column in the file is ignored — it's always
    server-generated. Every imported member starts "inactive" and is
    sent the same activation email as a member created one by one.

    Each row is validated independently, so one bad row doesn't stop
    the good ones. The response lists what was created and, per row
    number, what was wrong (207 if any row failed).

    HOW IT WORKS, AND WHY IT IS BUILT THIS WAY
    The old version handled each row as a separate "create member"
    request: 8 queries per row (load the library, duplicate check,
    COUNT the library's members for the number, savepoint, insert,
    release, cancel old links, insert link), so 1,000 rows took 8,000
    queries and about 18 seconds at a 10,000-member library. Each query
    is fast; the time goes on the round trips, and on the COUNT, which
    reads every member of the library again on every row.

    Now the same work is done for the whole file at once, in 4 steps:
      1. Check each row's fields in Python. No database needed.
      2. ONE query finds which emails / phone numbers already exist in
         the library. Duplicates inside the file itself are caught here
         too, with a set of what earlier rows used.
      3. In one transaction: reserve the next membership numbers for
         all rows at once, insert all members with one bulk_create and
         all activation links with another.
      4. Only after that transaction has committed, queue one email per
         member (see _queue_emails_after_commit).
    About 8 queries in total, however many rows the file has.
    """

    permission_classes = [IsAdminOrLibrarian]
    parser_classes = [MultiPartParser]

    # How many times post() checks duplicates again if another request
    # saved one of our emails / phones just before our INSERT.
    MAX_ATTEMPTS = 5

    def post(self, request, *args, **kwargs):
        upload = request.FILES.get("file")
        if not upload:
            return Response({"detail": "No file uploaded. Send it as 'file'."}, status=http_status.HTTP_400_BAD_REQUEST)

        library, error = self._resolve_library(request)
        if error:
            return error

        rows = list(csv.DictReader(upload.read().decode("utf-8-sig").splitlines()))

        # Refuse an over-sized file before doing any work. Read through
        # the module so tests can patch the limit.
        from apps.members import views as member_views
        if len(rows) > member_views.MAX_IMPORT_ROWS:
            return Response(
                {
                    "detail": (
                        f"This file has {len(rows)} rows; the limit is "
                        f"{member_views.MAX_IMPORT_ROWS}. Split it into smaller files."
                    )
                },
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        valid, field_errors = self._validate_rows(rows)

        # Normally this loop runs once. It runs again only if another
        # request saved a member with one of our emails / phones AFTER
        # our duplicate check and BEFORE our insert: the database's
        # unique index (sql/member_contact_unique.sql) then refuses the
        # insert, nothing is saved, and we check again, so that row is
        # reported as a duplicate and the rest are saved.
        for _ in range(self.MAX_ATTEMPTS):
            errors = list(field_errors)
            kept = self._drop_duplicates(library, valid, errors)
            try:
                members = self._save(library, kept)
                break
            except _ContactTaken:
                continue
        else:
            raise ValidationError("Members were being added at the same time. Please try again.")

        errors.sort(key=lambda error: error["row"])
        response_status = http_status.HTTP_201_CREATED if not errors else http_status.HTTP_207_MULTI_STATUS
        return Response(
            {
                "created_count": len(members),
                "created": [member.membership_no for member in members],
                "errors": errors,
            },
            status=response_status,
        )

    @staticmethod
    def _resolve_library(request):
        """
        Which library the file goes into, loaded ONCE for the whole file.
        Returns (library, None) or (None, error response).

        A librarian always imports into their own library (anything they
        send is ignored). An admin must say which library; a value that
        is not a real library id is refused up front, for the whole file,
        instead of failing every row with the same error.
        """
        user = request.user
        library_id = request.data.get("library_id") if user.is_admin else user.library_id
        if not library_id:
            return None, Response({"detail": "library_id is required."}, status=http_status.HTTP_400_BAD_REQUEST)
        try:
            library = Library.objects.get(pk=library_id)
        except (Library.DoesNotExist, ValueError, DjangoValidationError):
            # ValueError / ValidationError: the value isn't even a UUID.
            return None, Response({"detail": "Library not found."}, status=http_status.HTTP_400_BAD_REQUEST)
        # A closed (inactive) library takes no new members (Library.is_open).
        if not library.is_open:
            return None, Response({"detail": LIBRARY_INACTIVE_MESSAGE}, status=http_status.HTTP_400_BAD_REQUEST)
        return library, None

    @staticmethod
    def _validate_rows(rows):
        """
        Step 1: check each row's own fields (name present, email length,
        gender is a known choice...). MemberImportRowSerializer runs the
        same field rules as a normal create, but makes no database query,
        so this costs nothing per row in round trips.
        Returns ([(row number, cleaned data), ...], [errors]).
        """
        valid, errors = [], []
        for line_number, row in enumerate(rows, start=2):  # row 1 is the header
            # Server-controlled columns are never taken from the file.
            for column in ("library", "library_id", "membership_no", "status"):
                row.pop(column, None)
            serializer = MemberImportRowSerializer(data=row)
            if serializer.is_valid():
                valid.append((line_number, serializer.validated_data))
            else:
                errors.append({"row": line_number, "errors": serializer.errors})
        return valid, errors

    @staticmethod
    def _drop_duplicates(library, valid, errors):
        """
        Step 2: the same rule MemberSerializer.validate() applies to one
        member (email, ignoring case, and phone number must be unique
        within the library), checked for every row with ONE query.

        A row is also refused if an EARLIER row of the same file already
        used that email or phone. The old row-by-row import caught that
        by accident (the earlier row was already saved by then); here
        nothing is saved yet, so `seen_emails` / `seen_phones` do it.
        The first row wins and later ones get the error, as before.
        """
        emails = {data["email"].lower() for _, data in valid if data.get("email")}
        phones = {data["phone_number"] for _, data in valid if data.get("phone_number")}

        # One query: which of these emails / phones are already taken in
        # this library? Lower("email") makes the email match ignore case,
        # like email__iexact does in the single-member check.
        taken = (
            Member.objects.filter(library=library)
            .annotate(email_lower=Lower("email"))
            .filter(Q(email_lower__in=emails) | Q(phone_number__in=phones))
            .values_list("email_lower", "phone_number")
        )
        seen_emails, seen_phones = set(), set()
        for email_lower, phone in taken:
            seen_emails.add(email_lower)
            seen_phones.add(phone)

        kept = []
        for line_number, data in valid:
            email = (data.get("email") or "").lower()
            phone = data.get("phone_number") or ""
            if email and email in seen_emails:
                errors.append({"row": line_number, "errors": {
                    "email": ["A member with this email already exists in this library."]}})
            elif phone and phone in seen_phones:
                errors.append({"row": line_number, "errors": {
                    "phone_number": ["A member with this phone number already exists in this library."]}})
            else:
                kept.append(data)
            # Remember this row's values, so a later duplicate is caught.
            if email:
                seen_emails.add(email)
            if phone:
                seen_phones.add(phone)
        return kept

    def _save(self, library, valid):
        """
        Step 3: number, insert and link every valid row in one transaction.

        Membership numbers come from reserve_membership_numbers() (in
        serializers.py, shared with the single create), which locks the
        library's row and continues from the highest number in use. The
        lock lasts until this transaction commits, so nobody else can
        take one of these numbers in the meantime.

        If the INSERT is refused because an email / phone is already
        taken (another request saved it a moment after our duplicate
        check), the whole transaction is rolled back, so nothing
        half-saved remains, and post() checks the duplicates again.
        """
        if not valid:
            return []
        try:
            with transaction.atomic():
                numbers = reserve_membership_numbers(library, len(valid))
                members = [
                    Member(
                        library=library,
                        membership_no=number,
                        # Same rule as MemberSerializer.create(): a new
                        # member is always inactive until they click
                        # the link in their email.
                        status=Status.INACTIVE,
                        **data,
                    )
                    for number, data in zip(numbers, valid)
                ]
                # bulk_create = one INSERT for many rows (Django splits
                # very large lists into a few INSERTs on its own).
                Member.objects.bulk_create(members)

                # Brand-new members have no older links to cancel, so
                # the "mark old tokens used" UPDATE of
                # _create_activation_link is not needed here.
                links = [_build_activation(member) for member in members]
                MemberActivationToken.objects.bulk_create([token for token, _ in links])

                _queue_emails_after_commit(members, [url for _, url in links])
            return members
        except IntegrityError as exc:
            if contact_conflict_error(exc):
                raise _ContactTaken() from exc
            raise


class _ContactTaken(Exception):
    """Raised by MemberImportView._save(): see the loop in post()."""


def _queue_emails_after_commit(members, confirmation_urls):
    """
    Step 4 of the import: queue one activation email per member, but only
    once the transaction that saved them has COMMITTED.

    WHY after commit: the email task runs in a separate worker process
    that reads the member from the database. Queued too early, the worker
    could look before our transaction is committed and not find the
    member; and if the transaction were rolled back (the numbering retry
    above), emails would go out for members that were never saved.

    WHY robust=True: `.delay()` talks to the message broker over the
    network. If the broker is down it raises. With robust=True Django
    logs that error and carries on with the next callback, instead of
    turning an import that WAS saved into a 500 error. A member whose
    email didn't go out can be sent a new one with resend-activation.
    """
    for member, url in zip(members, confirmation_urls):
        transaction.on_commit(
            partial(send_member_welcome_email_task.delay, str(member.member_id), url),
            robust=True,
        )


# ---------------------------------------------------------------------------
# MEMBER EMAIL ACTIVATION
# POST /api/v1/members/activate/
#
# Called by the FRONTEND (not typed directly by the member) once they
# click the "Confirm my email address" button/link in their welcome email.
# The frontend reads `uid` and `token` out of the link's querystring and
# POSTs them here as JSON.
#
# permission_classes = [AllowAny] because the member isn't logged in at
# this point — they don't even have an account/password, just a link.
# The uid+token pair itself IS the proof of identity for this one action.
# ---------------------------------------------------------------------------
class MemberActivationView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = MemberActivationSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=http_status.HTTP_400_BAD_REQUEST)

        uid = serializer.validated_data["uid"]  # type: ignore
        raw_token = serializer.validated_data["token"]  # type: ignore

        # --- Look up the member ---
        try:
            member = Member.objects.get(pk=uid)
        except Member.DoesNotExist:
            # Deliberately vague — we don't want to confirm/deny whether a
            # given uid exists at all to an unauthenticated caller.
            return Response(
                {"detail": "Invalid confirmation link."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        # If they're already active, the link was simply clicked twice
        # (e.g. double-click, or opened in two tabs). Treat that as a
        # harmless success rather than an error.
        if member.status == Status.ACTIVE:
            return Response(
                {"detail": "This membership has already been confirmed."},
                status=http_status.HTTP_200_OK,
            )

        # --- Look up the token by hashing what was submitted ---
        # We never stored the raw token, only its hash, so to find the
        # matching row we hash the submitted value the same way and
        # compare — same principle as checking a password.
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

        try:
            activation_token = MemberActivationToken.objects.get(
                member=member,
                token_hash=token_hash,
            )
        except MemberActivationToken.DoesNotExist:
            return Response(
                {"detail": "Invalid confirmation link."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        if not activation_token.is_valid():
            return Response(
                {
                    "detail": "This confirmation link has expired. Ask your "
                    "librarian to resend it."
                },
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        # --- Everything checks out: activate the membership ---
        member.status = Status.ACTIVE
        member.save(update_fields=["status"])

        # Mark the token as used so this exact link can never be replayed.
        activation_token.is_used = True
        activation_token.save(update_fields=["is_used"])

        # Fire the "you're now active" confirmation email. This is a
        # separate, purely informational email from the original welcome
        # one — it doesn't ask the member to do anything further.
        # Same as the welcome email: `.delay()` queues this on the
        # broker for a worker to send, rather than making the member's
        # browser wait on Resend's API before this endpoint responds.
        # The member is active now whatever happens to this courtesy
        # email, so a queue failure is only logged (see _queue_task).
        _queue_task(send_member_active_email_task, str(member.member_id))

        return Response(
            {"detail": "Membership confirmed. You are now an active member."},
            status=http_status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# RESEND MEMBER ACTIVATION EMAIL
# POST /api/v1/members/<member_id>/resend-activation/
#
# For when the original 24-hour link expired before the member got around
# to clicking it. Restricted to admin/librarian since it's the library
# staff who would notice/handle this on the member's behalf (e.g. the
# member calls the front desk saying "my link doesn't work anymore").
# ---------------------------------------------------------------------------
class ResendMemberActivationView(APIView):
    permission_classes = [IsAdminOrLibrarian]

    def post(self, request, member_id):
        # Look the member up only among the members this user may see
        # (all for an admin, own library for a librarian). A plain
        # Member.objects.get() let a librarian of library A send a new
        # activation email to library B's member, and doing so also
        # cancelled that member's previous link. Another library's
        # member gets the same 404 as an id that doesn't exist.
        try:
            member = scoped_members_for(request.user).get(pk=member_id)
        except Member.DoesNotExist:
            return Response(
                {"detail": "Member not found."}, status=http_status.HTTP_404_NOT_FOUND
            )

        if member.status == Status.ACTIVE:
            return Response(
                {"detail": "This membership is already active."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            confirmation_url = _create_activation_link(member)

        if not _queue_task(send_member_welcome_email_task, str(member.member_id), confirmation_url):
            # Sending the email is this endpoint's whole job, so say it
            # failed. 503 = "service unavailable, try again later". The
            # new link is saved but was never sent; trying again later
            # simply replaces it with another one.
            return Response(
                {"detail": "The email service is unavailable right now. Please try again in a few minutes."},
                status=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            {"detail": "Confirmation email resent successfully."},
            status=http_status.HTTP_200_OK,
        )