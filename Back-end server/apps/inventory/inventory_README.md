# Inventory App

## Purpose

Keeps one row of counts per (library, book): how many copies the library has of the book in total, and how many are available, borrowed and reserved. The counts are a cache: `book_copies` is the source of truth, and every count is **recomputed** from it (never adjusted by +1/−1), so a missed or repeated update repairs itself on the next one.

## Model (`models.py`)

**`Inventory`** (`managed = False`, table `inventory`): `library`, `book`, `total_copies`, `available_copies`, `borrowed_copies`, `reserved_copies`, `updated_at`.

- **One row per (library, book)**, enforced by the unique index `uq_inventory_library_book` from `sql/inventory_unique.sql`. Migration 0002 does NOT create it (Django skips migrations for `managed = False` tables). The batched recount needs it (`INSERT ... ON CONFLICT`).
- "Borrowed" counts copies with status `checked_out`.

## Keeping the counts right (`services.py`)

- After any change to copies, the view (after its transaction has committed) calls `sync_inventory_pairs()` for a few titles or `sync_inventory_batch()` for many. A failure is logged, never turned into a 500: the copies are already saved.
- `sync_inventory()` recounts one title. If it finds duplicate rows (possible only before the SQL file was run), it deletes the extras.
- `sync_inventory_batch()` recounts many titles with 3 queries per chunk (lock, grouped count, upsert). Without the unique index it falls back to one title at a time and logs a warning.
- **Nightly** (`tasks.py`, Celery beat `reconcile-inventory-nightly`): `reconcile_all_inventory()` recounts every title that has copies or an inventory row, 1,000 at a time. About 7 s for 60,000 titles / 500,000 copies. A failing chunk is logged and the job carries on; it returns `(recounted, failed)`. To run it by hand:
  `python manage.py shell -c "from apps.inventory.services import reconcile_all_inventory; print(reconcile_all_inventory())"`

## API

**`GET /api/inventory/`** — admins and librarians. Librarians see only their own library.

- Each row: the counts plus `book_title`, `book_authors`, `book_isbn_13`, `book_isbn_10`, `library_name`, `library_code`.
- `?search=` title, authors or ISBN contains the text (several words: each must match); `?book_id=<uuid>`; `?library_id=<uuid>` (admins only). A non-UUID id is a 400.
- Sorted by book title, then library name. Paged: 100 per page by default, `?page_size=` up to 100.
- Always 2 queries per page (3 with `?search=`: the matching books are looked up first, using the trigram indexes from `sql/books_search_indexes.sql`).
