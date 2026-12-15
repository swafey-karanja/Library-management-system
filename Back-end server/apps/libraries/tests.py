"""
Tests for the libraries app.

Plain TestCase only: each test runs inside a transaction that is rolled
back at the end, so nothing written here survives, even though the test
database is the real one (KEEPDB). Never use TransactionTestCase here.

Views are called directly (no URLs needed), as an admin unless a test
says otherwise. (The earlier version of this file called the API without
logging in and created libraries without a library_code, so every test
failed: 403, then "duplicate key library_library_code_key".)

Some tests check the database rules from sql/library_code_lock.sql, so
that file must have been run on the test database.
"""
import uuid
from unittest import mock

from django.contrib.admin.sites import AdminSite
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from rest_framework.test import APIRequestFactory

from apps.borrow_transactions.tests import _call, make_admin, make_library
from apps.libraries.admin import LibraryAdmin
from apps.libraries.models import Library
from apps.libraries.views import LibraryCreateView, LibraryListView, LibraryUpdateView
from apps.users.views import LoginView
from core.throttles import throttled_admin_login


def list_libraries(user, name=None, page=None):
    """GET the library list as `user`, optionally ?name= and ?page=."""
    from urllib.parse import urlencode
    from rest_framework.test import force_authenticate
    query = urlencode({k: v for k, v in {"name": name, "page": page}.items() if v})
    request = APIRequestFactory().get("/" + (f"?{query}" if query else ""))
    force_authenticate(request, user=user)
    return LibraryListView.as_view()(request)


def new_code():
    """A code no other test library uses: 'T' + 9 random capitals/digits."""
    return "T" + uuid.uuid4().hex[:9].upper()


class LibraryTestCase(TestCase):
    def setUp(self):
        self.library = make_library()
        self.admin = make_admin(self.library)
        self.existing = Library.objects.create(
            library_code=new_code(),
            name=f"Existing Test Library {uuid.uuid4().hex[:6]}",
            url=f"https://{uuid.uuid4().hex[:8]}.example.com",
            enabled_modules={"members": True},
        )

    def create(self, **fields):
        body = {"name": f"New Library {uuid.uuid4().hex[:6]}", "library_code": new_code()}
        body.update(fields)
        body = {k: v for k, v in body.items() if v is not None}
        return _call(LibraryCreateView, "post", self.admin, body)

    def patch(self, library, body):
        return _call(LibraryUpdateView, "patch", self.admin, body, library_id=library.pk)


class CreateAndListTests(LibraryTestCase):
    """What the original tests meant to check, now working."""

    def test_create_library(self):
        response = self.create(url=f"https://{uuid.uuid4().hex[:8]}.example.com",
                               enabled_modules={"members": True, "books": True})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(Library.objects.filter(pk=response.data["library_id"]).exists())

    def test_name_is_required(self):
        response = _call(LibraryCreateView, "post", self.admin, {"library_code": new_code()})
        self.assertEqual(response.status_code, 400)
        self.assertIn("name", response.data)

    def test_duplicate_name_is_refused(self):
        response = self.create(name=self.existing.name)
        self.assertEqual(response.status_code, 400)
        self.assertIn("name", response.data)

    def test_list_shows_libraries(self):
        response = _call(LibraryListView, "get", self.admin)
        self.assertEqual(response.status_code, 200)
        self.assertIn("results", response.data)  # paged (issue 10)
        self.assertIn(self.existing.name, [row["name"] for row in list_libraries(self.admin, self.existing.name).data["results"]])


class LibraryCodeTests(LibraryTestCase):
    """Issue 1: the code is required, tidy, unique and permanent."""

    def test_code_is_required(self):
        response = self.create(library_code=None)
        self.assertEqual(response.status_code, 400)
        self.assertIn("library_code", response.data)

    def test_two_libraries_can_be_created(self):
        # Before: the first got code '' and the second crashed with a 500.
        self.assertEqual(self.create().status_code, 201)
        self.assertEqual(self.create().status_code, 201)

    def test_code_is_tidied_to_capitals(self):
        code = new_code()
        response = self.create(library_code=f"  {code.lower()} ")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["library_code"], code)

    def test_bad_codes_are_refused(self):
        for bad in ("", "MA-IN", "ABCDEFGHIJK", "MAIN LIB"):
            response = self.create(library_code=bad)
            self.assertEqual(response.status_code, 400, bad)
            self.assertIn("library_code", response.data)

    def test_code_in_use_is_refused_in_any_case(self):
        response = self.create(library_code=self.existing.library_code.lower())
        self.assertEqual(response.status_code, 400)
        self.assertIn("library_code", response.data)

    def test_code_cannot_be_changed_through_the_api(self):
        old = self.existing.library_code
        response = self.patch(self.existing, {"library_code": new_code()})
        self.assertEqual(response.status_code, 400)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.library_code, old)

    def test_sending_the_same_code_back_is_fine(self):
        response = self.patch(self.existing, {"library_code": self.existing.library_code,
                                              "name": f"Renamed {uuid.uuid4().hex[:6]}"})
        self.assertEqual(response.status_code, 200, response.data)

    def test_database_refuses_a_code_change(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Library.objects.filter(pk=self.existing.pk).update(library_code=new_code())

    def test_database_refuses_an_empty_code(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Library.objects.create(library_code="", name=f"No Code {uuid.uuid4().hex[:6]}")


class AdminSiteTests(LibraryTestCase):
    """Issue 2: /admin/ can't delete a library; the code is read-only there."""

    def setUp(self):
        super().setUp()
        self.model_admin = LibraryAdmin(Library, AdminSite())
        self.request = RequestFactory().get("/admin/libraries/library/")
        self.request.user = self.admin

    def test_nobody_can_delete_a_library(self):
        self.assertFalse(self.model_admin.has_delete_permission(self.request))
        self.assertFalse(self.model_admin.has_delete_permission(self.request, self.existing))
        self.assertNotIn("delete_selected", self.model_admin.get_actions(self.request))

    def test_code_is_editable_only_when_adding(self):
        self.assertNotIn("library_code", self.model_admin.get_readonly_fields(self.request))
        self.assertIn("library_code", self.model_admin.get_readonly_fields(self.request, self.existing))

    def test_code_and_status_are_on_the_form(self):
        fields = [f for _name, opts in self.model_admin.fieldsets for f in opts["fields"]]
        self.assertIn("status", fields)
        self.assertIn("library_code", fields)


class AdminLoginThrottleTests(TestCase):
    """Issue 3: /admin/login/ has the same limits as the API login."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        # Stand-in for Django's real admin login page: these tests are
        # about the limit in front of it, not the page itself.
        patcher = mock.patch("django.contrib.admin.site.login",
                             return_value=HttpResponse("login form"))
        self.admin_login = patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, email, ip="203.0.113.7"):
        request = RequestFactory().post("/admin/login/", {"username": email, "password": "x"},
                                        REMOTE_ADDR=ip)
        return throttled_admin_login(request)

    def test_password_guessing_is_stopped(self):
        for i in range(10):
            self.assertEqual(self.post("boss@example.com", ip=f"203.0.113.{i}").status_code, 200)
        response = self.post("boss@example.com", ip="203.0.113.99")
        self.assertEqual(response.status_code, 429)
        self.assertIn("Retry-After", response)
        self.assertEqual(self.admin_login.call_count, 10)

    def test_shares_the_counter_with_the_api_login(self):
        for _ in range(10):
            request = APIRequestFactory().post("/", {"email": "Boss@Example.com", "password": "x"},
                                               format="json", REMOTE_ADDR="198.51.100.3")
            LoginView.as_view()(request)
        self.assertEqual(self.post("boss@example.com").status_code, 429)

    def test_showing_the_form_is_not_counted(self):
        for _ in range(30):
            request = RequestFactory().get("/admin/login/")
            self.assertEqual(throttled_admin_login(request).status_code, 200)


# ---------------------------------------------------------------------------
# Issues 4-7: status, settings merge, blank url, librarian's own library
# ---------------------------------------------------------------------------
from apps.borrow_transactions.tests import (
    make_book, make_copy, make_librarian, make_member,
)
from apps.borrow_transactions.views import BorrowCheckoutView, BorrowReturnView
from apps.book_copies.models import BookCopy
from apps.libraries.views import MyLibraryView
from apps.members.views import MemberCreateView
from apps.users.models import User, UserRole, UserStatus

PASSWORD = "Str0ng!Passw0rd#"


class LibraryStatusTests(LibraryTestCase):
    """Issue 4: status can be changed, and "inactive" closes the library."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.librarian = User.objects.create_user(
            email=f"{uuid.uuid4().hex}@example.com", password=PASSWORD, name="Lib",
            role=UserRole.LIBRARIAN, status=UserStatus.ACTIVE, library_id=self.existing.pk,
        )
        self.member = make_member(self.existing)

    def close(self):
        response = self.patch(self.existing, {"status": "inactive"})
        self.assertEqual(response.status_code, 200, response.data)
        self.existing.refresh_from_db()

    def login(self):
        request = APIRequestFactory().post("/", {"email": self.librarian.email, "password": PASSWORD},
                                           format="json", REMOTE_ADDR="198.51.100.9")
        return LoginView.as_view()(request)

    def test_status_change_is_saved(self):
        self.close()
        self.assertEqual(self.existing.status, "inactive")

    def test_staff_of_a_closed_library_cannot_log_in(self):
        self.assertEqual(self.login().status_code, 200)
        self.close()
        response = self.login()
        self.assertEqual(response.status_code, 403)
        self.assertIn("library is inactive", response.data["detail"])

    def test_tokens_stop_working_when_the_library_closes(self):
        token = self.login().data["access"]
        self.close()
        request = APIRequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(MyLibraryView.as_view()(request).status_code, 401)

    def test_admin_of_a_closed_library_can_still_log_in(self):
        self.librarian.role = UserRole.ADMIN
        self.librarian.save(update_fields=["role"])
        self.close()
        self.assertEqual(self.login().status_code, 200)

    def test_reopening_lets_staff_back_in(self):
        self.close()
        self.patch(self.existing, {"status": "active"})
        self.assertEqual(self.login().status_code, 200)

    def test_no_new_loans(self):
        copy = make_copy(self.existing, make_book(), status=BookCopy.STATUS_AVAILABLE)
        self.close()
        response = _call(BorrowCheckoutView, "post", self.admin,
                         {"book_copy": str(copy.pk), "member": str(self.member.pk)})
        self.assertEqual(response.status_code, 409)
        self.assertIn("inactive", response.data["detail"])

    def test_no_new_members(self):
        self.close()
        response = _call(MemberCreateView, "post", self.admin, {
            "library": str(self.existing.pk), "name": "New Member",
            "email": f"{uuid.uuid4().hex}@example.com", "phone_number": "0700000001",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("library", response.data)

    def test_returns_still_work(self):
        from apps.borrow_transactions.tests import make_loan
        copy = make_copy(self.existing, make_book())
        loan = make_loan(copy, self.member)
        self.close()
        response = _call(BorrowReturnView, "post", self.admin, {}, pk=loan.pk)
        self.assertIn(response.status_code, (200, 201), getattr(response, "data", None))


class SettingsMergeTests(LibraryTestCase):
    """Issue 5: PATCH changes only the settings it sends."""

    def setUp(self):
        super().setUp()
        Library.objects.filter(pk=self.existing.pk).update(
            enabled_modules={"members": True, "max_active_loans": 8})

    def test_patch_keeps_the_other_settings(self):
        response = self.patch(self.existing, {"enabled_modules": {"fine_per_day": "1.00"}})
        self.assertEqual(response.status_code, 200, response.data)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.enabled_modules,
                         {"members": True, "max_active_loans": 8, "fine_per_day": "1.00"})

    def test_null_goes_back_to_the_default(self):
        self.patch(self.existing, {"enabled_modules": {"max_active_loans": None}})
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.enabled_modules, {"members": True})

    def test_bad_values_are_still_refused(self):
        response = self.patch(self.existing, {"enabled_modules": {"max_active_loans": "lots"}})
        self.assertEqual(response.status_code, 400)

    def test_put_replaces_everything(self):
        response = _call(LibraryUpdateView, "put", self.admin, {
            "name": self.existing.name, "library_code": self.existing.library_code,
            "enabled_modules": {"fine_per_day": "1.00"},
        }, library_id=self.existing.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.enabled_modules, {"fine_per_day": "1.00"})


class BlankUrlTests(LibraryTestCase):
    """Issue 6: a blank url is stored as "no url", so several are fine."""

    def test_two_libraries_with_a_blank_url(self):
        first, second = self.create(url=""), self.create(url="  ")
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(second.status_code, 201, second.data)
        self.assertIsNone(second.data["url"])

    def test_url_in_use_is_400(self):
        response = self.create(url=self.existing.url)
        self.assertEqual(response.status_code, 400)
        self.assertIn("url", response.data)

    def test_a_library_can_keep_its_own_url(self):
        response = self.patch(self.existing, {"url": self.existing.url})
        self.assertEqual(response.status_code, 200, response.data)


class MyLibraryTests(LibraryTestCase):
    """Issue 7: a librarian can read their own library (and only that)."""

    def test_librarian_sees_their_library(self):
        librarian = make_librarian(self.existing)
        response = _call(MyLibraryView, "get", librarian)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["library_id"], str(self.existing.pk))
        self.assertIn("enabled_modules", response.data)

    def test_librarian_still_cannot_list_or_edit_libraries(self):
        librarian = make_librarian(self.existing)
        self.assertEqual(_call(LibraryListView, "get", librarian).status_code, 403)
        response = _call(LibraryUpdateView, "patch", librarian, {"name": "Mine now"},
                         library_id=self.existing.pk)
        self.assertEqual(response.status_code, 403)


# ---------------------------------------------------------------------------
# Issues 8-10: names ignoring case, colours and logo, paging
# ---------------------------------------------------------------------------


class NameCaseTests(LibraryTestCase):
    def test_same_name_in_other_case_is_refused(self):
        response = self.create(name=self.existing.name.upper())
        self.assertEqual(response.status_code, 400)
        self.assertIn("name", response.data)

    def test_renaming_to_own_name_in_other_case_is_fine(self):
        response = self.patch(self.existing, {"name": self.existing.name.lower()})
        self.assertEqual(response.status_code, 200, response.data)


class BrandingTests(LibraryTestCase):
    def test_hex_colours_are_accepted_and_capitalised(self):
        response = self.patch(self.existing, {"primary_color": "#1e3a5f", "secondary_color": "#fff"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["primary_color"], "#1E3A5F")
        self.assertEqual(response.data["secondary_color"], "#FFF")

    def test_other_colours_are_refused(self):
        for bad in ("not a colour", "1E3A5F", "#12345", "red", "#GGGGGG"):
            response = self.patch(self.existing, {"primary_color": bad})
            self.assertEqual(response.status_code, 400, bad)

    def test_blank_colour_and_logo_mean_none(self):
        response = self.patch(self.existing, {"primary_color": "", "logo": " "})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data["primary_color"])
        self.assertIsNone(response.data["logo"])

    def test_logo_links_and_paths(self):
        for good in ("https://cdn.example.com/logo.png", "http://x.example/l.svg", "/media/logos/main.png"):
            self.assertEqual(self.patch(self.existing, {"logo": good}).status_code, 200, good)
        for bad in ("javascript:alert(1)", "data:image/png;base64,AAAA", "//evil.example/x.png", "logo.png"):
            self.assertEqual(self.patch(self.existing, {"logo": bad}).status_code, 400, bad)


class LibraryPagingTests(LibraryTestCase):
    def test_fifty_per_page_without_gaps(self):
        tag = uuid.uuid4().hex[:8]
        Library.objects.bulk_create([
            Library(library_id=uuid.uuid4(), library_code=new_code(), name=f"Paging {tag} {i:03d}")
            for i in range(55)
        ])
        first = list_libraries(self.admin, name=tag).data
        second = list_libraries(self.admin, name=tag, page=2).data
        self.assertEqual(first["count"], 55)
        self.assertEqual(len(first["results"]), 50)
        names = [r["name"] for r in first["results"] + second["results"]]
        self.assertEqual(len(set(names)), 55)
