"""
core/settings.py — Central configuration for the entire Django project.

WHAT IS THIS FILE?
    Django reads this file at startup to configure everything: database
    connection, installed apps, middleware, authentication, static files, and
    more.Every setting here controls a specific behaviour of your backend.

DATA FLOW OVERVIEW:
    HTTP Request
        ↓
    Django WSGI/ASGI server (wsgi.py / asgi.py)
        ↓
    Middleware stack (security checks, auth token extraction, CORS headers.)
        ↓
    URL Router (core/urls.py) — matches the URL path to an app
        ↓
    App-level URL router (e.g. users/urls.py)
        ↓
    View / ViewSet (users/views.py) — your business logic
        ↓
    Serializer (users/serializers.py) — validates input / formats output
        ↓
    Model (users/models.py) — talks to PostgreSQL via Django ORM
        ↓
    HTTP Response (JSON)
"""

from pathlib import Path
from datetime import timedelta
import os

# import sys
from dotenv import load_dotenv
from celery.schedules import crontab

# ---------------------------------------------------------------------------
# BASE DIRECTORY
# ---------------------------------------------------------------------------
# Path(__file__) is the absolute path to this settings.py file.
# .resolve().parent.parent goes two levels up to the project root
# (the folder that contains manage.py).
# We use BASE_DIR to build absolute paths to other files/folders.
BASE_DIR = Path(__file__).resolve().parent.parent

# sys.path.insert(0, os.path.join(BASE_DIR, "apps"))
# ---------------------------------------------------------------------------
# ENVIRONMENT VARIABLES
# ---------------------------------------------------------------------------
# We use a .env file to store secrets (DB password, JWT secret, etc.)
# so they are NEVER hardcoded in source code.
# python-dotenv loads them into os.environ automatically.
# Create a file called '.env' in the same folder as manage.py.
load_dotenv(BASE_DIR / ".env")

# ---------------------------------------------------------------------------
# SECURITY
# ---------------------------------------------------------------------------
# SECRET_KEY is used by Django to sign cookies, sessions, and CSRF tokens.
# NEVER expose this in production. Pull it from the .env file.
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "change-me-in-production")

# DEBUG = True enables detailed error pages and other dev helpers.
# MUST be False in production.
DEBUG = os.environ.get("DEBUG", "True") == "True"

# ALLOWED_HOSTS lists the domain names/IPs Django will serve.
# In development, localhost and 127.0.0.1 are enough.
# In production, add your actual domain, e.g. ["api.mylibrary.com"].
ALLOWED_HOSTS = os.environ.get(
    "ALLOWED_HOSTS",
    "localhost,127.0.0.1",
).split(",")

# ---------------------------------------------------------------------------
# INSTALLED APPS
# ---------------------------------------------------------------------------
# Django is built around "apps" — self-contained modules that each handle
# one concern. You register every app here so Django knows about it.
INSTALLED_APPS = [
    # --- Django built-in apps ---
    "django.contrib.admin",  # The /admin UI
    "django.contrib.auth",  # Built-in auth framework (users, permissions)
    "django.contrib.contenttypes",  # Generic FK support used by admin & permissions
    "django.contrib.sessions",  # Session engine
    "django.contrib.messages",  # One-time flash messages
    "django.contrib.staticfiles",  # Static file serving
    "django_filters",
    # --- Third-party packages ---
    "rest_framework",  # Django REST Framework — turns Django into an API server
    "rest_framework_simplejwt",  # JWT authentication support
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",  # Handles Cross-Origin Resource Sharing for the frontend
    "anymail",
    # --- Our own apps (one per module) ---
    # ---------------------------------------------------------------------------
    # MODULES
    # ---------------------------------------------------------------------------
    # Each app lives in its own folder inside the project root.
    "apps.users",  # User management (this is the first module we build)
    "apps.libraries",  # Library management
    "apps.books",  # Books management
    "apps.members", #Members app
    "apps.book_copies", #Book copies app
    "apps.borrow_transactions", #Borrow Transactions app
    "apps.notifications", #notifications app
    "apps.reservations", #reservations app
    "apps.inventory" #inventory app
]

# ---------------------------------------------------------------------------
# MIDDLEWARE
# ---------------------------------------------------------------------------
# Middleware are functions that wrap every request/response.
# They run in ORDER (top → bottom on request, bottom → top on response).
MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",  # Must be FIRST — adds CORS headers
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# ---------------------------------------------------------------------------
# URL CONFIGURATION
# ---------------------------------------------------------------------------
# This tells Django where to find the root URL file.
# All URL routing starts in core/urls.py, which then delegates to each app.
ROOT_URLCONF = "core.urls"

# ---------------------------------------------------------------------------
# TEMPLATES
# ---------------------------------------------------------------------------
# We're building a pure API backend, so templates are only used by the
# Django admin panel. You can ignore this for API development.
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# ---------------------------------------------------------------------------
# WSGI APPLICATION
# ---------------------------------------------------------------------------
# The WSGI application is the interface between Django and a web server
# (like Gunicorn or uWSGI) in production.
WSGI_APPLICATION = "core.wsgi.application"

# ---------------------------------------------------------------------------
# DATABASE — PostgreSQL
# ---------------------------------------------------------------------------
# Django supports multiple databases. We use PostgreSQL via psycopg2.
# All connection details are pulled from .env for security.
#
# YOUR .env FILE SHOULD CONTAIN:
#   DB_NAME=library_db
#   DB_USER=postgres
#   DB_PASSWORD=yourpassword
#   DB_HOST=localhost
#   DB_PORT=5432
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",  # Use the PostgreSQL backend
        "NAME": os.environ.get("DB_NAME", "library_db"),
        "USER": os.environ.get("DB_USER", "postgres"),
        "PASSWORD": os.environ.get("DB_PASSWORD", "admin"),
        "HOST": os.environ.get("DB_HOST", "localhost"),
        "PORT": os.environ.get("DB_PORT", "5433"),
        "TEST": {
            "NAME": os.environ.get(
                "DB_NAME", "library_db"
            ),  # reuse the real DB instead of creating a fresh test DB
            "KEEPDB": True,
        },
    }
}

# ---------------------------------------------------------------------------
# PASSWORD VALIDATION
# ---------------------------------------------------------------------------
# Django enforces these password rules when creating/updating users.
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": (
            "django.contrib.auth.password_validation."
            "UserAttributeSimilarityValidator"
        )
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": ("django.contrib.auth.password_validation.CommonPasswordValidator")},
    {"NAME": ("django.contrib.auth.password_validation.NumericPasswordValidator")},
]

# ---------------------------------------------------------------------------
# INTERNATIONALISATION
# ---------------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"  # Store all datetimes in UTC; convert in the frontend

# The time zone the libraries work in (decided 2026-12-16: Nairobi).
# Used for what PEOPLE read and when scheduled jobs run, never for what is
# stored: member emails show dates/times in this zone ("11:36 AM EAT"),
# and Celery Beat's crontab hours below are read in it (07:00 = 7 AM in
# Nairobi). TIME_ZONE above stays UTC so the database and the REST API
# keep working in UTC exactly as before.
LIBRARY_TIME_ZONE = os.environ.get("LIBRARY_TIME_ZONE", "Africa/Nairobi")

# The currency member emails show amounts in (decided 2026-12-16: Kenyan
# shillings). Display only: fine amounts are stored as plain numbers.
LIBRARY_CURRENCY = os.environ.get("LIBRARY_CURRENCY", "KES")
USE_I18N = True
USE_TZ = True  # Makes Django timezone-aware — important for due dates & fines!

# ---------------------------------------------------------------------------
# STATIC FILES
# ---------------------------------------------------------------------------
STATIC_URL = "static/"

# ---------------------------------------------------------------------------
# DEFAULT AUTO FIELD
# ---------------------------------------------------------------------------
# Django auto-creates a primary key for models that don't define one.
# We use UUIDs everywhere (matching your PostgreSQL schema), so this is a
# fallback for Django's own internal models (admin, auth, etc.).
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# DJANGO REST FRAMEWORK (DRF)
# ---------------------------------------------------------------------------
# DRF is the toolkit that turns Django into a REST API server.
# These settings apply globally to every API view.
REST_FRAMEWORK = {
    # Default authentication: JWT tokens sent in the Authorization header.
    # Format: "Authorization: Bearer <access_token>"
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    # By default, only authenticated users can access API endpoints.
    # Individual views can override this (e.g. login doesn't require auth).
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    # Return clean JSON error responses instead of HTML error pages.
    "EXCEPTION_HANDLER": "rest_framework.views.exception_handler",
    # Rate limits for the endpoints anyone can call without logging in
    # (login, token, password reset, activation). Each name is a `scope`
    # in core/throttles.py, which explains why each limit exists.
    # Format: "<number>/<sec|min|hour|day>". Too many requests → 429.
    "DEFAULT_THROTTLE_RATES": {
        "login_ip": "20/min",
        "login_email": "10/min",
        "password_reset_ip": "10/hour",
        "password_reset_email": "3/hour",
        "email_link_ip": "20/min",
        "token_refresh_ip": "60/min",
    },
    # How many proxies (nginx, a load balancer...) sit in front of Django.
    # Leave NUM_PROXIES unset when clients connect to Django directly.
    # Behind a proxy, set it (usually 1): otherwise every request seems to
    # come from the proxy's own IP and ALL users share one per-IP limit.
    "NUM_PROXIES": int(os.environ["NUM_PROXIES"]) if os.environ.get("NUM_PROXIES") else None,
}

# ---------------------------------------------------------------------------
# CACHE — where the rate-limit counters above are kept
# ---------------------------------------------------------------------------
# With no CACHE_URL, Django uses a memory cache inside each server process.
# That's fine on a laptop, but in production with several worker
# processes each one counts separately (an attacker gets N times the
# limit) and a restart resets every counter. Point CACHE_URL at Redis
# (the same server Celery uses is fine, ideally another db number), e.g.
#   CACHE_URL=redis://localhost:6379/1
if os.environ.get("CACHE_URL"):
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.environ["CACHE_URL"],
        }
    }

# ---------------------------------------------------------------------------
# SIMPLE JWT — JSON Web Token Configuration
# ---------------------------------------------------------------------------
# JWT works like a signed passport:
#   1. User logs in → server issues ACCESS token (short-lived) + REFRESH token (longer-lived)
#   2. Frontend stores both tokens.
#   3. For every API call, frontend sends: "Authorization: Bearer <access_token>"
#   4. When the access token expires, frontend uses the refresh token to get a new one.
#   5. When the refresh token expires, the user must log in again.
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(hours=24),  # Access token valid for 1 hour
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),  # Refresh token valid for 7 days
    "ROTATE_REFRESH_TOKENS": True,  # Issue a new refresh token on every refresh call
    "BLACKLIST_AFTER_ROTATION": True,  # Invalidate the old refresh token after rotation
    "UPDATE_LAST_LOGIN": True,  # Update user's last_login field on each login
    "ALGORITHM": "HS256",  # Signing algorithm (HMAC-SHA256)
    "SIGNING_KEY": SECRET_KEY,  # Use our Django SECRET_KEY to sign tokens
    "AUTH_HEADER_TYPES": ("Bearer",),  # Expect "Authorization: Bearer <token>"
    "AUTH_HEADER_NAME": "HTTP_AUTHORIZATION",
    # What to include in the token payload.
    # We include user_id so every view can know who made the request.
    "USER_ID_FIELD": "user_id",
    "USER_ID_CLAIM": "user_id",
    # Log out every session when a password changes. Each token carries a
    # fingerprint of the password hash at the time it was issued (claim
    # "hash_password"); on every request it is compared with the CURRENT
    # hash, so after a password change (or reset) old tokens get 401.
    # Without this, a stolen token kept working for up to 24 hours (access)
    # or 7 days (refresh) even after the victim changed their password.
    # Note: switching this on also logs out everyone once, because tokens
    # issued before have no fingerprint at all.
    "CHECK_REVOKE_TOKEN": True,
}

# ---------------------------------------------------------------------------
# CORS — Cross-Origin Resource Sharing
# ---------------------------------------------------------------------------
# Your React/Next.js frontend runs on a different port (e.g. localhost:3000)
# than the Django API (localhost:8000). Browsers block these cross-origin
# requests by default. CORS headers tell the browser it's safe to proceed.
CORS_ALLOWED_ORIGINS = os.environ.get(
    "CORS_ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"
).split(",")

# Allow the frontend to send cookies and Authorization headers cross-origin.
CORS_ALLOW_CREDENTIALS = True

# ---------------------------------------------------------------------------
# CUSTOM AUTH USER MODEL
# ---------------------------------------------------------------------------
# We tell Django to use OUR User model (in apps.users) instead of its
# built-in one. This is required because our users table uses UUID primary
# keys and has a library_id foreign key — things Django's default model
# doesn't have.
AUTH_USER_MODEL = "users.User"

# ---------------------------------------------------------------------------
# RESEND EMAIL SERVICE
# ---------------------------------------------------------------------------
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
RESEND_FROM_EMAIL = os.environ.get("RESEND_FROM_EMAIL", "noreply@swafey.top")

# Base URL of the frontend app — used to build the reset link in emails.
FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000")

EMAIL_BACKEND = "anymail.backends.resend.EmailBackend"
ANYMAIL = { "RESEND_API_KEY": os.environ.get("RESEND_API_KEY"), }

# Beat reads every crontab() hour below in this zone. It used to be UTC,
# which put the "07:00" overdue run at 10 AM in Nairobi.
CELERY_TIMEZONE = LIBRARY_TIME_ZONE

# ---------------------------------------------------------------------------
# CELERY BROKER / RESULT BACKEND
# ---------------------------------------------------------------------------
#
# BROKER vs RESULT BACKEND, in one sentence each:
#   - broker_url:        where task MESSAGES go when something calls
#                         `my_task.delay(...)` — this is the queue itself.
#                         A worker process, running separately from your
#                         Django server, watches this queue and pops tasks
#                         off it to actually run them.
#   - result_backend:     where the RETURN VALUE / success-or-failure of a
#                         finished task gets stored, in case some other
#                         part of the app wants to check on it later. Our
#                         member email tasks don't return anything
#                         meaningful, but plenty of Celery setups (this
#                         one included) still configure it for tasks that do.
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0")
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", "redis://localhost:6379/0")

# JSON only, for both the task's arguments and its return value. This is
# a security best-practice (Celery's other options, like `pickle`, can
# execute arbitrary code when deserialized) and also why every task in
# this project takes plain strings/UUIDs/dicts as arguments rather than
# whole model instances — a Django model instance isn't JSON-serializable.
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"

CELERY_BEAT_SCHEDULE = {
    "send-due-soon-reminders": {
        "task": "apps.notifications.tasks.send_due_soon_reminders",
        # Every 6 hours, on the hour.
        "schedule": crontab(minute=0, hour="0,6,12,18"),
    },
    "send-overdue-reminders": {
        "task": "apps.notifications.tasks.send_overdue_reminders",
        # Once daily at 07:00. Change the hour to whatever suits —
        # e.g. early morning so members see it before their day starts.
        "schedule": crontab(minute=0, hour=7),
    },
    'expire-reservations-every-15-minutes': {
        'task': 'reservations.expire_reservations',  # matches name= above
        'schedule': crontab(minute='*/15'),
    },
    # Self-heal: hands available copies to members left 'waiting' when a
    # return's after-commit fulfilment failed (apps/reservations/tasks.py).
    # Minutes 5, 20, 35, 50: between the expire job's runs.
    'heal-stranded-reservations': {
        'task': 'reservations.heal_stranded_reservations',
        'schedule': crontab(minute='5,20,35,50'),
    },
    'send-reservation-reminders-daily': {
        'task': 'apps.notifications.tasks.send_reservation_reminders',
        'schedule': crontab(hour=9, minute=0),
    },
    # Safety net for the inventory counts. Checkouts, returns and
    # reservations sync inventory AFTER their commit and only log a
    # failure (so a committed action never becomes a 500). This nightly
    # job recomputes every row from book_copies and repairs anything a
    # failed sync, or a cascade delete in Postgres, left wrong. 03:00 so
    # it runs while the libraries are quiet.
    # Email outbox (apps/notifications/outbox.py): hands every member
    # email that is still unsent (Redis was down after the commit, a
    # worker crashed, Resend failed) to the queue again. Normally finds
    # nothing; costs one indexed query.
    'requeue-unsent-emails-every-minute': {
        'task': 'notifications.requeue_unsent_emails',
        'schedule': crontab(minute='*'),
    },
    # Deletes notification_log rows older than 90 days, so the table
    # stops growing forever, and old email_outbox rows (sent: 30 days,
    # given up: 90 days) (apps/notifications/tasks.py). 04:00, after the
    # inventory job and before the 07:00 overdue run.
    'delete-old-notification-logs-nightly': {
        'task': 'notifications.delete_old_notification_logs',  # matches name= in the task
        'schedule': crontab(hour=4, minute=0),
    },
    'reconcile-inventory-nightly': {
        'task': 'inventory.reconcile_all_inventory',  # matches name= in apps/inventory/tasks.py
        'schedule': crontab(hour=3, minute=0),
    },
}