-- one_open_loan_per_copy.sql
-- At most ONE open loan per book copy, enforced by the database.
-- "Open" = not returned and status active/overdue. LOST loans are left out
-- on purpose: a lost copy can be found and lent again while the lost loan
-- stays on record.
--
-- STEP 1: check for existing duplicates. The index in step 2 cannot be
-- created while any exist. This should return NO rows.
SELECT bt.book_copy_id,
       bc.barcode,
       count(*)                       AS open_loans,
       array_agg(bt.id ORDER BY bt.borrowed_at) AS loan_ids
FROM borrow_transactions bt
JOIN book_copies bc ON bc.id = bt.book_copy_id
WHERE bt.returned_at IS NULL
  AND bt.status IN ('active', 'overdue')
GROUP BY bt.book_copy_id, bc.barcode
HAVING count(*) > 1;
-- If it returns rows: decide per copy which loan is the real one and
-- correct the others through PATCH /api/borrow-transactions/<id>/update/
-- (status "returned" or "lost"), then run step 1 again.

-- STEP 2: the index.
CREATE UNIQUE INDEX IF NOT EXISTS uq_one_open_loan_per_copy
    ON borrow_transactions (book_copy_id)
    WHERE returned_at IS NULL AND status IN ('active', 'overdue');
