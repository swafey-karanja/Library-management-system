# Django app efficiency/correctness playbook

Distilled from fixing `apps/book_copies` in the library management system
(multi-tenant: `Library` = tenant, `BookCopy`/`Inventory`/etc. belong to one
library; `Book` is shared catalog data). Apply the same checks to the next
app (`borrow_transactions`, `reservations`, `members`, `fines`, ...).

Always verify against a **real local Postgres** with the project's actual
enum columns (`book_status`, `book_condition`, etc.) — don't trust SQLite
or reasoning alone. Several of these bugs only reproduce on Postgres.

---

## 1. Postgres enum columns break `bulk_create` / `bulk_update`

Django's plain `CharField` reports its db type as `varchar`. Bulk
operations wrap values in a `CAST`, and Postgres rejects casting varchar
into a native enum column. Symptom: `column "x" is of type foo_enum but
expression is of type character varying`. Single `.save()` doesn't hit
this (bare literal, no cast) — only `bulk_create`/`bulk_update` do, and
Django 5.2+ also breaks `bulk_create` the same way (switched to `UNNEST`).

**Fix:** a small field subclass whose `db_type()` returns the enum name:

```python
class PostgresEnumField(models.CharField):
    def __init__(self, *args, enum_type, **kwargs):
        self.enum_type = enum_type
        super().__init__(*args, **kwargs)
    def db_type(self, connection):
        return self.enum_type if connection.vendor == "postgresql" else super().db_type(connection)
    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        kwargs["enum_type"] = self.enum_type
        return name, path, args, kwargs
```

Check every model for enum-backed columns (`status`, `condition`, etc.)
before assuming `bulk_create`/`bulk_update` will work on them.

---

## 2. Never `.save()`/`serializer.save()` in a loop over request rows

Replace with `bulk_create()` / `bulk_update()`. Check what the overridden
`save()` used to do (COUNTs, uniqueness checks) — that logic needs to move
out into a pure, DB-free helper function the view calls once per batch,
not once per row.

- `bulk_create`/`bulk_update` **skip** `Model.save()` and signals. Audit
  for listeners before converting a view; if none exist, document that.
- `auto_now_add` works fine with `bulk_create` (set at construction).
  Defaults that lived inside `save()` must be set explicitly in Python
  before the bulk call (e.g. `acquired_at = timezone.now()`).
- DRF `ModelSerializer` resolves FK fields and `UniqueValidator`s with one
  query *per row* unless avoided. For batch input, validate FK fields as
  plain `UUIDField`s (no DB hit) and resolve all referenced objects with
  one `filter(pk__in=...)` per entity type instead.

---

## 3. The lost-update bug in naive `bulk_update`

`bulk_update(objs, fields=[...])` writes **every** field in `fields` for
**every** row — not just what changed. The common workaround ("backfill
every untouched field with its current value first") is a race: if
another request changes one of those "untouched" fields between your read
and your `bulk_update()` call, your write silently reverts it.

**Fix:** group rows by *exactly which fields they changed*, and issue one
`bulk_update()` call per group, naming only that group's fields. A field
never in a call's `fields=` list can never be in that call's `UPDATE`
statement, so it can never be clobbered, concurrent change or not.

```python
def bulk_update_grouped_by_fields(model, rows, batch_size=None):
    """rows: iterable of (instance, field_names). Groups by field-name
    signature, calls bulk_update once per group."""
    groups = defaultdict(list)
    for instance, field_names in rows:
        key = tuple(sorted(set(field_names)))
        if key:
            groups[key].append(instance)
    for field_names, instances in groups.items():
        model.objects.bulk_update(instances, fields=list(field_names), batch_size=batch_size)
```

Apply this to every bulk-update-style endpoint and to the "update" half of
any import/upsert view. Only set attributes a row's request actually
touched — never read-then-reassign an untouched field.

Verify with `CaptureQueriesContext`: inspect the generated SQL text itself
and confirm an untouched field's column name never appears in the
`UPDATE` statement for rows that didn't change it.

---

## 4. Sequence-number generation (e.g. barcodes) must survive gaps and races

`COUNT(*) + 1` breaks the moment any row is deleted (a gap reproduces an
old number). Use `MAX(existing numbers) + 1` instead — idempotent under
gaps. Do the `COUNT`/`MAX` lookup **once per distinct group** (e.g. per
`(library, book)` pair), not once per row.

For the concurrency race (two requests reading the same "next number" at
once): lock the **tenant-owned row** (`Library`), never a shared catalog
row (`Book`) — locking shared rows blocks unrelated tenants and is a hard
rule violation in this project.

```python
with transaction.atomic():
    locked = {
        lib.pk: lib
        for lib in Library.objects.select_for_update(no_key=True)
                                   .filter(pk__in=sorted(library_pks))
                                   .order_by('pk')
    }
    ...
    Model.objects.bulk_create(new_rows)
```

- **Sort the pks before locking** (same fixed order everywhere a given
  table is locked) — prevents deadlocks between overlapping requests.
- **Use `select_for_update(no_key=True)`** (`FOR NO KEY UPDATE`), not
  plain `select_for_update()` (`FOR UPDATE`). Verified empirically: plain
  `FOR UPDATE` on a parent row blocks *any* unrelated `INSERT` into a
  child table referencing that row (Postgres takes an implicit key-share
  lock for every FK insert). `FOR NO KEY UPDATE` doesn't conflict with
  that implicit lock, so other same-library writes aren't stalled.
- Explicit user-supplied values (e.g. a custom barcode) must be honored,
  not silently overwritten by the auto-generator, and checked for
  collisions up front with one `filter(x__in=...)` query.
- Catch `IntegrityError` around the whole write as a backstop → clean
  409, not a 500. The transaction has already rolled back.

---

## 5. Streaming large read responses

For any export/download endpoint: don't build the whole response in
memory (`serializer.data` on a `many=True` queryset materializes
everything). Use `StreamingHttpResponse` + `.iterator(chunk_size=N)`,
serializing **one row at a time**. Requires Django ≥ 4.0 for
`select_related()` + `.iterator()` to actually avoid N+1 queries.

Also check: CSV formula-injection guard (prefix values starting with
`=+-@\t\r` with a quote), UTF-8 BOM for Excel, row/size caps.

**Gotcha:** if the view reads its own `?format=` query param, know that
`APIView.initial()` *also* reads a query param named by
`URL_FORMAT_OVERRIDE` (default: `"format"`) for its own content
negotiation, **before** `get()` runs, and raises `Http404` if the value
isn't a registered renderer format. If the view never returns a DRF
`Response` for the real export (only for its own error branches), this
negotiation is pure dead weight — override `perform_content_negotiation()`
to return a fixed renderer and skip it entirely, rather than renaming the
param and hoping nobody uses the old name.

---

## 6. Import/CSV upsert endpoints — five-phase structure

1. **Parse + validate every row in Python**, no DB access. Use a plain
   `Serializer` (not `ModelSerializer`) with FK fields as `UUIDField`, so
   validation never issues a per-row query. Cap file size and row count
   up front.
2. **One scoped lookup** for rows that already exist (by whatever the
   upsert key is), via `filter(key__in=all_keys)`.
3. **One lookup each** for every other referenced entity (`filter(pk__in=...)`).
4. **Classify in memory** into `to_create` / `to_update`, catching:
   invalid cell values, duplicate new keys within the same file,
   cross-tenant scoping violations (pattern C: creator's library must
   match the row), and a new row's key already used by another tenant.
   Record *which columns* each update row actually touched (see §3).
5. **One transaction**: lock involved tenant rows, one `bulk_create`,
   one grouped `bulk_update` (§3). A bad row should error out and be
   reported — never crash/roll back the whole batch.

---

## 7. Hardening update endpoints

- Any field baked into another field's derived value (e.g. a barcode
  encoding the owning library + book) must be **read-only** on the
  single-object update endpoint. Give that endpoint its own serializer
  subclass with extra `read_only_fields`, rather than loosening
  validation elsewhere.
- Check what happens when a once-`save()`-generated field (e.g. a
  barcode) is submitted as blank now that auto-generation moved out of
  `save()` — don't let a blank value silently persist.

---

## 8. Derived/aggregate tables (inventory-style counters)

If the app has a denormalized counter table (`Inventory`, totals, etc.)
that should track a source table:

- Recompute from scratch (`aggregate()` over the source rows) rather than
  incrementing/decrementing a delta — idempotent and self-healing even if
  a call is missed or runs twice.
- Call the sync explicitly after every write path that could move the
  derived numbers (create, status-changing update, bulk-update, import) —
  **only** when the relevant field (e.g. `status`) was actually among the
  columns that write touched. Use the §3 "touched fields" set to decide.
- Call it **after** the write's own `transaction.atomic()` block has
  exited/committed, not nested inside it — the sync has its own short
  transaction and shouldn't extend how long a tenant-row lock is held.
- Collapse a batch into the **distinct** set of affected keys before
  syncing (one call per `(tenant, entity)` pair, not one per row).
- If the sync takes its own `select_for_update()` on a different table,
  check Postgres lock-mode compatibility (§4) between that lock and any
  lock a concurrent write-view might be holding — verify with two real
  psycopg2 connections in both acquisition orders, don't just reason
  about it.

---

## Verification approach (do this for every app, not just read the diff)

1. Spin up local Postgres with the project's actual enum types and table
   DDL (close to `schema.sql`).
2. Stub `core/permissions.py` if needed and wire the app's models with
   real `Library`/`Book`-equivalent data.
3. Test each changed view with `CaptureQueriesContext` — assert query
   counts AND inspect the actual SQL text (not just row counts) for
   things like §3's "field never appears in this UPDATE."
4. Explicitly try to reproduce each bug being fixed before trusting the
   fix: delete-then-create (sequence gaps), concurrent status change
   racing a field-only update (lost updates), two lock orderings
   (deadlock check), explicit/duplicate/invalid input values.
5. Re-run every previous test file after each new change — regressions
   creep in fast when touching shared helpers like a bulk-write function.
