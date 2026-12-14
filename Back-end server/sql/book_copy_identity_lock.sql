-- book_copy_identity_lock.sql
-- A book copy's library, book and barcode can NEVER change once the copy
-- exists. Run once. Safe to run again (it replaces the function/trigger).
--
-- WHY IN THE DATABASE: the API already never changes these columns, but
-- direct SQL, a script, or some future endpoint could. If a copy changed
-- library, its barcode (which contains the old library's code) would lie,
-- and its loan history would suddenly appear in another library's
-- records. The rule for a book that physically moves: register it as a
-- NEW copy in the new library (new barcode), and retire the old copy
-- (status 'unavailable' or 'lost'), which keeps its history where it was.
--
-- HOW: a BEFORE UPDATE trigger compares the old and new values. It only
-- fires when one of the three columns is actually in the UPDATE, and
-- "IS DISTINCT FROM" means re-writing the SAME value (as a full
-- save() does) is allowed; only a real change is refused. Deleting a copy
-- is not affected.

CREATE OR REPLACE FUNCTION book_copies_identity_is_permanent()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.library_id IS DISTINCT FROM OLD.library_id
       OR NEW.book_id IS DISTINCT FROM OLD.book_id
       OR NEW.barcode IS DISTINCT FROM OLD.barcode THEN
        RAISE EXCEPTION
            'A book copy''s library, book and barcode cannot be changed (copy %). '
            'To move a book, register it as a new copy in the other library and retire this one.',
            OLD.id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS book_copies_identity_is_permanent ON book_copies;
CREATE TRIGGER book_copies_identity_is_permanent
    BEFORE UPDATE OF library_id, book_id, barcode ON book_copies
    FOR EACH ROW
    EXECUTE FUNCTION book_copies_identity_is_permanent();

-- Check it (should fail with the message above; ROLLBACK leaves nothing behind):
--   BEGIN;
--   UPDATE book_copies SET barcode = barcode || '-X' WHERE id = (SELECT id FROM book_copies LIMIT 1);
--   ROLLBACK;
