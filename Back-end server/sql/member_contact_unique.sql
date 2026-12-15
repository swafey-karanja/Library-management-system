-- =============================================================================
-- member_contact_unique.sql
--
-- WHAT: two UNIQUE indexes on `members`, so the database itself refuses a
--       second member with the same email (ignoring case) or the same phone
--       number IN THE SAME LIBRARY. The same person may still be a member
--       of two different libraries.
--
-- WHY:  the rule already exists in the app (MemberSerializer.validate()
--       looks for a clash before saving), but a "look first, then insert"
--       check has a gap: two requests for the same email that arrive at the
--       same moment both look, both see nothing, and both insert. Only the
--       database can close that gap, because it checks and inserts as one
--       step. The app keeps its own check too, since it gives a friendlier
--       error in the normal case; the index is the safety net for the race.
--       When the index does fire, the app turns it into the same 400 error
--       (see _contact_conflict_error in apps/members/serializers.py).
--
-- HOW TO RUN (once, on each database: dev, staging, production):
--   psql -d <database> -f "Back-end server/sql/member_contact_unique.sql"
--
--   Run it with psql as shown, NOT inside a transaction (no BEGIN, and not
--   from a GUI "run in transaction" mode): CREATE INDEX CONCURRENTLY builds
--   the index without locking the table against writes, but Postgres
--   refuses to do that inside a transaction.
--
--   Safe to run twice: IF NOT EXISTS skips an index that already exists.
--
-- STEP 1 FIRST: find existing duplicates. A unique index can't be built
-- while duplicates exist. If either query below returns rows, fix those
-- members first (change or correct the email / phone), then run the file
-- again. If CREATE INDEX fails part-way it leaves an INVALID index behind;
-- remove it with  DROP INDEX CONCURRENTLY <name>;  before running again.
-- =============================================================================

-- Step 1a: members sharing an email (ignoring case) within one library.
SELECT library_id, lower(email) AS email, count(*) AS members,
       string_agg(membership_no, ', ' ORDER BY created_at) AS membership_numbers
FROM members
GROUP BY library_id, lower(email)
HAVING count(*) > 1;

-- Step 1b: members sharing a phone number within one library.
SELECT library_id, phone_number, count(*) AS members,
       string_agg(membership_no, ', ' ORDER BY created_at) AS membership_numbers
FROM members
GROUP BY library_id, phone_number
HAVING count(*) > 1;

-- Step 2: the indexes.
-- lower(email) makes "Jane@X.com" and "jane@x.com" the same, matching the
-- app's case-insensitive email__iexact check. Phone numbers are compared as
-- stored, matching the app's exact phone check.
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_members_library_email
    ON members (library_id, lower(email));

CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_members_library_phone
    ON members (library_id, phone_number);

-- Check: both should be listed, and neither marked INVALID.
SELECT indexname, indexdef FROM pg_indexes
WHERE tablename = 'members' AND indexname LIKE 'uq_members_library_%';
