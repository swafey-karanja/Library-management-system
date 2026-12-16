# Notifications App

## Purpose
Handles all member email notifications for the library system: checkout confirmations, return confirmations, loan-update notices (when a librarian edits a transaction), plus scheduled "due soon" and "overdue" reminders. It also sends the reservation emails (placed, cancelled, ready for collection, expired) and a daily "your reserved book is waiting" reminder. Unlike most other apps in this project, **it has no `urls.py`** — it's not exposed as a REST API. It's invoked internally by other apps (`borrow_transactions`, `reservations`) and by Celery Beat on a schedule.

## Key Models
- **`NotificationLog`** — dedup/bookkeeping table only (not user-facing, no views/serializers). Fields:
  - `id` — UUID primary key.
  - `borrow_transaction_id` — plain `UUIDField` (indexed, **not** a FK) pointing at a `BorrowTransaction`. Kept as a raw UUID rather than a relation so this app doesn't need to import `borrow_transactions` models at load time.
  - `reservation_id` — plain `UUIDField` pointing at a `Reservation`, for reservation reminders. A row has either this or `borrow_transaction_id`, never both.
  - `notification_type` — `"due_soon"`, `"overdue"` or `"reservation_reminder"` (choices).
  - `sent_for_date` — meaning differs by type: for `due_soon` it's the transaction's fixed `due_date` (so a loan gets reminded once, ever); for `overdue` it's the date the loan reached its reminder step (due date + 1, 3, 7, 14, ... days), so each step is emailed once. (Rows written before 2026-12-16 hold the day they were sent; the old version sent daily, so these cover every step date and switching over sends no extra email.)
  - `sent_at` — `auto_now_add` timestamp.
  - Two partial `UniqueConstraint`s, `(borrow_transaction_id, notification_type, sent_for_date)` and `(reservation_id, notification_type, sent_for_date)`, enforce the dedup at the DB level. They are also the only lookup indexes: migration 0003 (and `sql/notification_log_indexes.sql`) dropped 4 indexes that repeated them.
  - Rows older than 90 days are deleted nightly by `delete_old_notification_logs` (04:00). Read-only in /admin/.
  - No custom methods beyond `__str__`.

- **`EmailOutbox`** (`email_outbox`, migration 0004 / `sql/email_outbox.sql`) — one row per member email that must go out (checkout, return, loan update, the four reservation emails): `task_name`, JSON `args`, `created_at`, `queued_at`, `sent_at`, `attempts`, `last_error`. Read-only in /admin/ ("Email Outbox": filter on Sent to see what is still owed).

## Email outbox (`outbox.py`) — emails survive a Redis outage
1. `borrow_transactions/notifications.py` and `reservations/notifications.py` call `queue_email(task_name, *args)` **inside** the view's transaction: the email row commits together with the loan/reservation (or rolls back with it).
2. After the commit, `hand_to_queue()` puts `deliver_outbox_email(row id)` on Celery and sets `queued_at`. If Redis is down this is logged (robust on_commit) and the row stays unsent — nothing is lost.
3. `deliver_outbox_email` locks the row (`FOR UPDATE SKIP LOCKED`), stops if it is already sent, runs the email task's body in the worker, and sets `sent_at`. A failure adds 1 to `attempts` and keeps `last_error`.
4. `requeue_unsent_emails` (every minute) re-queues unsent rows: never queued → 2 min after creation; queued but lost → 2 min after queuing; failed N times → 5 × N minutes after; gives up after 10 failures (ERROR in the log, row kept for /admin/). If Redis is still down it stops and waits for the next minute.
5. The nightly cleanup deletes sent rows after 30 days and given-up rows after 90.
- Only the 7 names in `OUTBOX_TASKS` can be stored or run. The one remaining duplicate case: Resend accepted the email but the worker died before `sent_at` was committed.
- Cost: one ~1 ms insert per email; the every-minute check is one query on a partial index (0.05 ms with 1,000,000 sent rows in the table).

## Background Tasks (Celery — `tasks.py`)
All tasks take only IDs/primitive values (never model instances) since Celery serializes args to JSON — each task re-fetches what it needs from the DB when it runs.

- **`send_checkout_email(transaction_ids)`** — `bind=True, max_retries=3, default_retry_delay=60`. Triggered by `borrow_transactions` (checkout views) via `transaction.on_commit(...).delay(...)`. Takes one or more transaction ids assumed to belong to the same member, fetches them, skips silently if the member has no email on file, renders `checkout.txt`/`.html`, and sends. Raises `self.retry()` on failure.
- **`send_return_email(transaction_ids)`** — same shape/retry behavior as checkout; renders `return.txt`/`.html` and includes each book's `fine_amount` plus a summed `total_fines`.
- **`send_update_email(transaction_id, changes)`** — one call per transaction (not batched, since a bulk update can touch different members at once). `changes` is a dict of `{field: {"old": ..., "new": ...}}` built by `borrow_transactions/notifications.py` for whichever of `due_date`, `returned_at`, `status`, `fine_amount` actually changed; values are pre-stringified/formatted there so they survive the JSON round-trip to the broker. Renders `transaction_update.txt`/`.html`; no-ops if `changes` is empty.
- **`send_due_soon_reminders()`** — no args, scheduled via `CELERY_BEAT_SCHEDULE` every 6h (`crontab(minute=0, hour="0,6,12,18")`). Finds unreturned loans with status `active` or `overdue` (not `lost`) whose `due_date` falls in a rolling window centered ~24h out (`DUE_SOON_LEAD_HOURS=24`, window widened by `DUE_SOON_SCAN_INTERVAL_HOURS=6` on each side so a missed run is still caught by the next one), filters out ones already logged in `NotificationLog`, groups the rest by member (one email per member listing all their soon-due books), sends, then `bulk_create`s `NotificationLog` rows (`ignore_conflicts=True`). If a send fails, that transaction is deliberately **not** logged, so the next scan naturally retries it — no separate retry mechanism.
- **`send_overdue_reminders()`** — no args, scheduled daily at 07:00 (`crontab(minute=0, hour=7)`). First calls `refresh_overdue_fines()` (apps/borrow_transactions/fines.py: one guarded UPDATE per chunk, per library rate). Then reads the unreturned, overdue loans whose status is `active` or `overdue` (**lost loans never get an email**), and keeps only loans that have reached a reminder step that hasn't been emailed yet: **day 1, day 3, day 7, then every 7 days** (14, 21, ...), counted in whole days late like the fine (`overdue_reminder_step()`). A missed run is caught up by the next one, once; several missed steps send one email, not a burst. Groups by member, sends one email per member (with `days_overdue`/`fine_amount` per book and a `total_fines`), and logs each loan's step.

- **`send_reservation_created_email` / `_cancelled_` / `_ready_` / `_expired_(reservation_id)`** — one email each, queued by `apps/reservations/notifications.py` after commit; retried 3 times like the loan emails.
- **`send_reservation_reminders()`** — daily at 09:00. Reminds members whose reserved copy is waiting to be collected, at most once a day, and **not on the day the copy became ready** (they got the "ready" email that day).
- **`delete_old_notification_logs()`** — daily at 04:00. Deletes log rows older than `LOG_RETENTION_DAYS` (90) in chunks of 10,000.

## Notable quirks / validation
- **One run at a time.** The three scheduled jobs wrap their work in `single_run(job)`, a Postgres advisory lock (`pg_try_advisory_lock`). A second copy started while one is running logs a warning and skips, instead of emailing everyone a second time. A crashed worker's lock is released when its connection closes. Needs a session-level DB connection (not PgBouncer in transaction mode).
- **Member batches.** The loan reminder jobs first read only (id, member, due date) for every matching loan, then load the full rows for `MEMBER_BATCH_SIZE` (500) members at a time; a member's loans are never split, so it is still one email per member. 30,000 overdue loans: about 54 MB peak instead of 143 MB.
- **Time zone.** Stored times are UTC. Emails show them in `settings.LIBRARY_TIME_ZONE` (Africa/Nairobi), with the zone name ("11:36 AM EAT"): `_send_email` renders inside `timezone.override()`, and `borrow_transactions/notifications.py` converts the update-email values the same way. Celery Beat's crontab hours are in that zone too (`CELERY_TIMEZONE`).
- **Plain-text templates** are wrapped in `{% autoescape off %}`, because Django escapes every template as HTML by default ("Pride & Prejudice" came out as "Pride &amp; Prejudice"). The `.html` templates are still escaped.
- `_send_email()` is the shared helper: renders `templates/notifications/{base}.txt` and `{base}.html` and sends via `EmailMultiAlternatives` (HTML body attached as the alternative, plain text as the fallback for clients/spam filters that prefer it) — every task goes through this, so template pairs must stay in sync.
- Dedup is intentionally different in shape for the two reminder types (fixed due date vs. "today") — see `NotificationLog.sent_for_date` above; don't assume it always means "today".
- Templates live in `templates/notifications/`, one `.html`/`.txt` pair each: `checkout`, `return`, `transaction_update`, `due_soon`, `overdue`, `reservation_created`, `reservation_cancelled`, `reservation_ready`, `reservation_expired`, `reservation_reminder`.
- **Library and currency.** `_send_email(..., library=...)` puts the member's library name in the From header (`"Westlands Library" <noreply@...>`, the address itself stays `RESEND_FROM_EMAIL`, the only verified domain) and in every template's sign-off, and gives every template `{{ currency }}` (`settings.LIBRARY_CURRENCY`, KES). Amounts are written `KES 1,250.00`.
- **Log rows in groups.** `_SentLog` writes log rows 200 at a time (and whatever is left when a job ends or fails) instead of one INSERT per member.
- Delivery goes through **`django-anymail`** configured for **Resend** (`RESEND_API_KEY`, `RESEND_FROM_EMAIL` in settings) — `_send_email` itself is backend-agnostic, it's the anymail config that routes it to Resend.

## Dependencies on other apps
- **`borrow_transactions`** is the sole integrator. Its views never call Celery/tasks directly — they go through `apps/borrow_transactions/notifications.py`, which wraps each call in `transaction.on_commit(lambda: send_x_email.delay(...))` so the email only fires after the DB transaction actually commits, and centralizes which fields are "email-worthy" (`NOTIFIABLE_FIELDS`) for update notices.
- **`reservations`** queues the four reservation emails through `apps/reservations/notifications.py` (same `on_commit` pattern). Its own `expire_reservations` task (every 15 min) changes statuses and queues the "expired" email that way.
