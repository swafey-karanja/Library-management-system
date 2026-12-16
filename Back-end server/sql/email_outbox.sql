-- email_outbox.sql
--
-- WHAT: creates the email_outbox table (apps/notifications/models.py,
-- EmailOutbox): one row per member email that must go out, saved in the
-- same transaction as the change it is about, so an email can no longer be
-- lost when Redis is down. See apps/notifications/outbox.py.
--
-- You do NOT need to run this if you run
--     python manage.py migrate notifications
-- (migration 0004 runs these exact statements). It is here so every database
-- change in this project is also written down in sql/. Safe to run more than
-- once, and before or after the migration (IF NOT EXISTS).
--
-- HOW TO RUN (from the "Back-end server" folder):
--   docker exec -i CONTAINER psql -U postgres -d library_db -v ON_ERROR_STOP=1 < sql/email_outbox.sql

CREATE TABLE IF NOT EXISTS email_outbox (
    id          uuid PRIMARY KEY,
    task_name   varchar(60)  NOT NULL,   -- email task name in apps/notifications/tasks.py
    args        jsonb        NOT NULL,   -- the arguments it is called with
    created_at  timestamptz  NOT NULL,
    queued_at   timestamptz  NULL,       -- last hand-over to the queue (NULL = never)
    sent_at     timestamptz  NULL,       -- NULL = still owed
    attempts    integer      NOT NULL DEFAULT 0,
    last_error  text         NOT NULL DEFAULT ''
);

-- Only UNSENT rows are ever searched (every minute); this partial index holds
-- just those, so the search stays instant however many sent rows pile up.
CREATE INDEX IF NOT EXISTS idx_email_outbox_unsent
    ON email_outbox (created_at) WHERE sent_at IS NULL;
