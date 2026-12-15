-- =============================================================================
-- users_email_unique.sql
--
-- One account per email address, whatever its upper/lower case.
--
-- WHY
--   The users table only had UNIQUE (email), which compares the exact
--   spelling, so "Jane.Doe@x.com" and "jane.doe@x.com" could be two
--   different accounts. Login lower-cased what was typed, so an account
--   stored with capitals could never log in at all.
--   The code now stores every new email lower-cased and looks emails up
--   ignoring case (email__iexact). This index makes the database enforce
--   the same rule, and makes that lookup fast.
--
-- WHY upper(email::text)
--   Django turns  email__iexact='x'  into  UPPER(email::text) = UPPER('x').
--   Postgres can only use an index for that if the index is on exactly the
--   same expression.
--
-- HOW TO RUN (NOT inside a transaction: no -1 / --single-transaction,
-- because CREATE INDEX CONCURRENTLY refuses to run in one):
--   psql -h localhost -p 5433 -U postgres -d library_db -v ON_ERROR_STOP=1 \
--        -f sql/users_email_unique.sql
--
-- CONCURRENTLY builds the index without blocking logins or other writes.
-- Safe to run again: every step checks whether it was already done.
-- =============================================================================


-- 1) Show accounts whose emails differ only in upper/lower case.
--    If this lists anything, step 2 FAILS (that's on purpose): decide which
--    account of each pair to keep, change the other one's email (or
--    deactivate it and give it a placeholder email), then run the file again.
SELECT upper(email::text) AS email_ignoring_case,
       count(*)           AS accounts,
       string_agg(email || ' (' || user_id || ', ' || status || ')', '; ') AS which
FROM users
GROUP BY upper(email::text)
HAVING count(*) > 1;


-- 2) The rule itself. If a previous run was interrupted, Postgres may have
--    left an INVALID half-built index with this name; drop that first.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        WHERE c.relname = 'users_email_upper_uniq' AND NOT i.indisvalid
    ) THEN
        RAISE NOTICE 'Dropping invalid index users_email_upper_uniq left by an earlier failed run';
        EXECUTE 'DROP INDEX users_email_upper_uniq';
    END IF;
END $$;

CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS users_email_upper_uniq
    ON users (upper(email::text));


-- 3) Lower-case the emails already stored, so every row follows the
--    same rule as new ones. Safe now: step 2 guarantees no two rows
--    differ only in case, so this can't create a duplicate.
--    (Login already worked for these rows after the code change; this
--    is only tidying.)
UPDATE users
SET email = lower(email)
WHERE email <> lower(email);
