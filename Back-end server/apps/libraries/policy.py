"""
apps/libraries/policy.py — each library's lending rules.

A library can set its own rules in its `enabled_modules` JSON column,
next to the module switches that are already there:

    {
      "members": true,
      "max_active_loans": 8,      <- loans a member may have out at once
      "loan_period_days": 21,     <- default loan length, in whole days
      "fine_per_day": "0.75"      <- fine per whole day late
    }

Any key that is missing (or holds a value that makes no sense) falls back
to the system default below, so a library that sets nothing behaves
exactly as before: 5 loans, 14 days, 0.50 a day.

WHY enabled_modules AND NOT NEW COLUMNS
---------------------------------------
The loan limit already lives there (max_active_loans), and using the
existing JSONB column means no ALTER TABLE for you to run. The cost is
that the database can't check the values, so this module does it twice:
  - validate_lending_settings() refuses bad values when a library is
    created or edited through the API (libraries/serializers.py);
  - the reader functions (loan_period_days(), fine_per_day(), ...)
    IGNORE a bad value and use the default instead of crashing, in case
    one was written straight into the database with SQL. A return or the
    nightly job must never fail because of a typo in a library's settings.

Who uses it:
  - BorrowTransaction.save() / the checkout views: default due date
  - BorrowTransaction.calculate_fine(): returns, corrections, un-waiving
  - borrow_transactions/fines.py: the nightly fine refresh (per library)
  - borrow_transactions/views.py _get_active_loan_limit(): the loan limit
"""
from decimal import Decimal, InvalidOperation

# --- the JSON keys -----------------------------------------------------------
MAX_ACTIVE_LOANS_KEY = 'max_active_loans'
LOAN_PERIOD_DAYS_KEY = 'loan_period_days'
FINE_PER_DAY_KEY = 'fine_per_day'

# --- system defaults (what a library gets if it sets nothing) -----------------
DEFAULT_MAX_ACTIVE_LOANS = 5
DEFAULT_LOAN_PERIOD_DAYS = 14
DEFAULT_FINE_PER_DAY = Decimal('0.50')

# --- sane bounds ---------------------------------------------------------------
# Wide enough for any real library, narrow enough to catch typos
# (e.g. 1400 days instead of 14).
MAX_LOAN_PERIOD_DAYS = 365
MAX_FINE_PER_DAY = Decimal('1000')
MAX_MAX_ACTIVE_LOANS = 1000


# ---------------------------------------------------------------------------
# Checking one value. Each returns (clean value, None) or (None, error).
# ---------------------------------------------------------------------------

def _whole_number(value, key, upper):
    # bool is a subclass of int in Python (True == 1), so it must be
    # refused explicitly, or {"loan_period_days": true} would mean 1 day.
    if isinstance(value, bool) or not isinstance(value, int):
        return None, f'{key} must be a whole number, e.g. 14.'
    if not 1 <= value <= upper:
        return None, f'{key} must be between 1 and {upper}.'
    return value, None


def _money(value, key):
    # Accept a JSON string ("0.75") or a JSON number (1, 0.75). Strings are
    # preferred: a float like 0.1 can't be stored exactly in binary.
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None, f'{key} must be an amount like "0.50".'
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None, f'{key} must be an amount like "0.50".'
    if not amount.is_finite():
        return None, f'{key} must be an amount like "0.50".'
    if amount < 0 or amount > MAX_FINE_PER_DAY:
        return None, f'{key} must be between 0 and {MAX_FINE_PER_DAY}.'
    if amount != amount.quantize(Decimal('0.01')):
        return None, f'{key} can have at most 2 decimal places.'
    return amount.quantize(Decimal('0.01')), None


_CHECKS = {
    MAX_ACTIVE_LOANS_KEY: lambda v: _whole_number(v, MAX_ACTIVE_LOANS_KEY, MAX_MAX_ACTIVE_LOANS),
    LOAN_PERIOD_DAYS_KEY: lambda v: _whole_number(v, LOAN_PERIOD_DAYS_KEY, MAX_LOAN_PERIOD_DAYS),
    FINE_PER_DAY_KEY: lambda v: _money(v, FINE_PER_DAY_KEY),
}


def validate_lending_settings(enabled_modules):
    """
    Checks the lending keys in an enabled_modules dict that is about to be
    saved. Returns {key: error message} for every bad value (empty if all
    are fine). Keys this module doesn't know (module switches etc.) are
    not touched.
    """
    errors = {}
    for key, check in _CHECKS.items():
        # None means "remove this setting, use the default" (see
        # LibrarySerializer.update), so it's always allowed.
        if enabled_modules.get(key) is not None:
            _value, error = check(enabled_modules[key])
            if error:
                errors[key] = error
    return errors


# ---------------------------------------------------------------------------
# Reading a library's rules (never raises; falls back to the default)
# ---------------------------------------------------------------------------

def _setting(library, key, default):
    modules = getattr(library, 'enabled_modules', None)
    if not isinstance(modules, dict) or modules.get(key) is None:
        return default
    value, error = _CHECKS[key](modules[key])
    return default if error else value


def max_active_loans(library):
    """How many loans a member of `library` may have out at once."""
    return _setting(library, MAX_ACTIVE_LOANS_KEY, DEFAULT_MAX_ACTIVE_LOANS)


def loan_period_days(library):
    """Default loan length at `library`, in whole days."""
    return _setting(library, LOAN_PERIOD_DAYS_KEY, DEFAULT_LOAN_PERIOD_DAYS)


def fine_per_day(library):
    """Fine per whole day late at `library`, as a Decimal with 2 places."""
    return _setting(library, FINE_PER_DAY_KEY, DEFAULT_FINE_PER_DAY)
