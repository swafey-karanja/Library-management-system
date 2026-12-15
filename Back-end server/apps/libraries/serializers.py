import re
import uuid
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.db import IntegrityError, transaction
from rest_framework import serializers
from .models import LIBRARY_CODE_VALIDATOR, Library


_HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _clean_color(value):
    """
    Branding colours must be hex codes, "#1E3A5F" or the short "#fff".
    Blank = no colour (NULL). Stored in capitals, so the same colour is
    always written the same way.

    Why: the frontend puts the value straight into CSS. Before, anything up
    to 20 characters was accepted ("not a colour"), which the page would
    just ignore at best.
    """
    value = (value or "").strip()
    if not value:
        return None
    if not _HEX_COLOR.match(value):
        raise serializers.ValidationError('Colour must be a hex code like "#1E3A5F" or "#FFF".')
    return value.upper()


LIBRARY_CODE_TAKEN = "Another library already uses this code."
LIBRARY_CODE_PERMANENT = (
    "The library code cannot be changed: it is part of the barcodes "
    "already made for this library's copies."
)


class LibrarySerializer(serializers.ModelSerializer):
    """
    Serializer for the Library model.

    A ModelSerializer automatically generates serializer fields based on
    the model's fields, which saves us from redeclaring name/url/etc by
    hand. We still need to override behaviour for a couple of fields
    (library_id, created_at) and the create() method, explained below.
    """

    class Meta:
        # Tells the serializer which model to base itself on.
        model = Library

        # Explicitly list every field we want exposed through the API.
        # Being explicit (rather than using '__all__') is good practice —
        # it means if we add a sensitive field to the model later, it
        # won't accidentally get exposed through the API until we
        # deliberately add it here.
        fields = [
            "library_id",
            "library_code",
            "name",
            "logo",
            "url",
            "primary_color",
            "secondary_color",
            "enabled_modules",
            "status",
            "created_at",
        ]

        # read_only_fields means: these fields will be INCLUDED when we
        # serialize a Library OUT to JSON (e.g. in the response after
        # creation), but the client is NOT allowed to set them when
        # sending data IN.
        read_only_fields = [
            "library_id",
            "created_at",
        ]

    # Declared by hand (instead of generated from the model) so the
    # automatic checks don't run on the raw input: "main " would fail the
    # capitals rule before validate_library_code() below could tidy it.
    # Required: a create without it is a 400, not a library with no code.
    library_code = serializers.CharField(max_length=10)

    # Declared by hand so that "" can be turned into "no url" (NULL) in
    # validate_url() BEFORE the uniqueness check. The column is unique, and
    # "" counts as a real value there, so the second library saved with a
    # blank url crashed with a 500. NULLs never clash with each other.
    url = serializers.CharField(
        max_length=255, required=False, allow_blank=True, allow_null=True
    )

    def validate_url(self, value):
        value = (value or "").strip()
        if not value:
            return None
        others = Library.objects.filter(url=value)
        if self.instance is not None:
            others = others.exclude(pk=self.instance.pk)
        if others.exists():
            raise serializers.ValidationError("Another library already uses this url.")
        return value

    def validate_library_code(self, value):
        """
        Tidies the code ("  main" -> "MAIN"), checks its format, checks
        no other library uses it (in any upper/lower case), and refuses
        any change to an existing library's code (see the model).
        """
        value = value.strip().upper()
        if self.instance is not None:
            # Updating. Sending the SAME code back (e.g. a PUT with every
            # field) is fine; a different one is refused.
            if value != self.instance.library_code.upper():
                raise serializers.ValidationError(LIBRARY_CODE_PERMANENT)
            return self.instance.library_code
        LIBRARY_CODE_VALIDATOR(value)  # raises Django's ValidationError -> DRF turns it into a 400
        if Library.objects.filter(library_code__iexact=value).exists():
            raise serializers.ValidationError(LIBRARY_CODE_TAKEN)
        return value

    def create(self, validated_data):
        """
        Overrides the default ModelSerializer.create() behaviour.

        Why we need this: our Library model has `managed = False`, which
        means Django never generated this table itself, so it has no
        knowledge of the table's DEFAULT gen_random_uuid() at the database
        level. Normally, leaving library_id out entirely and just calling
        Library.objects.create(**validated_data) would send an INSERT
        without a value for library_id, and rely on Postgres to fill it
        in via its DEFAULT clause — but Django's ORM doesn't handle that
        gap automatically for fields it doesn't manage.

        To keep things simple and reliable, we generate the UUID on the
        Python/Django side instead, using the same uuid4 algorithm
        Postgres's gen_random_uuid() effectively uses. This guarantees
        every Library created through the API always gets a valid,
        unique library_id without depending on database-side defaults
        being triggered correctly through the ORM.
        """
        validated_data["library_id"] = uuid.uuid4()
        if "enabled_modules" in validated_data:
            # Same rule as updates: null means "no setting" (not stored).
            validated_data["enabled_modules"] = self._new_modules({}, validated_data["enabled_modules"])
        try:
            # Savepoint, so a refused INSERT doesn't break the request's
            # transaction.
            with transaction.atomic():
                return Library.objects.create(**validated_data)
        except IntegrityError as exc:
            # The checks above passed, but another request created a
            # library with the same code / name / url at the same moment
            # and the database's unique constraint refused this one.
            # Answer 400 for that field, like the normal check, not 500.
            constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", "") or ""
            for field in ("library_code", "name", "url"):
                if constraint == f"library_{field}_key":
                    raise serializers.ValidationError(
                        {field: [f"Another library already uses this {field.replace('_', ' ')}."]}
                    )
            raise

    def update(self, instance, validated_data):
        """
        Overrides the default ModelSerializer.update() behaviour.

        `instance` is the existing Library object fetched from the
        database by the view (the one we're updating). `validated_data`
        is the cleaned, validated data sent in the PUT or PATCH request
        body — it will never contain library_id or created_at because
        those are declared as read_only_fields above, so DRF strips them
        out before validation even runs.

        How PUT vs PATCH works here:
        - PUT: the client sends ALL editable fields. validated_data will
          contain every field (name, logo, url, primary_color,
          secondary_color, enabled_modules). Any field the client omits
          will fail validation since fields are required by default.
        - PATCH: the client sends ONLY the fields they want to change.
          validated_data will only contain those fields. Fields not
          included are left untouched on the instance, because we use
          validated_data.get(field, current_value) below.

        The view controls which method is used — our UpdateAPIView
        supports both PUT and PATCH automatically.
        """
        # For each editable field, update the instance's attribute with
        # the new value if it was provided, or keep the existing value
        # if it wasn't (this is what makes PATCH work correctly).
        instance.name = validated_data.get("name", instance.name)
        instance.logo = validated_data.get("logo", instance.logo)
        instance.url = validated_data.get("url", instance.url)
        instance.primary_color = validated_data.get(
            "primary_color", instance.primary_color
        )
        instance.secondary_color = validated_data.get(
            "secondary_color", instance.secondary_color
        )
        if "enabled_modules" in validated_data:
            instance.enabled_modules = self._new_modules(
                instance.enabled_modules, validated_data["enabled_modules"]
            )
        # status was missing from this list, so PATCH {"status": "inactive"}
        # answered 200 but changed nothing. What "inactive" does: see
        # Library.is_open.
        instance.status = validated_data.get("status", instance.status)

        # Persist the changes to the database. Django's ORM generates an
        # UPDATE SQL statement targeting the row with this instance's
        # primary key (library_id).
        instance.save()

        # Return the updated instance so DRF can serialize it back to
        # JSON for the response.
        return instance

    def _new_modules(self, current, sent):
        """
        The enabled_modules to save.

        PATCH changes only the keys it sends, and keeps the rest. Before,
        it replaced the whole object: changing fine_per_day alone also
        removed max_active_loans and the module switches (so the loan
        limit silently went back to the default 5).
            saved:   {"members": true, "max_active_loans": 8}
            PATCH:   {"enabled_modules": {"fine_per_day": "1.00"}}
            now:     {"members": true, "max_active_loans": 8, "fine_per_day": "1.00"}
        A key sent as null is removed, which means "use the default again":
            PATCH:   {"enabled_modules": {"max_active_loans": null}}
        (Sending "enabled_modules": null itself clears every setting.)

        PUT (a full replace, by definition) still replaces the whole object.
        Either way, keys with null are not stored.
        """
        if sent is None:
            return {}   # "enabled_modules": null clears every setting
        merged = dict(current or {}) if self.partial else {}
        merged.update(sent)
        return {key: value for key, value in merged.items() if value is not None}

    def validate_name(self, value):
        """
        Field-level validation for `name`.

        DRF automatically calls a method named `validate_<field_name>`
        if it exists, passing in just that field's value. This runs in
        addition to the automatic checks DRF already does because of
        the model (e.g. uniqueness, max_length).

        Here we strip whitespace and reject empty/whitespace-only names,
        since the database only enforces NOT NULL, not "not just spaces".
        """
        cleaned_value = value.strip()
        if not cleaned_value:
            raise serializers.ValidationError(
                "Library name cannot be empty or just whitespace."
            )
        # The database's unique rule compares the exact spelling, so
        # "Main Library" and "main library" could both exist: two
        # libraries nobody can tell apart in a list. Compare ignoring case.
        others = Library.objects.filter(name__iexact=cleaned_value)
        if self.instance is not None:
            others = others.exclude(pk=self.instance.pk)
        if others.exists():
            raise serializers.ValidationError("Another library already uses this name.")
        return cleaned_value

    def validate_primary_color(self, value):
        return _clean_color(value)

    def validate_secondary_color(self, value):
        return _clean_color(value)

    def validate_logo(self, value):
        """
        The logo must be an http:// or https:// link, or a path on our own
        site starting with "/" (e.g. /media/logos/main.png). Blank = no logo.

        Why: the frontend puts this value into the page (an <img src>, maybe
        a link). Anything else, such as "javascript:alert(1)" or a data:
        URL, could run script or show arbitrary content in the dashboard.
        """
        value = (value or "").strip()
        if not value:
            return None
        if value.startswith("/") and not value.startswith("//"):
            # "//evil.example/x.png" would mean "another site", so it's
            # not treated as one of our paths.
            return value
        try:
            URLValidator(schemes=["http", "https"])(value)
        except DjangoValidationError:
            raise serializers.ValidationError(
                "Logo must be an http:// or https:// link, or a path starting with /."
            )
        return value

    def validate_status(self, value):
        """
        Validates that status is one of the allowed values defined in
        Library.Status. Although DRF already enforces choices validation
        automatically when choices are set on the model field, we add
        this explicit validator to return a clear, descriptive error
        message rather than the default generic one — making the API
        easier to consume for front-end developers.
        """
        allowed = [choice[0] for choice in Library.Status.choices]
        if value not in allowed:
            raise serializers.ValidationError(
                f"Invalid status '{value}'. Must be one of: {', '.join(allowed)}."
            )
        return value

    def validate_enabled_modules(self, value):
        """
        Ensures enabled_modules, if provided, is actually a JSON object
        (Python dict) rather than a list, string, or number. The database
        column is JSONB, which technically allows any valid JSON value,
        but for our use case ("which modules are enabled") we want to
        enforce that it's always a key-value mapping like:
            {"members": true, "fines": false}
        """
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError(
                'enabled_modules must be a JSON object (e.g. {"members": true}).'
            )

        # The lending rules also live in this JSON (loan limit, loan
        # period, fine per day: see apps/libraries/policy.py). The database
        # can't check them, so this is where bad values are stopped, with
        # one message per bad key, e.g.
        #   {"enabled_modules": {"fine_per_day": "... at most 2 decimal places."}}
        if value:
            from .policy import validate_lending_settings
            errors = validate_lending_settings(value)
            if errors:
                raise serializers.ValidationError(errors)
        return value
