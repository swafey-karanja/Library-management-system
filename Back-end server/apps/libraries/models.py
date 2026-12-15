import uuid
from django.core.validators import RegexValidator
from django.db import models

# 1 to 10 capital letters or digits. Barcodes contain the code, so it is
# kept to characters that are safe on a label and in a URL.
LIBRARY_CODE_VALIDATOR = RegexValidator(
    regex=r"^[A-Z0-9]{1,10}$",
    message="Library code must be 1 to 10 capital letters or digits, e.g. MAIN.",
)


class Library(models.Model):
    """
    Represents a single library tenant in the system.

    This model maps directly onto the 'library' table that was already
    created in PostgreSQL via raw SQL (see the schema script). Because the
    table already exists and is managed outside of Django's migration
    system, we set `managed = False` on the Meta class below — Django will
    read/write to this table, but will NEVER try to create, alter, or drop
    it through migrations. Any future schema changes must be made directly
    in PostgreSQL (matching the rest of the project's approach).

    Field-by-field, this mirrors the SQL definition:

        library_id UUID PRIMARY KEY DEFAULT gen_random_uuid()
        name VARCHAR(150) NOT NULL UNIQUE
        logo VARCHAR(500)
        url VARCHAR(255) UNIQUE
        primary_color VARCHAR(20)
        secondary_color VARCHAR(20)
        enabled_modules JSONB
        status VARCHAR(20) NOT NULL DEFAULT 'active'
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    """

    # --- Status choices ---
    # Defining allowed values as class-level constants rather than bare
    # strings serves two purposes:
    #   1. Django uses them to validate incoming data at the model/form
    #      level (in addition to the CHECK constraint in Postgres).
    #   2. They give us a single source of truth — if we ever need to
    #      reference these values elsewhere in code (e.g. filtering only
    #      active libraries), we write Library.Status.ACTIVE rather than
    #      the raw string "active", which makes typos impossible and
    #      refactoring easier.
    class Status(models.TextChoices):
        # TextChoices generates a tuple of (db_value, human_readable_label)
        # for each member. ACTIVE produces ("active", "Active") and
        # INACTIVE produces ("inactive", "Inactive"). Django stores the
        # db_value in the database and uses the label in admin/forms.
        ACTIVE = "active", "Active"
        INACTIVE = "inactive", "Inactive"

    # --- Primary Key ---
    # default=uuid.uuid4 generates a UUID on the Python side the moment
    # a new Library instance is created, before any SQL is sent. This is
    # necessary because managed=False means Django can't rely on the
    # database's DEFAULT gen_random_uuid() being triggered through the ORM.
    library_id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )

    # The short code of the library, e.g. "MAIN". It is part of every
    # automatically made barcode of this library's copies
    # ("9780141439518-MAIN-0001", see apps/book_copies/barcode.py), so:
    #   - it is REQUIRED (an empty code made barcodes like "...--0001", and
    #     the second library with an empty code crashed the create with a
    #     500, because codes are unique);
    #   - it is PERMANENT once the library exists (changing it would leave
    #     the barcodes already printed on books pointing at a code that no
    #     longer exists). The serializer and the Django admin refuse a
    #     change, and sql/library_code_lock.sql makes the database refuse it.
    # The validator below is used by the Django admin form and by the API.
    library_code = models.CharField(
        max_length=10,
        unique=True,
        null=False,
        blank=False,
        validators=[LIBRARY_CODE_VALIDATOR],
        help_text="Short branch code in capitals, e.g. 'MAIN', 'WEST'. Cannot be changed later.",
    )

    # --- Core fields ---
    # max_length values match the VARCHAR lengths defined in SQL exactly.
    # unique=True mirrors the UNIQUE constraints in the schema.
    name = models.CharField(
        max_length=150,
        unique=True,
        null=False,
        blank=False,
        help_text="The display name of the library. Must be unique across the system.",
    )

    logo = models.CharField(
        max_length=500,
        null=True,
        blank=True,
        help_text="URL or path to the library's logo image.",
    )

    url = models.CharField(
        max_length=255,
        unique=True,
        null=True,
        blank=True,
        help_text="The library's public-facing URL/subdomain, if any.",
    )

    primary_color = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        help_text="Primary branding color (e.g. hex code) for this library's theme.",
    )

    secondary_color = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        help_text="Secondary branding color (e.g. hex code) for this library's theme.",
    )

    # --- JSON field ---
    # Maps to the JSONB column in Postgres. Django's JSONField handles the
    # conversion between Python dicts/lists and JSON automatically.
    enabled_modules = models.JSONField(
        null=True,
        blank=True,
        default=dict,
        help_text="JSON object describing which system modules are enabled for this library.",
    )

    # --- Status field ---
    # Uses the Status choices class defined above. choices=Status.choices
    # tells Django the only valid values are "active" and "inactive".
    # default=Status.ACTIVE means every newly created library starts as
    # active unless explicitly set otherwise — this mirrors the DEFAULT
    # 'active' we added to the Postgres column via ALTER TABLE.
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
        null=False,
        blank=False,
        help_text="Whether this library is currently active or inactive.",
    )

    # --- Timestamps ---
    # auto_now_add=True makes Django set this automatically the moment the
    # row is created, mirroring the SQL `DEFAULT CURRENT_TIMESTAMP`.
    created_at = models.DateTimeField(
        auto_now_add=True,
        editable=False,
    )

    class Meta:
        managed = False
        db_table = "library"
        verbose_name = "Library"
        verbose_name_plural = "Libraries"
        indexes = [
            models.Index(fields=["name"], name="idx_library_name"),
        ]

    def __str__(self):
        return self.name

    @property
    def is_open(self):
        """
        False when the library has been closed (status "inactive").

        What "inactive" means (decided 2026-12-15): the library's data is
        kept untouched and an admin can switch it back, but meanwhile
          - its librarians can't log in (User.is_active),
          - no new loans (borrow_transactions checkout views),
          - no new members (members create and import).
        Returns, and everything else that only reads or closes things,
        keep working, so books that are out can still come back.
        """
        return self.status == self.Status.ACTIVE


# The answer given when something is refused because the library is closed.
LIBRARY_INACTIVE_MESSAGE = (
    "This library is inactive. An admin can reactivate it in the library settings."
)
