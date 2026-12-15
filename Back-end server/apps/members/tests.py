"""
Tests for the members app.

Like every test file in this repo these are plain `TestCase`s: each test
runs inside a transaction that Django rolls back at the end, so nothing
written here survives, even though the test database is the real one
(KEEPDB). Never switch these to TransactionTestCase, which commits.

The welcome email is sent through Celery (`.delay(...)` puts a job on the
message broker). The tests replace `.delay` with a mock so they need no
broker running, and so they can check whether an email *would* be sent.
"""
from unittest import mock

from django.test import TestCase

from apps.borrow_transactions.tests import (
    _call, _uid, make_admin, make_librarian, make_library, make_member,
)
from apps.members.models import Member, MemberActivationToken, Status
from apps.members.views import (
    MemberCreateView, MemberUpdateView, ResendMemberActivationView,
)

# Every test below patches the Celery call, so no broker is needed.
DELAY = "apps.members.views.send_member_welcome_email_task.delay"


def _new_member_body(library, **extra):
    """A valid body for POST /members/add/ (unique email and phone)."""
    body = {
        "library": str(library.pk),
        "name": "New Member",
        "email": f"{_uid()}@test.example",
        "phone_number": _uid()[:12],
    }
    body.update(extra)
    return body


class MemberUpdateLibraryIsolationTests(TestCase):
    """Issue 1: a librarian could edit any library's member by its id."""

    def setUp(self):
        self.library = make_library()
        self.other_library = make_library()
        self.librarian = make_librarian(self.library)
        self.own_member = make_member(self.library)
        self.foreign_member = make_member(self.other_library)

    def update(self, member, body, user=None):
        return _call(
            MemberUpdateView, "patch", user or self.librarian, body,
            member_id=member.pk,
        )

    def test_librarian_cannot_update_another_librarys_member(self):
        response = self.update(self.foreign_member, {"name": "Hacked"})

        # 404, not 403: to this librarian the member simply doesn't exist,
        # so the answer also doesn't reveal that the id is real.
        self.assertEqual(response.status_code, 404)
        self.foreign_member.refresh_from_db()
        self.assertEqual(self.foreign_member.name, "Test Member")

    def test_librarian_can_update_own_librarys_member(self):
        response = self.update(self.own_member, {"name": "Renamed"})

        self.assertEqual(response.status_code, 200, response.data)
        self.own_member.refresh_from_db()
        self.assertEqual(self.own_member.name, "Renamed")

    def test_admin_can_update_any_librarys_member(self):
        admin = make_admin(self.library)
        response = self.update(self.foreign_member, {"name": "Renamed"}, user=admin)

        self.assertEqual(response.status_code, 200, response.data)


class MemberLibraryIsPermanentTests(TestCase):
    """Issue 2 (update half): a member must never move between libraries."""

    def setUp(self):
        self.library = make_library()
        self.other_library = make_library()
        self.librarian = make_librarian(self.library)
        self.admin = make_admin(self.library)
        self.member = make_member(self.library)

    def update(self, user, body):
        return _call(MemberUpdateView, "patch", user, body, member_id=self.member.pk)

    def test_librarian_cannot_move_member_to_another_library(self):
        response = self.update(self.librarian, {"library": str(self.other_library.pk)})

        self.assertEqual(response.status_code, 400)
        self.assertIn("library", response.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.library_id, self.library.pk)

    def test_even_admin_cannot_move_member_to_another_library(self):
        response = self.update(self.admin, {"library": str(self.other_library.pk)})

        self.assertEqual(response.status_code, 400)
        self.member.refresh_from_db()
        self.assertEqual(self.member.library_id, self.library.pk)

    def test_sending_the_same_library_is_allowed(self):
        # A frontend form (or a PUT) may send every field back, library
        # included. That is not a move, so it must not be rejected.
        response = self.update(
            self.librarian, {"library": str(self.library.pk), "name": "Same Lib"},
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.name, "Same Lib")


@mock.patch(DELAY)
class MemberCreateLibraryIsolationTests(TestCase):
    """Issue 2 (create half): a librarian could create members in any library."""

    def setUp(self):
        self.library = make_library()
        self.other_library = make_library()
        self.librarian = make_librarian(self.library)
        self.admin = make_admin(self.library)

    def create(self, user, library):
        return _call(MemberCreateView, "post", user, _new_member_body(library))

    def test_librarian_cannot_create_member_in_another_library(self, delay):
        response = self.create(self.librarian, self.other_library)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Member.objects.filter(library=self.other_library).exists())
        # The check happens before saving, so no welcome email goes out.
        delay.assert_not_called()

    def test_librarian_can_create_member_in_own_library(self, delay):
        response = self.create(self.librarian, self.library)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Member.objects.filter(library=self.library).count(), 1)
        delay.assert_called_once()

    def test_admin_can_create_member_in_any_library(self, delay):
        response = self.create(self.admin, self.other_library)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Member.objects.filter(library=self.other_library).count(), 1)


@mock.patch(DELAY)
class ResendActivationLibraryIsolationTests(TestCase):
    """Issue 3: a librarian could resend activation for any library's member."""

    def setUp(self):
        self.library = make_library()
        self.other_library = make_library()
        self.librarian = make_librarian(self.library)
        self.own_member = make_member(self.library, status=Status.INACTIVE)
        self.foreign_member = make_member(self.other_library, status=Status.INACTIVE)

    def resend(self, member):
        return _call(ResendMemberActivationView, "post", self.librarian, member_id=member.pk)

    def test_librarian_cannot_resend_for_another_librarys_member(self, delay):
        response = self.resend(self.foreign_member)

        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            MemberActivationToken.objects.filter(member=self.foreign_member).exists()
        )
        delay.assert_not_called()

    def test_librarian_can_resend_for_own_librarys_member(self, delay):
        response = self.resend(self.own_member)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(
            MemberActivationToken.objects.filter(member=self.own_member).exists()
        )
        delay.assert_called_once()


# ---------------------------------------------------------------------------
# Import and export
# ---------------------------------------------------------------------------
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.http import StreamingHttpResponse
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.members.views import MemberExportView, MemberImportView


def _import(user, csv_text, library_id=None):
    """POST a CSV to the import view as `user` (multipart, like a browser)."""
    data = {"file": SimpleUploadedFile("members.csv", csv_text.encode("utf-8"))}
    if library_id is not None:
        data["library_id"] = str(library_id)
    request = APIRequestFactory().post("/unused/", data, format="multipart")
    force_authenticate(request, user=user)
    return MemberImportView.as_view()(request)


def _csv(count, start=0, prefix="p"):
    """A CSV with `count` valid, distinct rows."""
    lines = ["name,email,phone_number"]
    for n in range(start, start + count):
        lines.append(f"Person {n},{prefix}{n}@import.test,07{prefix}{n:08d}"[:200])
    return "\n".join(lines) + "\n"


@mock.patch(DELAY)
class MemberImportTests(TestCase):
    """Issue 4: the import ran 8 queries per row and had no size limit."""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)

    def test_query_count_does_not_grow_with_the_file(self, delay):
        # The whole point of the fix: 3 rows and 40 rows cost the same
        # number of queries. The old code ran 8 more per extra row.
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(_import(self.librarian, _csv(3, prefix="a")).status_code, 201)
        with CaptureQueriesContext(connection) as big:
            self.assertEqual(_import(self.librarian, _csv(40, prefix="b")).status_code, 201)

        self.assertEqual(len(small), len(big))
        self.assertLessEqual(len(big), 10)

    def test_members_are_created_inactive_numbered_in_order_with_a_link_each(self, delay):
        # One member already, numbered 000001, so the import starts at 2.
        lib_code = str(self.library.pk).split("-")[0].upper()
        existing = make_member(self.library)
        existing.membership_no = f"{lib_code}-000001"
        existing.save(update_fields=["membership_no"])
        with self.captureOnCommitCallbacks(execute=True):
            response = _import(self.librarian, _csv(3))

        self.assertEqual(response.status_code, 201, response.data)
        lib_code = str(self.library.pk).split("-")[0].upper()
        self.assertEqual(
            response.data["created"],
            [f"{lib_code}-000002", f"{lib_code}-000003", f"{lib_code}-000004"],
        )
        imported = Member.objects.filter(membership_no__in=response.data["created"])
        self.assertEqual({m.status for m in imported}, {Status.INACTIVE})
        self.assertEqual({m.library_id for m in imported}, {self.library.pk})
        self.assertEqual(
            MemberActivationToken.objects.filter(member__in=imported, is_used=False).count(), 3
        )
        # One email per member, queued once the import was saved.
        self.assertEqual(delay.call_count, 3)

    def test_emails_are_only_queued_after_the_import_is_saved(self, delay):
        # Without execute=True the commit callbacks are collected, not run:
        # so if .delay was called, it was called too early.
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            _import(self.librarian, _csv(2))

        delay.assert_not_called()
        self.assertEqual(len(callbacks), 2)

    def test_status_column_is_ignored(self, delay):
        csv_text = "name,email,phone_number,status\nSneaky,sneaky@x.test,0799,active\n"
        response = _import(self.librarian, csv_text)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Member.objects.get(email="sneaky@x.test").status, Status.INACTIVE)

    def test_duplicates_of_existing_members_are_rejected(self, delay):
        existing = make_member(self.library)
        csv_text = (
            "name,email,phone_number\n"
            f"Same Email,{existing.email.upper()},0711111111\n"   # email, any case
            f"Same Phone,new@x.test,{existing.phone_number}\n"
            "Fine,fine@x.test,0722222222\n"
        )
        response = _import(self.librarian, csv_text)

        self.assertEqual(response.status_code, 207)
        self.assertEqual(response.data["created_count"], 1)
        self.assertEqual(
            [(e["row"], list(e["errors"])) for e in response.data["errors"]],
            [(2, ["email"]), (3, ["phone_number"])],
        )

    def test_duplicates_within_the_file_keep_the_first_row(self, delay):
        csv_text = (
            "name,email,phone_number\n"
            "First,twin@x.test,0711000001\n"
            "Second,TWIN@x.test,0711000002\n"
            "Third,other@x.test,0711000001\n"
        )
        response = _import(self.librarian, csv_text)

        self.assertEqual(response.status_code, 207)
        self.assertEqual(response.data["created_count"], 1)
        self.assertEqual([e["row"] for e in response.data["errors"]], [3, 4])
        self.assertTrue(Member.objects.filter(name="First").exists())

    def test_bad_rows_are_reported_and_good_rows_still_saved(self, delay):
        csv_text = "name,email,phone_number\n,noname@x.test,0711\nGood,good@x.test,0712\n"
        response = _import(self.librarian, csv_text)

        self.assertEqual(response.status_code, 207)
        self.assertEqual(response.data["created_count"], 1)
        self.assertEqual(response.data["errors"][0]["row"], 2)
        self.assertIn("name", response.data["errors"][0]["errors"])

    def test_file_over_the_row_limit_is_refused_and_nothing_saved(self, delay):
        with mock.patch("apps.members.views.MAX_IMPORT_ROWS", 2):
            response = _import(self.librarian, _csv(3))

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Member.objects.filter(library=self.library).exists())

    def test_librarian_always_imports_into_own_library(self, delay):
        other_library = make_library()
        response = _import(self.librarian, _csv(1), library_id=other_library.pk)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Member.objects.filter(library=self.library).count(), 1)
        self.assertFalse(Member.objects.filter(library=other_library).exists())

    def test_admin_must_name_a_real_library(self, delay):
        admin = make_admin(self.library)
        self.assertEqual(_import(admin, _csv(1)).status_code, 400)
        self.assertEqual(_import(admin, _csv(1), library_id="not-a-uuid").status_code, 400)
        self.assertEqual(_import(admin, _csv(1), library_id=_uid_uuid()).status_code, 400)
        self.assertFalse(Member.objects.filter(email__endswith="@import.test").exists())

    def test_admin_imports_into_the_named_library(self, delay):
        admin = make_admin(self.library)
        other_library = make_library()
        response = _import(admin, _csv(2), library_id=other_library.pk)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Member.objects.filter(library=other_library).count(), 2)


def _uid_uuid():
    import uuid
    return uuid.uuid4()


class MemberExportTests(TestCase):
    """Issue 5: the export built the whole file in memory."""

    def setUp(self):
        self.library = make_library()
        self.other_library = make_library()
        self.librarian = make_librarian(self.library)
        self.member = make_member(self.library)
        self.foreign = make_member(self.other_library)

    def export(self, query=""):
        request = APIRequestFactory().get("/unused/" + query)
        force_authenticate(request, user=self.librarian)
        return MemberExportView.as_view()(request)

    @staticmethod
    def body(response):
        return b"".join(response.streaming_content).decode("utf-8-sig")

    def test_export_is_streamed(self):
        response = self.export()

        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response, StreamingHttpResponse)

    def test_csv_has_the_same_columns_and_only_own_library(self):
        lines = self.body(self.export()).strip().splitlines()

        self.assertEqual(
            lines[0],
            "member_id,library_id,membership_no,name,email,phone_number,"
            "address,gender,membership_type,status,created_at",
        )
        self.assertEqual(len(lines), 2)
        self.assertIn(str(self.member.pk), lines[1])
        self.assertIn(str(self.library.pk), lines[1])

    def test_formula_looking_names_are_made_safe(self):
        self.member.name = '=HYPERLINK("http://evil","Click")'
        self.member.save()

        self.assertIn("'=HYPERLINK", self.body(self.export()))

    def test_query_count_does_not_grow_with_the_rows(self):
        for _ in range(20):
            make_member(self.library)
        with CaptureQueriesContext(connection) as queries:
            self.body(self.export())

        # One COUNT for the size check, one SELECT for the rows.
        self.assertEqual(len(queries), 2)


# ---------------------------------------------------------------------------
# Issues 6 to 9
# ---------------------------------------------------------------------------
from datetime import timedelta

from django.utils import timezone
from kombu.exceptions import OperationalError as BrokerDown

from apps.members.serializers import MemberSerializer
from apps.members.views import (
    MemberActivationView, MemberBulkUpdateView, MemberListView,
)


def _expire(token):
    token.expires_at = timezone.now() - timedelta(minutes=1)
    token.save(update_fields=["expires_at"])


class EmailQueueDownTests(TestCase):
    """Issue 6: the email queue being down must not turn a save into a 500."""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)

    def test_create_still_succeeds_and_says_the_email_was_not_sent(self):
        with mock.patch(DELAY, side_effect=BrokerDown("broker down")):
            response = _call(MemberCreateView, "post", self.librarian, _new_member_body(self.library))

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["activation_email"], "not_sent")
        member = Member.objects.get(pk=response.data["member_id"])
        # The member and their link are saved, so a resend works later.
        self.assertTrue(MemberActivationToken.objects.filter(member=member, is_used=False).exists())

    def test_create_reports_queued_when_the_queue_works(self):
        with mock.patch(DELAY):
            response = _call(MemberCreateView, "post", self.librarian, _new_member_body(self.library))

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["activation_email"], "queued")

    def test_resend_says_so_when_the_queue_is_down(self):
        member = make_member(self.library, status=Status.INACTIVE)
        with mock.patch(DELAY, side_effect=BrokerDown("broker down")):
            response = _call(ResendMemberActivationView, "post", self.librarian, member_id=member.pk)

        self.assertEqual(response.status_code, 503)

    def test_confirming_still_activates_when_the_queue_is_down(self):
        member = make_member(self.library, status=Status.INACTIVE)
        with mock.patch(DELAY):
            from apps.members.views import _build_activation
            token, url = _build_activation(member)
            token.save()
        raw_token = url.split("token=")[1]

        with mock.patch(
            "apps.members.views.send_member_active_email_task.delay",
            side_effect=BrokerDown("broker down"),
        ):
            response = _call(
                MemberActivationView, "post", None,
                {"uid": str(member.pk), "token": raw_token},
            )

        self.assertEqual(response.status_code, 200, response.data)
        member.refresh_from_db()
        self.assertEqual(member.status, Status.ACTIVE)


class NeedsResendFilterTests(TestCase):
    """?needs_resend=true lists inactive members with no working link."""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        from apps.members.views import _build_activation

        def with_link(member, expired=False, used=False):
            token, _ = _build_activation(member)
            token.is_used = used
            token.save()
            if expired:
                _expire(token)
            return member

        self.expired = with_link(make_member(self.library, status=Status.INACTIVE), expired=True)
        self.waiting = with_link(make_member(self.library, status=Status.INACTIVE))
        self.deactivated = with_link(make_member(self.library, status=Status.INACTIVE), used=True)
        self.never_sent = make_member(self.library, status=Status.INACTIVE)
        self.active = make_member(self.library)

    def ids(self, query):
        request = APIRequestFactory().get("/unused/" + query)
        force_authenticate(request, user=self.librarian)
        response = MemberListView.as_view()(request)
        self.assertEqual(response.status_code, 200, response.data)
        return {row["member_id"] for row in response.data["results"]}

    def test_true_lists_inactive_members_without_a_working_link(self):
        self.assertEqual(
            self.ids("?needs_resend=true"),
            {str(m.pk) for m in (self.expired, self.deactivated, self.never_sent)},
        )

    def test_false_lists_everyone_else(self):
        self.assertEqual(
            self.ids("?needs_resend=false"),
            {str(m.pk) for m in (self.waiting, self.active)},
        )


class StaffCannotActivateTests(TestCase):
    """Issue 7: a member becomes active only through the email link."""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.admin = make_admin(self.library)
        self.inactive = make_member(self.library, status=Status.INACTIVE)
        self.active = make_member(self.library)

    def patch(self, member, body, user=None):
        return _call(MemberUpdateView, "patch", user or self.librarian, body, member_id=member.pk)

    def bulk(self, body):
        return _call(MemberBulkUpdateView, "patch", self.librarian, body)

    def test_update_cannot_set_active(self):
        for user in (self.librarian, self.admin):
            response = self.patch(self.inactive, {"status": "active"}, user=user)
            self.assertEqual(response.status_code, 400)
            self.assertIn("status", response.data)
        self.inactive.refresh_from_db()
        self.assertEqual(self.inactive.status, Status.INACTIVE)

    def test_update_can_deactivate(self):
        response = self.patch(self.active, {"status": "inactive"})

        self.assertEqual(response.status_code, 200, response.data)
        self.active.refresh_from_db()
        self.assertEqual(self.active.status, Status.INACTIVE)

    def test_resending_the_current_active_status_is_fine(self):
        response = self.patch(self.active, {"status": "active", "name": "Still Active"})

        self.assertEqual(response.status_code, 200, response.data)

    def test_bulk_update_cannot_set_active(self):
        response = self.bulk({"member_ids": [str(self.inactive.pk)], "status": "active"})

        self.assertEqual(response.status_code, 400)
        self.inactive.refresh_from_db()
        self.assertEqual(self.inactive.status, Status.INACTIVE)

    def test_bulk_update_can_deactivate(self):
        response = self.bulk({"member_ids": [str(self.active.pk)], "status": "inactive"})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["updated_count"], 1)


class BulkUpdateInputTests(TestCase):
    """Issue 8: a bad id gave a 500, and there was no limit on ids."""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.member = make_member(self.library)

    def bulk(self, ids):
        return _call(MemberBulkUpdateView, "patch", self.librarian, {"member_ids": ids, "gender": "male"})

    def test_an_id_that_is_not_a_uuid_is_a_400(self):
        response = self.bulk([str(self.member.pk), "not-a-uuid", 42])

        self.assertEqual(response.status_code, 400)
        self.assertIn("not-a-uuid", str(response.data))
        self.member.refresh_from_db()
        self.assertNotEqual(self.member.gender, "male")

    def test_too_many_ids_is_a_400(self):
        with mock.patch("apps.members.views.MAX_BULK_UPDATE_IDS", 2):
            response = self.bulk([str(self.member.pk), str(_uid_uuid()), str(_uid_uuid())])

        self.assertEqual(response.status_code, 400)

    def test_valid_ids_still_work(self):
        response = self.bulk([str(self.member.pk)])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["updated_count"], 1)


def _skip_app_duplicate_check():
    """
    Switch off MemberSerializer's own duplicate query, to act out the race
    it can't catch: two requests that both looked before either saved.
    What's left to stop the duplicate is the database's unique index.
    """
    return mock.patch.object(MemberSerializer, "validate", lambda self, attrs: attrs)


@mock.patch(DELAY)
class ContactUniquenessRaceTests(TestCase):
    """
    Issue 9: the database refuses duplicate email / phone in one library
    (needs sql/member_contact_unique.sql), and the app turns that into
    the usual 400, never a 500.
    """

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.existing = make_member(self.library)

    def test_create_with_a_taken_email_is_a_400(self, delay):
        body = _new_member_body(self.library, email=self.existing.email.upper())
        with _skip_app_duplicate_check():
            response = _call(MemberCreateView, "post", self.librarian, body)

        self.assertEqual(response.status_code, 400)
        self.assertIn("email", response.data)
        self.assertEqual(Member.objects.filter(library=self.library).count(), 1)
        delay.assert_not_called()

    def test_create_with_a_taken_phone_is_a_400(self, delay):
        body = _new_member_body(self.library, phone_number=self.existing.phone_number)
        with _skip_app_duplicate_check():
            response = _call(MemberCreateView, "post", self.librarian, body)

        self.assertEqual(response.status_code, 400)
        self.assertIn("phone_number", response.data)

    def test_update_to_a_taken_email_is_a_400(self, delay):
        other = make_member(self.library)
        with _skip_app_duplicate_check():
            response = _call(
                MemberUpdateView, "patch", self.librarian,
                {"email": self.existing.email}, member_id=other.pk,
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("email", response.data)

    def test_same_email_in_another_library_is_still_allowed(self, delay):
        other_library = make_library()
        body = _new_member_body(other_library, email=self.existing.email)
        response = _call(MemberCreateView, "post", make_admin(self.library), body)

        self.assertEqual(response.status_code, 201, response.data)

    def test_import_that_loses_the_race_reports_the_row_and_saves_the_rest(self, delay):
        # The first duplicate check misses the clash (as if the existing
        # member was saved a moment after it ran). The database refuses
        # the insert; the import checks again and reports that row.
        real_check = MemberImportView._drop_duplicates
        calls = []

        def first_check_misses(library, valid, errors):
            calls.append(1)
            if len(calls) == 1:
                return [data for _, data in valid]
            return real_check(library, valid, errors)

        csv_text = (
            "name,email,phone_number\n"
            f"Clash,{self.existing.email},0711000001\n"
            "Fine,fine@x.test,0711000002\n"
        )
        with mock.patch.object(MemberImportView, "_drop_duplicates", staticmethod(first_check_misses)):
            response = _import(self.librarian, csv_text)

        self.assertEqual(response.status_code, 207, response.data)
        self.assertEqual(response.data["created_count"], 1)
        self.assertEqual(response.data["errors"][0]["row"], 2)
        self.assertEqual(len(calls), 2)


# ---------------------------------------------------------------------------
# Issues 10 to 12, and the permanent-library trigger
# ---------------------------------------------------------------------------
from django.db import IntegrityError, transaction

from apps.members.views import MemberStatisticsView


class StatisticsTests(TestCase):
    """Issue 10: the statistics took 4 queries; now 1, same answer."""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        make_member(self.library)
        make_member(self.library, status=Status.INACTIVE)
        make_member(make_library())  # another library: not counted

    def test_one_query_with_every_choice_counted(self):
        with CaptureQueriesContext(connection) as queries:
            response = _call(MemberStatisticsView, "get", self.librarian)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(queries), 1)
        self.assertEqual(response.data["total_members"], 2)
        self.assertEqual(response.data["by_status"], {"active": 1, "inactive": 1})
        # Every choice is listed, zeros included, so a chart always gets
        # the same keys.
        self.assertEqual(sum(response.data["by_gender"].values()), 2)
        self.assertEqual(sum(response.data["by_membership_type"].values()), 2)
        from apps.members.models import Gender, MembershipType
        self.assertEqual(set(response.data["by_gender"]), {v for v, _ in Gender.CHOICES})
        self.assertEqual(
            set(response.data["by_membership_type"]), {v for v, _ in MembershipType.CHOICES}
        )


class ListOrderTiebreakerTests(TestCase):
    """Issue 11: members with the same created_at had no fixed order."""

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)

    def test_list_and_export_sort_by_id_after_the_requested_field(self):
        make_member(self.library)
        for view in (MemberListView, MemberExportView):
            request = APIRequestFactory().get("/unused/?ordering=-created_at")
            force_authenticate(request, user=self.librarian)
            with CaptureQueriesContext(connection) as queries:
                response = view.as_view()(request)
                if hasattr(response, "streaming_content"):
                    b"".join(response.streaming_content)
            select = [q["sql"] for q in queries if "ORDER BY" in q["sql"]][-1]
            self.assertIn('ORDER BY "members"."created_at" DESC, "members"."member_id" DESC', select)

    def test_same_created_at_pages_never_repeat_or_skip(self):
        # 65 members, all with the SAME created_at: 3 pages of 30.
        members = [make_member(self.library) for _ in range(65)]
        Member.objects.filter(pk__in=[m.pk for m in members]).update(
            created_at=timezone.now()
        )
        seen = []
        for page in (1, 2, 3):
            request = APIRequestFactory().get(f"/unused/?page={page}")
            force_authenticate(request, user=self.librarian)
            response = MemberListView.as_view()(request)
            seen += [row["member_id"] for row in response.data["results"]]
        self.assertEqual(sorted(seen), sorted(str(m.pk) for m in members))


@mock.patch(DELAY)
class MembershipNumberTests(TestCase):
    """
    Issue 12: numbers were "count of members + 1". After members are
    deleted that number is often already taken; after 5 in a row are
    taken, creating a member failed for good.
    """

    def setUp(self):
        self.library = make_library()
        self.librarian = make_librarian(self.library)
        self.lib_code = str(self.library.pk).split("-")[0].upper()

    def create(self):
        response = _call(MemberCreateView, "post", self.librarian, _new_member_body(self.library))
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["membership_no"]

    def test_numbers_continue_after_the_highest_even_after_deletions(self, delay):
        numbers = [self.create() for _ in range(10)]
        # Delete the five OLDEST: the count drops to 5, so "count + 1"
        # would try 6, 7, 8, 9 and 10, all still taken.
        Member.objects.filter(membership_no__in=numbers[:5]).delete()

        self.assertEqual(self.create(), f"{self.lib_code}-000011")

    def test_import_continues_after_the_highest_too(self, delay):
        numbers = [self.create() for _ in range(3)]
        Member.objects.filter(membership_no=numbers[0]).delete()

        response = _import(self.librarian, _csv(2))

        self.assertEqual(
            response.data["created"], [f"{self.lib_code}-000004", f"{self.lib_code}-000005"]
        )

    def test_numbers_in_another_format_are_ignored(self, delay):
        # A hand-typed or legacy number must not break the numbering.
        make_member(self.library)  # membership_no is a random hex string
        self.assertEqual(self.create(), f"{self.lib_code}-000001")

    def test_numbering_locks_the_library_row(self, delay):
        # Two members created at the same moment must not get the same
        # number: the numbering locks the library's row, so the second
        # waits for the first. Shown here by the locking query itself.
        with CaptureQueriesContext(connection) as queries:
            self.create()
        self.assertTrue(
            any('FROM "library"' in q["sql"] and "FOR NO KEY UPDATE" in q["sql"] for q in queries),
            "numbering did not lock the library row",
        )


class MemberLibraryTriggerTests(TestCase):
    """
    The database refuses to move a member to another library, even by
    direct SQL (needs sql/member_library_lock.sql).
    """

    def test_direct_update_of_library_is_refused(self):
        member = make_member(make_library())
        other = make_library()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Member.objects.filter(pk=member.pk).update(library=other)

    def test_saving_the_same_library_is_fine(self):
        member = make_member(make_library())
        member.name = "Renamed"
        member.save()  # writes library_id again, unchanged
        member.refresh_from_db()
        self.assertEqual(member.name, "Renamed")
