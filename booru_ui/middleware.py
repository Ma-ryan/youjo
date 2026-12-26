"""Site-wide IP ban enforcement (Moebooru ``check_ip_ban``).

Moebooru runs ``check_ip_ban`` as a ``before_action`` on the application
controller, i.e. on every request: a client whose IP is inside an active
ban is redirected to the bare ``/banned`` page, and expired bans
covering the client are deleted on sight (self-healing, Moebooru
parity). In Django that is a piece of middleware, registered last in
``MIDDLEWARE`` so it sees every request that reaches a view (WhiteNoise
serves /static/ before it, exactly like nginx serves assets in
Moebooru — a banned client cannot load the app, and the banned page is
bare).
"""
from __future__ import annotations

import base64
import hmac
import ipaddress
import os
import threading
from datetime import datetime, timedelta
from functools import lru_cache

import orjson
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import redirect
from django.utils import timezone


@lru_cache(maxsize=1)
def _trusted_networks(raw: str) -> tuple:
    """Parse ``TRUSTED_PROXY_CIDRS`` (comma-separated CIDRs, e.g.
    ``127.0.0.1/8,::1/128`` for a same-host nginx). Cached: the value is
    constant for the process lifetime."""
    nets = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            # strict=False: "127.0.0.1/8" (host bits set) is the
            # conventional way to name the loopback proxy hop
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError as exc:
            raise ImproperlyConfigured(
                f"TRUSTED_PROXY_CIDRS: {part!r} is not a valid IP address or CIDR"
            ) from exc
    return tuple(nets)


def client_ip(request) -> str:
    """The real client address for a request.

    ``REMOTE_ADDR`` is authoritative — *except* when it is one of the
    trusted proxy hops named in ``TRUSTED_PROXY_CIDRS``. Behind a proxy
    the browser's address is the leftmost ``X-Forwarded-For`` hop that is
    not itself a trusted proxy: walk the chain from the nearest hop
    (``REMOTE_ADDR``) outward and stop at the first untrusted address.

    A direct attacker can therefore never spoof their way out of an IP
    ban: with an untrusted ``REMOTE_ADDR`` the header is ignored
    entirely, and each trusted hop only appends the address it actually
    saw (nginx ``proxy_add_x_forwarded_for``).
    """
    ip = request.META.get("REMOTE_ADDR") or ""
    nets = _trusted_networks(settings.TRUSTED_PROXY_CIDRS)
    if not nets:
        return ip
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if not any(addr in net for net in nets):
        return ip
    xff = request.META.get("HTTP_X_FORWARDED_FOR") or ""
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    # nearest hop first: REMOTE_ADDR, then X-Forwarded-For right-to-left
    for hop in [ip] + list(reversed(hops)):
        try:
            hop_addr = ipaddress.ip_address(hop)
        except ValueError:
            return hop  # malformed hop: safest to treat as the client
        if not any(hop_addr in net for net in nets):
            return hop
    return hops[0] if hops else ip


#: How long (per worker process) the parsed set of *active* IP bans is
#: cached (IP_BAN_CACHE_TTL seconds; 0 disables the cache). Without it
#: every request pays a full ip_bans table scan plus an
#: ``ipaddress.ip_network`` parse per ban row (Moebooru instead runs one
#: SQL containment scan per request); the cache skips both the table
#: read and the parses, trading a bounded staleness — a lifted ban takes
#: up to this long to take effect, and a new ban up to this long to
#: bite. config/settings_test.py pins this to 0 so tests see ban changes
#: immediately.
_ban_cache_lock = threading.Lock()
_ban_cache: tuple[datetime, tuple[tuple[object, object], ...]] | None = None


def _ip_ban_cache_ttl() -> int:
    try:
        return int(os.environ.get("IP_BAN_CACHE_TTL", "30"))
    except ValueError:
        return 30


def clear_ip_ban_cache() -> None:
    """Drop the cached ban set (tests clear this around every test;
    ban changes in production wait out the TTL)."""
    global _ban_cache
    with _ban_cache_lock:
        _ban_cache = None


def _active_ban_set():
    """The active bans as ``(network, ban)`` pairs, parsed once per TTL
    refresh instead of once per ban per request. Expired rows are
    filtered in SQL (Moebooru's active/expiry predicates); unparsable
    rows cover no address and are dropped (contains_ip parity).

    Self-heal (Moebooru destroys the expired bans covering a client on
    sight) is folded into the refresh: every expired row is garbage
    (``is_active()`` already excludes it from enforcement), so all
    expired rows are dropped at once per refresh instead of a
    per-client scan on every request. Live rows are never collateral —
    only ``expires_at < now`` rows are deleted."""
    global _ban_cache
    from booru_core.models import IpBan

    ttl = _ip_ban_cache_ttl()
    now = timezone.now()
    with _ban_cache_lock:
        if ttl > 0 and _ban_cache is not None and now < _ban_cache[0]:
            return _ban_cache[1]
        expired_ids = []
        entries = []
        for ban in IpBan.objects.all():
            if ban.expires_at is not None and ban.expires_at <= now:
                expired_ids.append(ban.id)
                continue
            try:
                network = ipaddress.ip_network(ban.ip_addr, strict=False)
            except ValueError:
                continue  # an unparsable ban row can cover no address
            entries.append((network, ban))
        if expired_ids:
            IpBan.objects.filter(id__in=expired_ids).delete()
        if ttl > 0:
            _ban_cache = (now + timedelta(seconds=ttl), tuple(entries))
            return _ban_cache[1]
        return entries


class IpBanMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request) -> HttpResponse:
        # Moebooru: the banned page itself must stay reachable
        # (params[:controller] == "banned" && params[:action] == "index").
        if not request.path.startswith("/banned"):
            ip = client_ip(request)
            ban = self._find_ban(ip)
            # is_active() re-checks the row: it may have expired while it
            # sat in the TTL cache (the expired rows themselves are
            # dropped by the next cache refresh — Moebooru self-heal).
            if ban is not None and ban.is_active():
                return redirect("/banned/")
        return self.get_response(request)

    def _find_ban(self, ip: str | None):
        """The first *active* ban covering ``ip`` (Moebooru's
        ``IpBans.find_by("? <<= ip_addr", remote_ip)``; the ban rows are
        few, so a Python containment scan is the port — over the
        TTL-cached, pre-parsed set instead of the raw table)."""
        if not ip:
            return None
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return None
        # Unwrap IPv4-mapped IPv6 addresses (::ffff:x.x.x.x) so IPv4 bans
        # still apply on dual-stack listeners.
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        for network, ban in _active_ban_set():
            if addr.version == network.version and addr in network:
                return ban
        return None


MOD_PENDING_CACHE_KEY = "youjo:mod_pending"
MOD_PENDING_CACHE_TTL = 15


def invalidate_mod_pending_cache() -> None:
    from django.core.cache import cache

    cache.delete(MOD_PENDING_CACHE_KEY)


def _api_auth_error(reason: str, status: int = 403) -> HttpResponse:
    return HttpResponse(
        orjson.dumps({"success": False, "reason": reason}),
        content_type="application/json",
        status=status,
    )


def _extract_api_credentials(request) -> tuple[str, str] | None:
    """Extract explicit API token credentials if supplied, else ``None``.

    Zero DB/cache overhead for ordinary browser and anonymous requests.
    Supports:
      1. ``Authorization: Basic <base64(username:api_key)>`` (preferred — never
         leaks into URLs or access logs).
      2. ``username``/``login`` + ``api_key`` (Moebooru modern API auth) or
         ``login`` + ``password_hash`` (clients whose Moebooru UI only offers a
         hash box — paste the user's ``api_key`` there; PBKDF2 passwords are
         never downgraded to salted SHA1).
    """
    auth_header = request.META.get("HTTP_AUTHORIZATION") or ""
    if auth_header:
        parts = auth_header.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "basic":
            try:
                decoded = base64.b64decode(parts[1].strip(), validate=True).decode(
                    "utf-8", errors="strict"
                )
            except Exception:
                return ("", "")
            if ":" not in decoded:
                return ("", "")
            user_part, key_part = decoded.split(":", 1)
            return (user_part.strip(), key_part.strip())

    # Query params (GET or POST with query auth; blocked on /admin/ for
    # defense-in-depth so leaked scraper URLs/logs cannot reach admin panels).
    path = request.path or ""
    q = request.GET
    if not path.startswith("/admin/") and (
        "api_key" in q
        or ("password_hash" in q and ("login" in q or "username" in q))
    ):
        user_part = (q.get("username") or q.get("login") or "").strip()
        key_part = (q.get("api_key") or q.get("password_hash") or "").strip()
        return (user_part, key_part)

    # POST/PUT body params on .json/.xml API routes only (avoid parsing
    # arbitrary HTML form bodies or multipart uploads unnecessarily).
    if request.method in ("POST", "PUT") and path.endswith(
        (".json", ".xml")
    ):
        ct = (request.content_type or "").lower()
        if ct in (
            "application/x-www-form-urlencoded",
            "multipart/form-data",
        ):
            if request.method == "PUT" and ct == "application/x-www-form-urlencoded":
                from django.http import QueryDict

                p = QueryDict(request.body.decode("utf-8", errors="replace"))
            else:
                p = request.POST
            if "api_key" in p or (
                "password_hash" in p and ("login" in p or "username" in p)
            ):
                user_part = (p.get("username") or p.get("login") or "").strip()
                key_part = (p.get("api_key") or p.get("password_hash") or "").strip()
                return (user_part, key_part)

    return None


class ApiKeyAuthMiddleware:
    """Stateless token authentication for Moebooru-compatible API clients.

    Runs right after ``AuthenticationMiddleware`` and before
    ``CsrfViewMiddleware``:
      * Browser/anonymous requests with no API token pass straight through
        with 0 extra queries and full CSRF enforcement.
      * Requests carrying explicit API credentials are rate-limited, verified
        with ``hmac.compare_digest`` against ``UserProfile.api_key``, checked
        for active bans, and granted CSRF exemption **only** when the token
        itself succeeds (invalid tokens fail closed with 403 JSON and never
        fall back to an existing session cookie).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        creds = _extract_api_credentials(request)
        if creds is None:
            return self.get_response(request)

        username, provided_key = creds
        if not username or not provided_key:
            return _api_auth_error("Invalid API credentials", status=403)

        from django.contrib.auth import get_user_model

        from booru_core import ratelimit

        ip = client_ip(request)
        limited, has_acct_row = ratelimit.check_api_auth_limits(ip, username)
        if limited:
            return _api_auth_error(
                "Too many failed API authentication attempts", status=429
            )

        User = get_user_model()
        user = (
            User.objects.filter(username__iexact=username)
            .select_related("profile")
            .first()
        )
        profile = getattr(user, "profile", None) if user is not None else None
        stored_key = profile.api_key if profile is not None else ""
        if (
            user is None
            or not user.is_active
            or not stored_key
            or not hmac.compare_digest(stored_key, provided_key)
        ):
            ratelimit.record("api_auth", ip, username)
            ratelimit.record("api_auth_ip", ip)
            return _api_auth_error("Invalid API credentials", status=403)

        from booru_core.models import LEVEL_MEMBER, LEVEL_UNACTIVATED

        if profile.active_ban is not None:
            return _api_auth_error("This account is blocked", status=403)
        if profile.level <= LEVEL_UNACTIVATED:
            return _api_auth_error("Account not activated", status=403)
        if profile.level < LEVEL_MEMBER:
            return _api_auth_error("This account is blocked", status=403)

        if has_acct_row:
            ratelimit.clear("api_auth", ip, username)

        request.user = user
        request._api_authenticated = True
        # Safe CSRF exemption: this request proved possession of a secret
        # per-user API token (not an ambient browser cookie).
        request._dont_enforce_csrf_checks = True
        return self.get_response(request)


class UserCookieMiddleware:
    """Moebooru ``application_controller#init_cookies`` — every HTML
    response for a logged-in user carries the cookies the client-side
    JS reads:

    * ``user_id``     — the viewer's id
    * ``has_mail``    — "1"/"0"; init.cookie.js reveals #has-mail-notice
    * ``mod_pending`` — for janitors+, the flagged+pending post count;
      menu.js appends "(N)" to the menu Moderate link

    Skipped for media (``/data/``), JSON, XML, Atom, ZIP, API-token requests,
    and other non-HTML responses so static/API requests never hit the DB or
    emit cache-busting ``Set-Cookie`` headers.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if getattr(request, "_api_authenticated", False):
            return response
        path = request.path or ""
        if path.startswith("/data/") or path.endswith((".json", ".xml")):
            return response
        content_type = response.get("Content-Type") or ""
        if not content_type.startswith("text/html"):
            return response
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return response

        from django.conf import settings
        from django.core.cache import cache

        from booru_ui.auth import active_ban, get_profile

        profile = get_profile(user)
        cookie_kw = {"secure": not settings.DEBUG, "samesite": "Lax"}
        response.set_cookie("user_id", str(user.id), **cookie_kw)
        # Moebooru: cookies["has_mail"] = "1" if @current_user.has_mail? else "0"
        response.set_cookie("has_mail", "1" if profile.has_mail else "0", **cookie_kw)
        response.set_cookie("my_tags", profile.my_tags or "", **cookie_kw)
        if profile.is_janitor_or_higher() and active_ban(profile) is None:
            pending = cache.get(MOD_PENDING_CACHE_KEY)
            if pending is None:
                from booru_core.models import Post

                # Moebooru: Post.where("status" => %w[flagged pending]).count
                pending = Post.objects.filter(
                    status__in=(Post.STATUS_FLAGGED, Post.STATUS_PENDING)
                ).count()
                cache.set(MOD_PENDING_CACHE_KEY, pending, MOD_PENDING_CACHE_TTL)
            response.set_cookie("mod_pending", str(pending), **cookie_kw)
        return response
