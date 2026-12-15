"""
core/urls.py — Root URL Configuration (the "main router").

WHAT IS THIS FILE?
    Every HTTP request that reaches Django first lands here.
    Django reads the `urlpatterns` list from top to bottom and tries to
    match the request path against each pattern.
    When a match is found, Django forwards the request to the corresponding
    view or sub-router (include).

HOW URL ROUTING WORKS (data flow):
    Request: POST /api/v1/users/login/
        ↓
    core/urls.py   → matches 'api/v1/users/' → hands off to apps.users.urls
        ↓
    apps/users/urls.py → matches 'login/' → calls LoginView
        ↓
    LoginView.post() → validates credentials → returns JWT tokens

VERSIONING STRATEGY:
    We prefix every API route with /api/v1/ so that in future, if we
    introduce breaking changes, we can add /api/v2/ without removing v1.
    Clients on v1 keep working while we migrate them gradually.
"""

from django.contrib import admin
from django.urls import path, include

from core.throttles import throttled_admin_login
# SimpleJWT's views with our rate limits (and, for refresh, the
# password-change check) added: see the end of apps/users/views.py.
from apps.users.views import (
    ThrottledTokenObtainPairView as TokenObtainPairView,
    ThrottledTokenRefreshView as TokenRefreshView,
)

urlpatterns = [
    # Admin dashboard
    # The admin login page with our login rate limits (core/throttles.py).
    # It must come BEFORE "admin/" so Django finds it first.
    path("admin/login/", throttled_admin_login, name="admin-login-throttled"),
    path("admin/", admin.site.urls),
    # Auth Tokens
    path("api/v1/auth/token/", TokenObtainPairView.as_view(), name="token_obtain_pair"),
    path(
        "api/v1/auth/token/refresh/", TokenRefreshView.as_view(), name="token_refresh"
    ),
    # Users
    path("api/v1/users/", include("apps.users.urls")),
    # Libraries
    path("api/libraries/", include("apps.libraries.urls")),
    # Libraries
    path("api/books/", include("apps.books.urls")),
    # Members
    path("api/members/", include("apps.members.urls")),
    # Members
    path("api/book-copies/", include("apps.book_copies.urls")),
    # Borrow Transactions
    path("api/borrow-transactions/", include("apps.borrow_transactions.urls")),
    # Reservations
    path("api/reservations/", include("apps.reservations.urls")),
    # Inventory
    path("api/inventory/", include("apps.inventory.urls"))
]
