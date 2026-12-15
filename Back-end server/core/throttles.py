"""
Rate limits ("throttles") for the endpoints anyone can call without logging in.

WHY
---
Login, password reset and account activation are open to the whole
internet (AllowAny). Without a limit, a script can:
  - try thousands of passwords per minute against one account
    (brute force), or one common password against many accounts;
  - make us send hundreds of password-reset emails to one inbox, which
    annoys the owner and can get our sending domain marked as spam
    (and each email costs money with the email provider).

HOW DRF THROTTLING WORKS
------------------------
A throttle class is listed on a view (`throttle_classes = [...]`). Before
the view's code runs, DRF asks each throttle "may this request go
through?". The throttle builds a KEY for the request (for example
"throttle_login_ip_203.0.113.7"), keeps a list of recent request times
under that key in Django's cache, and refuses once there are more than
the allowed number in the time window. A refused request gets
"429 Too Many Requests" with a Retry-After header, and the view never runs.

The allowed numbers live in settings.py, REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"],
one entry per `scope` name below, e.g. "login_ip": "20/min".

TWO KINDS OF KEY, and why both
------------------------------
  * per IP address    stops one machine hammering us, whatever emails it tries.
  * per email address stops many machines (a botnet) working on ONE account:
                      each machine stays under the per-IP limit, but they all
                      share the same email key.

IMPORTANT for production (see the note in settings.py):
  * The counters live in Django's cache. With no CACHES setting, that is a
    memory cache INSIDE each server process: with 4 worker processes an
    attacker effectively gets 4x the limit, and a restart forgets every
    counter. Set CACHE_URL to a Redis address so all processes share one
    counter.
  * Behind a proxy or load balancer (nginx, a cloud load balancer), every
    request seems to come from the proxy's IP, so all users would share
    ONE per-IP counter. Set REST_FRAMEWORK["NUM_PROXIES"] to the number of
    proxies in front of Django, so DRF reads the real client IP from the
    X-Forwarded-For header.
"""
import hashlib

from rest_framework.throttling import SimpleRateThrottle


class _IPThrottle(SimpleRateThrottle):
    """Counts requests per client IP address. Subclasses only set `scope`."""

    def get_cache_key(self, request, view):
        # get_ident() is DRF's "client IP" (honours NUM_PROXIES).
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


def _submitted_email(request):
    """
    The email address typed into a login form:
      - an API request (DRF): the "email" field of the JSON body;
      - the Django admin login page (a plain HTML form): its field is
        called "username", but our accounts log in with their email.
    """
    data = getattr(request, "data", None)
    if hasattr(data, "get"):
        return data.get("email")
    return request.POST.get("username")


class _EmailThrottle(SimpleRateThrottle):
    """
    Counts requests per email address typed into the form.

    The email is lower-cased and trimmed first, so "Jane@X.com" and
    " jane@x.com" share one counter (otherwise changing the case would
    be an easy way round the limit). It is hashed before being used as a
    cache key: cache keys have length/character limits, and this way the
    cache never holds the raw address.

    Returning None means "don't count this request" — used when there's no
    usable email in the body; the view itself then answers 400, and the
    per-IP throttle still counts it.
    """

    def get_cache_key(self, request, view):
        email = _submitted_email(request)
        if not isinstance(email, str) or not email.strip():
            return None
        digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()
        return self.cache_format % {"scope": self.scope, "ident": digest}


# --- login (POST /api/v1/users/login/ and POST /api/v1/auth/token/) -------
class LoginIPThrottle(_IPThrottle):
    scope = "login_ip"


class LoginEmailThrottle(_EmailThrottle):
    scope = "login_email"


# --- "forgot password" (POST /api/v1/users/password-reset/) ---------------
class PasswordResetIPThrottle(_IPThrottle):
    scope = "password_reset_ip"


class PasswordResetEmailThrottle(_EmailThrottle):
    scope = "password_reset_email"


# --- links from emails: reset confirm + activation -------------------------
# These need a random token from the email, which can't be guessed, so the
# limit is only there to stop a script flooding the endpoints.
class EmailLinkIPThrottle(_IPThrottle):
    scope = "email_link_ip"


# --- token refresh (POST /api/v1/auth/token/refresh/) ----------------------
class TokenRefreshIPThrottle(_IPThrottle):
    scope = "token_refresh_ip"



# --- the Django admin login page (/admin/login/) ---------------------------
def throttled_admin_login(request, extra_context=None):
    """
    Django's own admin login page, with the SAME limits and the SAME
    counters as the API login (scopes login_ip and login_email).

    Why: /admin/login/ is a second way to check a password, and it is
    Django's own view, so the throttles on our API views don't apply to it.
    Without this, someone stopped by the API limits could simply carry on
    guessing an admin's password there. Because the counters are shared,
    10 tries on the API plus 10 on /admin/ is 20 tries for that email,
    not 10 each.

    core/urls.py routes admin/login/ here, ahead of admin.site.urls. Only
    POST (a login attempt) is counted; showing the form is free.
    """
    # Imported here, not at the top: the API views import this module,
    # and they don't need the admin site loaded.
    from django.contrib import admin
    from django.http import HttpResponse

    if request.method == "POST":
        for throttle in (LoginIPThrottle(), LoginEmailThrottle()):
            if not throttle.allow_request(request, None):
                wait = throttle.wait()
                response = HttpResponse(
                    "Too many login attempts. Please wait and try again.",
                    status=429,
                    content_type="text/plain",
                )
                if wait is not None:
                    response["Retry-After"] = str(int(wait) + 1)
                return response
    return admin.site.login(request, extra_context)
