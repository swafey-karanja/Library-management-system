"""
Tests for the users app.

Plain TestCase only: each test runs inside a transaction that is rolled
back at the end, so nothing written here survives, even though the test
database is the real one (KEEPDB). Never use TransactionTestCase here.

The activation email is replaced with a mock, so no email is sent.
"""
from unittest import mock

from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.borrow_transactions.tests import (
    _call, _uid, make_admin, make_librarian, make_library,
)
from apps.users.models import User, UserRole, UserStatus
from apps.users.views import (
    ResendActivationView, UserDetailView, UserListCreateView,
)

# The activation email is queued with .delay(); replacing .delay means
# nothing goes to Celery and the test can see what would have been queued.
SEND = "apps.users.views.send_user_activation_email_task.delay"
PASSWORD = "Str0ng!Passw0rd#"


def make_plain_user(library):
    """An account with the old "user" role (no longer creatable)."""
    user = User(library=library, name="Plain User", email=f"{_uid()}@example.com",
                role=UserRole.USER, status=UserStatus.ACTIVE, password="not-used")
    user.save()
    return user


def _list(user, query=""):
    request = APIRequestFactory().get("/unused/" + query)
    force_authenticate(request, user=user)
    return UserListCreateView.as_view()(request)


class UsersTestCase(TestCase):
    def setUp(self):
        # Replace the email sender for every test (started here, undone
        # automatically at the end of each test by addCleanup).
        patcher = mock.patch(SEND)
        self.send = patcher.start()
        self.addCleanup(patcher.stop)
        self.library = make_library()
        self.other_library = make_library()
        self.admin = make_admin(self.library)
        self.librarian = make_librarian(self.library)
        self.colleague = make_librarian(self.library)
        self.other_admin = make_admin(self.other_library)
        self.other_librarian = make_librarian(self.other_library)

    def patch(self, user, target, body):
        return _call(UserDetailView, "patch", user, body, user_id=target.pk)

    def new_account(self, user, **fields):
        body = {"name": "New Person", "email": f"{_uid()}@example.com",
                "password": PASSWORD, "role": "librarian"}
        body.update(fields)
        return _call(UserListCreateView, "post", user, body)


class SelfEditTests(UsersTestCase):
    """Issue 1: nobody can raise their own role (or status, or library)."""

    def test_librarian_cannot_make_themselves_admin(self):
        response = self.patch(self.librarian, self.librarian, {"role": "admin"})

        self.assertEqual(response.status_code, 403)
        self.librarian.refresh_from_db()
        self.assertEqual(self.librarian.role, UserRole.LIBRARIAN)

    def test_plain_user_cannot_make_themselves_admin(self):
        plain = make_plain_user(self.library)
        response = self.patch(plain, plain, {"role": "admin"})

        self.assertEqual(response.status_code, 403)
        plain.refresh_from_db()
        self.assertEqual(plain.role, UserRole.USER)

    def test_cannot_change_own_status_or_library(self):
        for body in ({"status": "active"}, {"library_id": str(self.other_library.pk)}):
            self.assertEqual(self.patch(self.librarian, self.librarian, body).status_code, 403)

    def test_anyone_can_change_their_own_name(self):
        response = self.patch(self.librarian, self.librarian, {"name": "New Name"})

        self.assertEqual(response.status_code, 200, response.data)
        self.librarian.refresh_from_db()
        self.assertEqual(self.librarian.name, "New Name")

    def test_admin_can_change_roles_status_and_library(self):
        response = self.patch(self.admin, self.colleague, {
            "role": "admin", "status": "suspended", "library_id": str(self.other_library.pk),
        })

        self.assertEqual(response.status_code, 200, response.data)
        self.colleague.refresh_from_db()
        self.assertEqual(
            (self.colleague.role, self.colleague.status, self.colleague.library_id),
            ("admin", "suspended", self.other_library.pk),
        )

    def test_admin_cannot_give_the_old_user_role(self):
        response = self.patch(self.admin, self.colleague, {"role": "user"})
        self.assertEqual(response.status_code, 400)


class CreateAccountTests(UsersTestCase):
    """Issue 2: only admins create accounts, always inactive until the email link."""

    def test_librarian_cannot_create_accounts(self):
        response = self.new_account(self.librarian, role="admin", status="active",
                                    library_id=str(self.other_library.pk))

        self.assertEqual(response.status_code, 403)
        self.send.assert_not_called()

    def test_admin_creates_an_inactive_account_and_an_email_goes_out(self):
        response = self.new_account(self.admin, status="active")

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], UserStatus.INACTIVE)
        self.assertEqual(User.objects.get(pk=response.data["user_id"]).status, UserStatus.INACTIVE)
        self.send.assert_called_once()

    def test_only_admin_or_librarian_roles(self):
        self.assertEqual(self.new_account(self.admin, role="user").status_code, 400)
        self.assertEqual(self.new_account(self.admin, role="admin").status_code, 201)

    def test_admin_can_create_in_another_library(self):
        response = self.new_account(self.admin, library_id=str(self.other_library.pk))

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(str(response.data["library_id"]), str(self.other_library.pk))


class ScopeTests(UsersTestCase):
    """Issue 3: librarians only see their own library, and change nobody else."""

    def test_librarian_cannot_see_another_librarys_user(self):
        response = _call(UserDetailView, "get", self.librarian, user_id=self.other_admin.pk)
        self.assertEqual(response.status_code, 404)

    def test_librarian_can_see_a_colleague(self):
        response = _call(UserDetailView, "get", self.librarian, user_id=self.colleague.pk)
        self.assertEqual(response.status_code, 200)

    def test_librarian_cannot_edit_anyone_else(self):
        foreign = self.patch(self.librarian, self.other_admin, {"status": "suspended"})
        colleague = self.patch(self.librarian, self.colleague, {"name": "Renamed"})

        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(colleague.status_code, 403)
        self.other_admin.refresh_from_db()
        self.assertEqual(self.other_admin.status, UserStatus.ACTIVE)

    def test_librarian_cannot_deactivate_anyone(self):
        for target, expected in ((self.other_admin, 403), (self.colleague, 403)):
            response = _call(UserDetailView, "delete", self.librarian, user_id=target.pk)
            self.assertEqual(response.status_code, expected)
            target.refresh_from_db()
            self.assertEqual(target.status, UserStatus.ACTIVE)

    def test_librarian_cannot_resend_activation(self):
        self.other_admin.status = UserStatus.INACTIVE
        self.other_admin.save()
        response = _call(ResendActivationView, "post", self.librarian, user_id=self.other_admin.pk)

        self.assertEqual(response.status_code, 403)
        self.send.assert_not_called()

    def test_plain_user_sees_only_themselves(self):
        plain = make_plain_user(self.library)
        self.assertEqual(_call(UserDetailView, "get", plain, user_id=plain.pk).status_code, 200)
        self.assertEqual(_call(UserDetailView, "get", plain, user_id=self.colleague.pk).status_code, 404)
        self.assertEqual(_list(plain).status_code, 403)

    def test_admin_can_manage_any_library(self):
        self.assertEqual(_call(UserDetailView, "get", self.admin, user_id=self.other_librarian.pk).status_code, 200)
        response = _call(UserDetailView, "delete", self.admin, user_id=self.other_librarian.pk)
        self.assertEqual(response.status_code, 200)

    def test_list_librarian_own_library_admin_everything(self):
        librarian_ids = {row["user_id"] for row in _list(self.librarian).data["results"]}
        filtered = {row["user_id"] for row in _list(self.admin, f"?library_id={self.other_library.pk}").data["results"]}

        self.assertIn(str(self.colleague.pk), {str(i) for i in librarian_ids})
        self.assertNotIn(str(self.other_admin.pk), {str(i) for i in librarian_ids})
        # The list is paged, so compare the total: an admin sees every account.
        self.assertEqual(_list(self.admin).data["count"], User.objects.count())
        self.assertEqual({str(i) for i in filtered}, {str(self.other_admin.pk), str(self.other_librarian.pk)})
        self.assertEqual(_list(self.admin, "?library_id=nope").status_code, 400)


# ---------------------------------------------------------------------------
# Issues 4-7: rate limits, email case, suspended accounts, old sessions
# ---------------------------------------------------------------------------
import hashlib
import uuid as _uuid
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from apps.users.models import EmailActivationToken, PasswordResetToken
from apps.users.views import (
    ChangePasswordView, EmailActivationView, LoginView, MeView,
    PasswordResetConfirmView, PasswordResetRequestView,
    ThrottledTokenObtainPairView, ThrottledTokenRefreshView,
)

from apps.users.tasks import send_password_reset_task, send_user_activation_email_task
from apps.users.emails import _build_activation_email_html, _build_reset_email_html
from apps.users.serializers import ChangePasswordSerializer  # noqa: F401
from apps.users.views import _send_activation  # noqa: F401

RESET_SEND = "apps.users.views.send_password_reset_task.delay"


def _anon(view_class, body, ip="198.51.100.1", token=None):
    """POST `body` to a view as an anonymous caller from address `ip`
    (or with an `Authorization: Bearer <token>` header)."""
    extra = {"REMOTE_ADDR": ip}
    if token:
        extra["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    request = APIRequestFactory().post("/unused/", body, format="json", **extra)
    return view_class.as_view()(request)


def _get_with_token(view_class, token):
    request = APIRequestFactory().get("/unused/", HTTP_AUTHORIZATION=f"Bearer {token}")
    return view_class.as_view()(request)


class AuthTestCase(UsersTestCase):
    def setUp(self):
        super().setUp()
        # Rate-limit counters live in the cache, which is NOT rolled back
        # with the test's transaction: start every test from zero.
        cache.clear()
        self.addCleanup(cache.clear)
        patcher = mock.patch(RESET_SEND)
        self.reset_send = patcher.start()
        self.addCleanup(patcher.stop)
        self.person = User.objects.create_user(
            email=f"{_uid()}@example.com", password=PASSWORD, name="Person",
            role=UserRole.LIBRARIAN, status=UserStatus.ACTIVE,
            library_id=self.library.library_id,
        )

    def login(self, email=None, password=PASSWORD, ip="198.51.100.1"):
        return _anon(LoginView, {"email": email or self.person.email, "password": password}, ip)

    def activation_link(self, user):
        raw = str(_uuid.uuid4())
        EmailActivationToken.objects.create(
            user=user, token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(hours=24),
        )
        return {"uid": str(user.pk), "token": raw}


class RateLimitTests(AuthTestCase):
    """Issue 4: login, token, reset and activation endpoints are rate limited."""

    def test_password_guessing_on_one_account_is_stopped_even_from_many_ips(self):
        for i in range(10):
            self.assertEqual(self.login(password="wrong", ip=f"203.0.113.{i}").status_code, 401)
        response = self.login(password="wrong", ip="203.0.113.99")
        self.assertEqual(response.status_code, 429)
        self.assertIn("Retry-After", response)

    def test_one_ip_trying_many_accounts_is_stopped(self):
        for i in range(20):
            self.assertEqual(self.login(email=f"nobody{i}@example.com").status_code, 401)
        self.assertEqual(self.login().status_code, 429)

    def test_simplejwt_token_endpoint_shares_the_login_limit(self):
        for _ in range(10):
            self.login(password="wrong", ip="203.0.113.5")
        response = _anon(ThrottledTokenObtainPairView,
                         {"email": self.person.email, "password": PASSWORD}, "203.0.113.6")
        self.assertEqual(response.status_code, 429)

    def test_case_change_does_not_get_round_the_email_limit(self):
        for i in range(10):
            self.login(email=self.person.email.upper(), password="wrong", ip=f"203.0.113.{i}")
        self.assertEqual(self.login(ip="203.0.113.50").status_code, 429)

    def test_reset_emails_to_one_address_are_limited(self):
        for i in range(3):
            response = _anon(PasswordResetRequestView, {"email": self.person.email}, f"203.0.113.{i}")
            self.assertEqual(response.status_code, 200)
        response = _anon(PasswordResetRequestView, {"email": self.person.email}, "203.0.113.9")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.reset_send.call_count, 3)

    def test_activation_endpoint_is_limited_per_ip(self):
        body = {"uid": str(_uuid.uuid4()), "token": "x"}
        for _ in range(20):
            self.assertEqual(_anon(EmailActivationView, body).status_code, 400)
        self.assertEqual(_anon(EmailActivationView, body).status_code, 429)

    def test_normal_login_still_works(self):
        response = self.login()
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.data)


class EmailCaseTests(AuthTestCase):
    """Issue 5: one account per email, whatever its upper/lower case."""

    def test_new_email_is_stored_lower_case(self):
        response = self.new_account(self.admin, email="  Jane.Doe@Example.COM ")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["email"], "jane.doe@example.com")

    def test_same_email_in_other_case_is_refused(self):
        self.assertEqual(self.new_account(self.admin, email="jane.doe@example.com").status_code, 201)
        response = self.new_account(self.admin, email="JANE.DOE@example.com")
        self.assertEqual(response.status_code, 400)
        self.assertIn("email", response.data)

    def test_login_ignores_case_of_what_is_typed(self):
        self.assertEqual(self.login(email=self.person.email.upper()).status_code, 200)

    def test_old_account_saved_with_capitals_can_log_in(self):
        # Rows created before the fix kept the capitals.
        User.objects.filter(pk=self.person.pk).update(email="Old.Style@Example.com")
        self.assertEqual(self.login(email="old.style@example.com").status_code, 200)
        self.assertEqual(self.login(email="Old.Style@Example.com").status_code, 200)

    def test_token_endpoint_ignores_case_too(self):
        response = _anon(ThrottledTokenObtainPairView,
                         {"email": self.person.email.upper(), "password": PASSWORD})
        self.assertEqual(response.status_code, 200)

    def test_password_reset_ignores_case(self):
        with mock.patch("apps.users.emails.send_password_reset_email") as send_email:
            send_password_reset_task.apply(args=[self.person.email.upper()])
        send_email.assert_called_once()
        self.assertEqual(send_email.call_args.kwargs["to_email"], self.person.email)

    def test_non_text_email_is_400_not_500(self):
        response = _anon(LoginView, {"email": 123, "password": PASSWORD})
        self.assertEqual(response.status_code, 400)


class SuspendedAccountTests(AuthTestCase):
    """Issue 6: an old activation link can't undo a suspension or deactivation."""

    def test_suspended_user_cannot_reactivate_with_a_leftover_link(self):
        link = self.activation_link(self.person)
        User.objects.filter(pk=self.person.pk).update(status=UserStatus.SUSPENDED)
        response = _anon(EmailActivationView, link)
        self.assertEqual(response.status_code, 400)
        self.person.refresh_from_db()
        self.assertEqual(self.person.status, UserStatus.SUSPENDED)

    def test_suspending_cancels_unused_links(self):
        link = self.activation_link(self.person)
        self.assertEqual(self.patch(self.admin, self.person, {"status": "suspended"}).status_code, 200)
        self.assertFalse(EmailActivationToken.objects.filter(user=self.person, is_used=False).exists())
        # Lifting the suspension by hand to "inactive" doesn't revive the old link.
        self.patch(self.admin, self.person, {"status": "inactive"})
        self.assertEqual(_anon(EmailActivationView, link).status_code, 400)

    def test_deactivated_user_cannot_reactivate_with_a_leftover_link(self):
        link = self.activation_link(self.person)
        response = _call(UserDetailView, "delete", self.admin, user_id=self.person.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_anon(EmailActivationView, link).status_code, 400)
        self.person.refresh_from_db()
        self.assertEqual(self.person.status, UserStatus.INACTIVE)

    def test_new_account_still_activates(self):
        self.person.status = UserStatus.INACTIVE
        self.person.save(update_fields=["status"])
        self.assertEqual(_anon(EmailActivationView, self.activation_link(self.person)).status_code, 200)

    def test_no_activation_email_for_a_suspended_account(self):
        User.objects.filter(pk=self.person.pk).update(status=UserStatus.SUSPENDED)
        response = _call(ResendActivationView, "post", self.admin, user_id=self.person.pk)
        self.assertEqual(response.status_code, 400)
        self.send.assert_not_called()


class PasswordChangeEndsSessionsTests(AuthTestCase):
    """Issue 7: changing or resetting a password logs out old sessions."""

    def setUp(self):
        super().setUp()
        tokens = self.login().data
        self.old_access, self.old_refresh = tokens["access"], tokens["refresh"]

    def change_own_password(self):
        request = APIRequestFactory().post(
            "/unused/", {"current_password": PASSWORD, "new_password": "An0ther!Passw0rd#"},
            format="json", HTTP_AUTHORIZATION=f"Bearer {self.old_access}",
        )
        return ChangePasswordView.as_view()(request, user_id=self.person.pk)

    def test_old_token_works_before_the_change(self):
        self.assertEqual(_get_with_token(MeView, self.old_access).status_code, 200)

    def test_change_password_logs_out_old_tokens_and_returns_new_ones(self):
        response = self.change_own_password()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(_get_with_token(MeView, self.old_access).status_code, 401)
        self.assertEqual(_anon(ThrottledTokenRefreshView, {"refresh": self.old_refresh}).status_code, 401)
        # The person who made the change stays logged in with the new tokens.
        self.assertEqual(_get_with_token(MeView, response.data["access"]).status_code, 200)
        refreshed = _anon(ThrottledTokenRefreshView, {"refresh": response.data["refresh"]})
        self.assertEqual(refreshed.status_code, 200)

    def test_password_reset_logs_out_old_tokens(self):
        raw = str(_uuid.uuid4())
        PasswordResetToken.objects.create(
            user=self.person, token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(hours=1),
        )
        response = _anon(PasswordResetConfirmView, {
            "uid": str(self.person.pk), "token": raw,
            "new_password": "An0ther!Passw0rd#", "confirm_password": "An0ther!Passw0rd#",
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(_get_with_token(MeView, self.old_access).status_code, 401)
        self.assertEqual(_anon(ThrottledTokenRefreshView, {"refresh": self.old_refresh}).status_code, 401)

    def test_change_password_cancels_old_reset_links(self):
        PasswordResetToken.objects.create(
            user=self.person, token_hash=_uid(), expires_at=timezone.now() + timedelta(hours=1),
        )
        self.change_own_password()
        self.assertFalse(PasswordResetToken.objects.filter(user=self.person, is_used=False).exists())

    def test_refresh_works_when_password_unchanged(self):
        self.assertEqual(_anon(ThrottledTokenRefreshView, {"refresh": self.old_refresh}).status_code, 200)


# ---------------------------------------------------------------------------
# Issues 8-11: timing, queued emails, HTML escaping, admin password set
# ---------------------------------------------------------------------------
import time


class TimingTests(AuthTestCase):
    """Issue 8: response time doesn't reveal whether an email has an account."""

    def _time(self, fn, runs=3):
        best = None
        for _ in range(runs):
            start = time.perf_counter()
            fn()
            took = time.perf_counter() - start
            best = took if best is None else min(best, took)
        return best

    def test_unknown_email_still_checks_a_password(self):
        with mock.patch("apps.users.views.User.set_password") as hashed:
            self.assertEqual(self.login(email="nobody@example.com").status_code, 401)
        hashed.assert_called_once()

    def test_login_takes_as_long_for_unknown_emails(self):
        known = self._time(lambda: self.login(password="wrong"))
        unknown = self._time(lambda: self.login(email="nobody@example.com", password="wrong"))
        # Before: ~1 ms vs ~160 ms. Now both run one password hash.
        self.assertGreater(unknown, known * 0.5)

    def test_reset_request_does_the_same_for_every_address(self):
        for email in (self.person.email, "nobody@example.com"):
            response = _anon(PasswordResetRequestView, {"email": email})
            self.assertEqual(response.status_code, 200)
        # Queued both times; only the worker knows the difference.
        self.assertEqual(self.reset_send.call_count, 2)
        self.assertFalse(PasswordResetToken.objects.filter(user=self.person).exists())


class QueuedEmailTests(AuthTestCase):
    """Issue 9: emails go through Celery, and failures are visible."""

    def test_create_queues_the_activation_email(self):
        response = self.new_account(self.admin)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["activation_email"], "queued")
        user_id, url = self.send.call_args.args
        self.assertEqual(user_id, response.data["user_id"])
        self.assertIn("/activate?uid=", url)

    def test_create_says_not_sent_when_the_queue_is_down(self):
        self.send.side_effect = ConnectionError("redis down")
        response = self.new_account(self.admin)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["activation_email"], "not_sent")
        self.assertTrue(User.objects.filter(pk=response.data["user_id"]).exists())

    def test_resend_says_503_when_the_queue_is_down(self):
        self.person.status = UserStatus.INACTIVE
        self.person.save(update_fields=["status"])
        self.send.side_effect = ConnectionError("redis down")
        response = _call(ResendActivationView, "post", self.admin, user_id=self.person.pk)
        self.assertEqual(response.status_code, 503)

    def test_reset_says_503_when_the_queue_is_down(self):
        self.reset_send.side_effect = ConnectionError("redis down")
        response = _anon(PasswordResetRequestView, {"email": "nobody@example.com"})
        self.assertEqual(response.status_code, 503)

    def test_reset_task_makes_a_working_link_for_a_real_account(self):
        with mock.patch("apps.users.emails.send_password_reset_email") as send_email:
            send_password_reset_task.apply(args=[self.person.email])
        url = send_email.call_args.kwargs["reset_url"]
        raw = url.split("token=")[1]
        token = PasswordResetToken.objects.get(user=self.person, is_used=False)
        self.assertEqual(token.token_hash, hashlib.sha256(raw.encode()).hexdigest())

    def test_reset_task_sends_nothing_for_unknown_or_inactive(self):
        User.objects.filter(pk=self.person.pk).update(status=UserStatus.SUSPENDED)
        with mock.patch("apps.users.emails.send_password_reset_email") as send_email:
            send_password_reset_task.apply(args=["nobody@example.com"])
            send_password_reset_task.apply(args=[self.person.email])
        send_email.assert_not_called()

    def test_failed_send_is_retried_not_swallowed(self):
        with mock.patch("apps.users.emails.send_activation_email", side_effect=RuntimeError("resend down")), \
                mock.patch.object(send_user_activation_email_task, "retry", side_effect=RuntimeError("retry")) as retry:
            with self.assertRaises(RuntimeError):
                send_user_activation_email_task.run(str(self.person.pk), "http://x/activate")
        retry.assert_called_once()


class EmailEscapingTests(TestCase):
    """Issue 10: names are escaped before going into the email HTML."""

    EVIL = '<a href="https://evil.example">Verify here</a>'

    def test_activation_email(self):
        body = _build_activation_email_html(self.EVIL, "http://x/activate?uid=1&token=2")
        self.assertNotIn("<a href=\"https://evil.example\">", body)
        self.assertIn("&lt;a href=&quot;https://evil.example&quot;&gt;", body)

    def test_reset_email(self):
        body = _build_reset_email_html(self.EVIL, "http://x/reset")
        self.assertNotIn("<a href=\"https://evil.example\">", body)

    def test_member_emails(self):
        from apps.members.emails import _build_active_email_html, _build_welcome_email_html
        for body in (_build_welcome_email_html(self.EVIL, "Lib", "http://x"),
                     _build_active_email_html(self.EVIL, "<b>Lib</b>")):
            self.assertNotIn("<a href=\"https://evil.example\">", body)
            self.assertNotIn("<b>Lib</b>", body)


class AdminSetsPasswordTests(AuthTestCase):
    """Issue 11: an admin sets someone else's password without their own."""

    NEW = "An0ther!Passw0rd#"

    def change(self, caller, target, body):
        return _call(ChangePasswordView, "post", caller, body, user_id=target.pk)

    def test_admin_sets_another_users_password_without_current_password(self):
        response = self.change(self.admin, self.person, {"new_password": self.NEW})
        self.assertEqual(response.status_code, 200, response.data)
        self.person.refresh_from_db()
        self.assertTrue(self.person.check_password(self.NEW))
        self.assertNotIn("access", response.data)  # the admin's own session is untouched

    def test_new_password_must_differ_from_the_users_password(self):
        response = self.change(self.admin, self.person, {"new_password": PASSWORD})
        self.assertEqual(response.status_code, 400)
        self.assertIn("new_password", response.data)

    def test_own_password_still_needs_current_password(self):
        self.assertEqual(self.change(self.person, self.person, {"new_password": self.NEW}).status_code, 400)
        response = self.change(self.person, self.person,
                               {"current_password": "wrong", "new_password": self.NEW})
        self.assertEqual(response.status_code, 400)
        self.assertIn("current_password", response.data)

    def test_librarian_cannot_set_someone_elses_password(self):
        response = self.change(self.librarian, self.person, {"new_password": self.NEW})
        self.assertEqual(response.status_code, 403)


# ---------------------------------------------------------------------------
# Issues 13-14: list pagination, last_login on /login/
# ---------------------------------------------------------------------------


class ListPaginationTests(UsersTestCase):
    def test_list_is_paged_50_at_a_time_without_gaps(self):
        for i in range(55):
            make_librarian(self.library)
        first = _list(self.librarian).data
        second = _list(self.librarian, "?page=2").data
        self.assertEqual(first["count"], 58)  # 55 + librarian + colleague + admin
        self.assertEqual(len(first["results"]), 50)
        self.assertEqual(len(second["results"]), 8)
        ids = [r["user_id"] for r in first["results"] + second["results"]]
        self.assertEqual(len(set(ids)), 58)

    def test_list_is_one_count_and_one_page_query(self):
        with self.assertNumQueries(2):
            _list(self.librarian)


class LastLoginTests(AuthTestCase):
    def test_login_records_last_login(self):
        self.assertIsNone(self.person.last_login)
        self.assertEqual(self.login().status_code, 200)
        self.person.refresh_from_db()
        self.assertIsNotNone(self.person.last_login)

    def test_failed_login_does_not(self):
        self.login(password="wrong")
        self.person.refresh_from_db()
        self.assertIsNone(self.person.last_login)
