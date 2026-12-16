"""
apps/inventory/tasks.py

The scheduled safety net for the `inventory` table. See the module
docstring of apps/inventory/services.py for the full picture.

WHY A NIGHTLY JOB IS NEEDED
---------------------------
Every checkout, return and reservation change syncs the inventory row
for its title, but it does so AFTER its own commit, and a failure there
is only logged (a committed loan must never turn into a 500). On top of
that, deleting a Book or Library cascades onto book_copies inside
Postgres, where no Python code runs at all. In both cases the counts can
be left wrong. This job recomputes every row from book_copies, so any
such drift lasts at most until the next run.

Scheduled in CELERY_BEAT_SCHEDULE (core/settings.py) under
'reconcile-inventory-nightly'. Celery finds this module through
app.autodiscover_tasks() in core/celery.py, which imports `tasks.py`
from every installed app.
"""
import logging

from celery import shared_task

from .services import reconcile_all_inventory

logger = logging.getLogger(__name__)


# An explicit name= keeps the beat schedule's 'task' string stable even
# if this module is moved or renamed later (same convention as
# 'reservations.expire_reservations').
@shared_task(name='inventory.reconcile_all_inventory')
def reconcile_inventory():
    """Recomputes every inventory row. Returns a short summary string."""
    reconciled, failed = reconcile_all_inventory()
    if failed:
        # Each failure was already logged with its details; this line makes
        # the night's result easy to spot in the worker log.
        logger.error('reconcile_all_inventory: %s pair(s) reconciled, %s FAILED', reconciled, failed)
    else:
        logger.info('reconcile_all_inventory: %s (library, book) pair(s) reconciled', reconciled)
    return f'Reconciled {reconciled} inventory row(s), {failed} failed.'
