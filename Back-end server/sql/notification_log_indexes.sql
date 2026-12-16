-- notification_log_indexes.sql
--
-- WHAT: drops 4 of notification_log's 7 indexes.
--
-- You do NOT need to run this if you run
--     python manage.py migrate notifications
-- (migration 0003 runs these exact statements). It is here so every
-- database change in this project is also written down in sql/, and for
-- anyone who changes the database by hand. Safe to run more than once, and
-- safe to run before or after the migration (IF EXISTS).
--
-- WHY THESE 4 ARE NOT NEEDED
-- The two UNIQUE indexes (uniq_notification_per_transaction_type_date and
-- uniq_notification_per_reservation_type_date) already sort the rows by
-- (loan or reservation id, type, date). Every lookup the reminder jobs make
-- names the id, so Postgres uses those unique indexes. The 4 dropped here
-- repeat them:
--   idx_notification_dedup_lookup      = the same 3 columns as the unique one
--   idx_notif_reservation_dedup        = the same 3 columns as the unique one
--   ..._borrow_transaction_id_c470b5f0 = just the first column of the above
--   ..._reservation_id_1dec17a1        = just the first column of the above
-- Each one is still updated on every insert, and takes disk space.
-- Measured on 320,000 rows: the table plus its indexes went from 115 MB to
-- 68 MB, and the reservation lookup still uses the unique index (1.2 ms).
--
-- HOW TO RUN (from the "Back-end server" folder):
--   docker exec -i CONTAINER psql -U postgres -d library_db -v ON_ERROR_STOP=1 < sql/notification_log_indexes.sql

DROP INDEX IF EXISTS idx_notification_dedup_lookup;
DROP INDEX IF EXISTS idx_notif_reservation_dedup;
DROP INDEX IF EXISTS notification_log_borrow_transaction_id_c470b5f0;
DROP INDEX IF EXISTS notification_log_reservation_id_1dec17a1;
