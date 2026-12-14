-- borrow_indexes.sql  (R6)
-- Run with psql OUTSIDE a transaction block: CREATE/DROP INDEX
-- CONCURRENTLY build the index without blocking checkouts and returns
-- while it runs, and Postgres refuses CONCURRENTLY inside BEGIN ... COMMIT.
-- (Some GUI tools wrap every script in a transaction; run these two
-- statements one at a time there.)

-- ---------------------------------------------------------------------------
-- 1. Open loans by due date
-- ---------------------------------------------------------------------------
-- Serves, every day:
--   - send_due_soon_reminders   (open loans due in the next window)
--   - send_overdue_reminders    (open loans with due_date < now)
--   - refresh_overdue_fines     (the nightly fine update, fines.py)
-- All three ask "which NOT-RETURNED loans are due before/around X". Only
-- the open loans go into this index (WHERE returned_at IS NULL), so it
-- stays tiny however much history the table builds up: in the test below
-- it was 224 kB for 30,000 open loans out of 1.53 million rows.
--
-- Measured on a scratch copy with 1.53M loans (30k open):
--   overdue reminders query:  137 ms (full table scan)  ->  60 ms
--   due-soon reminders query:  13 ms                    ->   8.5 ms
--
-- An earlier version of fine_waived.sql offered an index with the same
-- name but an extra "AND fine_waived = FALSE" condition. The reminder
-- queries don't filter on fine_waived, so they could NOT use that one.
-- If you created it, it is replaced here.
DROP INDEX CONCURRENTLY IF EXISTS idx_borrow_open_due;
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_borrow_open_due
    ON borrow_transactions (due_date)
    WHERE returned_at IS NULL;

-- ---------------------------------------------------------------------------
-- Checked and NOT added (so nobody adds them later "just in case")
-- ---------------------------------------------------------------------------
--   * (member_id) WHERE returned_at IS NULL, for the loan-limit count:
--     the existing member_id index already answers it in well under 1 ms
--     (a member has a few hundred loans at most).
--   * (book_copy_id) INCLUDE (status, returned_at, due_date), for the
--     per-library statistics: 99 MB, and Postgres still (rightly) chose a
--     table scan; forcing the index made it SLOWER (1100 ms vs 370 ms).
--   * The "one open loan per copy" lookups are already served by
--     uq_one_open_loan_per_copy (sql/one_open_loan_per_copy.sql).

-- ---------------------------------------------------------------------------
-- Check it on YOUR data (optional)
-- ---------------------------------------------------------------------------
-- Which indexes the table has now:
--   SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'borrow_transactions';
-- The overdue-reminder query; look for "idx_borrow_open_due" in the plan:
--   EXPLAIN ANALYZE SELECT id FROM borrow_transactions
--   WHERE returned_at IS NULL AND due_date < now();
