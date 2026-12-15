# Users App

## Purpose

This is the project's `AUTH_USER_MODEL` (`users.User`) — every other app's `request.user` is an instance of the model defined here. It's a custom `User` (UUID primary key, `library` FK scoping each user to one library) built on `AbstractBaseUser` instead of Django's default user, since it maps onto an existing PostgreSQL `users` table (`email` as the login field, no username). Beyond the user record itself, this app owns the full auth lifecycle: JWT login/logout, password change/reset, and email-based account activation (new users are created `inactive` until they confirm their email).

## Key Models (`models.py`)

### `User`
- **Fields**: `user_id` (UUID PK, auto-generated), `library` (FK, `on_delete=CASCADE`, DB column `library_id`), `name`, `email` (unique; stored lower-cased, matched ignoring case), `password` (DB column `password_hash` — always go through `set_password()`/`check_password()`, never touch it directly), `role` (choices `admin`/`librarian`/`user`, default `user`), `status` (choices `active`/`inactive`/`suspended`, default `active`), `created_at` (auto), `last_login` (nullable; set on every successful login, through either login endpoint).
- **`Meta`**: `managed = False`, `db_table = "users"` — this table already existed before Django; migrations never alter it. (The two token models below, by contrast, *are* Django-managed — their tables get created via normal migrations.)
- **Derived properties** (no DB column): `is_active` (`status == "active"`), `is_admin` (`role == "admin"`), `is_staff` (`role in [admin, librarian]` — lets librarians into the Django admin), `is_superuser` (`role == "admin"`). `has_perm()`/`has_module_perms()` both just return `is_superuser`.
- **Manager**: `UserManager.create_user(email, password, name, role, status, library_id, ...)` and `create_superuser(...)` (forces `role="admin"`, `status="active"`) — the latter is what `manage.py createsuperuser` calls.

### `PasswordResetToken` / `EmailActivationToken`
- Same shape: FK to `User` (`CASCADE`), `token_hash` (unique — SHA-256 hex digest of a random UUID4; the raw token only ever exists in the emailed link, never stored), `expires_at`, `is_used`, `created_at`. Both expose `is_valid()` → `not is_used and expires_at > now()`.
- Only difference is the expiry window: password reset = **1 hour**, email activation = **24 hours** (tables `password_reset_tokens` / `email_activation_tokens`).
- Side effect worth knowing: requesting a new token of either kind first marks any existing *unused* token for that user as `is_used=True` — so at most one live token per purpose per user at any time.

### `UserRole` / `UserStatus`
Plain constant classes (not models) holding the valid `role` / `status` choices — used to avoid magic strings.

## API Endpoints

**JWT tokens** (`core/urls.py`, not this app — `permission_classes` default to `AllowAny`):
- `POST /api/v1/auth/token/` — SimpleJWT's `TokenObtainPairView` with our rate limits added (`ThrottledTokenObtainPairView` in `views.py`). Body `{email, password}` (`USERNAME_FIELD = "email"`). Authenticates via Django's standard `authenticate()`, which checks `user.is_active` — an inactive account is rejected. Returns `{access, refresh}` only (no user payload).
- `POST /api/v1/auth/token/refresh/` — `ThrottledTokenRefreshView` (also refuses refresh tokens issued before a password change). Body `{refresh}`. Returns a new `{access, refresh}` pair — `ROTATE_REFRESH_TOKENS` + `BLACKLIST_AFTER_ROTATION` are both on, so the old refresh token is blacklisted the moment it's used.
- Note: the frontend actually uses this app's own `/login/` below, not this endpoint directly — `/login/` wraps the same token issuance but also returns the serialized user. Both exist and both work; know that there are two paths to a token pair.

**This app** (`apps/users/urls.py`, mounted at `/api/v1/users/`):
- `POST login/` — `AllowAny`. Body `{email, password}`. Manually checks the user exists, the password matches, and `is_active`; returns `401` with the *same* generic "Invalid credentials" message for both "no such email" and "wrong password" (avoids leaking which), `403` if the account is inactive. On success: `{access, refresh, user}`, and `last_login` is updated.
- `POST logout/` — `IsAuthenticated`. Body `{refresh}`. Blacklists that refresh token.
- `GET me/` — `IsAuthenticated`. Returns the requester's own serialized profile.
- `POST activate/` — `AllowAny`. Body `{uid, token}`. Hashes the token, looks up the matching `EmailActivationToken`, checks `is_valid()`, then flips `status → active`. Calling it again on an already-active account returns a `200` "already activated" (idempotent) rather than an error.
- `POST password-reset/` — `AllowAny`. Body `{email}`. **Always** returns the same `200` generic message, whether the email exists, is inactive, or is invalid — deliberate anti-enumeration design. It only queues `send_password_reset_task`; the worker creates the `PasswordResetToken` and emails the link if the address belongs to an active account. `503` (for every address) if the queue is down.
- `POST password-reset/confirm/` — `AllowAny`. Body `{uid, token, new_password, confirm_password}`. `confirm_password` must equal `new_password` (serializer cross-field check); `new_password` runs through Django's `validate_password` (length/common-password/similarity rules). Marks the token used on success.
- `GET /` — admins and librarians. A librarian gets their own library's users; an admin gets every library's, or one library's with `?library_id=<uuid>` (400 if not a UUID). Optional `?name=` / `?email=` (tokenized, punctuation/order-insensitive match, combined with AND — see `core/search.py`). Sorted by name, then id. Paged, 50 per page (`?page=2`): the response is `{count, next, previous, results}`.
- `POST /` — **admins only**. Body `{name, email, password, role, library_id?}`. `role` must be `admin` or `librarian` (the old `user` role can no longer be given). `library_id` defaults to the admin's own library. `status` is not accepted: every new account starts `inactive` until its owner clicks the link in the activation email, which is sent right after saving. Duplicate emails are rejected.
- `GET /<user_id>/` — any logged-in account, but only for accounts it may see: an admin any account, a librarian their own library's, anyone else only themselves. Others give 404 (as if the id did not exist).
- `PATCH /<user_id>/` — an **admin** may change `name`, `role` (`admin`/`librarian`), `status` and `library_id` of any account. **Everyone else** may change only their **own** `name`: another account gives 403 (404 if they can't even see it), and any other field gives 403 listing the fields that were refused.
- `DELETE /<user_id>/` — **admins only**. Soft-deactivate (`status → inactive`, row kept). You cannot deactivate your own account. Existing tokens of a deactivated user stop working at once (JWT authentication checks `is_active` on every request).
- `POST /<user_id>/change-password/` — `IsSameUserOrAdmin` (same `user_id` **or** `role == admin` — note this one excludes librarian, unlike most other endpoints here). Body `{current_password, new_password}`. Verifies `current_password` against the stored hash, requires the new password differ from the current one, and runs `validate_password`.
- `POST /<user_id>/resend-activation/` — **admins only**. No body. `400` if the account is already active; otherwise invalidates old activation tokens and sends a fresh one.

## Login security (issues 4–7, 2026-12-15)

- **Rate limits** (`core/throttles.py`, numbers in `settings.py` `DEFAULT_THROTTLE_RATES`). Too many requests → `429` with a `Retry-After` header.
  - login and `/api/v1/auth/token/` (shared counters): 20/min per IP, 10/min per email address (any case).
  - `password-reset/`: 10/hour per IP, 3/hour per email address.
  - `activate/` and `password-reset/confirm/`: 20/min per IP. Token refresh: 60/min per IP.
  - Counters live in Django's cache: set `CACHE_URL` (Redis) in production, and `NUM_PROXIES` when behind a proxy.
- **Emails ignore upper/lower case.** New emails are stored lower-cased (`UserManager.clean_email`); login, token and password reset find the account with any case (`UserManager.get_by_natural_key`); creating `JANE@x.com` when `jane@x.com` exists is a 400. The database enforces it with `sql/users_email_unique.sql`.
- **Suspended accounts** can't be re-activated by an activation link (400), and no activation email is sent to them. Suspending, deactivating or setting an account inactive cancels its unused activation and reset links.
- **A password change or reset logs out every existing session** (`CHECK_REVOKE_TOKEN` in settings): old access tokens get 401 and old refresh tokens can't be refreshed. `change-password` returns a new `{access, refresh}` pair when you change your own password, so you stay logged in on that device.

## Emails and passwords (issues 8–11, 2026-12-15)

- **Emails go through Celery** (`tasks.py`): `send_user_activation_email_task` and `send_password_reset_task`. A failed send is retried 3 times, one minute apart, and logged. Account creation answers `"activation_email": "queued"` or `"not_sent"` (queue down: the account is still created; use resend later). Resend-activation answers 503 if the queue is down.
- **No account enumeration by timing.** Login hashes the typed password even for an unknown email, so both take ~160 ms. Password reset only queues a task, for every address (~0.2 ms either way); the worker finds the account, makes the link and sends the email, or does nothing for an unknown or non-active address. If the queue is down, reset answers 503 for every address.
- **Email HTML is escaped**: a name containing HTML shows as text (`emails.py`; same fix in `apps/members/emails.py`).
- **change-password**: your own password needs `current_password`; an admin setting someone else's password sends only `new_password`. "Must differ" is checked against the target user's current password.

## Notes

- **`emails.py`** builds and sends both emails with the **Resend** SDK (`resend.Emails.send`, keyed by `RESEND_API_KEY`/`RESEND_FROM_EMAIL`), HTML built inline as an f-string with every value `html.escape`d. It is called only from `tasks.py` on the Celery worker, and lets errors propagate so the task retries. (Settings also configures a Django/Anymail `EMAIL_BACKEND` for Resend, but this app bypasses it and talks to the Resend SDK directly.)
- **Auth header**: `Authorization: Bearer <access_token>` (`SIMPLE_JWT["AUTH_HEADER_TYPES"] = ("Bearer",)`). Access tokens last 24h, refresh tokens 7 days, with rotation + blacklisting on every refresh.
- **Permission classes** (`core/permissions.py`): `IsAdminUser`, `IsAdminOrLibrarian`, and `IsSameUserOrAdmin` (change-password). Which accounts a caller can see is decided by `visible_users_for()` in `views.py`; every single-account endpoint looks the account up inside it.
- `AUTH_USER_MODEL = "users.User"` in settings — this app's `User` model is the one Django/DRF auth machinery uses project-wide.
