"""
apps/notifications/views.py - intentionally empty.

This app has no REST API (and no urls.py): its emails are sent by Celery
tasks (tasks.py), started by other apps after a commit or by Celery Beat
on a schedule. See notifications_README.md.
"""
