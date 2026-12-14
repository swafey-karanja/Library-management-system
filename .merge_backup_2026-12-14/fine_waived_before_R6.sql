-- fine_waived.sql
-- Run this ONCE on your database BEFORE deploying the code that uses
-- BorrowTransaction.fine_waived. borrow_transactions is managed = False,
-- so Django will not add this column for you.
--
-- NOT NULL DEFAULT FALSE: every existing loan starts as "not waived",
-- which is what it already is today.
ALTER TABLE borrow_transactions
    ADD COLUMN IF NOT EXISTS fine_waived BOOLEAN NOT NULL DEFAULT FALSE;

-- Optional, recommended: speeds up the nightly fine refresh and the
-- overdue reminders, which only look at loans that are still out and
-- not waived, ordered/filtered by due_date.
CREATE INDEX IF NOT EXISTS idx_borrow_open_due
    ON borrow_transactions (due_date)
    WHERE returned_at IS NULL AND fine_waived = FALSE;
