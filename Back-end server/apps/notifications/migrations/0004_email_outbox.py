"""
Creates email_outbox (see EmailOutbox in models.py and outbox.py).

WHY SeparateDatabaseAndState: the same SQL is in sql/email_outbox.sql for
anyone who changes the database by hand. CREATE TABLE IF NOT EXISTS makes
this migration safe to run before OR after that file; state_operations
tells Django's own record of the models the same thing.
"""
import uuid

import django.utils.timezone
from django.db import migrations, models


CREATE_SQL = """
CREATE TABLE IF NOT EXISTS email_outbox (
    id          uuid PRIMARY KEY,
    task_name   varchar(60)  NOT NULL,
    args        jsonb        NOT NULL,
    created_at  timestamptz  NOT NULL,
    queued_at   timestamptz  NULL,
    sent_at     timestamptz  NULL,
    attempts    integer      NOT NULL DEFAULT 0,
    last_error  text         NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_email_outbox_unsent
    ON email_outbox (created_at) WHERE sent_at IS NULL;
"""

DROP_SQL = "DROP TABLE IF EXISTS email_outbox;"


class Migration(migrations.Migration):

    dependencies = [
        ('notifications', '0003_drop_duplicate_indexes'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL(CREATE_SQL, reverse_sql=DROP_SQL)],
            state_operations=[
                migrations.CreateModel(
                    name='EmailOutbox',
                    fields=[
                        ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                        ('task_name', models.CharField(max_length=60)),
                        ('args', models.JSONField(default=list)),
                        ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                        ('queued_at', models.DateTimeField(blank=True, null=True)),
                        ('sent_at', models.DateTimeField(blank=True, null=True)),
                        ('attempts', models.IntegerField(default=0)),
                        ('last_error', models.TextField(blank=True, default='')),
                    ],
                    options={
                        'verbose_name': 'Email Outbox Entry',
                        'verbose_name_plural': 'Email Outbox',
                        'db_table': 'email_outbox',
                        'indexes': [models.Index(condition=models.Q(('sent_at__isnull', True)), fields=['created_at'], name='idx_email_outbox_unsent')],
                    },
                ),
            ],
        ),
    ]
