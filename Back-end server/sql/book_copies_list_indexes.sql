-- book_copies_list_indexes.sql  (R8, book_copies issue 6)
-- Run with psql OUTSIDE a transaction block: CREATE INDEX CONCURRENTLY
-- builds the index without blocking inserts/updates of copies while it
-- runs, and Postgres refuses CONCURRENTLY inside BEGIN ... COMMIT.
-- (Some GUI tools wrap every script in a transaction; run these two
-- statements one at a time there.) Safe to run twice (IF NOT EXISTS).

-- ---------------------------------------------------------------------------
-- What these are for
-- ---------------------------------------------------------------------------
-- GET /api/book-copies/ (and the export) sort newest first:
--     ORDER BY created_at DESC, id DESC
-- (`id` is the tiebreaker added in core/ordering.py, so copies with the
-- same date keep one fixed order between pages.)
-- Without an index on that order, Postgres must read and sort EVERY copy
-- (of the librarian's library, or of all libraries for an admin) just to
-- show the first 20, so page 1 gets slower as the collection grows. With
-- these indexes it reads the first 20 entries of the index and stops.
--
-- Measured on a scratch copy with 500,000 copies in 20 libraries
-- (whole request, median of 3):
--   librarian list, page 1:   39 ms  ->   9 ms
--   admin list, page 1:       95 ms  ->  28 ms  (most of what is left is
--                                                the page COUNT(*))
-- Size at 500,000 copies: 28 MB + 19 MB. Adding copies stayed within
-- measurement noise (500 copies in one request: ~70 ms either way).

-- Librarians: their list is always filtered by library_id first.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_book_copies_lib_created
    ON book_copies (library_id, created_at, id);

-- Admins: no library filter, all libraries in one list.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_book_copies_created
    ON book_copies (created_at, id);

-- ---------------------------------------------------------------------------
-- Checked and NOT added
-- ---------------------------------------------------------------------------
--   * (acquired_at, id), for ?ordering=acquired_at: an optional sort,
--     ~110 ms for an admin at 500,000 copies. Add the same pair of
--     indexes on acquired_at only if staff use that sort a lot.
--   * Indexes for ?search=: a "contains" search across 4 columns can't
--     use a normal index; trigram indexes (pg_trgm) were tried and barely
--     helped with the current query shape. Left for a later redesign.
--   * Deep pages (page 1000 and so on) stay ~60-90 ms: OFFSET still has to
--     step over every earlier row. Normal for page-number pagination.

-- ---------------------------------------------------------------------------
-- Check it on YOUR data (optional)
-- ---------------------------------------------------------------------------
--   SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'book_copies';
-- Look for "idx_book_copies_lib_created" in the plan (put a real
-- library id in):
--   EXPLAIN ANALYZE SELECT id FROM book_copies
--   WHERE library_id = '<library uuid>'
--   ORDER BY created_at DESC, id DESC LIMIT 20;
