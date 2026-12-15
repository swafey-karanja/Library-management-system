# Members App

## Purpose

Manages **library patrons** — the people who borrow books — as distinct from
the `users` app, which handles staff/system accounts (admins and librarians)
that log in and use the API. A `Member` is *not* a `User`: it's a standalone
patron record scoped to one library, identified by a human-facing membership
number, with no login of its own and no FK to the `User` model. Staff users
authenticate separately and act on members on their library's behalf, using
`request.user.is_admin` / `request.user.library_id` for scoping.

## Key Models

- **Member** — a library patron record, mapped to a pre-existing `members`
  table (`managed = False`; no Django migrations create/alter it).
  - `member_id` — UUID primary key
  - `library` (FK to `libraries.Library`, `on_delete=CASCADE`) — every member belongs to exactly one library (multi-tenant isolation); deleting a library deletes its members
  - `membership_no` — unique, human-facing library-card ID, server-generated (not user-settable)
  - `name`, `email`, `phone_number` — required; `address` — optional
  - `status` — `active` / `inactive` (choices defined on a plain `Status` class, not a model)
  - `gender` — `male` / `female` (default `female`)
  - `membership_type` — `student` / `normal` (default `normal`)
  - `created_at` — auto-set on creation
  - No custom model methods beyond `__str__` (`"name (membership_no)"`) — business logic (membership-number generation, etc.) lives in the serializer, not the model.

## API Endpoints

All endpoints require the **`IsAdminOrLibrarian`** permission (from
`core.permissions`) — there's no per-endpoint variation. Routes are mounted
under the app's URL prefix (e.g. `/members/`):

- **`GET /`** — list members, paginated 30/page.
  - `?search=<term>` — quick single-term match across name, membership_no, email, phone_number
  - `?name=`, `?email=`, `?membership_no=` — tokenized, punctuation/order-insensitive match (combinable, AND'd)
  - `?phone_number=` — digits-only match, ignores formatting
  - `?membership_type=`, `?gender=`, `?status=` — exact match
  - `?created_at_after=`, `?created_at_before=` — date range (ISO date, either optional)
  - `?ordering=name` / `?ordering=-created_at` — whitelisted to `name`, `membership_no`, `created_at`
  - Defaults to `status=active` only, unless `status` is explicitly passed
- **`POST /add/`** — create a member. A librarian may only name their own library (403 otherwise); an admin may name any. Body: `library`, `name`, `email`, `phone_number`, `gender`, `membership_type`, `status`, optional `address`. `membership_no`/`member_id`/`created_at` are server-set and rejected if sent.
- **`PUT`/`PATCH /<member_id>/update/`** — update a member; same writable fields as create, except that `library` can never change (400 if a different library is sent; sending the current one is fine). Another library's member gives 404 to a librarian. PATCH for partial updates (typical "edit member" form use).
- **`PATCH /bulk-update/`** — body: `{"member_ids": [...], "status"?, "gender"?, "membership_type"?}` — at least one of the three required; other values rejected with 400. `status` may only be `inactive`. At most 1,000 ids, all UUIDs (400 listing the bad ones otherwise). `member_ids` outside the caller's library are silently dropped (not errored), to avoid leaking cross-library existence.
- **`GET /stats/`** — no params; returns `total_members` plus counts `by_status`, `by_gender`, `by_membership_type`, scoped like the list view.
- **`GET /export/`** — same filters, search and ordering as the list, no pagination. `?format=csv` (default) or `?format=json`. Streamed (built by `core/exports.py`, like the loans and book copies exports), so memory stays flat however many rows. Formula-looking cells are prefixed with `'` so they open safely in Excel. More than 10,000 rows (`core.exports.MAX_EXPORT_ROWS`) is refused with 400: add a filter.
- **`POST /import/`** — multipart form with `file` (CSV, header row required, `name` at minimum; optional `email`/`phone_number`/`address`/`gender`/`membership_type`) and `library_id` (required if caller is admin; ignored/overridden to the caller's own library otherwise). Any `membership_no` column in the file is ignored. Each row is validated independently — a bad row is reported in the response, not fatal to the rest of the file (207 Multi-Status if any errors). At most 5,000 rows per file (`MAX_IMPORT_ROWS` in `views.py`); a bigger file is refused with 400 before anything is saved. Rows are checked one by one but saved together: one duplicate check, one membership-number count and two bulk inserts for the whole file, so the query count does not grow with the file. A row whose email or phone matches an existing member, or an earlier row of the same file, is reported as an error. Activation emails are queued after the import is saved.

## Notes

- **Library isolation**: every view that reads or changes existing members looks them up via `scoped_members_for(user)` in `views.py` — admins see all members, everyone else only their own library's. Used by list, update, bulk-update, stats, export and resend-activation, so isolation can't drift out of sync. Create and import, which make new members, check the target library instead (a librarian: own library only).
- **Activation only by email**: a member becomes `active` only through the link in their activation email (`POST /activate/`). Staff can set `inactive` (update or bulk update) but never `active` (400); to reactivate someone, use resend-activation.
- **Email queue down**: saving never fails because the email can't be queued. Create returns 201 with `"activation_email": "queued"` or `"not_sent"`; resend-activation returns 503 so staff can retry; confirming still activates. Once queued, the worker retries a failed send 3 times. `GET /?needs_resend=true` lists inactive members with no working link (expired, used, or never sent).
- **Email / phone unique per library in the database too**: `sql/member_contact_unique.sql` adds unique indexes on `(library_id, lower(email))` and `(library_id, phone_number)`, closing the gap when two requests add the same person at once. A clash caught there gives the same 400 as the app's own check.
- **A member's library is permanent**: `MemberSerializer.validate_library` refuses any change of library on update, for admins too, and the database refuses it as well (`sql/member_library_lock.sql`, a trigger).
- **Statistics**: one query (COUNT ... FILTER for every choice); every choice is listed, zeros included.
- **Ordering**: list and export use `core.ordering.StableOrderingFilter`, so rows with equal sort values keep one order across pages.
- **`membership_no` generation** (`reserve_membership_numbers` in `serializers.py`): format `<LIB_CODE>-NNNNNN`, numbered per library starting at 1, always continuing from the HIGHEST number in use (not the member count), so deleting members never causes a clash; `sql/member_number_index.sql` makes finding the highest instant. The library's row is locked (FOR NO KEY UPDATE) while numbering, so two members created at the same moment can't get the same number. Create and import share it.
- **Validation**: `email`/`phone_number` are required (non-blank, non-null) at the model level; `address` is optional. `member_id`, `created_at`, and `membership_no` are read-only on the serializer, so they can't be set/changed via the API even if included in a request body.
- No signals or other apps' code are triggered by member create/update/delete — effects are confined to this app's own views/serializer.
- **Cross-app dependencies**: FK to `libraries.Library`; permission class from `core.permissions`; relies on the authenticated `request.user` (from the `users` app) exposing `is_admin` and `library_id` for all the scoping/isolation logic above.
