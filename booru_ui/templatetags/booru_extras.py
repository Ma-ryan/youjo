"""Template filters for the Moebooru UI (mimicking moebooru helpers)."""
import os
import posixpath

from django import template
from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from django.utils.safestring import mark_safe

from booru_core.dtext import dtext_parse
from booru_core.models import Tag

register = template.Library()


@register.simple_tag
def staticv(path: str) -> str:
    """``{% staticv "booru_ui/css/style.css" %}`` — static URL with a
    cache-busting ``?v=<manifest-hash>`` query string.

    In DEBUG deployments WhiteNoise serves the UN-HASHED name
    (``/static/booru_ui/css/style.css``), which looks immutable to the
    browser: a long-lived session keeps reusing the cached file even
    after a rebuild/restart. Appending the manifest hash of the built
    artifact changes the URL on every ``collectstatic``, so browsers are
    forced to refetch — no hard reload needed. In production
    (hashed manifest URLs) the query string is redundant but harmless.
    Falls back to the plain URL if the file is missing from the manifest
    (e.g. a newly-added dev asset before ``collectstatic``).
    """
    try:
        url = staticfiles_storage.url(path)
    except ValueError:
        # missing from the manifest (newly-added asset before
        # collectstatic) — serve by the plain, unhashed URL
        url = settings.STATIC_URL + path
    try:
        hashed = staticfiles_storage.hashed_name(path)
    except ValueError:
        return url
    stem = os.path.splitext(os.path.basename(hashed))[0]
    version = stem.rsplit(".", 1)[-1]
    if version == stem:  # no hash component (file == hash)
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}v={version}"


@register.filter
def basename(path: str) -> str:
    """Moebooru ``File.basename`` — the last path segment of a URL/path."""
    return posixpath.basename(path or "")


@register.filter
def trim(value):
    """Strip surrounding whitespace (Django has no built-in ``trim``)."""
    return (value or "").strip()


@register.filter
def safe_http_url(value) -> str:
    """Return the trimmed URL only when it uses an ``http://`` or ``https://``
    scheme (no control chars or whitespace); otherwise return ``""``."""
    s = (value or "").strip()
    low = s.lower()
    if (low.startswith("http://") or low.startswith("https://")) and not any(
        ch.isspace() or ord(ch) < 32 for ch in s
    ):
        return s
    return ""


#: sentinel so ``|dtext`` (no arg) means "no inline substitution" while
#: ``|dtext:<id>`` does — even when <id> resolves to ""/None (Moebooru's
#: forum preview passes the not-yet-saved post's nil id).
_NO_OWNER = object()


@register.filter
def dtext(body, owner_id=_NO_OWNER):
    """Moebooru ``format_text`` (+ ``format_inlines`` when given an id):
    render a DText body as HTML.

    The input is fully HTML-escaped inside ``dtext_parse`` before any
    markup substitution, so the result is safe to embed unescaped. With
    ``|dtext:<owner_id>`` the rendered HTML is additionally passed through
    ``format_inlines`` (Moebooru forum post / wiki / comment parity —
    pools and notes use the plain ``|dtext`` like Moebooru).
    """
    html = dtext_parse(body)
    if owner_id is not _NO_OWNER:
        from booru_core.inlines import format_inlines

        html = format_inlines(html, owner_id if owner_id is not None else "")
    return mark_safe(html)


@register.filter
def dictget(mapping, key):
    """``mapping|dictget:key`` — dict lookup by a dynamic (variable) key.

    Django's ``{{ dict.key }}`` only supports literal string keys, so tag
    counts keyed by a variable tag name need this (defaults to 0).
    """
    if isinstance(mapping, dict):
        return mapping.get(key, 0)
    return 0


@register.filter
def tag_css(tag_type: int) -> str:
    """CSS class for a moebooru tag type (e.g. 'tag-type-artist')."""
    return Tag.css_class(tag_type)


@register.filter
def tag_type_name(tag_type: int) -> str:
    """Singular tag-type name (e.g. 'artist') for li.tag-type-<name>."""
    return Tag.type_name(tag_type)


@register.filter
def tags_display(raw: str) -> str:
    """Moebooru ``tag_string``/title display: underscores become spaces."""
    return (raw or "").replace("_", " ")


@register.simple_tag
def avatar(user, size: int = 125) -> str:
    """Moebooru ``AvatarHelper#avatar``: the user's avatar — the source
    post's sample/preview with the member's chosen crop region
    (``avatar_left/right/top/bottom`` fractions, Moebooru parity) scaled
    so its longest side is ``size`` px, aspect preserved. The crop is
    rendered with CSS (an absolutely-positioned, oversized ``<img>``
    inside an overflow-hidden box) — the Moebooru pre-cropped 125x125
    files are not ported. Linked to the post. Renders nothing without a
    visible avatar."""
    if user is None:
        return ""
    profile = getattr(user, "profile", None)
    if profile is None or not profile.has_avatar():
        return ""
    rendered = profile.avatar_render()
    if not rendered:
        return ""
    m = size / profile.AVATAR_MAX_SIZE
    fmt = lambda v: round(v * m, 2)  # noqa: E731
    return mark_safe(
        f'<a class="avatar-link" href="/post/{rendered["post_id"]}/">'
        f'<span class="avatar" style="width:{fmt(rendered["box_width"])}px;'
        f'height:{fmt(rendered["box_height"])}px;">'
        f'<img class="avatar-img" src="{rendered["url"]}" alt="" '
        f'loading="lazy" decoding="async" '
        f'style="width:{fmt(rendered["img_width"])}px;'
        f'height:{fmt(rendered["img_height"])}px;'
        f'left:{fmt(rendered["img_left"])}px;top:{fmt(rendered["img_top"])}px;">'
        f"</span></a>"
    )


@register.filter
def pretty_rating(rating: str) -> str:
    """Moebooru ``Post#pretty_rating`` — capitalised labels
    ("Safe"/"Questionable"/"Explicit")."""
    return {"s": "Safe", "q": "Questionable", "e": "Explicit"}.get(
        (rating or "").lower(), rating or ""
    )


@register.filter
def moebooru_time(dt) -> str:
    """Moebooru long timestamp: ``Nov. 3, 2026, 1:44 p.m.``"""
    if dt is None:
        return ""
    ampm = "a.m." if dt.hour < 12 else "p.m."
    hour = dt.hour % 12 or 12
    return f"{dt.strftime('%b.')} {dt.day}, {dt.year}, {hour}:{dt.minute:02d} {ampm}"


@register.filter
def timeago(dt) -> str:
    """Moebooru ``time.x_ago`` wrapping Rails
    ``distance_of_time_in_words`` — 'less than a minute ago', '7 days
    ago', 'about a month ago', ... (never a calendar date)."""
    if dt is None:
        return ""
    import math

    from django.utils import timezone

    seconds = max(0.0, (timezone.now() - dt).total_seconds())
    minute = 60.0
    hour = 3600.0
    day = 86400.0
    month = 30.0 * day
    year = 365.0 * day
    if seconds < 1:
        return "less than a minute ago"
    if seconds < 90:
        return "about a minute ago"
    if seconds < 45 * minute:
        return f"{math.ceil(seconds / minute)} minutes ago"
    if seconds < 90 * minute:
        return "about an hour ago"
    if seconds < 45 * hour:
        return f"{math.ceil(seconds / hour)} hours ago"
    if seconds < 90 * hour:
        return "about a day ago"
    if seconds < 45 * day:
        return f"{math.ceil(seconds / day)} days ago"
    if seconds < 60 * day:
        return "about a month ago"
    if seconds < year:
        return f"{math.ceil(seconds / month)} months ago"
    return f"{math.ceil(seconds / year)} years ago"


@register.filter
def wiki_edit_time(dt) -> str:
    """Moebooru wiki/index.html.erb 'Last edited' cell: ``%m/%d %I:%M``
    (zero-padded 12-hour clock)."""
    if dt is None:
        return ""
    hour12 = dt.hour % 12 or 12
    return f"{dt.month:02d}/{dt.day:02d} {hour12:02d}:{dt.minute:02d}"


@register.filter
def compact_time(dt) -> str:
    """Moebooru ``ApplicationHelper#compact_time``: '14:35' (today),
    'Nov 21' (this year), 'Nov 21, 2025' (older years)."""
    if dt is None:
        return ""
    from django.utils import timezone

    now = timezone.now()
    if dt > now.replace(hour=0, minute=0, second=0, microsecond=0):
        return dt.strftime("%H:%M")
    if dt > now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0):
        return dt.strftime("%b %e")
    return dt.strftime("%b %e, %Y")


@register.filter
def children_label(n: int) -> str:
    return "child post" if n == 1 else "child posts"


@register.filter
def id_color(id) -> str:
    """Moebooru ``ApplicationHelper#id_to_color`` (history row color strips)."""
    try:
        id = int(id)
    except (TypeError, ValueError):
        id = 0
    return f"rgb({id % 255}, {(id >> 8) % 255}, {(id >> 16) % 255})"


@register.filter
def pretty_sequence(sequence: str) -> str:
    """Moebooru ``PoolPost#pretty_sequence``: numeric → ``#N``, text →
    ``"N"``."""
    sequence = sequence or ""
    if sequence[:1].isdigit():
        return f"#{sequence}"
    return f'"{sequence}"'


@register.filter
def pretty_title(value: str) -> str:
    """Moebooru ``WikiPage#pretty_title``: underscores → spaces."""
    return (value or "").replace("_", " ")


@register.filter
def mpixels(post) -> str:
    """Moebooru ``size_mpix(post)`` — e.g. ``3.7 MPix``."""
    try:
        w = int(getattr(post, "width", 0) or 0)
        h = int(getattr(post, "height", 0) or 0)
    except (TypeError, ValueError):
        return ""
    if w <= 0 or h <= 0:
        return ""
    return f"{(w * h) / 1_000_000:.2f} MPix"
