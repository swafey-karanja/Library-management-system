-- member_number_index.sql
-- Makes finding "the highest membership number in this library" instant.
-- Run once, with psql, OUTSIDE a transaction (CREATE INDEX CONCURRENTLY
-- builds the index without blocking writes, but Postgres refuses to do
-- that inside a transaction):
--   psql -d <database> -f "Back-end server/sql/member_number_index.sql"
-- Safe to run twice (IF NOT EXISTS).
--
-- WHY: every new member (one-by-one or by import) gets the number after
-- the highest one in use in their library (reserve_membership_numbers in
-- apps/members/serializers.py). Without this index Postgres reads every
-- member of the library and pulls the digits out of each number: about
-- 35 ms at a library with 10,000 members, growing with the library, and
-- the library's row stays locked for that long. With it, Postgres jumps
-- to the end of the index: about 0.15 ms, whatever the size.
-- The app works without this index, only slower.
--
-- The expression must stay EXACTLY the same as the query in
-- reserve_membership_numbers(), or Postgres won't use the index:
--   substring(membership_no FROM '-([0-9]{1,18})$')::bigint
-- = the digits after the last "-", as a number (NULL for numbers in
-- another format; {1,18} keeps any value within bigint's range).

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_members_lib_number
    ON members (library_id, (substring(membership_no FROM '-([0-9]{1,18})$')::bigint));

-- Check: should be listed (and not marked INVALID in \d members).
SELECT indexname FROM pg_indexes WHERE indexname = 'idx_members_lib_number';
