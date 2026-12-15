-- =============================================================================
-- books_search_indexes.sql
--
-- WHAT: indexes that let the book search and the text filters skip
--       reading the whole `books` table.
--
-- WHY:  ?search=river (and ?title=, ?authors=, ?isbn_13=...) find books
--       whose text CONTAINS the word anywhere. Django writes that as
--           UPPER("books"."title"::text) LIKE UPPER('%river%')
--       An ordinary index can't help with "contains" (it only helps
--       with "starts with"), so Postgres read all the books, every time:
--       50-100 ms at 60,000 books, growing in step with the catalog.
--
--       A TRIGRAM index (from the pg_trgm extension, shipped with
--       Postgres) splits each value into 3-letter pieces ("riv", "ive",
--       "ver") and can find rows containing a word from those pieces.
--       Measured on 60,000 books: a title search went from 34 ms to 3 ms.
--       (Searches shorter than 3 letters can't use it and still read the
--       table, which is fine: they match most books anyway.)
--
--       The genre filter (?genre=Poetry) is a case-insensitive EQUALS,
--       UPPER(genre) = UPPER('Poetry'); a plain index on UPPER(genre)
--       serves it.
--
--       Each index is built on EXACTLY the expression Django writes,
--       UPPER(column::text), or Postgres won't use it.
--
--       Cost: books are added rarely, so the extra work on INSERT/UPDATE
--       is negligible. The indexes take some disk space (roughly the
--       size of the text they cover).
--
-- HOW TO RUN (once per database), with psql, OUTSIDE a transaction:
--   psql -d <database> -f "Back-end server/sql/books_search_indexes.sql"
--   CREATE INDEX CONCURRENTLY builds each index without blocking writes,
--   but Postgres refuses to do that inside a transaction.
--   Safe to run twice (IF NOT EXISTS).
--
--   CREATE EXTENSION needs a database owner or superuser. pg_trgm is a
--   "trusted" extension (Postgres 13+), so the database owner is enough.
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- The five ?search= fields (also used by the ?title=, ?subtitle=,
-- ?authors=, ?isbn_13= and ?isbn_10= filters).
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_books_title_trgm
    ON books USING gin (upper(title::text) gin_trgm_ops);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_books_subtitle_trgm
    ON books USING gin (upper(subtitle::text) gin_trgm_ops);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_books_authors_trgm
    ON books USING gin (upper(authors::text) gin_trgm_ops);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_books_isbn_13_trgm
    ON books USING gin (upper(isbn_13::text) gin_trgm_ops);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_books_isbn_10_trgm
    ON books USING gin (upper(isbn_10::text) gin_trgm_ops);

-- ?genre= (case-insensitive equals).
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_books_genre_upper
    ON books (upper(genre::text));

-- Check: six rows, none of them marked INVALID in \d books.
SELECT indexname FROM pg_indexes
WHERE tablename = 'books' AND (indexname LIKE 'idx_books_%_trgm' OR indexname = 'idx_books_genre_upper');
