-- library_code_lock.sql
-- A library's code (library_code, e.g. 'MAIN') can never change once it is
-- set, and new libraries must have a real code. Run once. Safe to run
-- again (it replaces the function/trigger and skips the constraint if it
-- is already there).
--
-- WHY: every automatically made barcode of a library's copies contains
-- its code ('9780141439518-MAIN-0001'). If the code changed, every barcode
-- already printed on its books would name a code that no longer exists.
-- The API and the Django admin already refuse a change; this makes the
-- database refuse it too (direct SQL, scripts, future endpoints).
--
-- ONE EXCEPTION: a library whose code is still EMPTY ('') may get a code
-- once. Before this fix, the API created libraries without a code, so the
-- first library made through it has ''. Step 1 lists those; give each a
-- code, for example:
--     UPDATE library SET library_code = 'WEST' WHERE library_id = '<id>';
-- (Barcodes already made for such a library contain no code, and keep it
-- that way: barcodes never change either.)
--
-- HOW TO RUN:
--   psql -h localhost -p 5433 -U postgres -d library_db -v ON_ERROR_STOP=1 \
--        -f sql/library_code_lock.sql


-- 1) Libraries with no code, or a code the API would no longer accept
--    (it must be 1-10 capital letters or digits). Only the empty ones
--    NEED fixing; the others keep working, they are just listed.
SELECT library_id, name, library_code,
       CASE WHEN library_code = '' THEN 'EMPTY: give it a code'
            ELSE 'old format (fine, cannot be changed)' END AS note
FROM library
WHERE library_code !~ '^[A-Z0-9]{1,10}$'
ORDER BY name;


-- 2) The code is permanent once it is not empty.
CREATE OR REPLACE FUNCTION library_code_is_permanent()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    -- IS DISTINCT FROM: re-writing the same value (as a full save() does)
    -- is allowed; only a real change is refused.
    IF NEW.library_code IS DISTINCT FROM OLD.library_code
       AND OLD.library_code <> '' THEN
        RAISE EXCEPTION
            'A library''s code cannot be changed (library %, code %): '
            'it is part of the barcodes of its copies.',
            OLD.library_id, OLD.library_code
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS library_code_is_permanent ON library;
CREATE TRIGGER library_code_is_permanent
    BEFORE UPDATE OF library_code ON library
    FOR EACH ROW
    EXECUTE FUNCTION library_code_is_permanent();


-- 3) No new library (and no update) may leave the code empty.
--    NOT VALID: existing rows with '' are not checked (so this runs even
--    before you have fixed them in step 1); every row inserted or updated
--    from now on is.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'library_code_not_empty' AND conrelid = 'library'::regclass
    ) THEN
        ALTER TABLE library
            ADD CONSTRAINT library_code_not_empty
            CHECK (library_code <> '') NOT VALID;
    END IF;
END $$;

-- Optional, once step 1 shows no EMPTY rows: make the check cover old
-- rows too (it then also shows as fully valid in \d library):
--   ALTER TABLE library VALIDATE CONSTRAINT library_code_not_empty;

-- Check it (should fail with the message above; ROLLBACK leaves nothing behind):
--   BEGIN;
--   UPDATE library SET library_code = 'CHANGED' WHERE library_code <> '' AND library_id = (SELECT library_id FROM library WHERE library_code <> '' LIMIT 1);
--   ROLLBACK;
