# Books App

## Purpose
Manages the library system's **catalog of titles**: the bibliographic record for a book (title, authors, ISBNs, genre, description, cover image), as distinct from a physical copy on a shelf (`book_copies`). The catalog is shared by every library: a book has no `library_id`. Copies, inventory and reservations refer to a book by `book_id`.

## Who can do what
- **Librarians** can only **list and search** books (`GET /`): that is all they need to find a book's `book_id` and add copies of it to their library.
- **Admins** can do everything: add, edit, bulk update, import, export and see stats.

## Key Model: `Book`
Maps onto the existing, **unmanaged** (`managed = False`) Postgres table `books`; the SQL scripts are the source of truth for the table.

- `book_id`: UUID primary key, generated in Python (`uuid.uuid4`).
- `title` and `authors` (required; `authors` is one free-text string such as `"J.K. Rowling, Mary GrandPré"`), `subtitle` (optional).
- `isbn_13` (13 digits) and `isbn_10` (10 characters, last may be `X`): optional, each **unique** in the database.
- `genre` (free text, up to 100 chars), `publication_year` (integer), `description` (long text), `cover_image` (http/https link).
- `created_at`: set on creation. No `updated_at`.
- Default ordering: by `title`.

## Validation rules (`serializers.py`)
- **ISBNs** are cleaned first, then checked: hyphens and spaces are removed (`978-3-16-148410-0` → `9783161484100`), ISBN-10's `x` is upper-cased, then exact length is checked, then "does another book already have it?" (one query). If two requests add the same ISBN at the same moment, the database's unique index refuses the second and the API answers the same 400 (never a 500).
- **Blank optional text** (`subtitle`, `genre`, `description`, `cover_image`, ISBNs) is stored as NULL, never as `""`.
- **`publication_year`**: from 1 to next year.
- **`cover_image`**: only `http://` or `https://` links (a `javascript:` link could run code in the admin's browser).

## API Endpoints
All routes are under `api/books/`.

- **`GET /`** (admins and librarians): list books, 50 per page.
  - `?search=<term>`: case-insensitive "contains" across `title`, `subtitle`, `isbn_10`, `isbn_13`, `authors` (several words are ANDed).
  - Filters (ANDed, from `BookFilter`): `title`, `subtitle`, `authors`, `isbn_10`, `isbn_13` (word-by-word, punctuation-insensitive), `genre` (case-insensitive exact), `publication_year`, `publication_year_min`/`_max`, `created_at_after`/`_before`.
  - `?ordering=`: `title` (default), `publication_year`, `created_at`, `-` for descending. `book_id` is always added as a tiebreaker (`core.ordering.StableOrderingFilter`), so books with the same title keep one order across pages.
- **`POST /add/`** (admins): create a book.
- **`PUT`/`PATCH /<book_id>/update/`** (admins): edit a book.
- **`PATCH /bulk-update/`** (admins): `{"book_ids": [...], "genre"?, "publication_year"?}`, at least one of the two; at most 1,000 ids, each a UUID. Answers `updated_count` and `not_found_ids`.
- **`GET /stats/`** (admins): total, publication year min/max/average, books per genre (the 50 most common; `books_by_genre_complete` says if there were more), and counts of books missing an ISBN-13, ISBN-10 or description (NULL or empty). Two queries.
- **`GET /export/`** (admins): CSV (default) or `?format=json`, built by `core/exports.py`: streamed (memory stays flat), formula-looking cells prefixed with `'` for Excel, and the same row limit as every export (`core.exports.MAX_EXPORT_ROWS`, 10,000). Accepts the list's search / filter / ordering parameters, so a bigger catalog is exported in parts, e.g. by `created_at_after`/`created_at_before` ranges or by genre.
- **`POST /import/`** (admins): multipart `file` (CSV with the export's columns; `book_id`/`created_at` ignored), at most 5,000 rows.
  - Each row is checked with the same rules as `POST /add/`; bad rows are listed in `failed_rows`, the rest are still saved.
  - **Duplicates are skipped** and listed in `duplicate_rows`: a row **with** an ISBN is a duplicate when that ISBN-13 or ISBN-10 is already in the catalog or earlier in the file; a row **without** any ISBN is a duplicate when a book with the same title and authors (ignoring case and extra spaces) is. So re-importing a file or an export adds nothing.
  - All new books are saved in one transaction with one `bulk_create`: a handful of queries per file, not per row.
  - Status: 201 if any book was created, 200 if the file only had duplicates, 400 if nothing could be created and some rows were invalid.

## Database files
- `sql/books_search_indexes.sql`: trigram indexes for search and the text filters, and an index for the genre filter (run with psql, outside a transaction).

## Notes
- Search vs. filters: `?search=` is one free-text term matched in any of five fields; the field parameters each target one field and are ANDed.
- No signals; the app only depends on `core` (permissions, exports, ordering).
