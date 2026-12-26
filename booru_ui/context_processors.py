"""Request-wide context for the Moebooru layout (base.html).

Mimics moebooru's application_helper (html_title, current-menu highlight)
without per-view boilerplate.
"""
from __future__ import annotations

import re

APP_NAME = "youjo"
_POST_SHOW_RE = re.compile(r"^/post/\d+/?$")
_POST_BROWSE_RE = re.compile(r"^/(?:post/)?browse/?$")

# Moebooru's _menu.html.erb renders data-controller="<controller_name>";
# menu.js uses that name to add .current-menu to the matching li and to
# reveal the matching .help-item. The mapping below mirrors Moebooru's
# controller names for the paths that have no dedicated menu item (the
# name then simply matches no li — no highlight, exactly like Moebooru).
_MENU_PREFIXES = [
    ("/comments/", "comment"),
    ("/comment/", "comment"),
    ("/tags/", "tag"),
    ("/tag/", "tag"),
    ("/pool/", "pool"),
    ("/wiki/", "wiki"),
    ("/note/", "note"),
    ("/artist/", "artist"),
    ("/help/", "help"),
    ("/account/", "user"),
    ("/user/", "user"),
    ("/login/", "user"),
    ("/register/", "user"),
    ("/user_record/", "user"),
    ("/favorites/", "user"),
    ("/settings/", "user"),
    ("/upload/", "post"),
    ("/post/", "post"),
    ("/forum/", "forum"),
    ("/history/", "history"),
    ("/batch/", "batch"),
    ("/dmail/", "dmail"),
    ("/inline/", "inline"),
    ("/tag_subscription/", "tag_subscription"),
    ("/job_task/", "job_task"),
    ("/report/", "report"),
    ("/admin/", "admin"),
    ("/static/", "static"),
]


def moebooru_context(request) -> dict:
    path = request.path or "/"
    active = "post"
    for prefix, name in _MENU_PREFIXES:
        if path.startswith(prefix):
            active = name
            break
    if path == "/":
        active = "post"

    if _POST_SHOW_RE.match(path):
        action = "post-show"
    elif _POST_BROWSE_RE.match(path):
        action = "post-browse"
    else:
        action = "index"

    # Moebooru ``tag_header``: the index page's title span shows the
    # current search terms as links (each raw underscored tag links to
    # itself while displaying spaces, never splitting on underscores).
    title_tags = []
    if path == "/":
        raw = request.GET.get("tags", "") or ""
        if raw.strip():
            title_tags = [
                {"raw": tok, "display": tok.replace("_", " ")}
                for tok in raw.split()
            ]

    # @current_user equivalent: the authenticated user (or None) plus its
    # profile/privileges, cached on the request so a page renders only one
    # profile lookup.
    user = None
    profile = None
    if not hasattr(request, "_youjo_current"):
        django_user = getattr(request, "user", None)
        user = django_user if (django_user is not None and django_user.is_authenticated) else None
        if user is not None:
            from .auth import get_profile

            profile = get_profile(user)
        request._youjo_current = (user, profile)
    else:
        user, profile = request._youjo_current

    # Moebooru layout inline script: TagCompletion.init(<version>) — the
    # current tag-data version so the completion widget can skip the
    # /tag/summary.json fetch when its localStorage blob is already
    # current.
    from booru_core.models import TagDataVersion

    tag_data_version = TagDataVersion.current_version()

    # Moebooru ``_menu.html.erb`` forum block: the 10 newest topics feed
    # the submenu for everyone; the unread styling/badge is computed
    # CLIENT-side (main.js syncForumMenu) by comparing the topics
    # against the viewer's read marker. Anonymous visitors see the
    # list, no badge (their read marker is the epoch).
    from datetime import timezone
    from django.core.cache import cache

    from booru_core.models import FORUM_REPLIES_PER_PAGE, ForumPost

    def _menu_iso(dt) -> str:
        return (
            dt.astimezone(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

    last_read = (
        profile.last_forum_topic_read_at
        if user is not None and profile is not None
        else None
    )
    forum_latest = cache.get("youjo:forum_latest")
    if forum_latest is None:
        forum_latest = [
            {
                "id": row["id"],
                "title": row["title"],
                "pages": 1 if row["response_count"] == 0 else -(-row["response_count"] // FORUM_REPLIES_PER_PAGE),
                "updated_at": _menu_iso(row["updated_at"]),
            }
            for row in ForumPost.objects.filter(parent_id__isnull=True)
            .order_by("-updated_at", "-id")
            .values("id", "title", "response_count", "updated_at")[:10]
        ]
        cache.set("youjo:forum_latest", forum_latest, 30)
    # Moebooru: (@current_user.last_forum_topic_read_at || Time.at(0)) —
    # never nil, so a never-read (or anonymous) viewer sees every topic
    # as unread in the submenu.
    forum_last_read_at = (
        _menu_iso(last_read) if last_read is not None else "1970-01-01T00:00:00.000Z"
    )

    # Moebooru application.html.erb: <script id="user-blacklisted-tags">
    # carries @current_user.blacklisted_tags_array as JSON for the
    # post.js blacklist UI (one line per blacklist, [] for anonymous).
    blacklisted_tags_list = (
        [line.strip() for line in profile.blacklisted_tags.splitlines() if line.strip()]
        if profile is not None and profile.blacklisted_tags
        else []
    )

    not_banned = bool(profile is not None and profile.active_ban is None)

    from django.conf import settings as dj_settings

    raw_source_url = (getattr(dj_settings, "SOURCE_URL", "") or "").strip()
    if raw_source_url.lower().startswith(("http://", "https://")):
        source_url = raw_source_url
    else:
        source_url = "https://github.com/Ma-ryan/youjo"

    return {
        "app_name": APP_NAME,
        "source_url": source_url,
        "active_menu": active,
        "action_name": action,
        "title_tags": title_tags,
        "current_user": user,
        "profile": profile,
        # convenience for templates (Moebooru @current_user.is_*_or_higher?)
        "is_logged_in": user is not None,
        "is_privileged": bool(not_banned and profile.is_privileged_or_higher()),
        "is_contributor": bool(not_banned and profile.is_contributor_or_higher()),
        "is_janitor": bool(not_banned and profile.is_janitor_or_higher()),
        "is_mod": bool(not_banned and profile.is_mod_or_higher()),
        "is_admin": bool(not_banned and profile.is_admin_or_higher()),
        # Moebooru application.html.erb: <html> gains hide-advanced-editing
        # unless @current_user.show_advanced_editing (anonymous: false).
        "show_advanced_editing": bool(
            profile and profile.show_advanced_editing
        ),
        # forum submenu JSON scripts (Moebooru layouts/_menu.html.erb)
        "forum_latest": forum_latest,
        "forum_last_read_at": forum_last_read_at,
        "tag_data_version": tag_data_version,
        # rendered with the json_script filter as
        # <script id="user-blacklisted-tags" type="application/json">…</script>
        "blacklisted_tags_list": blacklisted_tags_list,
    }
