from django.db import IntegrityError, transaction
from rest_framework import serializers
from django.db import connection

from apps.libraries.models import Library

from .models import Member, Status


# Error messages shared by the app's own checks and by the database's
# unique indexes (sql/member_contact_unique.sql), so the user sees the
# same words whichever one caught the duplicate.
EMAIL_TAKEN = "A member with this email already exists in this library."
PHONE_TAKEN = "A member with this phone number already exists in this library."
ACTIVATION_ONLY_BY_EMAIL = (
    "A member becomes active only by confirming the link in their activation "
    "email. Use resend-activation to send them a new link."
)

def reserve_membership_numbers(library, how_many):
    """
    Returns the next `how_many` membership numbers for `library`, in
    order, e.g. ["1A2B3C4D-000011", "1A2B3C4D-000012"]. MUST be called
    inside a transaction (transaction.atomic()), and the members must be
    saved in that same transaction.

    FORMAT: "<LIB_CODE>-<number>", where LIB_CODE is the first block of
    the library's UUID in capitals and the number counts up per library,
    padded to 6 digits. (Unchanged, so existing numbers stay valid.)

    WHY "HIGHEST + 1", NOT "COUNT + 1": the old rule was "how many members
    the library has, plus 1". After a member is deleted the count goes
    down, but the highest number in use does not, so count + 1 was often
    a number still in use. The code retried 5 numbers further on; once
    five in a row were taken (delete the five oldest members of a library
    with ten), creating a member failed every time. The highest number in
    use only ever goes up, so highest + 1 is always free. Numbers that
    don't end in "-<digits>" (typed by hand, or older data) are ignored.

    WHY THE LOCK: two requests adding members to the same library at the
    same moment would both read the same highest number and pick the
    same next one. Locking the library's row makes the second request
    wait until the first has committed; it then sees the first one's
    numbers. It's FOR NO KEY UPDATE, the lightest lock that blocks
    another FOR NO KEY UPDATE: it doesn't stop other tables (loans,
    copies...) from referring to the library meanwhile, and the lock is
    released as soon as the transaction ends.
    """
    # Lock the library row (the result itself isn't needed).
    list(
        Library.objects.select_for_update(no_key=True)
        .filter(pk=library.pk)
        .values_list("pk", flat=True)
    )

    lib_code = str(library.library_id).split("-")[0].upper()
    # Highest number already used in this library, read straight from
    # the membership numbers. substring(x FROM pattern) returns the part
    # of x inside the pattern's (...), here the digits after the last
    # "-"; it gives NULL for numbers in another format, and MAX skips
    # NULLs. ::bigint turns the digits into a number, so 000010 > 000009.
    #
    # Written as raw SQL because the expression must match the index in
    # sql/member_number_index.sql EXACTLY, character for character, for
    # Postgres to use it (0.15 ms instead of reading every member of the
    # library). The pattern is part of the SQL text, not a parameter,
    # for the same reason. Don't change one without the other.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COALESCE(MAX(substring(membership_no FROM '-([0-9]{1,18})$')::bigint), 0) "
            "FROM members WHERE library_id = %s",
            [library.pk],
        )
        highest = cursor.fetchone()[0]

    return [f"{lib_code}-{number:06d}" for number in range(highest + 1, highest + 1 + how_many)]


# Unique index name -> (field, message). Names from member_contact_unique.sql.
_CONTACT_CONSTRAINTS = {
    "uq_members_library_email": ("email", EMAIL_TAKEN),
    "uq_members_library_phone": ("phone_number", PHONE_TAKEN),
}


def contact_conflict_error(exc):
    """
    If the IntegrityError `exc` came from one of the email / phone unique
    indexes, return the matching 400 ValidationError; otherwise None.

    HOW: Django's IntegrityError wraps the database driver's own error,
    kept in `exc.__cause__`. Postgres reports which constraint failed,
    and the driver exposes that as `.diag.constraint_name`. Matching on
    the name (not the message text) tells an email clash apart from,
    say, a membership_no clash, which needs a different response.
    """
    diag = getattr(exc.__cause__, "diag", None)
    match = _CONTACT_CONSTRAINTS.get(getattr(diag, "constraint_name", None))
    if match is None:
        return None
    field, message = match
    return serializers.ValidationError({field: [message]})


from django.db.models import Q


class MemberSerializer(serializers.ModelSerializer):
    """Serializer for the Member model. Used for both list output and create input."""

    class Meta:
        model = Member
        fields = [
            "member_id",
            "library",
            "membership_no",
            "name",
            "email",
            "phone_number",
            "address",
            "status",
            "gender",
            "membership_type",
            "created_at",
        ]
        read_only_fields = [
            "member_id",
            "created_at",
            "membership_no",
        ]

    def validate_status(self, status):
        """
        A member becomes active ONLY by clicking the link in their
        activation email (MemberActivationView). Staff can deactivate a
        member here, but not activate one: to reactivate someone, send
        them a new link with resend-activation.

        Sending "active" for a member who is ALREADY active is allowed,
        because an edit form or a PUT sends every field back unchanged.
        On create the status is ignored anyway (create() forces
        "inactive"), so this only refuses a real change to active.
        """
        if (
            status == Status.ACTIVE
            and self.instance is not None
            and self.instance.status != Status.ACTIVE
        ):
            raise serializers.ValidationError(ACTIVATION_ONLY_BY_EMAIL)
        return status

    def validate_library(self, library):
        """
        A member belongs to one library for life: they can never be moved
        to another. (Their loans, fines and reservations all belong to
        that library, so moving the member would leave those behind.)

        DRF calls a method named `validate_<field name>` automatically,
        for that one field, whenever the field is sent. On create there is
        no member yet (`self.instance` is None), so any library is fine
        here; the create view checks the user may use it. On update,
        sending the member's *current* library is allowed, because a
        frontend form or a PUT often sends every field back unchanged.
        Only a different library is refused, for everyone, admins too.
        """
        if self.instance is not None and library.pk != self.instance.library_id:
            raise serializers.ValidationError("A member's library cannot be changed.")
        return library

    def validate(self, attrs):
        """
        DRF calls `validate()` after all individual field validators have
        passed, but before `create()`/`update()` runs. It receives the
        full dict of validated (not-yet-saved) data as `attrs`, which
        makes it the right place to check rules that span more than one
        field — here, "email/phone must be unique *within this library*".

        The database enforces the same rule with two unique indexes
        (sql/member_contact_unique.sql). This check still runs first
        because it gives a clear error in the normal case; the indexes
        catch the case it can't: two requests for the same email at the
        same moment, which both check before either saves.
        """
        # On create, `library` is present in attrs because it's a
        # required field on the model. On update (if this serializer is
        # ever reused with a PATCH/PUT view), the client might only send
        # the fields that changed, so fall back to the existing member's
        # library in that case.
        library = attrs.get("library") or getattr(self.instance, "library", None)
        email = attrs.get("email")
        phone = attrs.get("phone_number")

        # Nothing to check against if neither field was actually sent.
        if library is None or (not email and not phone):
            return attrs

        # Build an OR filter: match on email OR phone, whichever was provided.
        conflict_filter = Q()
        if email:
            conflict_filter |= Q(email__iexact=email)  # case-insensitive match
        if phone:
            conflict_filter |= Q(phone_number=phone)

        # Scope the search to members of *this* library only — the same
        # person is allowed to be a member at a different library with
        # the same email/phone, just not twice at the same one.
        existing_members = Member.objects.filter(library=library).filter(conflict_filter)

        # If we're updating an existing member (not creating), exclude
        # themself from the check — otherwise every update would fail
        # by "conflicting" with its own record.
        if self.instance is not None:
            existing_members = existing_members.exclude(pk=self.instance.pk)

        conflict = existing_members.first()
        if conflict:
            # Report which field actually caused the conflict, so the
            # client gets a useful, field-specific error message.
            if email and conflict.email and conflict.email.lower() == email.lower():
                raise serializers.ValidationError({"email": EMAIL_TAKEN})
            raise serializers.ValidationError({"phone_number": PHONE_TAKEN})

        return attrs

    def create(self, validated_data):
        # Force every newly-created member to start out INACTIVE, no
        # matter what (if anything) the client sent for "status". This is
        # what makes the email-confirmation flow meaningful: a member only
        # ever becomes "active" by clicking the link we email them (see
        # MemberActivationView in views.py) — never by simply being
        # created, and never by a client passing "status": "active" on
        # this same request.
        #
        # We deliberately do this here in create() rather than relying on
        # the model's `default=Status.INACTIVE` alone, because a model
        # default only applies when the field is *omitted* — if a client
        # explicitly sent "status": "active" in the request body, the
        # model default would never kick in and would silently let that
        # through. Setting it here overrides whatever was submitted.
        validated_data["status"] = Status.INACTIVE

        # Auto-generate the per-library membership_no. The number is
        # reserved and the member saved in ONE transaction, which is what
        # makes the lock inside reserve_membership_numbers() work: no
        # other request can take the same number before this one commits,
        # so no retrying is needed.
        library = validated_data["library"]
        try:
            with transaction.atomic():
                validated_data["membership_no"] = reserve_membership_numbers(library, 1)[0]
                return Member.objects.create(**validated_data)
        except IntegrityError as exc:
            # An email / phone clash (the race described in validate())
            # is a 400 with the usual message.
            conflict = contact_conflict_error(exc)
            if conflict:
                raise conflict from exc
            raise

    def update(self, instance, validated_data):
        """
        The normal ModelSerializer update, plus: if the database refuses
        it because the new email / phone is already taken (the race
        described in validate()), answer 400 instead of 500.

        transaction.atomic() here is a savepoint: a refused UPDATE is
        undone on its own, without breaking any transaction around it.
        """
        try:
            with transaction.atomic():
                return super().update(instance, validated_data)
        except IntegrityError as exc:
            conflict = contact_conflict_error(exc)
            if conflict:
                raise conflict from exc
            raise



# ---------------------------------------------------------------------------
# MEMBER EMAIL ACTIVATION SERIALIZER
# ---------------------------------------------------------------------------
class MemberImportRowSerializer(MemberSerializer):
    """
    Checks ONE row of an import file: the same field rules as a normal
    create (name required, lengths, gender / membership_type choices...),
    minus the parts MemberImportView does for the whole file at once.

    - No `library` field: the import loads the library once for the
      whole file. As a field it would be loaded again on every row.
    - No `status` field: imported members always start inactive.
    - validate() is switched off: the parent's validate() runs a
      duplicate email/phone query per row. The import does that check
      for every row with one query (MemberImportView._drop_duplicates).

    So validating a row makes no database query at all.
    """

    class Meta(MemberSerializer.Meta):
        fields = [
            field for field in MemberSerializer.Meta.fields
            if field not in ("library", "status")
        ]

    def validate(self, attrs):
        return attrs


class MemberExportSerializer(MemberSerializer):
    """
    The member export's row format. Same as MemberSerializer, plus
    `library_id` as a plain UUID column (the export's CSV has always
    called the column library_id, and core/exports.py picks columns by
    name). Reads member.library_id, which is already on the row, so it
    costs no extra query.
    """

    library_id = serializers.UUIDField(read_only=True)

    class Meta(MemberSerializer.Meta):
        fields = MemberSerializer.Meta.fields + ["library_id"]


# `Serializer` (not `ModelSerializer`) because this isn't validating fields
# on the Member model itself — it's validating the two pieces of data the
# frontend sends back after the member clicks the link in their welcome
# email: which member (uid) and proof they own that email (token).
#
# Kept intentionally tiny/dumb: this serializer's only job is "are these
# two fields present and the right shape?". All of the actual security
# checks (does this token exist, has it expired, has it been used already)
# happen in MemberActivationView, because they require database lookups
# and business rules that don't belong in a serializer.
class MemberActivationSerializer(serializers.Serializer):
    uid = serializers.UUIDField()
    token = serializers.CharField()