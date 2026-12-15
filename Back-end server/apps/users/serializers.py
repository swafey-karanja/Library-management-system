from rest_framework import serializers
from django.contrib.auth.password_validation import validate_password
from .models import User, UserRole, UserStatus
from apps.libraries.models import Library


# ---------------------------------------------------------------------------
# CREATE USER SERIALIZER
# ---------------------------------------------------------------------------
# Used when an admin/librarian registers a new system user (POST /api/v1/users/).
# Handles input validation and secure password hashing before saving.
# Roles a NEW account can have, and the only roles an admin can give.
# The model still knows the old "user" role (existing rows may have it),
# but no account can be created with it or moved to it any more.
ASSIGNABLE_ROLES = [UserRole.ADMIN, UserRole.LIBRARIAN]

EMAIL_TAKEN = "An account with this email already exists."


class UserCreateSerializer(serializers.ModelSerializer):
    """
    Input for POST /users/ (admins only, see UserListCreateView).

    - role: "admin" or "librarian" only.
    - status: NOT accepted from the client. Every new account starts
      "inactive" and becomes active only when its owner clicks the link
      in the activation email. Before, the client's status was saved as
      sent, so an account could be created already active with a password
      chosen by whoever created it, skipping the email step entirely.
    """

    library_id = serializers.PrimaryKeyRelatedField(
        source="library",
        queryset=Library.objects.all(),
    )
    password = serializers.CharField(
        write_only=True,
        min_length=8,
        validators=[validate_password],
    )
    role = serializers.ChoiceField(choices=ASSIGNABLE_ROLES)
    # Declared by hand so the automatic "unique" check (which compares the
    # exact spelling, so "Jane@x.com" and "jane@x.com" both passed) is
    # replaced by the case-insensitive check in validate_email below.
    email = serializers.EmailField(max_length=255)

    class Meta:
        model = User
        fields = [
            "user_id",
            "library_id",
            "name",
            "email",
            "password",
            "role",
            "status",
        ]
        # status is read-only: shown in the response, never taken from input.
        read_only_fields = ["user_id", "status"]
        extra_kwargs = {
            "password": {"write_only": True},
        }

    def validate_email(self, value):
        """
        Store every email lower-cased and refuse one that is already used
        in ANY spelling: "Jane@x.com" is taken if "jane@x.com" exists.
        (Two people creating the same address at the same moment can both
        pass this check; the unique index in sql/users_email_unique.sql
        then refuses the second, and the view turns that into a 400.)
        """
        value = User.objects.clean_email(value)
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError(EMAIL_TAKEN)
        return value

    def create(self, validated_data):
        password = validated_data.pop("password")
        library = validated_data.pop("library")  # a Library instance, from library_id input
        return User.objects.create_user(
            password=password,
            library_id=library.library_id,  # the raw UUID the manager expects
            status=UserStatus.INACTIVE,
            **validated_data,
        )


class UserUpdateSerializer(serializers.ModelSerializer):
    """
    Input for PATCH /users/<user_id>/ when an ADMIN edits an account.
    (Everyone else may only change their own name: UserDetailView checks
    that before this serializer is used.)

    library_id is declared by hand: listed as a plain name in `fields` it
    became a read-only field, so changing a user's library was silently
    ignored.
    """

    role = serializers.ChoiceField(choices=ASSIGNABLE_ROLES, required=False)
    status = serializers.ChoiceField(choices=UserStatus.CHOICES, required=False)
    library_id = serializers.PrimaryKeyRelatedField(
        source="library", queryset=Library.objects.all(), required=False,
    )

    class Meta:
        model = User
        fields = ["name", "role", "status", "library_id"]

    def update(self, instance, validated_data):
        """
        Called by serializer.save() on an existing user. Only the fields
        actually sent are in validated_data (partial update), so only
        those change.
        """
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save()
        return instance


class ChangePasswordSerializer(serializers.Serializer):
    """
    Input for POST /users/<user_id>/change-password/.

    Context needed: "request" (who is asking) and "user" (whose password
    changes; ChangePasswordView passes both).

    - Changing YOUR OWN password: current_password is required and must
      be your current password (so someone who finds your laptop logged
      in can't lock you out).
    - An ADMIN setting SOMEONE ELSE's password: no current_password. The
      admin doesn't know it, and before, the check was done against the
      ADMIN's own password, which made no sense. "Must differ from the
      current password" is checked against that user's password.
    """

    # `Serializer` (not ModelSerializer) because we're not saving a model directly —
    # we're validating fields and then calling set_password() in the view.
    current_password = serializers.CharField(write_only=True, required=False)
    new_password = serializers.CharField(
        write_only=True,
        min_length=8,
        validators=[validate_password],
    )

    def _is_own_password(self):
        return self.context["user"].pk == self.context["request"].user.pk

    def validate(self, attrs):
        target = self.context["user"]
        if self._is_own_password():
            current = attrs.get("current_password")
            if not current:
                raise serializers.ValidationError(
                    {"current_password": "This field is required."}
                )
            if not target.check_password(current):
                raise serializers.ValidationError(
                    {"current_password": "Current password is incorrect."}
                )
        # check_password() hashes, so compare with the TARGET's stored
        # password, whoever is asking.
        if target.check_password(attrs["new_password"]):
            raise serializers.ValidationError(
                {"new_password": "New password must differ from the current password."}
            )
        return attrs


# ---------------------------------------------------------------------------
# USER RESPONSE SERIALIZER
# ---------------------------------------------------------------------------
# Read-only serializer used to format User objects in all API responses.
# Kept separate so we have one consistent shape for all outgoing user data.
class UserResponseSerializer(serializers.ModelSerializer):

    class Meta:
        model = User
        fields = [
            "user_id",
            "library_id",
            "name",
            "email",
            "role",
            "status",
        ]
        # All fields are read-only here — this serializer is only used for output.
        read_only_fields = fields


# ---------------------------------------------------------------------------
# PASSWORD RESET REQUEST SERIALIZER
# ---------------------------------------------------------------------------
# Validates the email submitted on the "forgot password" form.
class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return User.objects.clean_email(value)


# ---------------------------------------------------------------------------
# PASSWORD RESET CONFIRM SERIALIZER
# ---------------------------------------------------------------------------
# Validates the uid, token, and new password submitted on the reset form.
class PasswordResetConfirmSerializer(serializers.Serializer):

    uid = serializers.UUIDField()
    token = serializers.CharField()
    new_password = serializers.CharField(
        write_only=True,
        min_length=8,
        validators=[validate_password],
    )
    confirm_password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        if attrs["new_password"] != attrs["confirm_password"]:
            raise serializers.ValidationError(
                {"confirm_password": "Passwords do not match."}
            )
        return attrs


# ---------------------------------------------------------------------------
# EMAIL ACTIVATION SERIALIZER
# ---------------------------------------------------------------------------
# Validates the uid and token submitted by the frontend after the user
# clicks the activation link in their welcome email.
class EmailActivationSerializer(serializers.Serializer):
    uid = serializers.UUIDField()
    token = serializers.CharField()
