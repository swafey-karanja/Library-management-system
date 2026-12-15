import uuid
import hashlib
import logging

from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.pagination import PageNumberPagination
from django.contrib.auth.models import update_last_login
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.settings import api_settings as jwt_settings
from rest_framework_simplejwt.utils import get_md5_hash_password
from django.db import IntegrityError, transaction

from .models import User, UserRole, UserStatus, PasswordResetToken, EmailActivationToken
from .serializers import (
    EMAIL_TAKEN,
    UserCreateSerializer,
    UserUpdateSerializer,
    UserResponseSerializer,
    ChangePasswordSerializer,
    PasswordResetRequestSerializer,
    PasswordResetConfirmSerializer,
    EmailActivationSerializer,
)
from core.permissions import (
    IsAdminOrLibrarian,
    IsAdminUser,
    IsSameUserOrAdmin,
)

from core.search import filter_by_tokens
from core.throttles import (
    EmailLinkIPThrottle,
    LoginEmailThrottle,
    LoginIPThrottle,
    PasswordResetEmailThrottle,
    PasswordResetIPThrottle,
    TokenRefreshIPThrottle,
)

from django.utils import timezone
from datetime import timedelta

from .tasks import send_password_reset_task, send_user_activation_email_task
from django.conf import settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# HELPER
# ---------------------------------------------------------------------------


def get_user_or_404(user_id):
    try:
        return User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return None


# ---------------------------------------------------------------------------
# WHO CAN SEE AND CHANGE WHICH ACCOUNTS
#
#   admin      sees every account in every library, and is the only role
#              that can create accounts, change roles / status / library,
#              deactivate, or resend an activation email.
#   librarian  sees the accounts of their OWN library (read-only).
#   anyone     sees their own account and may change their own NAME
#              (and their password, through change-password).
#
# Before, the single-user endpoints below had no library check at all and
# let any logged-in account edit any field of its own record, role
# included: a librarian (or a "user") could make themselves admin, and a
# librarian could edit, suspend or deactivate accounts of other libraries.
# ---------------------------------------------------------------------------


def visible_users_for(user):
    """
    The accounts `user` is allowed to SEE, as a queryset. Every endpoint
    that looks up one account by id searches inside this, so an account
    the caller may not see gives 404, exactly as if the id didn't exist
    (which also doesn't reveal that it does).
    """
    if user.is_admin:
        return User.objects.all()
    if user.role == UserRole.LIBRARIAN:
        return User.objects.filter(library_id=user.library_id)
    return User.objects.filter(pk=user.pk)


def find_visible_user(request, user_id):
    """The account `user_id` if the caller may see it, else None."""
    return visible_users_for(request.user).filter(pk=user_id).first()


# ---------------------------------------------------------------------------
# EMAIL LINKS AND SESSIONS
# ---------------------------------------------------------------------------


def cancel_email_links(user):
    """
    Make every unused activation link and password-reset link of `user`
    useless (marked as used, the same as after a click).

    Called when an admin suspends or deactivates an account. Before, an
    activation link sent earlier stayed valid for 24 hours, and the
    activation endpoint turned ANY non-active account active, so a
    suspended user could click their old welcome email and undo the
    suspension themselves.
    """
    EmailActivationToken.objects.filter(user=user, is_used=False).update(is_used=True)
    PasswordResetToken.objects.filter(user=user, is_used=False).update(is_used=True)


def new_tokens_for(user):
    """
    A fresh access + refresh token pair, as login returns.

    Used after a password change: the change ends every session that
    existed before it (see CHECK_REVOKE_TOKEN in settings.py), including
    the one that made the change, so that person gets new tokens back
    and stays logged in.
    """
    refresh = RefreshToken.for_user(user)
    return {"access": str(refresh.access_token), "refresh": str(refresh)}


NOT_FOUND = {"detail": "User not found."}

# Fields anyone may change on their OWN account.
SELF_EDITABLE_FIELDS = {"name"}


# ---------------------------------------------------------------------------
# USER LIST + CREATE
# GET  /api/v1/users/   → list users: a librarian's own library, or every
#                         library for an admin            (admin + librarian)
# POST /api/v1/users/   → create a new account            (admin only)
# ---------------------------------------------------------------------------


class UserPagination(PageNumberPagination):
    """
    50 accounts per page (?page=2, ?page=3 ...), like the books list.

    Why: without pages, the list sent EVERY account in one response.
    Fine for a few staff, but it grows with the system (5,000 accounts
    took 177 ms and 0.9 MB in one response). With pages, the response
    is always small, and "count" in it tells the frontend how many
    accounts match in total.
    """

    page_size = 50
    max_page_size = 50


class UserListCreateView(APIView):
    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAdminUser()]
        return [IsAdminOrLibrarian()]

    def get(self, request):
        """
        Librarians get the users of their own library; admins get the
        users of every library, or of one with ?library_id=<uuid>.

        Supports optional search via query params:
            ?name=jane            -> only users whose name matches "jane"
            ?email=doe             -> only users whose email matches "doe"
            ?name=jane&email=doe   -> BOTH must match (combined with AND)

        Both use the same tokenized, punctuation/order-insensitive
        matching as the books and members search (see core/search.py) -
        e.g. ?name=Doe, Jane and ?name=Jane Doe return the same users.
        """
        users = visible_users_for(request.user)

        library_id = request.query_params.get("library_id")
        if library_id and request.user.is_admin:
            try:
                users = users.filter(library_id=uuid.UUID(library_id))
            except ValueError:
                return Response(
                    {"detail": "library_id must be a valid id."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # request.query_params is a QueryDict (GET params) - .get()
        # returns None if the param wasn't supplied at all, which is
        # exactly the "not searching on this field" signal we want.
        name_query = request.query_params.get("name")
        email_query = request.query_params.get("email")

        # Each call further narrows `users` - calling filter_by_tokens
        # twice in a row (once per field) combines them with AND.
        if name_query:
            users = filter_by_tokens(users, "name", name_query)
        if email_query:
            users = filter_by_tokens(users, "email", email_query)

        # The user_id tiebreak keeps the order identical between requests,
        # so no account is skipped or shown twice across pages.
        users = users.order_by("name", "user_id")

        # An APIView (unlike a generic ListAPIView) doesn't paginate by
        # itself, so the paginator is called by hand: it reads ?page=,
        # runs a COUNT plus a LIMIT/OFFSET query, and wraps the rows as
        # {"count", "next", "previous", "results"}.
        paginator = UserPagination()
        page = paginator.paginate_queryset(users, request, view=self)
        serializer = UserResponseSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request):
        """
        Create a new account (admins only). The role must be "admin" or
        "librarian"; the account always starts "inactive" (see
        UserCreateSerializer) and its activation email is sent right
        after it is saved. library_id defaults to the admin's own library
        if not sent.
        """
        data = request.data.copy()
        data.setdefault("library_id", str(request.user.library_id))

        serializer = UserCreateSerializer(data=data)
        if serializer.is_valid():
            try:
                # savepoint: if the INSERT fails, only it is undone and the
                # request's transaction (if any) can carry on.
                with transaction.atomic():
                    user = serializer.save()
            except IntegrityError:
                # The email check in the serializer passed, but someone
                # created the same address (in any upper/lower case) at the
                # same moment, and the database's unique index refused this
                # one. Report it like the normal check would.
                return Response(
                    {"email": [EMAIL_TAKEN]}, status=status.HTTP_400_BAD_REQUEST
                )
            queued = _send_activation(user)
            body = dict(UserResponseSerializer(user).data)
            # The account IS created either way. This tells the admin
            # whether the activation email is on its way ("queued") or
            # could not be queued ("not_sent": use resend-activation
            # once the queue is back).
            body["activation_email"] = "queued" if queued else "not_sent"
            return Response(body, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ---------------------------------------------------------------------------
# USER DETAIL
# GET    /api/v1/users/<user_id>/  → one account (see "who can see" above)
# PATCH  /api/v1/users/<user_id>/  → admin: name/role/status/library;
#                                    anyone else: their own name only
# DELETE /api/v1/users/<user_id>/  → deactivate (admin only)
# ---------------------------------------------------------------------------


class UserDetailView(APIView):
    def get_permissions(self):
        if self.request.method == "DELETE":
            return [IsAdminUser()]
        return [IsAuthenticated()]

    def get(self, request, user_id):
        user = find_visible_user(request, user_id)
        if not user:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        return Response(UserResponseSerializer(user).data, status=status.HTTP_200_OK)

    def patch(self, request, user_id):
        """Partial update — only fields present in the request body are changed."""
        user = find_visible_user(request, user_id)
        if not user:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)

        if not request.user.is_admin:
            # Not an admin: only your own account, and only your name.
            # A librarian can SEE colleagues (so this is 403, not 404),
            # but can't change them.
            if user.pk != request.user.pk:
                return Response(
                    {"detail": "Only an admin can change another user's account."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            not_allowed = sorted(set(request.data) - SELF_EDITABLE_FIELDS)
            if not_allowed:
                # Refused, not silently ignored, so the caller knows the
                # change did NOT happen.
                return Response(
                    {"detail": f"You can only change your own name. Not allowed: {', '.join(not_allowed)}."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        serializer = UserUpdateSerializer(user, data=request.data, partial=True)
        if serializer.is_valid():
            updated_user = serializer.save()
            if updated_user.status != UserStatus.ACTIVE:
                # Suspended or made inactive: links in old emails must not
                # let the person switch the account back on (see
                # cancel_email_links). Their tokens stop working by
                # themselves: authentication refuses non-active accounts.
                cancel_email_links(updated_user)
            return Response(
                UserResponseSerializer(updated_user).data, status=status.HTTP_200_OK
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, user_id):
        """
        Soft delete (admins only) — sets status to 'inactive' rather than
        removing the row, preserving all historical records linked to this
        user. An inactive user can't log in, and their existing tokens stop
        working at once (JWT authentication checks is_active on every
        request).
        """
        user = find_visible_user(request, user_id)
        if not user:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)

        if request.user.user_id == user.user_id:
            return Response(
                {"detail": "You cannot deactivate your own account."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.status = UserStatus.INACTIVE
        user.save(update_fields=["status"])
        # A deactivated account is "inactive" again, which is also the
        # status of a brand-new account waiting for its welcome email, so
        # an unused activation link would switch it straight back on.
        cancel_email_links(user)

        return Response(
            {"detail": "User deactivated successfully."},
            status=status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# CHANGE PASSWORD
# POST /api/v1/users/<user_id>/change-password/
#
# Only the account owner or an admin can change a password.
# Librarians cannot change another user's password.
# ---------------------------------------------------------------------------


class ChangePasswordView(APIView):
    permission_classes = [IsSameUserOrAdmin]

    def post(self, request, user_id):
        user = get_user_or_404(user_id)
        if not user:
            return Response(
                {"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND
            )

        self.check_object_permissions(request, user)

        # The serializer needs to know who is asking (request.user) and whose
        # password changes (user): the rules differ when an admin sets
        # someone else's password. See ChangePasswordSerializer.
        serializer = ChangePasswordSerializer(
            data=request.data, context={"request": request, "user": user}
        )
        if serializer.is_valid():
            user.set_password(serializer.validated_data["new_password"])  # type: ignore
            user.save(update_fields=["password"])
            # From here on every token issued before this change is
            # refused (settings.py: CHECK_REVOKE_TOKEN), so anyone who stole
            # a token is logged out. An old "forgot password" link must not
            # be usable either.
            PasswordResetToken.objects.filter(user=user, is_used=False).update(is_used=True)
            body = {"detail": "Password updated successfully. Other sessions were logged out."}
            if user.pk == request.user.pk:
                # The caller's own tokens just stopped working too; hand
                # out new ones so they stay logged in on THIS device.
                # (An admin changing someone else's password keeps their
                # own tokens, which were not affected.)
                body.update(new_tokens_for(user))
            return Response(body, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ---------------------------------------------------------------------------
# LOGIN
# POST /api/v1/users/login/
# ---------------------------------------------------------------------------


class LoginView(APIView):
    permission_classes = [AllowAny]
    # Rate limits: per IP and per email address (core/throttles.py).
    throttle_classes = [LoginIPThrottle, LoginEmailThrottle]

    def post(self, request):
        email = request.data.get("email", "")
        password = request.data.get("password", "")

        # Anything but text (a number, a list...) used to crash with a 500.
        if not isinstance(email, str) or not isinstance(password, str) \
                or not email.strip() or not password:
            return Response(
                {"detail": "Email and password are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            # Case-insensitive: see UserManager.get_by_natural_key.
            user = User.objects.get_by_natural_key(email)
        except User.DoesNotExist:
            # Hash the typed password anyway, and throw the result away.
            # Checking a password takes ~150 ms ON PURPOSE (that's what
            # makes stolen hashes slow to crack). Before, an unknown email
            # answered in ~1 ms and a known one in ~160 ms, so the same
            # error message didn't hide which emails have accounts: the
            # response TIME gave it away. Now both take the same time.
            # (Django's own login backend does exactly this.)
            User().set_password(password)
            # Return the same message for both "not found" and "wrong password"
            # so we don't leak whether an email address is registered.
            return Response(
                {"detail": "Invalid credentials."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if not user.check_password(password):
            return Response(
                {"detail": "Invalid credentials."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if not user.is_active:
            # Say which one it is: the account, or the whole library
            # (see User.is_active). The password was right, so this
            # reveals nothing to someone who doesn't already have it.
            detail = (
                "This account is inactive. Contact your administrator."
                if user.status != UserStatus.ACTIVE
                else "Your library is inactive. Contact your administrator."
            )
            return Response({"detail": detail}, status=status.HTTP_403_FORBIDDEN)

        refresh = RefreshToken.for_user(user)
        # Record the login time. SimpleJWT's /api/v1/auth/token/ already
        # does this (UPDATE_LAST_LOGIN in settings.py); this endpoint
        # didn't, so last_login stayed empty for everyone who logged in
        # through the frontend.
        update_last_login(None, user)

        return Response(
            {
                "access": str(refresh.access_token),
                "refresh": str(refresh),
                "user": UserResponseSerializer(user).data,
            },
            status=status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# LOGOUT
# POST /api/v1/users/logout/
# ---------------------------------------------------------------------------


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get("refresh")
        if not refresh_token:
            return Response(
                {"detail": "Refresh token is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            token = RefreshToken(refresh_token)
            token.blacklist()
        except Exception:
            return Response(
                {"detail": "Invalid or already expired token."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {"detail": "Logged out successfully."}, status=status.HTTP_200_OK
        )


# ---------------------------------------------------------------------------
# ME — current authenticated user's own profile
# GET /api/v1/users/me/
# ---------------------------------------------------------------------------


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(
            UserResponseSerializer(request.user).data, status=status.HTTP_200_OK
        )


# ---------------------------------------------------------------------------
# PASSWORD RESET REQUEST
# POST /api/v1/users/password-reset/
#
# Step 1 of the flow: user submits their email address.
# We always return the same 200 response whether the email exists or not —
# this prevents attackers from using this endpoint to discover registered emails.
# ---------------------------------------------------------------------------
class PasswordResetRequestView(APIView):
    permission_classes = [AllowAny]
    # Each request sends an email, so it is limited per IP and per email
    # address (core/throttles.py): stops anyone flooding an inbox.
    throttle_classes = [PasswordResetIPThrottle, PasswordResetEmailThrottle]

    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        email = serializer.validated_data["email"]  # type: ignore

        # Hand the whole job (find the account, make the link, send the
        # email) to the worker: see send_password_reset_task in tasks.py.
        # This view does exactly the same thing for every address, so
        # neither its answer nor how long it takes reveals whether the
        # address has an account.
        if not _queue(send_password_reset_task, email):
            # The queue (Redis) is down. Also the same for every address,
            # so it reveals nothing, and it's honest: no email will come.
            return Response(
                {"detail": "Password reset is unavailable right now. Please try again in a few minutes."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            {"detail": "If that email is registered, a reset link has been sent."},
            status=status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# PASSWORD RESET CONFIRM
# POST /api/v1/users/password-reset/confirm/
#
# Step 2 of the flow: user submits uid + token from the email link
# plus their new password (entered twice on the reset form).
# ---------------------------------------------------------------------------
class PasswordResetConfirmView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [EmailLinkIPThrottle]

    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        uid = serializer.validated_data["uid"]  # type: ignore
        raw_token = serializer.validated_data["token"]  # type: ignore
        new_password = serializer.validated_data["new_password"]  # type: ignore

        # --- Look up the user ---
        try:
            user = User.objects.get(pk=uid)
        except User.DoesNotExist:
            return Response(
                {"detail": "Invalid or expired reset link."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # --- Look up the token by hashing the submitted raw token ---
        # We never store the raw token, so we hash it and compare against
        # what's in the DB — same approach as verifying a hashed password.
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

        try:
            reset_token = PasswordResetToken.objects.get(
                user=user,
                token_hash=token_hash,
            )
        except PasswordResetToken.DoesNotExist:
            return Response(
                {"detail": "Invalid or expired reset link."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # --- Validate the token ---
        if not reset_token.is_valid():
            return Response(
                {"detail": "This reset link has expired or has already been used."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # --- Apply the new password ---
        user.set_password(new_password)
        user.save(update_fields=["password"])

        # Mark the token as used so it can't be replayed.
        reset_token.is_used = True
        reset_token.save(update_fields=["is_used"])
        # The new password also logs out every existing session (tokens
        # carry a fingerprint of the old password: CHECK_REVOKE_TOKEN in
        # settings.py). That is the point of a reset when an account may
        # have been taken over.

        return Response(
            {"detail": "Password reset successfully. You can now log in."},
            status=status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# HELPER — generates an activation token and fires the welcome email.
# Extracted into a standalone function so it can be called from the
# user create view without making that view too long.
# ---------------------------------------------------------------------------
def _queue(task, *args):
    """
    Put a Celery task on the queue. True if queued, False if the queue
    (Redis) could not be reached.

    .delay() talks to Redis over the network and raises if Redis is down.
    The caller has usually saved its work already, so the error is logged
    (with its stack trace) and the caller decides what to tell the user,
    instead of turning a saved request into a 500. Same as
    apps/members/views.py::_queue_task.
    """
    try:
        task.delay(*args)
        return True
    except Exception:
        logger.exception("Could not queue %s", task.name)
        return False


def _send_activation(user, request=None):
    """
    Creates an EmailActivationToken for the given user and queues the
    welcome / activation email (sent by the Celery worker, see tasks.py).
    Returns True if the email was queued, False if the queue was down.
    """
    raw_token = str(uuid.uuid4())
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

    # Invalidate any pre-existing unused tokens for this user first.
    EmailActivationToken.objects.filter(user=user, is_used=False).update(is_used=True)

    EmailActivationToken.objects.create(
        user=user,
        token_hash=token_hash,
        expires_at=timezone.now() + timedelta(hours=24),
    )

    frontend_url = settings.FRONTEND_URL.rstrip("/")
    activation_url = (
        f"{frontend_url}/activate" f"?uid={user.user_id}" f"&token={raw_token}"
    )

    return _queue(send_user_activation_email_task, str(user.user_id), activation_url)


# ---------------------------------------------------------------------------
# EMAIL ACTIVATION
# POST /api/v1/users/activate/
#
# Called by the frontend immediately after the user clicks the link in
# their welcome email. No authentication required — the uid + token pair
# is the proof of identity.
# ---------------------------------------------------------------------------
class EmailActivationView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [EmailLinkIPThrottle]

    def post(self, request):
        serializer = EmailActivationSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        uid = serializer.validated_data["uid"]  # type: ignore
        raw_token = serializer.validated_data["token"]  # type: ignore

        # Look up the user.
        try:
            user = User.objects.get(pk=uid)
        except User.DoesNotExist:
            return Response(
                {"detail": "Invalid activation link."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # If the user is already active the link was clicked more than once.
        if user.status == UserStatus.ACTIVE:
            return Response(
                {"detail": "This account has already been activated."},
                status=status.HTTP_200_OK,
            )

        # A suspended account is switched back on only by an admin. Before,
        # any non-active account was activated here, so an old welcome
        # link undid a suspension.
        if user.status == UserStatus.SUSPENDED:
            return Response(
                {"detail": "This account is suspended. Contact your administrator."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Hash the submitted token and look it up.
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

        try:
            activation_token = EmailActivationToken.objects.get(
                user=user,
                token_hash=token_hash,
            )
        except EmailActivationToken.DoesNotExist:
            return Response(
                {"detail": "Invalid activation link."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not activation_token.is_valid():
            return Response(
                {
                    "detail": "This activation link has expired. Contact your administrator to resend it."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Activate the account and invalidate the token.
        user.status = UserStatus.ACTIVE
        user.save(update_fields=["status"])

        activation_token.is_used = True
        activation_token.save(update_fields=["is_used"])

        return Response(
            {"detail": "Account activated successfully. You can now log in."},
            status=status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# RESEND ACTIVATION EMAIL
# POST /api/v1/users/<user_id>/resend-activation/
#
# Admin or librarian can trigger a fresh activation email if the original
# link expired before the user clicked it.
# ---------------------------------------------------------------------------
class ResendActivationView(APIView):
    # Admins only: accounts are managed by admins (see "who can see and
    # change which accounts" above). Before, any librarian could do this
    # for any account of any library.
    permission_classes = [IsAdminUser]

    def post(self, request, user_id):
        user = find_visible_user(request, user_id)
        if not user:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)

        if user.status == UserStatus.ACTIVE:
            return Response(
                {"detail": "This account is already active."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if user.status == UserStatus.SUSPENDED:
            # The link would be refused anyway (EmailActivationView). To
            # lift a suspension, the admin changes the status.
            return Response(
                {"detail": "This account is suspended. Change its status before sending an activation email."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not _send_activation(user):
            # Before, this said "resent successfully" even when the send
            # failed. The new link is saved; only the email is missing,
            # so trying again later is safe.
            return Response(
                {"detail": "The activation email could not be queued. Please try again in a few minutes."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            {"detail": "Activation email queued. It should arrive within a few minutes."},
            status=status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# JWT ENDPOINTS FROM SIMPLEJWT, WITH OUR RULES ADDED
# POST /api/v1/auth/token/          → same as /api/v1/users/login/
# POST /api/v1/auth/token/refresh/  → swap a refresh token for new tokens
#
# core/urls.py uses these instead of SimpleJWT's own views.
# ---------------------------------------------------------------------------


class ThrottledTokenObtainPairView(TokenObtainPairView):
    """
    SimpleJWT's login endpoint, with the SAME rate limits as our
    /users/login/ (and the same counters, since the throttles share their
    scope names). Without this, the limits on /users/login/ could be
    bypassed simply by guessing passwords here instead.
    """
    throttle_classes = [LoginIPThrottle, LoginEmailThrottle]


class PasswordAwareTokenRefreshSerializer(TokenRefreshSerializer):
    """
    SimpleJWT checks the password fingerprint (CHECK_REVOKE_TOKEN) when a
    token is USED on an API call, but not when a refresh token is swapped
    for new tokens. Without this check, a refresh token stolen before a
    password change could still be swapped for new tokens (useless ones,
    since they'd carry the old fingerprint, but it hides that the session
    is over). This makes the refresh endpoint answer 401 at once.
    """

    def validate(self, attrs):
        refresh = self.token_class(attrs["refresh"])
        if jwt_settings.CHECK_REVOKE_TOKEN:
            user = User.objects.filter(
                pk=refresh.payload.get(jwt_settings.USER_ID_CLAIM)
            ).first()
            if user is None or refresh.payload.get(
                jwt_settings.REVOKE_TOKEN_CLAIM
            ) != get_md5_hash_password(user.password):
                raise InvalidToken("The password has changed since this token was issued.")
        return super().validate(attrs)


class ThrottledTokenRefreshView(TokenRefreshView):
    serializer_class = PasswordAwareTokenRefreshSerializer
    throttle_classes = [TokenRefreshIPThrottle]
