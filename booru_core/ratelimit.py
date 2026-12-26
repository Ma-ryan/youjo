"""DB-backed rate limiting for the credential endpoints.

Moebooru's login/check/signup/reset are anonymously reachable with no
lockout; youjo keeps the flows but adds per-client budgets, because
open endpoints without cost allow (a) password brute force, (b)
username enumeration (``/user/check/`` returns existence), (c) account
spam, and (d) mailbox-reset flooding for anyone who knows name+email.

Design notes:

* Counters live in the DB (:class:`booru_core.models.LoginAttempt`),
  not in a process-local cache: Granian runs one process per core, so a
  per-process counter would multiply every limit by the worker count.
* ``record`` is one atomic statement (``INSERT … ON CONFLICT DO UPDATE``
  with a sliding-window reset) — concurrent workers cannot
  lost-update each other's counts.
* ``is_limited`` checks the budget; it also lazily deletes counters
  whose last event fell out of the window. Dead rows (clients that
  never returned) are culled opportunistically, at most once per five
  minutes per process.
"""
from __future__ import annotations

import hashlib
import time
from datetime import timedelta

from django.db import connection
from django.utils import timezone

from booru_core.models import LoginAttempt

#: endpoint → (label, max events per window, window)
#:
#: login: per account, wrong-password attempts (the blocked-account and
#:   empty-name paths are free — a banned account is not brute-forceable
#:   and there is no account to attack).
#: check_name: per account, wrong-password attempts at /user/check/.
#: check_ip: per IP, EVERY /user/check/ request — the enumeration cap
#:   (unknown-name probes included; 200/15min leaves plenty of room for
#:   a human mistyping a name).
#: signup_ip: per IP, account-creation attempts (only validated signups
#:   count — a failed form has no row and no cost worth charging).
#: reset_name: per (IP, account), reset requests — one of these rewrites
#:   the account's password, so the budget is small and the window long.
#: reset_ip: per IP, reset requests across accounts (mailbox flood cap).
POLICIES: dict[str, tuple[str, int, timedelta]] = {
    "login": ("login", 10, timedelta(minutes=15)),
    "login_ip": ("login_ip", 50, timedelta(minutes=15)),
    "check_name": ("check_name", 10, timedelta(minutes=15)),
    "check_ip": ("check_ip", 200, timedelta(minutes=15)),
    "signup_ip": ("signup_ip", 5, timedelta(minutes=15)),
    "reset_name": ("reset_name", 5, timedelta(hours=1)),
    "reset_ip": ("reset_ip", 30, timedelta(hours=1)),
    "api_auth": ("api_auth", 10, timedelta(minutes=15)),
    "api_auth_ip": ("api_auth_ip", 50, timedelta(minutes=15)),
    "resend_confirm_ip": ("resend_confirm_ip", 10, timedelta(hours=1)),
    "resend_confirm_email": ("resend_confirm_email", 3, timedelta(hours=1)),
    "activate_ip": ("activate_ip", 30, timedelta(minutes=15)),
}

_last_cull = 0.0


def _key(endpoint: str, ip: str, name: str = "") -> str:
    lowered = (name or "").lower()
    raw = f"{endpoint}:{ip}:{lowered}"
    # LoginAttempt.key is VARCHAR(255) — hash long names so an arbitrary-length
    # username can never trigger a PostgreSQL DataError (HTTP 500).
    if len(raw) > 200:
        digest = hashlib.sha256(lowered.encode("utf-8", errors="replace")).hexdigest()
        return f"{endpoint}:{ip}:sha256:{digest}"[:255]
    return raw


def _cull(now) -> None:
    global _last_cull
    if time.monotonic() - _last_cull >= 300:
        _last_cull = time.monotonic()
        LoginAttempt.objects.filter(
            updated_at__lt=now - timedelta(days=1)
        ).delete()


def record(endpoint: str, ip: str, name: str = "") -> int:
    """Count one event for (endpoint, ip, name); returns the new count.

    The count restarts at 1 when the previous event is older than the
    endpoint's window (sliding window, reset done in the same statement
    so it is race-free)."""
    _label, _limit, window = POLICIES[endpoint]
    key = _key(endpoint, ip, name)
    now = timezone.now()
    with connection.cursor() as cur:
        cur.execute(
            """
            INSERT INTO login_attempts (key, failures, updated_at)
            VALUES (%s, 1, %s)
            ON CONFLICT (key) DO UPDATE
                SET failures = CASE
                        WHEN login_attempts.updated_at < %s THEN 1
                        ELSE login_attempts.failures + 1
                    END,
                    updated_at = %s
            """,
            [key, now, now - window, now],
        )
        cur.execute(
            "SELECT failures FROM login_attempts WHERE key = %s", [key]
        )
        count = cur.fetchone()[0]
    _cull(now)
    return count


def is_limited(endpoint: str, ip: str, name: str = "") -> bool:
    """True when (endpoint, ip, name) has hit its budget inside the
    current window."""
    _label, limit, window = POLICIES[endpoint]
    row = LoginAttempt.objects.filter(key=_key(endpoint, ip, name)).first()
    if row is None or row.failures < limit:
        return False
    if (timezone.now() - row.updated_at) > window:
        row.delete()
        return False
    return True


def clear(endpoint: str, ip: str, name: str = "") -> None:
    """Drop the counter (a successful login pays off its mistakes)."""
    LoginAttempt.objects.filter(key=_key(endpoint, ip, name)).delete()


def check_api_auth_limits(ip: str, name: str) -> tuple[bool, bool]:
    """Single-query check for both per-account (``api_auth``) and per-IP
    (``api_auth_ip``) budgets.

    Returns ``(limited, has_account_row)`` so callers only issue a ``DELETE``
    clear on successful auth when a prior failure row actually existed.
    """
    k_acct = _key("api_auth", ip, name)
    k_ip = _key("api_auth_ip", ip, "")
    rows = {
        r.key: r
        for r in LoginAttempt.objects.filter(key__in=[k_acct, k_ip])
    }
    if not rows:
        return False, False
    now = timezone.now()
    limited = False
    expired_keys: list[str] = []
    for ep, key in (("api_auth", k_acct), ("api_auth_ip", k_ip)):
        row = rows.get(key)
        if row is None:
            continue
        _label, limit, window = POLICIES[ep]
        if (now - row.updated_at) > window:
            expired_keys.append(key)
        elif row.failures >= limit:
            limited = True
    if expired_keys:
        LoginAttempt.objects.filter(key__in=expired_keys).delete()
    has_account_row = k_acct in rows and k_acct not in expired_keys
    return limited, has_account_row
