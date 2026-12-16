-- =============================================================================
-- inventory_unique.sql
--
-- One inventory row per (library, book), enforced by the database.
--
-- WHY
--   The inventory table keeps counts per (library, book): total, available,
--   borrowed and reserved copies. The code assumes exactly ONE row per
--   pair, but the database never enforced it: apps/inventory/migrations/
--   0002 was meant to add the rule, and Django skips migrations for
--   tables with managed = False, so it was never created. Two problems
--   followed:
--     1. The batched recount (used when copies are added or imported)
--        writes with INSERT ... ON CONFLICT (library_id, book_id), which
--        Postgres refuses when no unique rule exists on those columns.
--        The error was only logged, so those counts were never updated.
--     2. Two requests at the same moment could create two rows for one
--        pair. From then on, every recount of that title failed with
--        MultipleObjectsReturned (also only logged), so its counts froze.
--
-- WHAT THIS FILE DOES
--   1. Lists pairs that have more than one row.
--   2. Keeps one row per pair and deletes the others. Nothing is lost:
--      the rows only hold counts, and step 3 recomputes them.
--   3. Recounts every pair from book_copies (the source of truth).
--   4. Adds the unique rule (index uq_inventory_library_book).
--
-- HOW TO RUN (NOT inside a transaction: no -1 / --single-transaction,
-- because CREATE INDEX CONCURRENTLY refuses to run in one). Use the port
-- your database really listens on:
--   psql -h localhost -p 5432 -U postgres -d library_db -v ON_ERROR_STOP=1 \
--        -f sql/inventory_unique.sql
--
-- Safe to run again. If step 4 fails because a new duplicate appeared
-- between steps 2 and 4 (the app kept running), just run the file again.
-- =============================================================================


-- 1) Pairs with more than one inventory row.
SELECT library_id, book_id, count(*) AS rows_for_this_pair
FROM inventory
GROUP BY library_id, book_id
HAVING count(*) > 1
ORDER BY rows_for_this_pair DESC;


-- 2) Keep one row per pair (the most recently updated; ties broken by id),
--    delete the rest.
DELETE FROM inventory i
USING (
    SELECT id,
           row_number() OVER (
               PARTITION BY library_id, book_id
               ORDER BY updated_at DESC NULLS LAST, id
           ) AS position
    FROM inventory
) ranked
WHERE i.id = ranked.id
  AND ranked.position > 1;


-- 3) Recount every row from book_copies, in one statement. Rows whose
--    copies are all gone get zeros, like the app gives them.
UPDATE inventory i
SET total_copies     = coalesce(c.total, 0),
    available_copies = coalesce(c.available, 0),
    borrowed_copies  = coalesce(c.borrowed, 0),
    reserved_copies  = coalesce(c.reserved, 0),
    updated_at       = now()
FROM inventory i2
LEFT JOIN (
    SELECT library_id, book_id,
           count(*)                                     AS total,
           count(*) FILTER (WHERE status = 'available') AS available,
           count(*) FILTER (WHERE status = 'checked_out') AS borrowed,
           count(*) FILTER (WHERE status = 'reserved')  AS reserved
    FROM book_copies
    GROUP BY library_id, book_id
) c ON c.library_id = i2.library_id AND c.book_id = i2.book_id
WHERE i.id = i2.id;


-- 4) The rule itself. If an earlier run was interrupted, Postgres may have
--    left an INVALID half-built index with this name; drop that first.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        WHERE c.relname = 'uq_inventory_library_book' AND NOT i.indisvalid
    ) THEN
        RAISE NOTICE 'Dropping invalid index uq_inventory_library_book left by an earlier failed run';
        EXECUTE 'DROP INDEX uq_inventory_library_book';
    END IF;
END $$;

-- A unique INDEX (not a table constraint) is enough for
-- INSERT ... ON CONFLICT (library_id, book_id), and it can be built
-- CONCURRENTLY, without blocking checkouts and returns while it builds.
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_inventory_library_book
    ON inventory (library_id, book_id);

-- Optional, afterwards: idx_inventory_lookup is on the same two columns,
-- so the new unique index can do its job and it is no longer needed.
-- Dropping it saves a little on every inventory write:
--   DROP INDEX CONCURRENTLY IF EXISTS idx_inventory_lookup;
