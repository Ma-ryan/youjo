"""Account authentication for the youjo UI.

Modern port of Moebooru's ``UserAuthenticationMethods`` + session-cookie
logic (``UserController#save_cookies``):

* PBKDF2 password hashing via ``django.contrib.auth`` (replaces the
  legacy salted-SHA1 ``password_hash``).
* Case-insensitive usernames (Moebooru stores ``name_normalized`` and
  matches case-insensitively).
* Django session login; 30-day cookie.
* Banned users are refused at login (Moebooru's blocked-account handling).

View decorators mirror Moebooru's ``member_only`` / ``janitor_only`` /
``mod_only`` before_actions.
"""
from __future__ import annotations

import functools
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.contrib.auth import login as _django_login
from django.contrib.auth import logout as _django_logout
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.utils import timezone

from booru_core.models import Ban, UserProfile

User = get_user_model()


# ---------------------------------------------------------------------------
# Lookup helpers
# ---------------------------------------------------------------------------

def get_current_user(request):
    """The authenticated Django user, or ``None`` (Moebooru's
    ``@current_user`` — the anonymous user is represented as ``None``)."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return None
    return user


def get_profile(user) -> UserProfile | None:
    """The user's :class:`UserProfile`, creating it if somehow missing."""
    if user is None:
        return None
    try:
        return user.profile
    except UserProfile.DoesNotExist:
        return UserProfile.objects.create(user=user)


def find_user_by_name(name: str) -> User | None:
    """Case-insensitive username lookup (Moebooru ``name_normalized``)."""
    if not isinstance(name, str) or not name:
        return None
    return (
        User.objects.filter(username__iexact=name)
        .select_related("profile")
        .first()
    )


# ---------------------------------------------------------------------------
# Login / logout (UserController#save_cookies / #logout)
# ---------------------------------------------------------------------------

def login_user(request, user: User) -> UserProfile:
    profile = get_profile(user)
    if profile is not None:
        profile.last_logged_in = timezone.now()
        profile.save(update_fields=["last_logged_in"])
    _django_login(request, user)
    return profile


def logout_user(request) -> None:
    _django_logout(request)


def active_ban(profile: UserProfile | None) -> Ban | None:
    if profile is None:
        return None
    return profile.active_ban


# ---------------------------------------------------------------------------
# Decorators (Moebooru before_actions)
# ---------------------------------------------------------------------------

def _wants_api_error(request) -> bool:
    path = request.path or ""
    return (
        getattr(request, "_api_authenticated", False)
        or path.endswith((".json", ".xml"))
    )


def _api_forbidden(reason: str = "Access denied"):
    import orjson
    from django.http import HttpResponse

    return HttpResponse(
        orjson.dumps({"success": False, "reason": reason}),
        content_type="application/json",
        status=403,
    )


def _login_redirect(request) -> HttpResponseRedirect:
    if _wants_api_error(request):
        return _api_forbidden("Access denied")
    path = request.get_full_path()
    return HttpResponseRedirect(f"/login/?url={quote(path)}")


def login_required(view_func):
    """Moebooru ``no_anonymous``/``member_only``: anonymous visitors go to
    ``/login/?url=<current path>`` and come back after signing in (or 403 JSON
    on ``.json``/``.xml`` API endpoints)."""
    from booru_core.models import LEVEL_MEMBER, LEVEL_UNACTIVATED

    @functools.wraps(view_func)
    def wrapper(request, *args, **kwargs):
        user = get_current_user(request)
        if user is None:
            return _login_redirect(request)
        profile = get_profile(user)
        if not user.is_active or active_ban(profile) is not None or (
            profile is not None and LEVEL_UNACTIVATED < profile.level < LEVEL_MEMBER
        ):
            if _wants_api_error(request):
                return _api_forbidden("This account is blocked.")
            return render(request, "booru_ui/error.html",
                          {"error": "This account is blocked."}, status=403)
        if profile is None or profile.level <= LEVEL_UNACTIVATED:
            if _wants_api_error(request):
                return _api_forbidden("Account not activated.")
            return render(request, "booru_ui/error.html",
                          {"error": "Your account has not been activated yet."}, status=403)
        request.user = user
        return view_func(request, *args, **kwargs)

    return wrapper


def level_required(min_level: int):
    """Moebooru ``janitor_only`` / ``mod_only`` / ``admin_only``."""

    def decorator(view_func):
        @functools.wraps(view_func)
        def wrapper(request, *args, **kwargs):
            user = get_current_user(request)
            if user is None:
                return _login_redirect(request)
            profile = get_profile(user)
            ban = active_ban(profile)
            if not user.is_active or ban is not None:
                if _wants_api_error(request):
                    return _api_forbidden("This account is blocked.")
                return render(request, "booru_ui/error.html",
                              {"error": "This account is blocked."}, status=403)
            if profile is None or profile.level < min_level:
                if _wants_api_error(request):
                    return _api_forbidden("Access denied.")
                return render(request, "booru_ui/error.html",
                              {"error": "Access denied."}, status=403)
            request.user = user
            return view_func(request, *args, **kwargs)

        return wrapper

    return decorator
