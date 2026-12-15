-- member_library_lock.sql
-- A member's library can NEVER change once the member exists. Run once.
-- Safe to run again (it replaces the function and the trigger).
--
-- WHY IN THE DATABASE: the API already refuses it (MemberSerializer.
-- validate_library returns 400, for admins too), but direct SQL, a
-- script, or some future endpoint could still do it. A member who moved
-- would take their loan history, fines and reservations into another
-- library's records, and their membership number (which starts with the
-- old library's code) would lie. A person who joins another library
-- gets a NEW member record there.
--
-- HOW: a BEFORE UPDATE trigger compares the old and new library_id. It
-- only fires when library_id is part of the UPDATE, and
-- "IS DISTINCT FROM" means writing the SAME value again (as Django's
-- full save() does) is allowed; only a real change is refused. Same
-- design as book_copy_identity_lock.sql. Deleting a member is not
-- affected.

CREATE OR REPLACE FUNCTION members_library_is_permanent()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.library_id IS DISTINCT FROM OLD.library_id THEN
        RAISE EXCEPTION
            'A member''s library cannot be changed (member %). '
            'To join another library, the person needs a new membership there.',
            OLD.member_id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS members_library_is_permanent ON members;
CREATE TRIGGER members_library_is_permanent
    BEFORE UPDATE OF library_id ON members
    FOR EACH ROW
    EXECUTE FUNCTION members_library_is_permanent();

-- Check it (should fail with the message above; ROLLBACK leaves nothing behind):
--   BEGIN;
--   UPDATE members SET library_id = (SELECT library_id FROM library
--          WHERE library_id <> members.library_id LIMIT 1)
--   WHERE member_id = (SELECT member_id FROM members LIMIT 1);
--   ROLLBACK;
