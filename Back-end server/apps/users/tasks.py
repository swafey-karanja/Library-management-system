"""
apps/users/tasks.py

Celery tasks for the two staff-account emails: account activation and
password reset. Same pipeline as apps/members/tasks.py (read its module
docstring for how .delay(), the broker and the worker fit together).

WHY THESE MOVED OFF THE REQUEST
  1. Speed: the request no longer waits for Resend's API.
  2. Retries: a failed send is retried by the worker (3 more tries, one
     minute apart), and logged with logger.exception instead of print().
  3. Privacy (password reset): see send_password_reset_task below.

Tasks take only plain strings (ids, URLs, an email address), never model
instances: the broker only carries JSON, and the worker re-reads the
current row when it runs.
"""

import hashlib
import logging
import uuid
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from .models import PasswordResetToken, User

logger = logging.getLogger(__name__)

# How long a password-reset link stays valid.
RESET_LINK_LIFETIME = timedelta(hours=1)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_user_activation_email_task(self, user_id, activation_url):
    """
    Queued by _send_activation() in views.py after the activation token is
    saved. The link (with its token) is built by the view; this task only
    sends it.
    """
    from .emails import send_activation_email

    user = User.objects.filter(pk=user_id).first()
    if user is None:
        logger.warning("send_user_activation_email_task: user %s no longer exists", user_id)
        return

    try:
        send_activation_email(
            user_name=user.name, to_email=user.email, activation_url=activation_url
        )
    except Exception as exc:
        logger.exception("send_user_activation_email_task failed for user %s", user_id)
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_password_reset_task(self, email):
    """
    Does ALL the work of a "forgot password" request: find the account,
    create the reset token, send the email.

    WHY THE LOOKUP HAPPENS HERE AND NOT IN THE VIEW
    The view must answer exactly the same way, and in the same TIME,
    whether or not the email has an account; otherwise someone can find
    out which addresses are registered (account enumeration). Before,
    the view itself sent the email only for real accounts, so a request
    for a registered address took a few hundred ms longer, and timing it
    gave the answer away. Now the view does the same thing for every
    address (put this task on the queue) and the difference happens on
    the worker, where the caller can't time it.

    If the account doesn't exist or isn't active, nothing is sent.
    """
    from .emails import send_password_reset_email

    try:
        user = User.objects.get_by_natural_key(email)
    except User.DoesNotExist:
        return
    if not user.is_active:
        return

    # A retry after a failed send creates a new token (and cancels the
    # previous one), so only the link in the email that finally arrives
    # works.
    raw_token = str(uuid.uuid4())
    PasswordResetToken.objects.filter(user=user, is_used=False).update(is_used=True)
    PasswordResetToken.objects.create(
        user=user,
        # Only the hash is stored; the raw token exists only in the email.
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        expires_at=timezone.now() + RESET_LINK_LIFETIME,
    )

    frontend_url = settings.FRONTEND_URL.rstrip("/")
    reset_url = f"{frontend_url}/reset-password?uid={user.user_id}&token={raw_token}"

    try:
        send_password_reset_email(
            user_name=user.name, to_email=user.email, reset_url=reset_url
        )
    except Exception as exc:
        logger.exception("send_password_reset_task failed for user %s", user.user_id)
        raise self.retry(exc=exc)
