"""
apps/notifications/admin.py

A READ-ONLY view of notification_log in Django's /admin/, so staff can
answer "did this member get the overdue reminder?" without psql.

WHY READ-ONLY: these rows are the reminder jobs' memory of what was
sent. Adding one by hand would stop a real reminder from going out;
deleting one would make the job send that reminder again. The nightly
cleanup (delete_old_notification_logs) is the only thing that removes
rows.
"""
from django.contrib import admin

from .models import EmailOutbox, NotificationLog


@admin.register(NotificationLog)
class NotificationLogAdmin(admin.ModelAdmin):
    list_display = ("notification_type", "borrow_transaction_id", "reservation_id", "sent_for_date", "sent_at")
    list_filter = ("notification_type", "sent_for_date")
    # Exact id search: paste a loan or reservation id to see its emails.
    search_fields = ("=borrow_transaction_id", "=reservation_id")
    date_hierarchy = "sent_at"
    ordering = ("-sent_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(EmailOutbox)
class EmailOutboxAdmin(admin.ModelAdmin):
    """
    READ-ONLY view of the email outbox: filter "Sent: no" to see emails
    still owed, with how often they failed and the last error. Rows are
    only changed by the outbox jobs (outbox.py); editing one by hand could
    send an email twice or never.
    """
    list_display = ("task_name", "created_at", "queued_at", "sent_at", "attempts", "short_error")
    list_filter = (("sent_at", admin.EmptyFieldListFilter), "task_name")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)

    @admin.display(description="Last error")
    def short_error(self, obj):
        return obj.last_error[:80]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
