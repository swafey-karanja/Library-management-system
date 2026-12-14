-- fine_waived.sql
-- Run this ONCE on your database BEFORE deploying the code that uses
-- BorrowTransaction.fine_waived. borrow_transactions is managed = False,
-- so Django will not add this column for you.
--
-- NOT NULL DEFAULT FALSE: every existing loan starts as "not waived",
-- which is what it already is today.
ALTER TABLE borrow_transactions
    ADD COLUMN IF NOT EXISTS fine_waived BOOLEAN NOT NULL DEFAULT FALSE;

-- (The optional index that used to be here moved to borrow_indexes.sql,
-- with a better definition. Run that file instead.)
