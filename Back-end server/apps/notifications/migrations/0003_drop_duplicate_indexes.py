"""
Drops 4 of notification_log's 7 indexes, because they only repeat what
the 2 unique indexes already give (see sql/notification_log_indexes.sql
for the full reasoning and the measurements).

WHY SeparateDatabaseAndState:
the same 4 DROPs are also in sql/notification_log_indexes.sql, for anyone
who changes the database by hand with psql. Plain Django operations
(RemoveIndex, AlterField) would fail or guess if the indexes were already
gone. RunSQL with DROP INDEX IF EXISTS works either way: it is safe to run
this migration before OR after the SQL file. state_operations tells
Django's own record of the model the same thing, so `makemigrations`
doesn't try to add the indexes back.

Fast: notification_log is small and DROP INDEX only removes files. It does
take a short exclusive lock on the table, so avoid running it exactly
while a reminder job is writing (07:00, 09:00 and every 6 hours).
"""
from django.db import migrations, models


DROP_SQL = """
DROP INDEX IF EXISTS idx_notification_dedup_lookup;
DROP INDEX IF EXISTS idx_notif_reservation_dedup;
DROP INDEX IF EXISTS notification_log_borrow_transaction_id_c470b5f0;
DROP INDEX IF EXISTS notification_log_reservation_id_1dec17a1;
"""

# Going back re-creates them (same names and columns as before).
RECREATE_SQL = """
CREATE INDEX IF NOT EXISTS idx_notification_dedup_lookup
    ON notification_log (borrow_transaction_id, notification_type, sent_for_date);
CREATE INDEX IF NOT EXISTS idx_notif_reservation_dedup
    ON notification_log (reservation_id, notification_type, sent_for_date);
CREATE INDEX IF NOT EXISTS notification_log_borrow_transaction_id_c470b5f0
    ON notification_log (borrow_transaction_id);
CREATE INDEX IF NOT EXISTS notification_log_reservation_id_1dec17a1
    ON notification_log (reservation_id);
"""


class Migration(migrations.Migration):

    dependencies = [
        ('notifications', '0002_remove_notificationlog_uniq_notification_per_transaction_type_date_and_more'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL(DROP_SQL, reverse_sql=RECREATE_SQL)],
            state_operations=[
                migrations.RemoveIndex(model_name='notificationlog', name='idx_notification_dedup_lookup'),
                migrations.RemoveIndex(model_name='notificationlog', name='idx_notif_reservation_dedup'),
                migrations.AlterField(
                    model_name='notificationlog', name='borrow_transaction_id',
                    field=models.UUIDField(blank=True, null=True),
                ),
                migrations.AlterField(
                    model_name='notificationlog', name='reservation_id',
                    field=models.UUIDField(blank=True, null=True),
                ),
            ],
        ),
    ]
