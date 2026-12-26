"""Cached runtime site settings backed by ``SiteSetting`` with env defaults."""
from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings
from django.core.cache import cache
from django.db import transaction

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_CONTRIBUTOR,
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    SiteSetting,
)

SITE_SETTINGS_CACHE_KEY = "youjo:site_settings"
SITE_SETTINGS_CACHE_TTL = 60

KEY_TAGGER_ENABLED = "tagger_enabled"
KEY_TAGGER_MIN_LEVEL = "tagger_min_level"
KEY_TAGGER_RATE_LIMIT = "tagger_rate_limit"

TAGGER_LEVEL_CHOICES: tuple[tuple[int, str], ...] = (
    (LEVEL_MEMBER, "Member (all logged-in non-banned users)"),
    (LEVEL_PRIVILEGED, "Privileged"),
    (LEVEL_CONTRIBUTOR, "Contributor"),
    (LEVEL_JANITOR, "Janitor"),
    (LEVEL_MOD, "Moderator"),
    (LEVEL_ADMIN, "Admin"),
)
VALID_TAGGER_LEVELS: frozenset[int] = frozenset(v for v, _ in TAGGER_LEVEL_CHOICES)


@dataclass(frozen=True)
class TaggerPolicy:
    url: str
    token: str
    timeout: float
    enabled: bool
    min_level: int
    rate_limit: int  # requests per minute per non-mod user; 0 = unlimited

    @property
    def is_configured(self) -> bool:
        return bool(self.url)

    @property
    def is_active(self) -> bool:
        return bool(self.url and self.enabled)


def invalidate_site_settings_cache() -> None:
    cache.delete(SITE_SETTINGS_CACHE_KEY)


def _load_overrides() -> dict[str, str]:
    cached = cache.get(SITE_SETTINGS_CACHE_KEY)
    if cached is not None:
        return cached
    overrides = dict(SiteSetting.objects.values_list("key", "value"))
    cache.set(SITE_SETTINGS_CACHE_KEY, overrides, SITE_SETTINGS_CACHE_TTL)
    return overrides


def get_tagger_policy() -> TaggerPolicy:
    """Resolve effective auto-tagger policy (env defaults + DB overrides)."""
    url = (getattr(settings, "TAGGER_URL", "") or "").strip().rstrip("/")
    token = (getattr(settings, "TAGGER_TOKEN", "") or "").strip()
    timeout = max(1.0, float(getattr(settings, "TAGGER_TIMEOUT", 15.0) or 15.0))

    default_enabled = bool(getattr(settings, "TAGGER_ENABLED", True))
    default_level = int(getattr(settings, "TAGGER_MIN_LEVEL", LEVEL_MEMBER))
    if default_level not in VALID_TAGGER_LEVELS:
        default_level = LEVEL_MEMBER
    default_rate = max(0, int(getattr(settings, "TAGGER_RATE_LIMIT", 15)))

    overrides = _load_overrides()

    raw_enabled = overrides.get(KEY_TAGGER_ENABLED)
    if raw_enabled is None:
        enabled = default_enabled
    else:
        enabled = raw_enabled.strip().lower() in ("1", "true", "yes", "on")

    raw_level = overrides.get(KEY_TAGGER_MIN_LEVEL)
    min_level = default_level
    if raw_level is not None:
        try:
            parsed = int(raw_level)
            if parsed in VALID_TAGGER_LEVELS:
                min_level = parsed
        except ValueError:
            pass

    raw_rate = overrides.get(KEY_TAGGER_RATE_LIMIT)
    rate_limit = default_rate
    if raw_rate is not None:
        try:
            rate_limit = max(0, min(1000, int(raw_rate)))
        except ValueError:
            pass

    return TaggerPolicy(
        url=url,
        token=token,
        timeout=timeout,
        enabled=enabled,
        min_level=min_level,
        rate_limit=rate_limit,
    )


@transaction.atomic
def save_tagger_policy(
    *,
    enabled: bool,
    min_level: int,
    rate_limit: int,
) -> TaggerPolicy:
    """Persist admin-chosen auto-tagger policy to ``SiteSetting``."""
    if min_level not in VALID_TAGGER_LEVELS:
        raise ValueError(f"Unsupported tagger minimum level: {min_level}")
    clamped_rate = max(0, min(1000, int(rate_limit)))

    rows = (
        (KEY_TAGGER_ENABLED, "1" if enabled else "0"),
        (KEY_TAGGER_MIN_LEVEL, str(int(min_level))),
        (KEY_TAGGER_RATE_LIMIT, str(clamped_rate)),
    )
    for key, val in rows:
        SiteSetting.objects.update_or_create(key=key, defaults={"value": val})
    invalidate_site_settings_cache()
    return get_tagger_policy()


def can_use_tagger(user, profile, *, policy: TaggerPolicy | None = None) -> bool:
    """True when ``user`` is allowed to invoke ``POST /tag/suggest.json``."""
    pol = policy if policy is not None else get_tagger_policy()
    if not pol.is_active:
        return False
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if profile is None:
        return False
    if profile.active_ban is not None:
        return False
    return int(profile.level) >= pol.min_level
