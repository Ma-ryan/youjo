"""
HTML UI: the Moebooru (yande.re) layout.

Ported 1:1 from moebooru's ERB views where possible:
  app/views/layouts/default.html.erb   → base.html
  app/views/post/index.html.erb        → index.html
  app/views/post/show.html.erb         → post_detail.html
  app/views/post/_search.html.erb      → _search.html
  app/views/post/_tags.html.erb        → _tags.html
  PostHelper#print_preview             → index.html <li> structure

The HTML path is allowed to materialize model instances (small pages), but
tag filtering still goes through the array-based search compiler and the
same index-friendly queries as the JSON API.
"""
from __future__ import annotations

import functools
import html.parser
import itertools
import json
import math
import os
import random
import re
import secrets
import shlex
import time as time_mod
import traceback
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from urllib.parse import quote, urlencode, urlparse

from django.conf import settings
from django.db import connection, transaction
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password  # noqa: F401
from pathlib import Path
from django.db.models import Count, Q, Sum
from django.db.models.expressions import RawSQL
from django.db.models.functions import Length
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseRedirect,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_POST

from booru_core.models import (
    COMMENT_THRESHOLD,
    FORUM_REPLIES_PER_PAGE,
    LEVEL_ADMIN,
    LEVEL_BLOCKED,
    LEVEL_CONTRIBUTOR,
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_NAMES,
    LEVEL_PRIVILEGED,
    LEVEL_UNACTIVATED,
    MEMBER_COMMENT_LIMIT,
    MEMBER_POST_LIMIT,
    STARTING_LEVEL,
    Artist,
    Ban,
    BatchUpload,
    Comment,
    IpBan,
    Dmail,
    FavoriteTag,
    Flag,
    ForumPost,
    JobTask,
    Note,
    NoteVersion,
    POST_HISTORY_FIELDS,
    Pool,
    PoolHistory,
    PoolPost,
    Post,
    PostHistory,
    PostVote,
    Tag,
    TagAlias,
    TagImplication,
    TagSubscription,
    UserRecord,
    UserProfile,
    WikiPage,
    WikiPageVersion,
    normalize_tag,
)
from booru_core.pagination import MAX_PAGE_SIZE, bounded_count, page_items, search_total_estimate
from booru_core.pool_zip import pool_zip_entries, zip_stream
from booru_core import jobs as jobs_module
from booru_core import ratelimit
from booru_core import services
from booru_core.atom import ATOM_LIMIT, PICLENS_PER_PAGE, post_atom_feed, post_piclens_feed
from booru_core.search import (
    ORDER_RANDOM,
    SearchError,
    SearchQuery,
    natural_sort_key,
    parse_page_param,
    pool_sequence_order,
)
from booru_ui.context_processors import APP_NAME
from booru_ui.middleware import client_ip, invalidate_mod_pending_cache
from booru_core.artists import (
    ArtistError,
    artist_url_pattern,
    artist_url_prefill,
    create_artist,
    normalize_artist_name,
    update_artist,
)
from booru_core.voting import VoteError, cast_vote, vote_score_for
from booru_core.services import (
    POST_HISTORY_DEFAULTS,
    ForumError,
    PoolAccessDeniedError,
    PoolPostAlreadyExistsError,
    add_pool_post,
    apply_post_metatags,
    apply_tag_directives,
    batch_activate_posts,
    can_user_update_pool,
    copy_pool,
    create_forum_post,
    delete_forum_post,
    find_wiki_page,
    get_pool_samples,
    log_pool_history,
    log_post_history,
    normalize_pool_name,
    normalize_wiki_title,
    parse_tag_string,
    pool_zip_members,
    refresh_last_commented_at,
    remove_pool_post,
    replace_post_tags,
    revert_note,
    revert_post_tags,
    revert_wiki_page,
    save_note,
    save_wiki_page,
    set_post_parent,
    snapshot_pool,
    snapshot_post_history,
    transfer_pool_post_to_parent,
    undo_post_history,
    update_pool_links,
    user_favorited_tags,
    user_profile_tag_summaries,
    user_uploaded_tags,
    wiki_page_change,
    WikiPageError,
)
from booru_core.dtext import dtext_parse
from booru_core.tag_rules import (
    TagRuleError,
    apply_tag_aliases,
    approve_tag_aliases,
    approve_tag_implication_ids,
    create_tag_alias,
    create_tag_implication,
)
from booru_core.wiki_diff import wiki_diff as wiki_diff_bodies
from booru_media.download import (
    PIXIV_SOURCE_RE,
    SourceDownloadError,
    download_to_tempfile,
)
from booru_media.ingest import ingest_upload
from booru_media.processor import UnsupportedImageError
from booru_media.video import VideoProcessingError

from . import auth

User = get_user_model()

#: Moebooru username rules (User validations): 3–25 chars, alnum + underscore.
_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,25}$")
# Static `/user/<action>/` route segments that would shadow a user's profile URL.
_RESERVED_USERNAMES = frozenset({
    "account", "activate_user", "authenticate", "autocomplete_name", "block",
    "block_ip", "blocked", "check", "create", "edit", "email", "home", "index",
    "invites", "login", "logout", "modify_blacklist", "password", "register",
    "remove_avatar", "resend_confirmation", "reset_password", "set_avatar",
    "settings", "show", "signup", "unblock", "unblock_ip", "update",
})

# Moebooru post#index default: `limit = 40 if limit <= 0` (cap 1000, Moebooru
# `limit = 1000 if limit > 1000`; youjo's shared cap is MAX_PAGE_SIZE).
UI_PAGE_SIZE = 40

# Session key holding the last non-empty index search ("scratch" search).
# The post page's +/– quick-search links build on top of it (a youjo
# extension over Moebooru, where only the show request's own ?tags= is the
# base), so an accumulated tag list survives clicking between posts:
# +dress on one post, then +blue_eyes on the next searches both tags.
SCRATCH_SEARCH_KEY = "scratch_search"

# Moebooru pool#index per_page (20) and the pool show page (24, the default
# non-browse grid size).
POOL_INDEX_PAGE_SIZE = 20
POOL_SHOW_PAGE_SIZE = 24
# Moebooru pool#import caps the searchable result list at 500.
POOL_IMPORT_MAX_POSTS = 500

# Moebooru comment#index paginates the *posts* (10/page); the digest shows
# each post's last 6 comments (Post#recent_comments) and links the rest.
COMMENT_INDEX_PAGE_SIZE = 10
COMMENT_RECENT_SHOWN = 6
# Moebooru comment#search per_page.
COMMENT_SEARCH_PAGE_SIZE = 30


def _parse_query(request):
    tags = request.GET.get("tags", "") or ""
    try:
        return SearchQuery.parse(tags), None
    except SearchError as exc:
        return SearchQuery.parse(""), str(exc)


# Moebooru ``Tag.sort_by_type`` order (TagHelper#tag_links, index action):
# Artist -> Circle -> Copyright -> Character -> General -> Faults.
_TYPE_SORT_ORDER = {
    Tag.TYPE_ARTIST: 0,
    Tag.TYPE_CIRCLE: 1,
    Tag.TYPE_COPYRIGHT: 2,
    Tag.TYPE_CHARACTER: 3,
    Tag.TYPE_GENERAL: 4,
    Tag.TYPE_FAULTS: 5,
}


def _sort_sidebar_rows(
    rows: list[dict], *, count_sorting: bool = True
) -> list[dict]:
    """Sort sidebar rows by tag type, then optionally count desc, then name
    (Moebooru ``Tag.sort_by_type``: ``count_sorting=True`` on post#index,
    ``count_sorting=False`` on post#show)."""
    if count_sorting:
        return sorted(
            rows,
            key=lambda r: (
                _TYPE_SORT_ORDER.get(r["tag_type"], len(_TYPE_SORT_ORDER)),
                -r["post_count"],
                r["name"],
            ),
        )
    return sorted(
        rows,
        key=lambda r: (
            _TYPE_SORT_ORDER.get(r["tag_type"], len(_TYPE_SORT_ORDER)),
            r["name"],
        ),
    )


def _shape_sidebar(
    rows: list[dict],
    search_tags: str = "",
    *,
    count_sorting: bool = True,
) -> list[dict]:
    """Shape sorted rows into the flat template contract:
    ``{"name", "count", "tag_type_name", "plus_query", "minus_query"}``
    (li.tag-type-<name>). The +/– quick-search hrefs (Moebooru
    tag_links: ``tags: "#{name} #{params[:tags]}"``) are pre-encoded
    here so the partial needs no view-local knowledge."""
    shaped = [
        {
            "name": r["name"],
            "count": r["post_count"],
            "tag_type_name": Tag.type_name(r["tag_type"]),
            "plus_query": quote(f"{r['name']} {search_tags}", safe=""),
            "minus_query": quote(f"-{r['name']} {search_tags}", safe=""),
        }
        for r in _sort_sidebar_rows(rows, count_sorting=count_sorting)
    ]
    return shaped


def _popular_tags_cache_ttl() -> int:
    """In-process TTL (seconds) for the popular-tags scan; 0 disables the
    cache. Moebooru caches the same scan for an hour (``$poptags``);
    10 minutes keeps the sidebar fresh without rescanning the 24h window
    on every non-search page render. config/settings_test.py pins this to
    0 so the test suite always sees fresh data."""
    try:
        return int(os.environ.get("POPULAR_TAGS_TTL", "600"))
    except ValueError:
        return 600


_popular_tags_cache: dict[str, tuple[float, list[dict]]] = {}


def clear_popular_tags_cache() -> None:
    """Drop the cached scan (tests clear this around every test)."""
    from django.core.cache import cache

    _popular_tags_cache.clear()
    cache.delete("youjo:popular_sidebar_tags")


def _compute_popular_rows() -> list[dict]:
    """The 24h window scan — single SQL unnest + JOIN tag (excludes type 0,
    deleted posts, and held posts)."""
    cutoff = timezone.now() - timedelta(days=1)
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT t.name, COUNT(*)::int AS cnt, t.tag_type
            FROM "post" p
            CROSS JOIN LATERAL unnest(p.tag_array) AS u(tag_name)
            JOIN tag t ON t.name = u.tag_name
            WHERE p.created_at >= %s
              AND p.status <> %s
              AND NOT p.is_held
              AND t.tag_type <> %s
            GROUP BY t.name, t.tag_type
            ORDER BY cnt DESC, t.name ASC
            LIMIT 25
            """,
            [cutoff, Post.STATUS_DELETED, Tag.TYPE_GENERAL],
        )
        return [
            {"name": name, "post_count": cnt, "tag_type": tag_type}
            for name, cnt, tag_type in cur.fetchall()
        ]


def _popular_sidebar_tags(search_tags: str = "") -> list[dict]:
    """Top 25 popular tags from the last 24 hours, shared via Redis cache
    plus short in-process TTL cache."""
    from django.core.cache import cache

    ttl = _popular_tags_cache_ttl()
    l1_ttl = min(ttl, 30)
    now = time_mod.monotonic()
    if ttl > 0:
        hit = _popular_tags_cache.get("rows")
        if hit is not None and now - hit[0] < l1_ttl:
            rows = hit[1]
        else:
            cached = cache.get("youjo:popular_sidebar_tags")
            if cached is not None:
                rows = cached
            else:
                rows = _compute_popular_rows()
                cache.set("youjo:popular_sidebar_tags", rows, ttl)
            _popular_tags_cache["rows"] = (now, rows)
    else:
        rows = _compute_popular_rows()
    return _shape_sidebar(rows, search_tags)


def _query_sidebar_tags(sq: SearchQuery, search_tags: str = "") -> list[dict]:
    """Sidebar for a non-empty search (Moebooru ``post/_tags.html.erb``):
    excluded tags (``-`` prefix), included/union tags, plus related tags
    from ``Tag.find_related`` (excluding already listed tags)."""
    excluded = list(sq.excluded)
    included = list(dict.fromkeys(sq.required + sq.optional))
    related_names: list[str] = []
    if included:
        seen = set(excluded) | set(included)
        for pair in Tag.find_related(included):
            tname = pair[0] if isinstance(pair, (list, tuple)) and pair else str(pair)
            if tname and tname not in seen:
                seen.add(tname)
                related_names.append(tname)
                if len(related_names) >= 25:
                    break
    names = set(excluded) | set(included) | set(related_names)
    if not names:
        return []
    by_name = {
        t["name"]: t
        for t in Tag.objects.filter(name__in=names).values(
            "name", "post_count", "tag_type"
        )
    }

    def row(name: str, lookup: str | None = None) -> dict:
        t = by_name.get(lookup or name)
        return {
            "name": name,
            "post_count": t["post_count"] if t else 0,
            "tag_type": t["tag_type"] if t else Tag.TYPE_GENERAL,
        }

    # excluded group first (Moebooru renders tag_links(:exclude) before
    # :include, then Tag.find_related), each group type-sorted
    return (
        _shape_sidebar([row(f"-{n}", n) for n in excluded], search_tags)
        + _shape_sidebar([row(n) for n in included], search_tags)
        + _shape_sidebar([row(n) for n in related_names], search_tags)
    )


def _sidebar_tags(sq: SearchQuery, tags_query: str) -> list[dict]:
    """Flat ``sidebar_tags`` context list for the unified <h5>Tags</h5>
    block (single list, Moebooru type order, one row per tag)."""
    if (tags_query or "").strip():
        return _query_sidebar_tags(sq, tags_query)
    return _popular_sidebar_tags(tags_query)


def _pager_url(request, page: int) -> str:
    params = {k: v for k, v in request.GET.items() if k != "page"}
    params["page"] = str(page)
    return f"/?{urlencode(params)}"


_PG_INT32_MAX = 2_147_483_647
_PG_INT32_MIN = -2_147_483_648
_PG_INT64_MAX = (1 << 63) - 1


def _safe_pos_int(raw: str | None, *, max_val: int = _PG_INT64_MAX) -> int | None:
    """Parse a positive ASCII decimal integer bounded to ``[1, max_val]``.

    Guards against Unicode digits passing ``str.isdigit()``, Python 3.11+
    4300-digit ``int()`` ``ValueError``, and PostgreSQL integer overflow
    ``DataError``.
    """
    s = (raw or "").strip()
    if not (s and s.isascii() and s.isdigit()):
        return None
    stripped = s.lstrip("0")
    if not stripped or len(stripped) > 19:
        return None
    val = int(stripped)
    return val if 1 <= val <= max_val else None


def _safe_int(
    raw: str | None,
    *,
    min_val: int = _PG_INT32_MIN,
    max_val: int = _PG_INT32_MAX,
) -> int | None:
    """Parse a signed ASCII decimal integer bounded to ``[min_val, max_val]``."""
    s = (raw or "").strip()
    if not s:
        return None
    neg = s.startswith("-")
    digits = s[1:] if neg else s
    if not (digits and digits.isascii() and digits.isdigit()):
        return None
    stripped = digits.lstrip("0") or "0"
    if len(stripped) > 19:
        return None
    val = -int(stripped) if neg else int(stripped)
    return val if min_val <= val <= max_val else None


def index(request):
    sq, error = _parse_query(request)
    tags_query = request.GET.get("tags", "")
    try:
        before_id, page = parse_page_param(request.GET.get("page"))
    except SearchError as exc:
        return render(request, "booru_ui/error.html", {"error": str(exc)}, status=400)
    raw_limit = request.GET.get("limit")
    if raw_limit is not None and str(raw_limit).strip() != "":
        parsed_limit = _safe_int(str(raw_limit), min_val=1, max_val=MAX_PAGE_SIZE)
        if parsed_limit is None:
            # Clamp invalid/out-of-range limit safely instead of raising ValueError 500
            parsed_any = _safe_int(str(raw_limit))
            limit = max(1, min(parsed_any, MAX_PAGE_SIZE)) if parsed_any is not None else UI_PAGE_SIZE
        else:
            limit = parsed_limit
    else:
        limit = UI_PAGE_SIZE

    # same deleted bypass as the JSON API: an explicit id: form or a
    # deleted:/status:deleted query surfaces deleted posts; posts with
    # is_shown_in_index off stay hidden from the default index (Moebooru
    # Post.visible). An explicit shown: query overrides the default
    # visibility filter (shown:only must be able to find hidden posts).
    qs = Post.objects.all()
    if not (sq.id_specified or sq.include_deleted):
        qs = qs.exclude(status=Post.STATUS_DELETED)
        if not sq.shown_specified:
            qs = qs.filter(is_shown_in_index=True)
        if not sq.holds_specified:
            qs = qs.filter(is_held=False)
    qs = sq.apply(qs)

    # Moebooru applies the tag blacklist CLIENT-side only (post.js
    # init_blacklisted/apply_blacklists): post#index has no blacklist
    # filter, every cell is rendered with the .javascript-hide class and
    # the JS un-hides the posts that don't match (the sidebar count then
    # works; with JS disabled nothing is hidden, as in Moebooru).
    total = search_total_estimate(sq)
    if total is None:
        total = bounded_count(qs)  # exact up to 10,000; avoids full 1M-row COUNT(*)

    items, has_more = page_items(
        qs.select_related("creator", "flag_detail", "flag_detail__user"),
        limit,
        page=page,
        before_id=before_id,
        keyset_ok=(sq.ordering == ["-id"]),
    )
    total_pages = max(1, -(-total // limit)) if total else 1

    searching_pool = None
    if isinstance(sq.pool, int):
        searching_pool = Pool.objects.filter(id=sq.pool).first()

    # Moebooru ambiguous tags notice + "Maybe you meant:" suggestions
    searched_plain = list(dict.fromkeys(sq.required + sq.optional))
    ambiguous_tags: list[str] = []
    if searched_plain:
        ambiguous_tags = list(
            Tag.objects.filter(name__in=searched_plain, ambiguous=True)
            .order_by("name")
            .values_list("name", flat=True)
        )
    tag_suggestions: list[dict] = []
    if total == 0 and len(searched_plain) == 1:
        needle = searched_plain[0]
        if len(needle) >= 2:
            escaped_needle = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            sugg_qs = (
                Tag.objects.filter(name__ilike=f"%{escaped_needle}%", post_count__gt=0)
                .exclude(name=needle)
                .order_by("-post_count")[:5]
            )
            tag_suggestions = [
                {
                    "name": t.name,
                    "display": t.name.replace("_", " "),
                    "tag_type_name": Tag.type_name(t.tag_type),
                }
                for t in sugg_qs
            ]

    posts_meta = _serialize_posts_hover_meta(items)

    # Moebooru post/index.html.erb: preload next page's preview thumbnails
    # via <script class="js-preload-posts" type="application/json">.
    # Skip for order:random to avoid a wasted second ORDER BY RANDOM() sort.
    preload_posts: list[dict] = []
    if has_more and sq.ordering != ORDER_RANDOM:
        next_slice_qs = qs.only("id", "md5")
        if before_id is not None and sq.ordering == ["-id"] and items:
            next_rows = list(
                next_slice_qs.filter(id__lt=items[-1].id).values("id", "md5")[:limit]
            )
        else:
            offset = page * limit
            next_rows = list(next_slice_qs.values("id", "md5")[offset:offset + limit])
        preload_posts = [
            {
                "id": r["id"],
                "url": f"{settings.MEDIA_URL}preview/{r['md5'][:2]}/{r['md5']}.webp",
            }
            for r in next_rows
        ]

    eff_page = 1 if before_id is not None else page
    eff_total_pages = max(total_pages, eff_page + 1) if has_more else total_pages
    if before_id is not None and items:
        next_params = request.GET.copy()
        next_params["page"] = f"b{items[-1].id}"
        next_url = "/?" + next_params.urlencode()
    else:
        next_url = _pager_url(request, page + 1)
    resp = render(request, "booru_ui/index.html", {
        "posts": items,
        "posts_meta": posts_meta,
        "preload_posts": preload_posts,
        "searching_pool": searching_pool,
        "ambiguous_tags": ambiguous_tags,
        "tag_suggestions": tag_suggestions,
        "tags_query": tags_query,
        "browse_href": _browse_href(tags_query),
        "error": error,
        "total": total,
        "page": eff_page,
        "before_id": before_id,
        "total_pages": eff_total_pages,
        "has_more": has_more,
        "can_prev": (before_id is None and page > 1),
        "can_next": has_more,
        "prev_url": _pager_url(request, page - 1),
        "next_url": next_url,
        "page_links": _page_links(
            eff_page, eff_total_pages, lambda n: _pager_url(request, n)
        ),
        "first_url": _pager_url(request, 1),
        "last_url": _pager_url(request, eff_total_pages),
        "sidebar_tags": _sidebar_tags(sq, tags_query),
    })
    # Persist scratch search in a lightweight cookie (never mutating the DB
    # session on anonymous/bot GETs) only when the value actually changed.
    prev_scratch = request.COOKIES.get(SCRATCH_SEARCH_KEY, "")
    clean_query = tags_query if tags_query.strip() else ""
    if clean_query and clean_query != prev_scratch:
        resp.set_cookie(
            SCRATCH_SEARCH_KEY, clean_query[:512],
            secure=not settings.DEBUG, samesite="Lax",
        )
    elif not clean_query and prev_scratch:
        resp.delete_cookie(SCRATCH_SEARCH_KEY, samesite="Lax")
    return resp


def _serialize_posts_hover_meta(posts) -> dict:
    """Compact metadata payload powering Moebooru's hover overlay (.post-hover),
    PostModeMenu, and QuickEdit.

    Non-general tag types are deduplicated once at the top level (general tags
    are omitted because JS defaults unknown tags to ``"general"``), cutting the
    inline ``posts-hover-data`` JSON script by ~70–80%.
    """
    all_tags: set[str] = set()
    for p in posts:
        all_tags.update(p.tag_list)
    non_general_types = {
        t["name"]: Tag.type_name(t["tag_type"])
        for t in Tag.objects.filter(name__in=all_tags)
        .exclude(tag_type=Tag.TYPE_GENERAL)
        .values("name", "tag_type")
    } if all_tags else {}
    out: dict[str, dict] = {}
    for p in posts:
        flag = getattr(p, "flag_detail", None)
        entry: dict = {
            "id": p.id,
            "tags": p.cached_tags,
            "score": p.score,
            "rating": p.rating,
            "width": p.width,
            "height": p.height,
            "file_size": p.file_size,
            "file_ext": p.file_ext,
            "status": p.status,
            "parent_id": p.parent_id,
            "has_children": bool(p.has_children),
            "creator": p.creator.username if p.creator_id else "Anonymous",
        }
        if flag is not None:
            entry["flag_reason"] = flag.reason
            entry["flag_by"] = flag.flagged_by
        out[str(p.id)] = entry
    return {"tag_types": non_general_types, "posts": out}


def post_random(request):
    """Moebooru ``post#random`` — O(log N) random active post probe."""
    import random
    from django.db.models import Max, Min

    qs = Post.objects.filter(
        status=Post.STATUS_ACTIVE, is_shown_in_index=True, is_held=False
    )
    bounds = qs.aggregate(lo=Min("id"), hi=Max("id"))
    lo, hi = bounds["lo"], bounds["hi"]
    if lo is None or hi is None:
        return redirect("/")
    pick = random.randint(lo, hi)
    post_id = (
        qs.filter(id__gte=pick).order_by("id").values_list("id", flat=True).first()
        or qs.order_by("id").values_list("id", flat=True).first()
    )
    return redirect(f"/post/{post_id}/" if post_id else "/")


@auth.level_required(LEVEL_CONTRIBUTOR)
@require_POST
def post_reparent(request, post_id: int):
    """Moebooru ``Post.reparent_post`` — make this post the parent of its
    former parent and all siblings."""
    user = request.user
    post = Post.objects.filter(id=post_id).first()
    if post is None:
        raise Http404("post not found")
    old_parent_id = post.parent_id
    if old_parent_id is None:
        if _wants_json(request):
            return JsonResponse({"success": False, "reason": "Post has no parent"}, status=400)
        return redirect(f"/post/{post.id}/")
    old_parent = Post.objects.filter(id=old_parent_id).first()
    if old_parent is None:
        if _wants_json(request):
            return JsonResponse({"success": False, "reason": "Parent not found"}, status=404)
        return redirect(f"/post/{post.id}/")

    grandparent_id = old_parent.parent_id
    siblings = list(
        Post.objects.filter(parent_id=old_parent.id).exclude(id=post.id)
    )
    snap_post = snapshot_post_history(post)
    snap_old = snapshot_post_history(old_parent)

    set_post_parent(post, grandparent_id)
    post.save(update_fields=["parent"])
    set_post_parent(old_parent, post.id)
    old_parent.save(update_fields=["parent"])
    for sib in siblings:
        snap_sib = snapshot_post_history(sib)
        set_post_parent(sib, post.id)
        sib.save(update_fields=["parent"])
        log_post_history(sib, user, snap_sib)
    log_post_history(post, user, snap_post)
    log_post_history(old_parent, user, snap_old)

    if _wants_json(request):
        return JsonResponse({"success": True, "post_id": post.id})
    return redirect(f"/post/{post.id}/?notice=Parent updated")


def _wants_json(request) -> bool:
    accept = request.headers.get("Accept") or ""
    return (
        request.path.endswith(".json")
        or "application/json" in accept
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )


def query_error(request):
    return render(request, "booru_ui/error.html", {"error": request.GET.get("error", "")},
                  status=400)


def help_ratings(request):
    return render(request, "booru_ui/help_ratings.html",
                  {"sidebar_tags": _popular_sidebar_tags()})


def help_tags(request):
    return render(request, "booru_ui/help_tags.html",
                  {"sidebar_tags": _popular_sidebar_tags()})


# ---------------------------------------------------------------------------
# Help section (Moebooru HelpController) — youjo-accurate content.
# Moebooru's own help pages predate several features and describe things
# youjo does not have (dmail, invites, tag scripts, bookmarklets, the
# Firefox extension, IRC, trac, mass tag edit), so the pages here are
# rewritten against what youjo actually does.
# ---------------------------------------------------------------------------

def help_index(request):
    """``help#index`` — the help landing page: a link list of every help
    topic that exists on youjo."""
    return render(request, "booru_ui/help_index.html")


# topic → template; content pages are static (no sidebar context).
_HELP_TOPICS = {
    "about": "booru_ui/help_about.html",
    "api": "booru_ui/help_api.html",
    "cheatsheet": "booru_ui/help_cheatsheet.html",
    "comments": "booru_ui/help_comments.html",
    "dmail": "booru_ui/help_dmail.html",
    "dtext": "booru_ui/help_dtext.html",
    "faq": "booru_ui/help_faq.html",
    "favorites": "booru_ui/help_favorites.html",
    "forum": "booru_ui/help_forum.html",
    "image_sampling": "booru_ui/help_image_sampling.html",
    "notes": "booru_ui/help_notes.html",
    "pools": "booru_ui/help_pools.html",
    "post_relationships": "booru_ui/help_post_relationships.html",
    "posts": "booru_ui/help_posts.html",
    "start": "booru_ui/help_start.html",
    "users": "booru_ui/help_users.html",
    "voting": "booru_ui/help_voting.html",
    "wiki": "booru_ui/help_wiki.html",
}


def help_page(request, topic: str):
    """``help#show`` — a static help topic (unknown topics 404)."""
    template = _HELP_TOPICS.get(topic)
    if template is None:
        raise Http404("help page not found")
    return render(request, template)


def help_bookmarklet(request):
    """``help#show`` (bookmarklet, Moebooru ``help/bookmarklet.en.html.erb``).

    The only help page with a per-request value: the bookmarkable
    ``javascript:`` link embeds the upload URL of *this* host, so it is
    routed as a literal (the ``help_page`` catch-all is static)."""
    return render(request, "booru_ui/help_bookmarklet.html", {
        "upload_url": request.build_absolute_uri("/upload/"),
    })


def help_mass_tag_edit(request):
    """``help#mass_tag_edit`` — literal help route for mass tag editing."""
    return render(request, "booru_ui/help_mass_tag_edit.html")


def help_tag_scripts(request):
    """``help#tag_scripts`` — literal help route for tag scripts."""
    return render(request, "booru_ui/help_tag_scripts.html")


def static_opensearch(request):
    """Moebooru ``static#opensearch`` — OpenSearch XML description."""
    from django.utils.html import escape

    app_name = escape(getattr(settings, "APP_NAME", "youjo"))
    search_url = escape(request.build_absolute_uri("/")) + "?tags={searchTerms}"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">\n'
        f"  <ShortName>{app_name}</ShortName>\n"
        f"  <Description>Search images in {app_name} image board.</Description>\n"
        "  <AdultContent>1</AdultContent>\n"
        f'  <Url type="text/html" template="{search_url}" />\n'
        "</OpenSearchDescription>\n"
    )
    return HttpResponse(
        xml, content_type="application/opensearchdescription+xml; charset=utf-8"
    )


# ---------------------------------------------------------------------------
# Accounts — Moebooru ``UserController`` port
#   home / login / logout / signup / show / edit / change_password /
#   change_email / blocked_users
# ---------------------------------------------------------------------------

def user_home(request):
    """``user#home`` — the "My Account" page."""
    user = auth.get_current_user(request)
    profile = auth.get_profile(user)
    return render(request, "booru_ui/user/home.html", {
        "user": user,
        "profile": profile,
        "notice": request.GET.get("notice", ""),
        "sidebar_tags": _popular_sidebar_tags(),
    })


def _safe_redirect_url(request, url: str | None, default: str) -> str:
    """Return ``url`` only if it is a safe relative same-site path (rejects
    protocol-relative ``//``, backslash-normalized ``/\\``, scheme-bearing
    URLs, and control characters); otherwise return ``default``."""
    from django.utils.http import url_has_allowed_host_and_scheme

    if not url or not isinstance(url, str):
        return default
    if any(ord(ch) < 32 for ch in url):
        return default
    if not url.startswith("/") or url.startswith(("//", "/\\")):
        return default
    if not url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()}, require_https=False
    ):
        return default
    return url


def user_login(request):
    """``user#login`` + ``user#authenticate``.

    Moebooru semantics: case-insensitive name, ``url`` redirect param
    (must be same-site), blocked accounts refused.
    """
    error = ""
    if request.method == "POST":
        name = (request.POST.get("user[name]") or "").strip()
        password = request.POST.get("user[password]") or ""
        url_param = request.POST.get("url") or ""

        # brute-force budget (per client IP + account, Moebooru has none
        # of this): wrong passwords accumulate, a success clears, and a
        # spent budget refuses attempts before any password check runs
        ip = client_ip(request)
        if name and (
            ratelimit.is_limited("login", ip, name)
            or ratelimit.is_limited("login_ip", ip)
        ):
            error = ("Too many failed sign-in attempts. Please wait a "
                     "few minutes and try again.")
        else:
            user = auth.find_user_by_name(name)
            profile = auth.get_profile(user) if user else None
            ban = auth.active_ban(profile) if profile else None
            if user is not None and (
                not user.is_active
                or ban is not None
                or (profile is not None and LEVEL_UNACTIVATED < profile.level < LEVEL_MEMBER)
            ):
                error = "This account is blocked."
            elif user is not None and user.check_password(password):
                if profile is not None and profile.level <= LEVEL_UNACTIVATED:
                    error = (
                        "Your account has not been activated yet. Please check "
                        "your email or request a new confirmation email."
                    )
                else:
                    ratelimit.clear("login", ip, name)
                    auth.login_user(request, user)
                    return HttpResponseRedirect(
                        _safe_redirect_url(request, url_param, "/account/")
                    )
            else:
                if name:
                    ratelimit.record("login", ip, name)
                    ratelimit.record("login_ip", ip)
                error = "Failed to sign in."

    return render(request, "booru_ui/user/login.html", {
        "error": error,
        # Moebooru respond_to_success/error land on login with a flash;
        # youjo carries the message as ?notice= (see reset_password).
        "notice": request.GET.get("notice", ""),
        "url_param": request.POST.get("url") or request.GET.get("url") or "",
        "sidebar_tags": _popular_sidebar_tags(),
    })


@require_POST
def user_logout(request):
    """``user#logout``."""
    auth.logout_user(request)
    resp = redirect("/account/?notice=You are now logged out")
    for cookie_name in ("user_id", "has_mail", "mod_pending", "my_tags", "recent_tags"):
        resp.delete_cookie(cookie_name)
    return resp


def user_check(request):
    """Moebooru ``user#check`` (POST, public) — the JSON credential
    check of Moebooru's login popup.

    Unknown user → ``response: "unknown-user"`` (``exists: false``).
    Known user → ``exists: true`` plus ``id``/``name``/``no_email``
    (returned even without a password, "for UI cosmetics"), then the
    password is verified: ``wrong-password``, or on success the session
    is established (Moebooru ``save_cookies``) and
    ``response: "success"``.

    youjo modernizations: ``pass_hash`` is not returned (Moebooru's is
    the SHA1 credential hash its JS cookie scheme consumes; youjo's
    stored hash is a PBKDF2 string and must not be served). Blocked
    accounts are not refused here (Moebooru parity — the password is
    simply verified; every login-required page then refuses the
    blocked session with 403, like Moebooru's ``blocked_only``).
    """
    if request.method != "POST":
        raise Http404("no such route")

    username = request.POST.get("username") or ""
    password = request.POST.get("password") or ""
    ip = client_ip(request)

    # enumeration/brute-force budgets (Moebooru has none of this): a
    # per-IP cap on EVERY check (this endpoint is a username-existence
    # oracle — 200/15min bounds how many names one client can probe) and
    # a per-account cap on wrong passwords. Blocked clients get the
    # unknown-user shape, so the limit itself leaks nothing.
    if username and (
        ratelimit.is_limited("check_ip", ip)
        or ratelimit.is_limited("check_name", ip, username)
    ):
        return JsonResponse({
            "message": "User does not exist",
            "success": True,
            "response": "unknown-user",
            "exists": False,
            "name": username,
        })

    user = auth.find_user_by_name(username)
    if user is None:
        ratelimit.record("check_ip", ip)
        return JsonResponse({
            "message": "User does not exist",
            "success": True,
            "response": "unknown-user",
            "exists": False,
            "name": username,
        })

    profile = auth.get_profile(user)
    ret = {
        "exists": True,
        "id": user.id,
        "name": user.username,
        "no_email": not (user.email or "").strip(),
    }
    if not user.check_password(password):
        ratelimit.record("check_ip", ip)
        ratelimit.record("check_name", ip, username)
        return JsonResponse({
            "message": "Wrong password",
            "success": True,
            "response": "wrong-password",
            **ret,
        })
    if (
        not user.is_active
        or auth.active_ban(profile) is not None
        or (LEVEL_UNACTIVATED < profile.level < LEVEL_MEMBER)
    ):
        return JsonResponse({
            "message": "This account is blocked.",
            "success": False,
            "response": "blocked",
            **ret,
        })
    if profile.level <= LEVEL_UNACTIVATED:
        return JsonResponse({
            "message": (
                "Your account has not been activated yet. Please check your "
                "email or request a new confirmation email."
            ),
            "success": False,
            "response": "unactivated",
            **ret,
        })
    # Moebooru save_cookies: a successful check establishes the session
    ratelimit.clear("check_name", ip, username)
    auth.login_user(request, user)
    return JsonResponse({
        "message": "Successful",
        "success": True,
        "response": "success",
        **ret,
        # Moebooru user_info_cookie: "id;level;use_browser"
        "user_info": (
            f"{user.id};{profile.level};"
            f"{1 if profile.use_browser else 0}"
        ),
    })


@auth.login_required
def user_authenticate(request):
    """Moebooru ``user#authenticate`` (POST/PUT, logged-in) — the second
    step of the JS login flow: the session is (re)saved and the client
    is handed back the redirect target. ``url`` must be same-site
    (Moebooru checks the leading ``/``; youjo also rejects protocol-
    relative ``//`` targets, like ``user_login``); anything else goes
    home. JSON (``.json`` path or an ``application/json`` Accept
    header): the ``respond_to_success("You are now logged in")``
    payload; HTML: a redirect to the target."""
    if request.method not in ("POST", "PUT"):
        raise Http404("no such route")

    if request.method == "POST":
        data = request.POST
    else:
        # PUT: Django only parses request.POST for POST requests
        from django.http import QueryDict

        data = QueryDict(
            request.body.decode("utf-8", errors="replace"),
            encoding=settings.DEFAULT_CHARSET,
        )

    url_param = _safe_redirect_url(request, data.get("url") or "", "/account/")

    if request.path.endswith(".json") or "application/json" in (
        request.headers.get("Accept") or ""
    ):
        return JsonResponse({
            "message": "You are now logged in",
            "success": True,
        })
    return redirect(url_param)


def user_autocomplete_name(request):
    """Moebooru ``user#autocomplete_name`` (GET, public) — username
    completion: at least 2 characters, names containing the term
    (case-insensitive, LIKE-escaped), top 20 by length then name.
    JSON: a bare array of names (Moebooru ``render json: @users``)."""
    if request.method != "GET":
        raise Http404("no such route")

    keyword = request.GET.get("term") or ""
    if len(keyword) < 2:
        # safe=False: Moebooru renders a bare JSON array, not an object
        return JsonResponse([], safe=False)

    # Moebooru String#to_escaped_for_sql_like around "*term*"
    escaped = (
        keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    names = list(
        User.objects
        .annotate(_len=Length("username"))
        .filter(username__ilike=f"%{escaped}%")
        .order_by("_len", "username")
        .values_list("username", flat=True)[:20]
    )
    # safe=False: Moebooru renders a bare JSON array, not an object
    return JsonResponse(names, safe=False)


def user_signup(request):
    """``user#signup`` + ``user#create`` — open registration.

    When ``settings.ENABLE_ACCOUNT_EMAIL_ACTIVATION`` is off (default), new
    accounts start at ``starting_level`` (Member, 20) and are signed in
    immediately. When enabled, an email address is required, the account
    starts at ``LEVEL_UNACTIVATED`` (0), and an activation email is sent.
    """
    errors: list[str] = []
    require_activation = bool(
        getattr(settings, "ENABLE_ACCOUNT_EMAIL_ACTIVATION", False)
    )
    if request.method == "POST":
        name = (request.POST.get("user[name]") or "").strip()
        email = (request.POST.get("user[email]") or "").strip()
        password = request.POST.get("user[password]") or ""
        confirmation = request.POST.get("user[password_confirmation]") or ""

        if not _USERNAME_RE.match(name):
            errors.append("Name must be 3-25 characters, letters, digits and underscores only.")
        elif name.lower() in _RESERVED_USERNAMES:
            errors.append("That name is reserved.")
        elif auth.find_user_by_name(name) is not None:
            errors.append("That name is already taken.")
        if len(password) < 5:
            errors.append("Password must be at least five characters.")
        if password != confirmation:
            errors.append("Password confirmation does not match.")
        if require_activation and not email:
            errors.append("Email address is required for account activation.")
        if email:
            # full RFC check (the old "@" substring test admitted CRLF
            # "emails" that later 500'd the password-reset path)
            from django.core.exceptions import ValidationError
            from django.core.validators import validate_email

            try:
                validate_email(email)
            except ValidationError:
                errors.append("Email address is invalid.")

        if not errors:
            # account-spam budget per client IP (only validated signups
            # count — a failed form creates no row, so it is free)
            ip = client_ip(request)
            if ratelimit.is_limited("signup_ip", ip):
                errors.append(
                    "Too many signups from your address. Please wait a "
                    "few minutes and try again."
                )
            else:
                ratelimit.record("signup_ip", ip)
                user = User.objects.create_user(
                    username=name, email=email, password=password
                )
                if require_activation:
                    import logging
                    from booru_core import mailer

                    prof = auth.get_profile(user)
                    prof.level = LEVEL_UNACTIVATED
                    prof.save(update_fields=["level"])
                    token = mailer.confirmation_hash(user)
                    activate_url = mailer.site_url(
                        request, f"/user/activate_user/?hash={token}"
                    )
                    try:
                        mailer.send_confirmation_email(
                            user, activate_url=activate_url
                        )
                    except Exception:
                        logging.getLogger(__name__).exception(
                            "Failed sending confirmation email for user %s", user.id
                        )
                    return redirect(
                        "/login/?notice=Account created. Please check your email to activate your account."
                    )
                # post_save signal created the profile at STARTING_LEVEL.
                auth.login_user(request, user)
                return redirect("/account/?notice=New account created")

    return render(request, "booru_ui/user/signup.html", {
        "errors": errors,
        "require_activation": require_activation,
        "sidebar_tags": _popular_sidebar_tags(),
    })


def user_activate_user(request):
    """Moebooru ``user#activate_user``: activate an unactivated account via
    O(1) signed, expiring confirmation token."""
    from booru_core import mailer

    ip = client_ip(request)
    if ratelimit.is_limited("activate_ip", ip):
        return redirect("/account/?notice=Too+many+attempts.+Please+wait+and+try+again.")

    token = (request.GET.get("hash") or request.POST.get("hash") or "").strip()
    notice = "Invalid confirmation code"
    if token:
        ratelimit.record("activate_ip", ip)
        uid = mailer.parse_confirmation_uid(token)
        cand = (
            User.objects.filter(
                id=uid, is_active=True, profile__level=LEVEL_UNACTIVATED
            )
            .select_related("profile")
            .first()
            if uid is not None
            else None
        )
        if (
            cand is not None
            and auth.active_ban(cand.profile) is None
            and mailer.verify_confirmation_hash(cand, token)
        ):
            cand.profile.level = STARTING_LEVEL
            cand.profile.save(update_fields=["level"])
            notice = "Account has been activated"
    return redirect(f"/account/?notice={quote(notice)}")


def user_resend_confirmation(request):
    """Moebooru ``user#resend_confirmation``: re-send confirmation email for
    an unactivated account (rate-limited, anti-enumeration notice)."""
    import logging
    from booru_core import mailer

    _generic_notice = (
        "If an unactivated account exists for that email, a confirmation email "
        "has been sent."
    )
    if request.method == "POST":
        email = (request.POST.get("email") or "").strip()
        ip = client_ip(request)
        if ratelimit.is_limited("resend_confirm_ip", ip) or (
            email and ratelimit.is_limited("resend_confirm_email", ip, email)
        ):
            return redirect(
                "/account/?notice=Too+many+confirmation+requests.+Please+wait+and+try+again."
            )
        ratelimit.record("resend_confirm_ip", ip)
        if email:
            ratelimit.record("resend_confirm_email", ip, email)
        user = (
            User.objects.filter(
                email__iexact=email,
                is_active=True,
                profile__level=LEVEL_UNACTIVATED,
            )
            .select_related("profile")
            .order_by("-id")
            .first()
            if email
            else None
        )
        if user is not None and auth.active_ban(user.profile) is None:
            token = mailer.confirmation_hash(user)
            activate_url = mailer.site_url(
                request, f"/user/activate_user/?hash={token}"
            )
            try:
                mailer.send_confirmation_email(user, activate_url=activate_url)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Failed resending confirmation email for user %s", user.id
                )
        return redirect(f"/account/?notice={quote(_generic_notice)}")

    return render(request, "booru_ui/user/resend_confirmation.html", {
        "sidebar_tags": _popular_sidebar_tags(),
    })


USERS_PER_PAGE = 20  # Moebooru user#index: 20/page


def user_index(request):
    """``user#index`` — the user listing (Moebooru parity): name/level
    filters, Name/Posts/Notes/Date ordering, per-user post & note stats,
    20/page. Open to everyone (Moebooru gates nothing on this action)."""
    from django.db.models.functions import Lower

    name = (request.GET.get("name") or "").strip()
    level = (request.GET.get("level") or "any").strip()
    order = (request.GET.get("order") or "date").strip()
    user_id = (request.GET.get("id") or "").strip()

    base_qs = UserProfile.objects.all()
    if name:
        base_qs = base_qs.filter(user__username__icontains=name)
    if level != "any":
        parsed_level = _safe_int(level)
        if parsed_level is not None:
            base_qs = base_qs.filter(level=parsed_level)
    parsed_uid = _safe_pos_int(user_id)
    if parsed_uid is not None:
        base_qs = base_qs.filter(user_id=parsed_uid)

    page = _page_param(request)
    total = base_qs.count()
    total_pages = max(1, -(-total // USERS_PER_PAGE))

    # Avoid multi-table Cartesian join (user__posts x user__note_versions):
    # only annotate the single ordered relation when sorting by posts/notes,
    # then compute all per-user stats for the 20 page rows in 2 small GROUP BYs.
    qs = base_qs.select_related("user", "invited_by")
    if order == "name":
        qs = qs.order_by(Lower("user__username"), "id")
    elif order == "posts":
        qs = qs.annotate(_ord_posts=Count("user__posts")).order_by("-_ord_posts", "id")
    elif order == "notes":
        qs = qs.annotate(_ord_notes=Count("user__note_versions")).order_by("-_ord_notes", "id")
    else:  # "date" — Moebooru default: id DESC
        qs = qs.order_by("-id")

    # Slice directly using clamped page so OFFSET queries stay bounded
    # without collapsing high-page queries to OFFSET 0.
    users = list(qs[(page - 1) * USERS_PER_PAGE:page * USERS_PER_PAGE + 1])
    has_more = len(users) == USERS_PER_PAGE + 1
    users = users[:USERS_PER_PAGE]

    page_user_ids = [up.user_id for up in users]
    post_stats: dict[int, dict] = {}
    note_stats: dict[int, int] = {}
    if page_user_ids:
        for row in (
            Post.objects.filter(creator_id__in=page_user_ids)
            .values("creator_id")
            .annotate(
                post_count=Count("id"),
                deleted_count=Count("id", filter=Q(status=Post.STATUS_DELETED)),
                pos_count=Count("id", filter=Q(status=Post.STATUS_ACTIVE, score__gt=1)),
                neg_count=Count("id", filter=Q(status=Post.STATUS_ACTIVE, score__lt=-1)),
            )
        ):
            post_stats[row["creator_id"]] = row
        note_stats = dict(
            NoteVersion.objects.filter(author_id__in=page_user_ids)
            .values("author_id")
            .annotate(n=Count("id"))
            .values_list("author_id", "n")
        )

    # Moebooru shows Pos/Neg percentages only for users with > 100 posts;
    # the denominator is the *total* post count.
    for up in users:
        ps = post_stats.get(up.user_id)
        up.post_count = ps["post_count"] if ps else 0
        up.deleted_count = ps["deleted_count"] if ps else 0
        up.pos_count = ps["pos_count"] if ps else 0
        up.neg_count = ps["neg_count"] if ps else 0
        up.note_count = note_stats.get(up.user_id, 0)
        up.level_name = LEVEL_NAMES.get(up.level, str(up.level))
        up.show_pct = up.post_count > 100
        if up.show_pct:
            up.pos_pct = round(100.0 * up.pos_count / up.post_count)
            up.neg_pct = round(100.0 * up.neg_count / up.post_count)
        else:
            up.pos_pct = 0
            up.neg_pct = 0

    def _user_page_url(p: int) -> str:
        params = []
        if name:
            params.append(f"name={quote(name)}")
        if level != "any":
            params.append(f"level={quote(level)}")
        if order:
            params.append(f"order={quote(order)}")
        if user_id:
            params.append(f"id={quote(user_id)}")
        params.append(f"page={p}")
        return "/user/?" + "&".join(params)

    eff_page = min(page, total_pages)
    return render(request, "booru_ui/user/index.html", {
        "users": users,
        "name": name,
        "level": level,
        "order": order,
        "page": page,
        "has_more": has_more,
        "can_prev": page > 1,
        "can_next": has_more,
        "prev_url": _user_page_url(page - 1) if page > 1 else None,
        "next_url": _user_page_url(page + 1) if has_more else None,
        "page_links": _page_links(eff_page, total_pages, _user_page_url),
        "level_choices": sorted(LEVEL_NAMES.items()),
    })


def user_show(request, name: str):
    """``user#show`` — a user's profile page (own or someone else's).

    Moebooru layout: left stats table (join date, level, subscriptions,
    posts, deleted posts, votes as a ★1/★2/★3 row, comments, edits,
    tag edits, note edits, wiki edits, forum posts), right tag table
    (favorite artists/copyrights/characters/tags, uploaded
    tags/artists/copyrights/characters/circles), then the post strips —
    tag subscriptions, favourites, uploads (yande.re order).
    """
    from booru_core.models import ForumPost

    user = auth.find_user_by_name(name)
    if user is None:
        raise Http404("user not found")
    profile = auth.get_profile(user)
    viewer = auth.get_current_user(request)
    viewer_profile = auth.get_profile(viewer)

    post_agg = Post.objects.filter(creator=user).aggregate(
        total=Count("id"),
        deleted=Count("id", filter=Q(status=Post.STATUS_DELETED)),
    )
    posts_total = post_agg["total"]
    posts_deleted = post_agg["deleted"]
    comments_total = Comment.objects.filter(author=user, deleted=False).count()
    wiki_edits_total = WikiPageVersion.objects.filter(user=user).count()
    # Votes as a ★1/★2/★3 row (Moebooru user#show): single GROUP BY score.
    from urllib.parse import quote

    raw_vote_counts = dict(
        PostVote.objects.filter(user=user, score__in=(1, 2, 3))
        .values("score")
        .annotate(n=Count("id"))
        .values_list("score", "n")
    )
    vote_counts = {score: raw_vote_counts.get(score, 0) for score in (1, 2, 3)}
    vote_stars = [
        {
            "score": score,
            "count": vote_counts[score],
            "url": "/?tags=" + quote(f"vote:>={score}:{user.username} order:vote", safe=":"),
        }
        for score in (1, 2, 3)
    ]
    # Edit history (Moebooru: History counts; youjo's per-table equivalents).
    tag_edits_total = PostHistory.objects.filter(user=user).count()
    note_edits_total = NoteVersion.objects.filter(author=user).count()
    edits_total = tag_edits_total + note_edits_total + wiki_edits_total + (
        PoolHistory.objects.filter(user=user).count()
    )
    forum_posts_total = ForumPost.objects.filter(creator=user).count()
    # Visible tag subscriptions — compile s.tag_query directly without
    # re-querying TagSubscription/auth_user via `sub:`.
    subs_display = []
    for s in TagSubscription.objects.filter(user=user, is_visible_on_profile=True):
        try:
            sq = SearchQuery.parse(s.tag_query)
            posts = list(
                sq.apply(Post.objects.filter(status=Post.STATUS_ACTIVE, is_held=False))
                .select_related("creator")[:5]
            )
        except SearchError:
            posts = []
        subs_display.append({
            "sub": s,
            "tokens": sorted(s.tag_query.split()),
            "posts": posts,
        })
    is_owner = viewer is not None and viewer.id == user.id
    has_avatar = profile.has_avatar()
    can_manage_avatar = _can_manage_user_avatar(viewer, user)
    rec_agg = UserRecord.objects.filter(user=user).aggregate(
        pos=Count("id", filter=Q(is_positive=True)),
        neg=Count("id", filter=Q(is_positive=False)),
    )
    record_pos = rec_agg["pos"]
    record_neg = rec_agg["neg"]
    recent_posts = list(
        Post.objects.filter(
            creator=user,
            status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING),
            is_held=False,
        )
        .select_related("creator")
        .order_by("-id")[:5]
    )
    recent_favorites = list(
        PostVote.objects.filter(user=user, score=3, post__is_held=False)
        .exclude(post__status=Post.STATUS_DELETED)
        .select_related("post", "post__creator")
        .order_by("-updated_at", "-post_id")[:5]
    )

    tag_summaries = user_profile_tag_summaries(user)
    recent_invites = list(
        UserProfile.objects.filter(invited_by=user)
        .select_related("user")
        .order_by("-user_id")[:5]
    )
    can_invite = bool(
        viewer_profile is not None
        and auth.active_ban(viewer_profile) is None
        and viewer_profile.is_janitor_or_higher()
        and profile.level <= LEVEL_MEMBER
    )
    favorite_tag_list = list(
        FavoriteTag.objects.filter(user=user).select_related("tag").order_by("id")
    )

    show_level = (
        profile.level < 20 or profile.level > 33
        or (
            viewer_profile is not None
            and viewer_profile.is_mod_or_higher()
            and auth.active_ban(viewer_profile) is None
        )
    )
    ban = profile.active_ban

    return render(request, "booru_ui/user/show.html", {
        "user": user,
        "profile": profile,
        "viewer": viewer,
        "viewer_profile": viewer_profile,
        "posts_total": posts_total,
        "posts_deleted": posts_deleted,
        "comments_total": comments_total,
        "wiki_edits_total": wiki_edits_total,
        "vote_counts": vote_counts,
        "vote_stars": vote_stars,
        "edits_total": edits_total,
        "tag_edits_total": tag_edits_total,
        "note_edits_total": note_edits_total,
        "forum_posts_total": forum_posts_total,
        "subs_display": subs_display,
        "is_owner": is_owner,
        "has_avatar": has_avatar,
        "can_manage_avatar": can_manage_avatar,
        "record_exists": record_pos + record_neg > 0,
        "record_net": record_pos - record_neg,
        "recent_posts": recent_posts,
        "recent_favorites": recent_favorites,
        "favorite_artists": tag_summaries["favorite_artists"],
        "favorite_copyrights": tag_summaries["favorite_copyrights"],
        "favorite_characters": tag_summaries["favorite_characters"],
        "favorite_circles": tag_summaries["favorite_circles"],
        "favorite_tag_list": favorite_tag_list,
        "recent_invites": recent_invites,
        "can_invite": can_invite,
        "uploaded_tags": tag_summaries["uploaded_tags"],
        "uploaded_artists": tag_summaries["uploaded_artists"],
        "uploaded_copyrights": tag_summaries["uploaded_copyrights"],
        "uploaded_characters": tag_summaries["uploaded_characters"],
        "uploaded_circles": tag_summaries["uploaded_circles"],
        "show_level": show_level,
        "ban": ban,
    })


# Moebooru CONFIG["max_tag_subscriptions"]
MAX_TAG_SUBSCRIPTIONS = 5


def _tag_subscription_page(request, error: str = ""):
    subs = list(TagSubscription.objects.filter(user=request.user))
    return render(request, "booru_ui/tag_subscription_index.html", {
        "subscriptions": subs,
        "max_subs": MAX_TAG_SUBSCRIPTIONS,
        "error": error,
        "sidebar_tags": _popular_sidebar_tags(),
    })


def _tag_subscription_form_values(request) -> tuple[str, str, bool]:
    name = (request.POST.get("name") or "").strip()
    tag_query = (request.POST.get("tag_query") or "").strip()
    visible = request.POST.get("is_visible_on_profile", "1") == "1"
    return name, tag_query, visible


@auth.login_required
def tag_subscription_index(request):
    """Moebooru ``tag_subscription#index`` (member) — manage the member's
    saved tag subscriptions (``sub:<user>:<name>`` queries)."""
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    return _tag_subscription_page(request)


@auth.login_required
def tag_subscription_create(request):
    if request.method != "POST":
        return redirect("/tag_subscription/")
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    if TagSubscription.objects.filter(user=request.user).count() >= MAX_TAG_SUBSCRIPTIONS:
        return _tag_subscription_page(
            request,
            f"You can have at most {MAX_TAG_SUBSCRIPTIONS} tag subscriptions",
        )
    name, tag_query, visible = _tag_subscription_form_values(request)
    if not name or len(name) > 64:
        return _tag_subscription_page(request, "Subscription name is required (max 64 characters)")
    if any(ch.isspace() for ch in name):
        return _tag_subscription_page(request, "Subscription name cannot contain spaces")
    if not tag_query or len(tag_query) > 512:
        return _tag_subscription_page(request, "Tag query is required (max 512 characters)")
    if TagSubscription.objects.filter(user=request.user, name=name).exists():
        return _tag_subscription_page(request, f"A subscription named “{name}” already exists")
    TagSubscription.objects.create(
        user=request.user, name=name, tag_query=tag_query,
        is_visible_on_profile=visible,
    )
    return redirect("/tag_subscription/?notice=Tag subscription created")


@auth.login_required
def tag_subscription_update(request, subscription_id: int):
    if request.method != "POST":
        return redirect("/tag_subscription/")
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    sub = TagSubscription.objects.filter(user=request.user, id=subscription_id).first()
    if sub is None:
        raise Http404("subscription not found")
    name, tag_query, visible = _tag_subscription_form_values(request)
    if not name or len(name) > 64:
        return _tag_subscription_page(request, "Subscription name is required (max 64 characters)")
    if any(ch.isspace() for ch in name):
        return _tag_subscription_page(request, "Subscription name cannot contain spaces")
    if not tag_query or len(tag_query) > 512:
        return _tag_subscription_page(request, "Tag query is required (max 512 characters)")
    if TagSubscription.objects.filter(user=request.user, name=name).exclude(id=sub.id).exists():
        return _tag_subscription_page(request, f"A subscription named “{name}” already exists")
    sub.name = name
    sub.tag_query = tag_query
    sub.is_visible_on_profile = visible
    sub.save(update_fields=["name", "tag_query", "is_visible_on_profile"])
    return redirect("/tag_subscription/?notice=Tag subscription updated")


@auth.login_required
def tag_subscription_delete(request, subscription_id: int):
    if request.method != "POST":
        return redirect("/tag_subscription/")
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    sub = TagSubscription.objects.filter(user=request.user, id=subscription_id).first()
    if sub is None:
        raise Http404("subscription not found")
    sub.delete()
    return redirect("/tag_subscription/?notice=Tag subscription deleted")


@auth.login_required
def user_settings(request):
    """``user#edit`` + ``user#update`` — account settings (preferences)."""
    user = request.user
    profile = user.profile
    notice = ""
    if request.method == "POST":
        if request.POST.get("commit") == "Cancel":
            return redirect("/account/")
        profile.blacklisted_tags = request.POST.get("user[blacklisted_tags]", "").strip()
        if "user[my_tags]" in request.POST:
            profile.my_tags = request.POST.get("user[my_tags]", "").strip()
        for field in ("always_resize_images", "receive_dmails",
                      "show_samples", "use_browser", "show_advanced_editing"):
            setattr(profile, field, request.POST.get(f"user[{field}]") == "on")
        profile.save()
        notice = "Account settings saved"
    subs_display = [
        {"sub": s, "tokens": sorted(s.tag_query.split())}
        for s in TagSubscription.objects.filter(user=user)
    ]
    resp = render(request, "booru_ui/user/edit.html", {
        "user": user,
        "profile": profile,
        "subs_display": subs_display,
        "settings_page": "edit",
        "notice": notice,
    })
    if request.method == "POST":
        resp.set_cookie(
            "my_tags",
            profile.my_tags,
            httponly=False,
            secure=not settings.DEBUG,
            samesite="Lax",
        )
    return resp


@auth.login_required
def settings_api(request):
    """Moebooru ``settings/api#show`` + ``#update`` — view/reset API key."""
    user = request.user
    profile = user.profile
    if request.method == "POST":
        profile.regenerate_api_key()
        return redirect("/settings/api/?notice=API+key+reset")
    api_key = profile.ensure_api_key()
    return render(request, "booru_ui/user/settings_api.html", {
        "user": user,
        "profile": profile,
        "api_key": api_key,
        "settings_page": "api",
    })


@auth.login_required
def user_modify_blacklist(request):
    """Moebooru ``user#modify_blacklist`` — add/remove whole lines in the
    caller's tag blacklist. Moebooru's route is ``via: [:post, :put]``
    (its JS posts to ``.json`` with ``add[]``/``remove[]`` arrays); any
    other method is a 404 (no such route).

    JSON: Moebooru's ``respond_to_success("Tag blacklist updated",
    api: {result: …})`` — the final blacklist lines as ``result``.
    HTML: the respond_to_success HTML branch (redirect home → the
    settings page, where the blacklist lives).

    Not ported: Moebooru's ``user#remove_from_blacklist`` — an empty
    action with no template and no callers (a dead route that 500s in
    Moebooru itself).
    """
    if request.method not in ("POST", "PUT"):
        raise Http404("no such route")

    if request.method == "POST":
        data = request.POST
    else:
        # PUT: Django only parses request.POST for POST requests; Rails
        # (Moebooru) parses form params for both.
        from django.http import QueryDict

        data = QueryDict(
            request.body.decode("utf-8", errors="replace"),
            encoding=settings.DEFAULT_CHARSET,
        )

    profile = request.user.profile
    lines = [
        line.strip()
        for line in profile.blacklisted_tags.splitlines()
        if line.strip()
    ]
    # Moebooru's JS (jQuery) serializes the add/remove arrays as
    # ``add[]=…``/``remove[]=…``; a bare ``add=``/``remove=`` is accepted
    # too (the test client's form encoding).
    for add in data.getlist("add") + data.getlist("add[]"):
        add = add.strip()
        if add and add not in lines:
            lines.append(add)
    for remove in data.getlist("remove") + data.getlist("remove[]"):
        remove = remove.strip()
        if remove in lines:
            lines.remove(remove)
    profile.blacklisted_tags = "\n".join(lines)
    profile.save(update_fields=["blacklisted_tags"])

    if request.path.endswith(".json") or "application/json" in (
        request.headers.get("Accept") or ""
    ):
        # Moebooru: respond_to_success("Tag blacklist updated",
        # { action: "home" }, api: { result: blacklisted_tags_array })
        return JsonResponse({
            "message": "Tag blacklist updated",
            "success": True,
            "result": lines,
        })
    return redirect("/user/settings/?notice=Tag blacklist updated")


@auth.login_required
def user_change_password(request):
    """``user#change_password`` — changing the password requires the
    current one (Moebooru ``validate_current_password``)."""
    user = request.user
    error = ""
    if request.method == "POST":
        current = request.POST.get("user[current_password]") or ""
        new = request.POST.get("user[password]") or ""
        confirmation = request.POST.get("user[password_confirmation]") or ""
        if not user.check_password(current):
            error = "Invalid current password."
        elif len(new) < 5:
            error = "New password must be at least five characters."
        elif new != confirmation:
            error = "Password confirmation does not match."
        else:
            from django.contrib.auth import update_session_auth_hash

            user.set_password(new)
            user.save(update_fields=["password"])
            update_session_auth_hash(request, user)
            return redirect("/user/settings/?notice=Password changed")
    return render(request, "booru_ui/user/change_password.html", {
        "user": user,
        "profile": user.profile,
        "settings_page": "password",
        "error": error,
    })


@auth.login_required
def user_change_email(request):
    """``user#change_email``."""
    user = request.user
    error = ""
    if request.method == "POST":
        current = request.POST.get("user[current_password]") or ""
        new_email = (request.POST.get("user[email]") or "").strip()
        if not user.check_password(current):
            error = "Invalid current password."
        elif new_email:
            from django.core.exceptions import ValidationError
            from django.core.validators import validate_email

            try:
                validate_email(new_email)
            except ValidationError:
                error = "Email address is invalid."
            else:
                user.email = new_email
                user.save(update_fields=["email"])
                return redirect("/user/settings/?notice=Email changed")
        else:
            user.email = new_email
            user.save(update_fields=["email"])
            return redirect("/user/settings/?notice=Email changed")
    return render(request, "booru_ui/user/change_email.html", {
        "user": user,
        "profile": user.profile,
        "settings_page": "email",
        "error": error,
    })


def user_reset_password(request):
    """``user#reset_password`` — e-mail a throwaway password.

    Moebooru's security model (no reset token): the requester must know
    both the account name *and* the e-mail address registered on it, and
    the "reset" is a fresh random password (:func:`_admin_random_password`)
    delivered only to that address. Every outcome is a redirect-with-notice
    (Moebooru ``respond_to_success``/``respond_to_error``), and the whole
    reset+send is one transaction so a failed send rolls the password back
    (Moebooru's ``rescue Net::SMTP*Error`` → "your e-mail was invalid").
    """
    if request.method == "POST":
        name = (request.POST.get("user[name]") or "").strip()
        email = (request.POST.get("user[email]") or "").strip()

        # Moebooru's outcome messages are an enumeration oracle ("account
        # does not exist" vs "wrong email") and a forced-reset DoS
        # (name+email known → rewrite the victim's password at will).
        # Every outcome now gets the same generic notice, and per-
        # account / per-IP budgets cap how often a client can force the
        # rewrite.
        ip = client_ip(request)
        _sent_notice = ("Error: If that account exists and has an email "
                        "address on file, a reset password has been sent.")
        if name and (
            ratelimit.is_limited("reset_name", ip, name)
            or ratelimit.is_limited("reset_ip", ip)
        ):
            return redirect(
                "/user/reset_password/?notice=Error: Too many reset "
                "attempts. Please wait a while and try again.")
        if name:
            ratelimit.record("reset_name", ip, name)
            ratelimit.record("reset_ip", ip)

        user = auth.find_user_by_name(name)
        if user is not None:
            # Moebooru compares exact (``@user.email !=
            # params[:user][:email]``); strip is the only leniency added.
            current = (user.email or "").strip()
            if current and current == email:
                import smtplib

                from django.db import transaction

                from booru_core import mailer

                try:
                    with transaction.atomic():
                        new_password = _admin_random_password()
                        user.set_password(new_password)
                        user.save(update_fields=["password"])
                        mailer.send_password_reset(
                            user, new_password,
                            login_url=mailer.site_url(request, "/login/"))
                except (smtplib.SMTPException, OSError):
                    return redirect(
                        f"/login/?notice={quote(_sent_notice)}")
                return redirect(
                    f"/login/?notice={quote(_sent_notice)}")

        # unknown account / no email / email mismatch: identical redirect
        # target and notice as success so the response cannot be used as an
        # account-existence oracle.
        return redirect(f"/login/?notice={quote(_sent_notice)}")

    return render(request, "booru_ui/user/reset_password.html", {
        "name": (request.GET.get("user[name]") or "").strip(),
        "email": (request.GET.get("user[email]") or "").strip(),
        "notice": request.GET.get("notice", ""),
        "sidebar_tags": _popular_sidebar_tags(),
    })


# ---------------------------------------------------------------------------
# Moderation — Moebooru ``PostController`` status actions
#   flag / delete / approve / undelete / moderate
# ---------------------------------------------------------------------------

def _can_user_delete(post: Post, user) -> bool:
    """``Post#can_user_delete?`` — mods always; creators for their own held
    posts (any age) or own posts uploaded within the last day. Banned users
    can delete nothing."""
    profile = auth.get_profile(user)
    if profile is not None and auth.active_ban(profile) is not None:
        return False
    if profile is not None and profile.is_mod_or_higher():
        return True
    if post.creator_id == user.id:
        if post.is_held:
            return True
        return (timezone.now() - post.created_at) < timedelta(days=1)
    return False


def post_flag(request, post_id: int):
    """``post#flag`` — member+ may flag an active post (reason required)."""
    user = auth.get_current_user(request)
    if user is None:
        return auth._login_redirect(request)
    if auth.active_ban(auth.get_profile(user)) is not None:
        return HttpResponse("This account is blocked.", status=403)
    post = Post.objects.filter(
        id=post_id, status__in=(Post.STATUS_ACTIVE, Post.STATUS_FLAGGED)
    ).first()
    if post is None:
        raise Http404("post not found")
    if post.status == Post.STATUS_FLAGGED:
        return redirect(f"/post/{post.id}/")

    if request.method == "POST":
        reason = (request.POST.get("reason") or "").strip()
        if not reason:
            if _wants_json(request):
                return JsonResponse({"success": False, "reason": "A reason is required."}, status=400)
            return render(request, "booru_ui/post_flag.html",
                          {"post": post, "user": user,
                           "error": "A reason is required.",
                           "sidebar_tags": _post_sidebar_tags(post)},
                          status=400)
        post.status = Post.STATUS_FLAGGED
        post.save(update_fields=["status"])
        Flag.objects.update_or_create(
            post=post,
            defaults={
                "user": user,
                "reason": reason,
                "created_at": timezone.now(),
                "is_resolved": False,
            },
        )
        invalidate_mod_pending_cache()
        if _wants_json(request):
            return JsonResponse({"success": True, "post_id": post.id, "status": post.status})
        return redirect(f"/post/{post.id}/")

    return render(request, "booru_ui/post_flag.html", {
        "post": post,
        "user": user,
        "error": "",
        "sidebar_tags": _post_sidebar_tags(post),
    })


def post_delete(request, post_id: int):
    """``post#delete`` + ``post#destroy`` — creator (24h window) or mod+."""
    user = auth.get_current_user(request)
    if user is None:
        return auth._login_redirect(request)
    post = Post.objects.filter(id=post_id).first()
    if post is None:
        raise Http404("post not found")
    if not _can_user_delete(post, user):
        return HttpResponse("Access denied.", status=403)

    if request.method == "POST":
        reason = (request.POST.get("reason") or "").strip()
        post.status = Post.STATUS_DELETED
        post.save(update_fields=["status"])
        if post.parent_id is not None:
            Post.objects.filter(id=post.parent_id).update(
                has_children=Post.objects.filter(parent_id=post.parent_id)
                .exclude(status=Post.STATUS_DELETED)
                .exists()
            )
        Flag.objects.update_or_create(
            post=post,
            defaults={
                "user": user,
                "reason": reason,
                "created_at": timezone.now(),
                "is_resolved": False,
            },
        )
        invalidate_mod_pending_cache()
        if _wants_json(request):
            return JsonResponse({"success": True, "post_id": post.id, "status": post.status})
        return redirect(f"/post/{post.id}/")

    post_parent = Post.objects.filter(id=post.parent_id).first() if post.parent_id else None
    return render(request, "booru_ui/post_delete.html", {
        "post": post,
        "post_parent": post_parent,
        "user": user,
        "sidebar_tags": _post_sidebar_tags(post),
    })


@auth.login_required
@require_POST
def post_approve(request, post_id: int):
    """``post#approve`` — janitor+ approves pending / unflags flagged posts;
    per Moebooru, a regular user who flagged a post may also unflag their own
    flagged post."""
    user = request.user
    profile = auth.get_profile(user)
    post = (
        Post.objects.select_related("flag_detail")
        .filter(id=post_id, status__in=(Post.STATUS_PENDING, Post.STATUS_FLAGGED))
        .first()
    )
    if post is None:
        raise Http404("post not found")
    flag = getattr(post, "flag_detail", None)
    is_self_unflag = (
        post.status == Post.STATUS_FLAGGED
        and flag is not None
        and flag.user_id == user.id
    )
    if not (profile.is_janitor_or_higher() or is_self_unflag):
        if _wants_json(request):
            return JsonResponse({"success": False, "reason": "Access denied."}, status=403)
        return render(
            request, "booru_ui/error.html", {"error": "Access denied."}, status=403
        )
    post.status = Post.STATUS_ACTIVE
    if profile.is_janitor_or_higher():
        post.approver = user
        post.save(update_fields=["status", "approver"])
    else:
        post.save(update_fields=["status"])
    if flag is not None:
        flag.is_resolved = True
        flag.save(update_fields=["is_resolved"])
    invalidate_mod_pending_cache()
    if _wants_json(request):
        return JsonResponse({"success": True, "post_id": post.id, "status": post.status})
    return redirect(f"/post/{post.id}/")


@auth.level_required(LEVEL_JANITOR)
@require_POST
def post_undelete(request, post_id: int):
    """``post#undelete`` — janitor+ restores a deleted post."""
    post = Post.objects.filter(id=post_id, status=Post.STATUS_DELETED).first()
    if post is None:
        raise Http404("post not found")
    post.status = Post.STATUS_ACTIVE
    post.save(update_fields=["status"])
    if post.parent_id is not None:
        Post.objects.filter(id=post.parent_id).update(has_children=True)
    invalidate_mod_pending_cache()
    if _wants_json(request):
        return JsonResponse({"success": True, "post_id": post.id, "status": post.status})
    return redirect(f"/post/{post.id}/")


@auth.level_required(LEVEL_JANITOR)
def post_moderate(request):
    """Moebooru ``post#moderate`` — pending & flagged moderation queues
    with search filter and batch Approve / Delete."""
    if request.method == "POST":
        commit = (request.POST.get("commit") or "").strip().lower()
        reason = (request.POST.get("reason") or request.POST.get("reason2") or "").strip()
        ids: list[int] = []
        for key in request.POST:
            m = re.match(r"^ids\[(\d+)\]$", key)
            if m:
                ids.append(int(m.group(1)))
        if ids:
            targets = list(
                Post.objects.filter(
                    id__in=ids, status__in=(Post.STATUS_PENDING, Post.STATUS_FLAGGED)
                )
            )
            if commit == "delete":
                for p in targets:
                    p.status = Post.STATUS_DELETED
                    p.save(update_fields=["status"])
                    if p.parent_id is not None:
                        Post.objects.filter(id=p.parent_id).update(
                            has_children=Post.objects.filter(parent_id=p.parent_id)
                            .exclude(status=Post.STATUS_DELETED)
                            .exists()
                        )
                    Flag.objects.update_or_create(
                        post=p,
                        defaults={
                            "user": request.user,
                            "reason": reason or "Deleted by moderator",
                            "created_at": timezone.now(),
                            "is_resolved": False,
                        },
                    )
                notice = f"Deleted {len(targets)} post(s)"
            else:
                for p in targets:
                    p.status = Post.STATUS_ACTIVE
                    p.approver = request.user
                    p.save(update_fields=["status", "approver"])
                    flag = getattr(p, "flag_detail", None)
                    if flag is not None:
                        flag.is_resolved = True
                        flag.save(update_fields=["is_resolved"])
                notice = f"Approved {len(targets)} post(s)"
            if targets:
                invalidate_mod_pending_cache()
            query = (request.POST.get("query") or request.GET.get("query") or "").strip()
            dest = "/post/moderate/"
            params = {"notice": notice}
            if query:
                params["query"] = query
            return redirect(f"{dest}?{urlencode(params)}")
        return redirect("/post/moderate/")

    query = (request.GET.get("query") or "").strip()
    base_qs = Post.objects.select_related(
        "creator", "flag_detail", "flag_detail__user"
    )
    search_error = ""
    if query:
        try:
            sq = parse_query(query)
            base_qs = sq.apply(base_qs)
        except SearchError as exc:
            search_error = str(exc)

    pending_posts = list(
        base_qs.filter(status=Post.STATUS_PENDING).order_by("-id")[:100]
    )
    flagged_posts = list(
        base_qs.filter(status=Post.STATUS_FLAGGED).order_by("-id")[:100]
    )
    return render(request, "booru_ui/post_moderate.html", {
        "posts": pending_posts,
        "pending_posts": pending_posts,
        "flagged_posts": flagged_posts,
        "query": query,
        "error": search_error,
        "viewer": request.user,
        "sidebar_tags": _popular_sidebar_tags(),
        "browse_href": _browse_href(),
    })


# Moebooru ``post#deleted_index``: 25 per page.
DELETED_INDEX_PAGE_SIZE = 25


def deleted_index(request):
    """Moebooru ``post#deleted_index`` — the deleted-posts table
    (post / user / tags / reason, plus a "by" column for mod+), newest
    deletion first. The image itself is never exposed: Moebooru selects
    only ``id``, ``cached_tags``, ``user_id`` and the flag reason.

    ``user_id=`` filters to one user's posts; viewing *your own* list
    also acknowledges the new-deletions badge (Moebooru parity).
    """
    user = auth.get_current_user(request)
    user_id = _safe_pos_int(request.GET.get("user_id"))

    if user is not None and user_id == user.id:
        profile = user.profile
        profile.last_deleted_post_seen_at = timezone.now()
        profile.save(update_fields=["last_deleted_post_seen_at"])

    posts = (
        Post.objects
        .filter(status=Post.STATUS_DELETED)
        .select_related("creator", "flag_detail", "flag_detail__user")
        # INNER JOIN parity: Moebooru joins flagged_post_details, so a
        # deleted post without a flag row is not listed (ordering over
        # the reverse OneToOne alone would be a LEFT OUTER JOIN).
        .filter(flag_detail__isnull=False)
        .order_by("-flag_detail__created_at", "-id")
    )
    if user_id is not None:
        posts = posts.filter(creator_id=user_id)

    page = _page_param(request)
    total = posts.count()
    total_pages = max(1, -(-total // DELETED_INDEX_PAGE_SIZE))
    page = min(max(1, page), total_pages)
    items = list(posts[(page - 1) * DELETED_INDEX_PAGE_SIZE:
                       page * DELETED_INDEX_PAGE_SIZE])

    def _page_url(p: int) -> str:
        # will_paginate parity: keep the active user filter in the page
        # links.
        extra = f"&user_id={user_id}" if user_id is not None else ""
        return f"/post/deleted_index/?page={p}{extra}"

    profile = auth.get_profile(user)
    is_mod = bool(
        profile is not None
        and profile.level >= LEVEL_MOD
        and auth.active_ban(profile) is None
    )
    return render(request, "booru_ui/post_deleted_index.html", {
        "items": items,
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "browse_href": _browse_href(),
        "can_prev": page > 1,
        "can_next": page < total_pages,
        "prev_url": _page_url(page - 1) if page > 1 else None,
        "next_url": _page_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, _page_url),
        "user_id": user_id,
        "is_mod": is_mod,
        "sidebar_tags": _popular_sidebar_tags(),
    })


@require_POST
def acknowledge_new_deleted_posts(request):
    """Moebooru ``post#acknowledge_new_deleted_posts`` (GET or POST) —
    stamp ``last_deleted_post_seen_at`` and clear the upload-page badge.
    Anonymous calls are no-ops (Moebooru's ``unless is_anonymous?``).

    JSON (``.json`` path or an ``application/json`` Accept header)
    returns Moebooru's ``respond_to_success("Success")`` payload; any
    other request goes back to the upload page (the server-rendered
    stand-in for Moebooru's XHR, which hides the notice in place).
    """
    user = auth.get_current_user(request)
    if user is not None:
        profile = user.profile
        profile.last_deleted_post_seen_at = timezone.now()
        profile.save(update_fields=["last_deleted_post_seen_at"])

    if request.path.endswith(".json") or "application/json" in (
        request.headers.get("Accept") or ""
    ):
        return JsonResponse({"success": True, "message": "Success"})
    return redirect("/upload/")


# ---------------------------------------------------------------------------
# Popular pages (Moebooru post#popular_recent / #popular_by_day /
# #popular_by_week / #popular_by_month)
# ---------------------------------------------------------------------------

POPULAR_POSTS_LIMIT = 40  # Moebooru: .limit(40)

# Moebooru's period map (ActiveSupport 1.month == 30 days, 1.year == 365).
POPULAR_PERIODS: dict[str, tuple[timedelta, str]] = {
    "1d": (timedelta(days=1), "last 24 hours"),
    "1w": (timedelta(days=7), "last week"),
    "1m": (timedelta(days=30), "last month"),
    "1y": (timedelta(days=365), "last year"),
}


def _popular_posts(start: datetime, end: datetime) -> list[Post]:
    """Moebooru's popular query: ``Post.available`` (not deleted, not held)
    created inside [start, end), top 40 by score (newest first on ties)."""
    return list(
        Post.objects.exclude(status=Post.STATUS_DELETED)
        .filter(is_held=False, created_at__gte=start, created_at__lt=end)
        .select_related("creator")
        .order_by("-score", "-id")[:POPULAR_POSTS_LIMIT]
    )


def _query_date(request) -> date | None:
    """Moebooru ``set_query_date``: ``?year=&month=[&day=]`` → a date
    (defaults to today); ``None`` on invalid values (views 400)."""

    def _int(name: str) -> int | None:
        value = (request.GET.get(name) or "").strip()
        if not value:
            return None
        return _safe_int(value, min_val=1, max_val=9998)

    try:
        raw_year = (request.GET.get("year") or "").strip()
        raw_month = (request.GET.get("month") or "").strip()
        raw_day = (request.GET.get("day") or "").strip()
        if raw_year and raw_month:
            year = _int("year")
            month = _int("month")
            day = _int("day") if raw_day else 1
            if year is None or month is None or day is None or year < 2:
                return None
            return date(year, month, day)
        if raw_year:
            if _int("year") is None:
                return None
        if raw_month:
            if _int("month") is None:
                return None
        if raw_day:
            if _int("day") is None:
                return None
        return timezone.localdate()
    except (ValueError, OverflowError):
        return None


def post_atom(request):
    """``post#atom`` — an Atom feed of the latest posts (up to 40),
    honouring the ``tags`` search query and a ``?verbose=`` flag
    (Moebooru ``index.atom.builder`` + ``_post_atom.html.erb``)."""
    try:
        sq = SearchQuery.parse(request.GET.get("tags", ""))
    except SearchError as exc:
        resp = HttpResponse(
            f"Invalid query: {exc}",
            content_type="text/plain; charset=utf-8",
            status=400,
        )
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    # Never expose deleted posts or their media URLs in the public Atom feed.
    qs = Post.objects.exclude(status=Post.STATUS_DELETED)
    if not sq.id_specified:
        if not sq.shown_specified:
            qs = qs.filter(is_shown_in_index=True)
        if not sq.holds_specified:
            qs = qs.filter(is_held=False)
    qs = sq.apply(qs)
    posts = list(qs.select_related("creator")[:ATOM_LIMIT])

    xml = post_atom_feed(
        posts,
        request=request,
        tags_query=request.GET.get("tags", ""),
        verbose=bool(request.GET.get("verbose")),
        app_name=APP_NAME,
    )
    return HttpResponse(
        xml, content_type="application/atom+xml; charset=utf-8"
    )


def post_popular_recent(request):
    """``post#popular_recent`` — the top 40 posts by score of the last 24
    hours (or 1w/1m/1y with ``?period=``)."""
    period = (request.GET.get("period") or "").strip()
    if period not in POPULAR_PERIODS:
        period = "1d"
    delta, period_name = POPULAR_PERIODS[period]
    end = timezone.now()
    start = end - delta
    return render(request, "booru_ui/post_popular_recent.html", {
        "period": period,
        "period_name": period_name,
        "browse_href": _browse_href(request.GET.get("tags", "")),
        "period_choices": list(POPULAR_PERIODS),
        "posts": _popular_posts(start, end),
        "subnav_date": start.date(),
    })


def post_popular_by_day(request):
    """``post#popular_by_day`` — the top 40 posts by score of one day
    (``?year=&month=&day=``, default today)."""
    day = _query_date(request)
    if day is None:
        return HttpResponse("Bad Request", status=400)
    posts = _popular_posts(
        datetime.combine(day, time.min, tzinfo=dt_timezone.utc),
        datetime.combine(day + timedelta(days=1), time.min, tzinfo=dt_timezone.utc),
    )
    return render(request, "booru_ui/post_popular_by_day.html", {
        "day": day,
        "prev_date": day - timedelta(days=1),
        "browse_href": _browse_href(request.GET.get("tags", "")),
        "next_date": day + timedelta(days=1),
        "today": timezone.localdate(),
        "posts": posts,
        "subnav_date": day,
    })


def post_popular_by_week(request):
    """``post#popular_by_week`` — the top 40 posts of the week containing
    ``?year=&month=&day=`` (weeks start on Sunday)."""
    anchor = _query_date(request)
    if anchor is None:
        return HttpResponse("Bad Request", status=400)
    week_start = anchor - timedelta(days=(anchor.weekday() + 1) % 7)
    week_end = week_start + timedelta(days=7)  # exclusive
    posts = _popular_posts(
        datetime.combine(week_start, time.min, tzinfo=dt_timezone.utc),
        datetime.combine(week_end, time.min, tzinfo=dt_timezone.utc),
    )
    return render(request, "booru_ui/post_popular_by_week.html", {
        "start": week_start,
        "end": week_end - timedelta(days=1),
        "browse_href": _browse_href(request.GET.get("tags", "")),
        "prev_start": week_start - timedelta(days=7),
        "next_start": week_start + timedelta(days=7),
        "today": timezone.localdate(),
        "posts": posts,
        "subnav_date": week_start,
    })


def post_popular_by_month(request):
    """``post#popular_by_month`` — the top 40 posts of one month
    (``?year=&month=``)."""
    anchor = _query_date(request)
    if anchor is None:
        return HttpResponse("Bad Request", status=400)
    month_start = anchor.replace(day=1)
    if month_start.month == 12:
        next_month = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month = month_start.replace(month=month_start.month + 1)
    if month_start.month == 1:
        prev_month = month_start.replace(year=month_start.year - 1, month=12)
    else:
        prev_month = month_start.replace(month=month_start.month - 1)
    posts = _popular_posts(
        datetime.combine(month_start, time.min, tzinfo=dt_timezone.utc),
        datetime.combine(next_month, time.min, tzinfo=dt_timezone.utc),
    )
    return render(request, "booru_ui/post_popular_by_month.html", {
        "start": month_start,
        "end": next_month - timedelta(days=1),
        "browse_href": _browse_href(request.GET.get("tags", "")),
        "prev_start": prev_month,
        "next_start": next_month,
        "today": timezone.localdate(),
        "posts": posts,
        "subnav_date": month_start,
    })


@auth.level_required(LEVEL_MOD)
def user_block(request, user_id: int):
    """Moebooru ``user#block`` — GET the ban form, POST to create the ban
    (mod+; moderators/administrators cannot be banned).

    Moebooru's Ban side effects (level demotion to "Blocked" + restore,
    user record) are deliberately not ported: youjo blocks through
    ``UserProfile.active_ban`` (login refusal, 403 on protected pages,
    dmail rules, profile notice) without touching the level, so there is
    nothing to restore on unban. Duration is days — blank means permanent
    (``expires_at`` NULL, youjo model semantics)."""
    user = User.objects.filter(id=user_id).first()
    if user is None:
        raise Http404("user not found")

    error = ""
    reason_value = request.POST.get("ban[reason]", "") if request.method == "POST" else ""
    duration_value = (
        request.POST.get("ban[duration]", "") if request.method == "POST" else ""
    )

    if request.method == "POST":
        if user.profile.is_mod_or_higher():
            error = "You can not ban other moderators or administrators"
        else:
            expires_at = None
            duration_raw = duration_value.strip()
            if duration_raw:
                try:
                    days = float(duration_raw)
                    if not math.isfinite(days) or days <= 0 or days > 36500:
                        raise ValueError("duration out of range")
                except ValueError:
                    error = "Invalid duration (use a number of days, or leave blank for permanent)."
                else:
                    expires_at = timezone.now() + timedelta(days=days)
            if not error:
                Ban.objects.create(
                    user=user,
                    reason=reason_value.strip(),
                    banned_by=request.user,
                    expires_at=expires_at,
                )
                return redirect(f"/user/blocked/?notice={quote(f'User {user.username} blocked.')}")

    return render(request, "booru_ui/user/block.html", {
        "user": user,
        "error": error,
        "reason_value": reason_value,
        "duration_value": duration_value,
        "viewer": request.user,
    })


@auth.level_required(LEVEL_MOD)
def user_unblock(request):
    """Moebooru ``user#unblock`` — drop the bans of the checked users
    (the blocked-users page's checkbox form; all ban rows per user,
    Moebooru ``destroy_all`` parity)."""
    if request.method != "POST":
        return redirect("/user/blocked/")
    user_ids: list[int] = []
    for key in request.POST:
        m = re.match(r"^user\[(\d+)\]$", key)
        if m:
            uid = _safe_pos_int(m.group(1))
            if uid is not None:
                user_ids.append(uid)
    count = Ban.objects.filter(user_id__in=user_ids).delete()[0]
    return redirect(
        f"/user/blocked/?notice={quote(f'{count} ban{"s" if count != 1 else ""} removed.')}")


@auth.level_required(LEVEL_MOD)
def block_ip(request):
    """Moebooru ``blocks#block_ip`` (mod+): ban an IP address or mask.

    ``ban[ip_addr]`` accepts a single address or a CIDR range (Moebooru
    "IP masks may be used, such as 127.0.0.1/24"); blank duration is
    permanent. Moebooru's ``CanNotBanSelf`` guard: a ban that would cover
    the moderator's own address is refused (their transaction rolls the
    insert back; here it is never inserted)."""
    if request.method != "POST":
        return redirect("/user/blocked/")
    ip_raw = (request.POST.get("ban[ip_addr]") or "").strip()
    reason = (request.POST.get("ban[reason]") or "").strip()
    duration_raw = (request.POST.get("ban[duration]") or "").strip()

    error = ""
    ip_norm = None
    try:
        ip_norm = IpBan.normalize(ip_raw)
    except ValueError:
        error = "Invalid IP address or mask."
    expires_at = None
    if not error and duration_raw:
        try:
            days = float(duration_raw)
            if not math.isfinite(days) or days <= 0 or days > 36500:
                raise ValueError("duration out of range")
        except ValueError:
            error = "Invalid duration (use a number of days, or leave blank for permanent)."
        else:
            expires_at = timezone.now() + timedelta(days=days)
    if not error and ip_norm:
        # CanNotBanSelf (Moebooru): refuse a range containing ourselves.
        # client_ip(): behind the documented proxy REMOTE_ADDR is the
        # proxy's own address, so the ban-self check would compare the
        # wrong address (and banning 127.0.0.1/8 would ban everyone).
        if IpBan(ip_addr=ip_norm).contains_ip(client_ip(request)):
            error = "You can not ban yourself"
    if error:
        return render(request, "booru_ui/user/blocked.html", {
            "bans": [],
            "ip_bans": [],
            "error": error,
            "ban_ip_value": ip_raw,
            "ban_reason_value": reason,
            "ban_duration_value": duration_raw,
            "notice": "",
            "viewer": request.user,
            "sidebar_tags": _popular_sidebar_tags(),
        }, status=400)

    IpBan.objects.create(
        ip_addr=ip_norm, reason=reason,
        banned_by=request.user, expires_at=expires_at,
    )
    return redirect(
        f"/user/blocked/?notice={quote(f'IP {ip_norm} blocked.')}")


@auth.level_required(LEVEL_MOD)
def unblock_ip(request):
    """Moebooru ``blocks#unblock_ip``: drop the checked IP bans."""
    if request.method != "POST":
        return redirect("/user/blocked/")
    ban_ids: list[int] = []
    for key in request.POST:
        m = re.match(r"^ip_ban\[(\d+)\]$", key)
        if m:
            bid = _safe_pos_int(m.group(1))
            if bid is not None:
                ban_ids.append(bid)
    count = IpBan.objects.filter(id__in=ban_ids).delete()[0]
    return redirect(
        f"/user/blocked/?notice={quote(f'{count} IP ban{"s" if count != 1 else ""} removed.')}")


def banned_index(request):
    """Moebooru ``banned#index`` — the bare page a banned IP lands on
    (reason + expiry). Reaching it without a ban redirects home."""
    ban = None
    ip = client_ip(request)
    for b in IpBan.objects.all():
        if b.contains_ip(ip) and b.is_active():
            ban = b
            break
    if ban is None:
        return redirect("/")
    if ban.expires_at:
        # Moebooru time_ago_in_words: round to the nearest unit
        left = int((ban.expires_at - timezone.now()).total_seconds())
        days = round(left / 86400)
        hours = round(left / 3600)
        minutes = max(1, round(left / 60))
        if days >= 1:
            expires_text = f"This will expire in {days} day{'s' if days != 1 else ''}."
        elif hours >= 1:
            expires_text = f"This will expire in {hours} hour{'s' if hours != 1 else ''}."
        else:
            expires_text = f"This will expire in {minutes} minute{'s' if minutes != 1 else ''}."
    else:
        expires_text = "This ban is permanent."
    return render(request, "booru_ui/banned.html", {
        "ban": ban,
        "expires_text": expires_text,
    })


@auth.level_required(LEVEL_MOD)
def user_blocked(request):
    """``user#show_blocked_users`` — active user bans, soonest expiry
    first, plus the blocked-IPs section (list + unblock + new-ban form)."""
    from django.db.models import Q

    now = timezone.now()
    bans = (
        Ban.objects.filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .select_related("user", "banned_by")
        .order_by("expires_at")  # Postgres: NULLs last (permanent bans)
    )
    ip_bans = IpBan.objects.select_related("banned_by").order_by("id")
    return render(request, "booru_ui/user/blocked.html", {
        "bans": bans,
        "ip_bans": ip_bans,
        "notice": request.GET.get("notice", ""),
        "error": "",
        "ban_ip_value": "",
        "ban_reason_value": "",
        "ban_duration_value": "",
        "viewer": request.user,
        "sidebar_tags": _popular_sidebar_tags(),
    })


def comment_index_redirect(request):
    """Legacy plural URL — Moebooru serves the comment index at /comment
    (bots and scrapers scrape the singular), so /comments/ 302s there
    with the query string preserved."""
    qs = request.META.get("QUERY_STRING")
    return redirect("/comment/" + (f"?{qs}" if qs else ""))


def tag_index_redirect(request):
    """Legacy plural URL — Moebooru serves the tag index at /tag, so
    /tags/ 302s there with the query string preserved."""
    qs = request.META.get("QUERY_STRING")
    return redirect("/tag/" + (f"?{qs}" if qs else ""))


def comments(request):
    """Moebooru comment#index — the most recently *commented* posts
    (10/page, ``last_commented_at`` desc), each with its last 6 comments.
    Served at /comment/ (Moebooru parity; /comments/ redirects here)."""
    page = _page_param(request)

    profile = auth.get_profile(request.user) if request.user.is_authenticated else None
    qs = (
        Post.objects.exclude(last_commented_at=None)
        .filter(is_held=False)
        .order_by("-last_commented_at", "-id")
        .select_related("creator")
    )
    # Moebooru ``can_be_seen_by?(user, show_deleted: true)``: deleted posts
    # only surface to mods.
    if not (
        profile is not None
        and profile.is_mod_or_higher()
        and auth.active_ban(profile) is None
    ):
        qs = qs.exclude(status=Post.STATUS_DELETED)
    total = qs.count()
    posts = list(qs[(page - 1) * COMMENT_INDEX_PAGE_SIZE:page * COMMENT_INDEX_PAGE_SIZE])

    shown: dict[int, list[Comment]] = {}
    hidden: dict[int, int] = {}
    post_ids = [p.id for p in posts]
    if post_ids:
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT id, post_id, total_cnt
                FROM (
                    SELECT id, post_id,
                           ROW_NUMBER() OVER (PARTITION BY post_id ORDER BY id DESC) AS rn,
                           COUNT(*) OVER (PARTITION BY post_id) AS total_cnt
                    FROM comment
                    WHERE post_id = ANY(%s) AND NOT deleted
                ) sub
                WHERE rn <= %s
                """,
                [post_ids, COMMENT_RECENT_SHOWN],
            )
            win_rows = cur.fetchall()
        top_ids = [r[0] for r in win_rows]
        for _, pid, total_cnt in win_rows:
            if total_cnt > COMMENT_RECENT_SHOWN:
                hidden[pid] = total_cnt - COMMENT_RECENT_SHOWN
        if top_ids:
            for c in (
                Comment.objects.filter(id__in=top_ids)
                .select_related("author", "author__profile", "author__profile__avatar_post")
                .order_by("id")
            ):
                shown.setdefault(c.post_id, []).append(c)

    # Moebooru comment/index.html.erb wraps each header tag in a
    # tag-type-<type> span (Tag.type_name) — one query for every tag on
    # the page.
    tag_names: set[str] = set()
    for p in posts:
        tag_names.update(p.cached_tags.split())
    tag_types = dict(
        Tag.objects.filter(name__in=tag_names).values_list("name", "tag_type")
    )

    user = auth.get_current_user(request)
    user_votes: dict[int, int] = {}
    if user is not None and post_ids:
        user_votes = dict(
            PostVote.objects.filter(user=user, post_id__in=post_ids)
            .values_list("post_id", "score")
        )

    entries = [
        {
            "post": p,
            "comments": shown.get(p.id, []),
            "hidden": hidden.get(p.id, 0),
            "user_vote": user_votes.get(p.id, 0),
            "typed_tags": [
                {
                    "name": t,
                    "display": t.replace("_", " "),
                    "css_class": Tag.css_class(
                        tag_types.get(t, Tag.TYPE_GENERAL)
                    ),
                }
                for t in p.cached_tags.split()
            ],
        }
        for p in posts
    ]

    total_pages = max(1, -(-total // COMMENT_INDEX_PAGE_SIZE))
    def comment_url(n: int) -> str:
        return f"/comment/?page={n}"
    return render(request, "booru_ui/comment_index.html", {
        "entries": entries,
        "page": page,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * COMMENT_INDEX_PAGE_SIZE < total,
        "prev_url": comment_url(page - 1) if page > 1 else None,
        "next_url": comment_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, comment_url),
    })


#: Hard cap on ?page= for the list views that paginate with a raw OFFSET
#: slice (no keyset escape hatch). Mirrors search.MAX_PAGE_NUMBER (10000):
#: a deep OFFSET costs O(offset) per request, and unbounded page values
#: exist only in attacks/malformed links. 10000 pages ≈ 250k posts deep
#: at 25/page — beyond any legitimate browse of these (smaller) lists.
MAX_PAGE = 10_000


def _page_param(request) -> int:
    """?page= as an int clamped to [1, MAX_PAGE] (non-numeric → 1).
    Shared by every OFFSET-paginated list view — the old inline parse
    clamped only the low side, so ?page=999999999 forced a full-offset
    scan per request."""
    try:
        page = int(request.GET.get("page", 1))
    except (TypeError, ValueError):
        page = 1
    return max(1, min(page, MAX_PAGE))


def _page_numbers(page: int, total_pages: int) -> list[int | None]:
    """yande.re will_paginate page window (inner_window=2, outer_window=1):
    first two pages, a 5-page inner window around ``page`` shifted inward at
    the edges (e.g. page 1/2 -> ``1 2 3 4 5 … N-1 N``), and last two pages;
    ``None`` marks a '…' gap when 2+ pages are skipped."""
    if total_pages <= 1:
        return []
    win_from = page - 2
    win_to = page + 2
    if win_to > total_pages:
        win_from -= win_to - total_pages
        win_to = total_pages
    if win_from < 1:
        win_to += 1 - win_from
        win_from = 1
        win_to = min(win_to, total_pages)
    wanted = sorted(
        {
            p
            for p in (
                1,
                2,
                total_pages - 1,
                total_pages,
                *range(win_from, win_to + 1),
            )
            if 1 <= p <= total_pages
        }
    )
    out: list[int | None] = []
    prev: int | None = None
    for p in wanted:
        if prev is not None and p > prev + 1:
            if p == prev + 2:
                out.append(prev + 1)
            else:
                out.append(None)
        out.append(p)
        prev = p
    return out


def _page_links(page: int, total_pages: int, build_url) -> list:
    """``_page_numbers`` with URLs: ``None`` marks a '…' gap, ``url is
    None`` marks the current page, ``rel`` is prev/next for the pages
    adjacent to the current one. ``build_url(n)`` builds a page URL."""
    links = []
    for n in _page_numbers(page, total_pages):
        if n is None:
            links.append(None)
        elif n == page:
            links.append({"num": n, "url": None, "rel": ""})
        else:
            links.append(
                {
                    "num": n,
                    "url": build_url(n),
                    "rel": "prev" if n == page - 1 else ("next" if n == page + 1 else ""),
                }
            )
    return links


def _can_manage_comment(comment: Comment, user) -> bool:
    """Moebooru ``User#has_permission?(comment)``: mod+ or the author."""
    if user is None or not user.is_authenticated:
        return False
    profile = getattr(user, "profile", None)
    if profile is not None and auth.active_ban(profile) is not None:
        return False
    if profile is not None and profile.is_mod_or_higher():
        return True
    return comment.author_id == user.id


def comment_show(request, comment_id: int):
    """Moebooru comment#show: the single comment + return link."""
    comment = (
        Comment.objects.select_related("post", "author")
        .filter(id=comment_id, deleted=False, post__is_held=False)
        .exclude(post__status=Post.STATUS_DELETED)
        .first()
    )
    if comment is None:
        raise Http404("comment not found")
    return render(request, "booru_ui/comment_show.html", {"comment": comment})


def comment_edit(request, comment_id: int):
    """Moebooru comment#edit (form only; permission enforced on update)."""
    comment = Comment.objects.filter(id=comment_id, deleted=False).first()
    if comment is None:
        raise Http404("comment not found")
    return render(request, "booru_ui/comment_edit.html", {"comment": comment})


@auth.login_required
@require_POST
def comment_update(request, comment_id: int):
    """Moebooru comment#update — author or mod only."""
    comment = Comment.objects.filter(id=comment_id, deleted=False).first()
    if comment is None:
        raise Http404("comment not found")
    if not _can_manage_comment(comment, request.user):
        return HttpResponse("Access denied.", status=403)
    body = (request.POST.get("comment[body]") or "").strip()[:5000]
    if not body:
        # Moebooru validates ``body`` with /\S/ ("has no content")
        return render(request, "booru_ui/comment_edit.html", {
            "comment": comment,
            "body": request.POST.get("comment[body]") or "",
            "error": "Comment has no content.",
        })
    comment.body = body
    comment.save(update_fields=["body"])
    return redirect("/comment/")


@auth.login_required
@require_POST
def comment_delete(request, comment_id: int):
    """Moebooru comment#destroy — author or mod only.

    Soft-deleted (``deleted=True``) instead of hard-deleted so the audit
    trail survives; ``last_commented_at`` is re-derived afterwards.
    """
    comment = Comment.objects.filter(id=comment_id, deleted=False).first()
    if comment is None:
        raise Http404("comment not found")
    if not _can_manage_comment(comment, request.user):
        return HttpResponse("Access denied.", status=403)
    comment.deleted = True
    comment.save(update_fields=["deleted"])
    refresh_last_commented_at(comment.post_id)
    return redirect(f"/post/{comment.post_id}/")


@require_POST
def comment_flag(request, comment_id: int):
    """Moebooru comment#mark_as_spam — open (even anonymous, per
    Moebooru's before_actions); surfaces the comment on the moderate page."""
    comment = Comment.objects.filter(id=comment_id, deleted=False).first()
    if comment is None:
        raise Http404("comment not found")
    comment.is_spam = True
    comment.save(update_fields=["is_spam"])
    return redirect("/comment/")


# Moebooru String#to_escaped_for_tsquery: strip at the first NUL, then
# backslash-escape space \ ( ) & | ! : ' * plus PG phrase operators < >
_TSQUERY_ESCAPED_RE = re.compile(r"[\s\\()&|!:'<>*]")
_COMMENT_USER_TOKEN_RE = re.compile(r"^(.+?):(.*)$")


def _escape_for_tsquery(s: str) -> str:
    s = s.split("\0", 1)[0]
    return _TSQUERY_ESCAPED_RE.sub(lambda m: "\\" + m.group(0), s)


def comment_search(request):
    """Moebooru comment#search: AND full-text over the tsvector index with a
    ``user:name`` author filter (unknown user → no results)."""
    page = _page_param(request)

    query = (request.GET.get("query") or "").strip()
    qs = (
        Comment.objects.select_related(
            "post", "author", "author__profile", "author__profile__avatar_post"
        )
        .filter(deleted=False, post__is_held=False)
        .exclude(post__status=Post.STATUS_DELETED)
        .order_by("-id")
    )
    dead = False
    if query:
        keywords = []
        for token in query.split():
            m = _COMMENT_USER_TOKEN_RE.match(token)
            if m and m.group(1) == "user":
                author = User.objects.filter(username__iexact=m.group(2)).first()
                if author is None:
                    dead = True
                    break
                qs = qs.filter(author=author)
                continue
            keywords.append(token)
        if keywords:
            escaped = [e for e in (_escape_for_tsquery(k) for k in keywords) if e]
            if escaped:
                tsq = " & ".join(escaped)
                qs = qs.annotate(
                    _match=RawSQL(
                        "search_index @@ to_tsquery('english', %s)", [tsq]
                    )
                ).filter(_match=True)
            else:
                dead = True
    else:
        dead = True

    total = 0 if dead else qs.count()
    items = [] if dead else list(
        qs[(page - 1) * COMMENT_SEARCH_PAGE_SIZE:page * COMMENT_SEARCH_PAGE_SIZE]
    )
    total_pages = max(1, -(-total // COMMENT_SEARCH_PAGE_SIZE))
    def comment_search_url(p: int) -> str:
        return f"/comment/search/?query={quote(query)}&page={p}"
    return render(request, "booru_ui/comment_search.html", {
        "comments": items,
        "query": query,
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * COMMENT_SEARCH_PAGE_SIZE < total,
        "prev_url": comment_search_url(page - 1) if page > 1 else None,
        "next_url": comment_search_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, comment_search_url),
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.level_required(LEVEL_JANITOR)
def comment_moderate(request):
    """Moebooru comment#moderate (janitor_only): bulk-approve/delete the
    comments flagged as spam."""
    if request.method == "POST":
        ids = []
        for key in request.POST:
            if key.startswith("c[") and key.endswith("]"):
                try:
                    ids.append(int(key[2:-1]))
                except ValueError:
                    pass
        comments = Comment.objects.filter(id__in=ids, deleted=False)
        if request.POST.get("commit") == "Delete":
            post_ids = set(comments.values_list("post_id", flat=True))
            comments.update(deleted=True)
            for pid in post_ids:
                refresh_last_commented_at(pid)
        elif request.POST.get("commit") == "Approve":
            comments.update(is_spam=False)
        return redirect("/comment/moderate/")

    comments = list(
        Comment.objects.filter(is_spam=True, deleted=False)
        .select_related("author", "post")
        .order_by("-id")[:200]
    )
    return render(request, "booru_ui/comment_moderate.html", {"comments": comments})


def pool_index(request):
    """Moebooru ``pool#index`` — searchable pool listing (20/page).

    Query tokens (shell-split, quotes allowed):
      * ``order:<name|date|updated|id>`` — default ``date``, or ``name``
        when a full-text search is active;
      * ``limit:<n>`` — page size, capped at 100;
      * ``posts:<range>`` — ``pools.post_count`` range (``10-``/``-10``/
        ``10-20``/``10``);
      * anything else is ANDed into a tsquery over ``search_index``
        (name+description); multi-word (quoted) tokens additionally
        require a case-insensitive substring match so phrases match
        adjacently.
    """
    page = _page_param(request)

    raw_query = (request.GET.get("query") or "").strip()
    try:
        tokens = shlex.split(raw_query)
    except ValueError:
        tokens = raw_query.split()

    search_tokens: list[str] = []
    order = request.GET.get("order")
    per_page = POOL_INDEX_PAGE_SIZE
    posts_q = None
    for token in tokens:
        m = re.match(r"^(order|limit|posts):(.+)$", token)
        if m:
            key, value = m.group(1), m.group(2)
            if key == "order":
                order = value
            elif key == "limit":
                parsed_lim = _safe_pos_int(value, max_val=100)
                per_page = parsed_lim if parsed_lim is not None else POOL_INDEX_PAGE_SIZE
            else:
                posts_q = _pool_count_q(value)
        else:
            search_tokens.append(token)

    qs = Pool.objects.select_related("creator")
    if posts_q is not None:
        qs = qs.filter(posts_q)
    if search_tokens:
        escaped_tokens = [e for e in (_escape_for_tsquery(t) for t in search_tokens) if e]
        if escaped_tokens:
            tsq = " & ".join(escaped_tokens)
            qs = qs.annotate(
                _match=RawSQL("search_index @@ to_tsquery('english', %s)", [tsq])
            ).filter(_match=True)
        else:
            qs = qs.none()
        # adjacency re-check for quoted phrases (Moebooru position() filter)
        for token in search_tokens:
            if " " not in token:
                continue
            phrase = token.lower()
            qs = qs.filter(RawSQL(
                "position(lower(%s) IN lower(replace(name, '_', ' '))) > 0 "
                "OR position(lower(%s) IN lower(description)) > 0",
                [phrase, phrase],
            ))

    if order is None:
        order = "date" if not search_tokens else "name"
    if order == "name":
        qs = qs.order_by(natural_sort_key("pools", "name"))
    elif order == "updated":
        qs = qs.order_by("-updated_at")
    elif order == "id":
        qs = qs.order_by("-id")
    else:
        qs = qs.order_by("-created_at")

    total = qs.count()
    total_pages = max(1, -(-total // per_page))
    items = list(qs[(page - 1) * per_page: page * per_page])
    samples = get_pool_samples([p.id for p in items])
    # Moebooru Post.init_hover_thumb: the hover image is the sample post's
    # preview, shown at its ACTUAL preview dimensions (the 300px fit-box),
    # not the 150px index-thumbnail box.
    # script-context escaping: the payload lands in a <script> element
    samples_json = _json_script({
        str(pid): {
            "id": post.id,
            "url": post.preview_url,
            "width": post.actual_preview_width,
            "height": post.actual_preview_height,
        }
        for pid, post in samples.items()
    })

    def pool_url(p: int) -> str:
        # echo only params present in the request (Rails will_paginate
        # behaviour): /pool/ → /pool/?page=N, no default order suffix
        return f"/pool/?page={p}" + (
            f"&query={quote(raw_query)}" if raw_query else ""
        ) + (f"&order={quote(order)}" if request.GET.get("order") else "")

    return render(request, "booru_ui/pool_index.html", {
        "pools": items,
        "samples": samples,
        "samples_json": samples_json,
        "query": raw_query,
        "order": order,
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "can_prev": page > 1,
        "can_next": page < total_pages,
        "prev_url": pool_url(page - 1) if page > 1 else None,
        "next_url": pool_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, pool_url),
        "is_logged_in": request.user.is_authenticated,
    })


def _pool_count_q(value: str):
    """``posts:<range>`` → Q over ``pools.post_count`` (Moebooru
    ``sql_range_for_where``); None when the value is not a usable range."""
    v = value.strip()
    if not v or not v.isascii():
        return None
    m = re.match(r"^(\d+)-(\d+)$", v)
    if m:
        lo = _safe_int(m.group(1), min_val=0, max_val=_PG_INT32_MAX)
        hi = _safe_int(m.group(2), min_val=0, max_val=_PG_INT32_MAX)
        if lo is None or hi is None:
            return None
        return Q(post_count__range=(lo, hi))
    if re.match(r"^\d+-$", v):
        lo = _safe_int(v[:-1], min_val=0, max_val=_PG_INT32_MAX)
        return Q(post_count__gte=lo) if lo is not None else None
    if re.match(r"^-\d+$", v):
        hi = _safe_int(v[1:], min_val=0, max_val=_PG_INT32_MAX)
        return Q(post_count__lte=hi) if hi is not None else None
    if v.isdigit():
        exact = _safe_int(v, min_val=0, max_val=_PG_INT32_MAX)
        return Q(post_count=exact) if exact is not None else None
    return None


def _pool_or_404(pool_id: int) -> Pool:
    pool = Pool.objects.filter(id=pool_id).first()
    if pool is None:
        raise Http404("pool not found")
    return pool


def _pool_page_items(pool_id: int, page: int, per_page: int, *, total_hint: int | None = None):
    """Pool member posts via the ``pool:`` metatag (spec §2.4) — 24/page on
    the show page; deleted posts stay hidden (spec §2.6 status default)."""
    sq = SearchQuery.parse("")
    sq.pool = pool_id
    qs = Post.objects.exclude(status=Post.STATUS_DELETED).select_related("creator", "flag_detail", "flag_detail__user")
    qs = sq.apply(qs)
    total = total_hint if total_hint is not None else qs.count()
    items = list(qs[(page - 1) * per_page: page * per_page])
    return items, total


def pool_show(request, pool_id: int):
    """Moebooru ``pool#show`` — the pool's posts (24/page) + footer links."""
    pool = _pool_or_404(pool_id)
    page = _page_param(request)
    per_page = POOL_SHOW_PAGE_SIZE

    # ZIP download metadata also gives exact active non-deleted count,
    # avoiding a duplicate qs.count() in _pool_page_items.
    zip_meta = (
        PoolPost.objects.filter(pool_id=pool.id, active=True)
        .exclude(post__status=Post.STATUS_DELETED)
        .aggregate(count=Count("id"), total=Sum("post__file_size"))
    )
    zip_has_posts = bool(zip_meta["count"])
    zip_size = zip_meta["total"] or 0

    posts, total = _pool_page_items(pool.id, page, per_page, total_hint=zip_meta["count"] or 0)
    total_pages = max(1, -(-total // per_page))

    user = request.user
    can_edit = bool(user.is_authenticated) and can_user_update_pool(pool, user)
    profile = auth.get_profile(user) if user.is_authenticated else None
    is_mod_unbanned = bool(
        profile is not None
        and profile.is_mod_or_higher()
        and auth.active_ban(profile) is None
    )
    can_manage = bool(
        user.is_authenticated
        and (pool.creator_id == user.id or is_mod_unbanned)
    )
    can_copy = bool(
        profile is not None
        and profile.is_contributor_or_higher()
        and auth.active_ban(profile) is None
        and can_edit
    )
    browse_mode = request.GET.get("browse_mode") == "1"

    def show_url(p: int) -> str:
        suffix = "&browse_mode=1" if browse_mode else ""
        return f"/pool/{pool.id}/?page={p}{suffix}"

    return render(request, "booru_ui/pool_show.html", {
        "pool": pool,
        "posts": posts,
        "posts_meta": _serialize_posts_hover_meta(posts),
        "browse_mode": browse_mode,
        "total": total,
        "page": page,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page < total_pages,
        "prev_url": show_url(page - 1) if page > 1 else None,
        "next_url": show_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, show_url),
        "can_edit": can_edit,
        "can_manage": can_manage,
        "can_copy": can_copy,
        "is_logged_in": user.is_authenticated,
        "zip_has_posts": zip_has_posts,
        "zip_size_human": _human_size(zip_size),
    })


def pool_atom(request):
    """Moebooru ``pool/index.atom`` — Atom 1.0 feed of active pools."""
    from booru_core.atom import _attr as xml_attr, _text as xml_text
    from .context_processors import APP_NAME

    pools = list(
        Pool.objects.filter(is_active=True)
        .select_related("creator")
        .order_by("-updated_at", "-id")[:24]
    )
    scheme = request.scheme
    host = request.get_host()
    base = f"{scheme}://{host}"
    updated = (
        pools[0].updated_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        if pools
        else timezone.now().strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        f"<title>{xml_text(APP_NAME)} - Pools</title>",
        f'<link href="{xml_attr(base)}/pool.atom" rel="self"/>',
        f'<link href="{xml_attr(base)}/pool/" rel="alternate"/>',
        f"<id>{xml_text(base)}/pool/</id>",
        f"<updated>{updated}</updated>",
    ]
    for pool in pools:
        p_url = f"{base}/pool/{pool.id}/"
        p_upd = pool.updated_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        author = pool.creator.username if pool.creator_id else "Anonymous"
        parts.extend([
            "<entry>",
            f"<title>{xml_text(pool.pretty_name)}</title>",
            f'<link href="{xml_attr(p_url)}" rel="alternate"/>',
            f"<id>{xml_text(p_url)}</id>",
            f"<updated>{p_upd}</updated>",
            f"<author><name>{xml_text(author)}</name></author>",
            f"<summary>{xml_text(pool.description or pool.pretty_name)}</summary>",
            "</entry>",
        ])
    parts.append("</feed>")
    return HttpResponse(
        "\n".join(parts), content_type="application/atom+xml; charset=utf-8"
    )


@auth.login_required
def pool_select(request):
    """Moebooru ``pool#select`` — compact inline pool picker HTML for the
    post show Options panel."""
    post_id = _safe_pos_int(request.GET.get("post_id"))
    post = Post.objects.filter(id=post_id).first() if post_id else None
    if post is None:
        raise Http404("post not found")
    pools = _visible_pools_for(request.user).order_by(natural_sort_key("pools", "name"))
    return render(request, "booru_ui/pool_select.html", {
        "post": post,
        "pools": pools,
    })


def _human_size(n: int) -> str:
    """Moebooru ``number_to_human_size``: 1234 -> '1.2 KB'."""
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _pool_form_errors(pool) -> list[str]:
    errors = []
    if not pool.name:
        errors.append("Name can't be blank.")
    return errors


def _visible_pools_for(user) -> Pool:
    """Pools a user may add posts to (Moebooru pool#add_post GET): active,
    public or their own; anonymous sees public only."""
    qs = Pool.objects.filter(is_active=True).select_related("creator")
    if user.is_authenticated:
        return qs.filter(Q(is_public=True) | Q(creator=user))
    return qs.filter(is_public=True)


@auth.login_required
def pool_create(request):
    """Moebooru ``pool#create`` — GET form / POST create (member only)."""
    pool = Pool(creator=request.user, is_public=True)
    error = ""
    if request.method == "POST":
        name = (request.POST.get("pool[name]") or "").strip()
        pool.name = normalize_pool_name(name)
        pool.description = request.POST.get("pool[description]", "").strip()
        pool.is_public = request.POST.get("pool[is_public]") == "on"
        if not pool.name:
            error = "Name can't be blank."
        elif len(pool.name) > 255:
            error = "Name is too long (max 255 characters)."
        elif Pool.objects.filter(name=pool.name).exists():
            error = "Name has already been taken."
        else:
            pool.save()
            log_pool_history(pool, request.user, action=PoolHistory.ACTION_POOL_CREATE)
            return redirect(f"/pool/{pool.id}/?notice=Pool created")
    return render(request, "booru_ui/pool_create.html", {
        "pool": pool,
        "error": error,
        "is_logged_in": True,
    })


@auth.login_required
def pool_update(request, pool_id: int):
    """Moebooru ``pool#update`` — GET form / POST (can_be_updated_by)."""
    pool = _pool_or_404(pool_id)
    if not can_user_update_pool(pool, request.user):
        return HttpResponse("Access denied.", status=403)
    profile = auth.get_profile(request.user)
    can_manage = profile.is_mod_or_higher() or pool.creator_id == request.user.id
    error = ""
    if request.method == "POST":
        name = normalize_pool_name((request.POST.get("pool[name]") or "").strip())
        if not name:
            error = "Name can't be blank."
        elif len(name) > 255:
            error = "Name is too long (max 255 characters)."
        elif Pool.objects.filter(name=name).exclude(id=pool.id).exists():
            error = "Name has already been taken."
        else:
            previous = snapshot_pool(pool)
            pool.name = name
            pool.description = request.POST.get("pool[description]", "").strip()
            if can_manage:
                pool.is_public = request.POST.get("pool[is_public]") == "on"
                pool.is_active = request.POST.get("pool[is_active]") == "on"
            pool.save()
            log_pool_history(pool, request.user,
                             action=PoolHistory.ACTION_POOL_UPDATE,
                             previous_pool=previous)
            return redirect(f"/pool/{pool.id}/?notice=Pool updated")
    return render(request, "booru_ui/pool_update.html", {
        "pool": pool,
        "can_manage": can_manage,
        "error": error,
        "is_logged_in": True,
    })


@auth.login_required
def pool_destroy(request, pool_id: int):
    """Moebooru ``pool#destroy`` — GET confirm / POST (creator or mod+).
    A hard delete (Moebooru parity); members' pool_posts cascade."""
    pool = _pool_or_404(pool_id)
    profile = auth.get_profile(request.user)
    if not (profile.is_mod_or_higher() or pool.creator_id == request.user.id):
        return HttpResponse("Access denied.", status=403)
    if request.method == "POST":
        # Log before the hard delete (the pool FK is SET_NULL, so the row
        # survives).
        log_pool_history(pool, request.user, action=PoolHistory.ACTION_POOL_DELETE)
        pool.delete()
        return redirect("/pool/?notice=Pool deleted")
    return render(request, "booru_ui/pool_destroy.html", {
        "pool": pool,
        "is_logged_in": True,
    })


@auth.login_required
def pool_add_post(request, post_id: int):
    """Moebooru ``pool#add_post`` — GET form (post + pool select + sequence)
    / POST add (member only). Success → back to the post; an existing
    membership → 423 ``Post already exists``."""
    post = Post.objects.filter(id=post_id).first()
    if post is None:
        raise Http404("post not found")
    user = request.user
    error = ""
    if request.method == "POST":
        target_id = _safe_pos_int(request.POST.get("pool_id"))
        target = (
            Pool.objects.filter(id=target_id, is_active=True).first()
            if target_id is not None
            else None
        )
        if target is None:
            error = "Please select a pool."
            if _wants_json(request):
                return JsonResponse({"success": False, "reason": error}, status=400)
        else:
            sequence = (request.POST.get("pool[sequence]") or "").strip()[:255] or None
            try:
                add_pool_post(target, post.id, sequence=sequence, user=user)
            except PoolAccessDeniedError:
                if _wants_json(request):
                    return JsonResponse({"success": False, "reason": "Access denied."}, status=403)
                return HttpResponse("Access denied.", status=403)
            except PoolPostAlreadyExistsError:
                if _wants_json(request):
                    return JsonResponse({"success": False, "reason": "Post already exists"}, status=423)
                return HttpResponse("Post already exists", status=423)
            if _wants_json(request):
                return JsonResponse({"success": True, "pool_id": target.id, "post_id": post.id})
            return redirect(f"/post/{post.id}/?notice=Post added to pool")
    pools = _visible_pools_for(user).order_by(natural_sort_key("pools", "name"))
    return render(request, "booru_ui/pool_add_post.html", {
        "post": post,
        "pools": pools,
        "error": error,
        "is_logged_in": True,
    })


@auth.login_required
def pool_remove_post(request, pool_id: int, post_id: int):
    """Moebooru ``pool#remove_post`` — POST only (called from the pool show
    page's delete mode). JSON response + ``X-Post-Id`` header like Moebooru's
    ``respond_to_success``."""
    if request.method != "POST":
        raise Http404
    pool = _pool_or_404(pool_id)
    if not can_user_update_pool(pool, request.user):
        return HttpResponse("Access denied.", status=403)
    post = Post.objects.filter(id=post_id).first()
    if post is None:
        return HttpResponse("Post not found", status=404)
    removed = remove_pool_post(pool, post.id, user=request.user)
    response = HttpResponse(
        json.dumps({"reason": "Post removed" if removed else "Post is not in the pool"}),
        content_type="application/json",
    )
    response["X-Post-Id"] = str(post.id)
    return response


@auth.login_required
@require_POST
def pool_change_sequence(request, pool_id: int, post_id: int):
    """Post-page banner "change page" — re-sequence the membership (the
    ``pool:<n>:<seq>`` metatag, as JSON)."""
    pool = _pool_or_404(pool_id)
    if not can_user_update_pool(pool, request.user):
        return _pool_json({"reason": "Access denied."}, 403)
    if Post.objects.filter(id=post_id).first() is None:
        return _pool_json({"reason": "Post not found"}, 404)
    sequence = (request.POST.get("sequence") or "").strip()
    if not sequence or " " in sequence or len(sequence) > 255:
        return _pool_json({"reason": "Invalid page number"}, 400)
    try:
        add_pool_post(pool, post_id, sequence=sequence, user=request.user,
                      ignore_already_exists=True)
    except PoolPostAlreadyExistsError:
        return _pool_json({"reason": "Post already exists"}, 423)
    return _pool_json({"reason": "Post updated", "sequence": sequence})


@auth.login_required
@require_POST
def pool_transfer_post(request, pool_id: int, post_id: int):
    """Post-page banner "transfer to parent" — swap the membership onto the
    post's parent at the same sequence (Moebooru Pool#transfer_post)."""
    pool = _pool_or_404(pool_id)
    if not can_user_update_pool(pool, request.user):
        return _pool_json({"reason": "Access denied."}, 403)
    post = Post.objects.filter(id=post_id).first()
    if post is None:
        return _pool_json({"reason": "Post not found"}, 404)
    if post.parent_id is None:
        return _pool_json({"reason": "Post has no parent"}, 400)
    transfer_pool_post_to_parent(pool, post.id, post.parent_id, user=request.user)
    return _pool_json({"reason": "Pool post transferred to parent"})


def _pool_json(payload: dict, status: int = 200) -> HttpResponse:
    return HttpResponse(json.dumps(payload), content_type="application/json",
                        status=status)


@auth.login_required
def pool_order(request, pool_id: int):
    """Moebooru ``pool#order`` — GET form (sequence per member) / POST
    reorder (``pool_post_sequence[<pool_post_id>]=<seq>``) then
    ``update_pool_links``."""
    pool = _pool_or_404(pool_id)
    if not can_user_update_pool(pool, request.user):
        return HttpResponse("Access denied.", status=403)
    if request.method == "POST":
        from django.db import transaction as _tx

        with _tx.atomic():
            for raw_id, seq in request.POST.items():
                if not raw_id.startswith("pool_post_sequence["):
                    continue
                pp_id = _safe_pos_int(raw_id[len("pool_post_sequence["):-1])
                if pp_id is None:
                    continue
                pp = PoolPost.objects.filter(
                    id=pp_id, pool_id=pool.id
                ).first()
                if pp is None:
                    continue
                new_seq = str(seq)[:255]
                if pp.sequence != new_seq:
                    previous = {"sequence": pp.sequence}
                    PoolPost.objects.filter(id=pp.id).update(sequence=new_seq)
                    pp.refresh_from_db()
                    log_pool_history(
                        pool, request.user,
                        action=PoolHistory.ACTION_MEMBER_REORDER,
                        pool_post=pp, previous_member=previous,
                    )
            update_pool_links(pool.id)
        return redirect(f"/pool/{pool.id}/?notice=Ordering updated")
    pool_posts = list(
        pool.pool_posts.filter(active=True)
        .select_related("post")
        .order_by(*pool_sequence_order())
    )
    return render(request, "booru_ui/pool_order.html", {
        "pool": pool,
        "pool_posts": pool_posts,
        "is_logged_in": True,
    })


@auth.login_required
def pool_import(request, pool_id: int):
    """Moebooru ``pool#import`` — GET: search form (a tag query) whose results
    (≤500) render as import checkboxes; POST: ``posts[<post_id>]=<seq>``
    params imported in sequence order (existing members skipped)."""
    pool = _pool_or_404(pool_id)
    if not can_user_update_pool(pool, request.user):
        return HttpResponse("Access denied.", status=403)
    if request.method == "POST":
        # posts[<id>]=<seq> — import in ascending sequence order
        pairs = []
        for key, seq in request.POST.items():
            if not key.startswith("posts[") or not key.endswith("]"):
                continue
            pid = _safe_pos_int(key[len("posts["):-1])
            if pid is not None:
                seq_val = _safe_int(str(seq))
                pairs.append((seq_val if seq_val is not None else 0, pid))
        pairs.sort()
        existing_ids = set(
            Post.objects.filter(id__in=[pid for _, pid in pairs]).values_list("id", flat=True)
        )
        from django.db import transaction as _tx

        with _tx.atomic():
            for _, pid in pairs:
                if pid not in existing_ids:
                    continue
                try:
                    add_pool_post(pool, pid, skip_update_pool_links=True,
                                  user=request.user)
                except (PoolPostAlreadyExistsError, PoolAccessDeniedError):
                    pass
            update_pool_links(pool.id)
        return redirect(f"/pool/{pool.id}/?notice=Posts imported")

    query = (request.GET.get("query") or "").strip()
    posts = []
    if query:
        try:
            sq = SearchQuery.parse(query)
            qs = Post.objects.exclude(status=Post.STATUS_DELETED)
            qs = sq.apply(qs)
            posts = list(qs[:POOL_IMPORT_MAX_POSTS])
        except SearchError:
            posts = []
    return render(request, "booru_ui/pool_import.html", {
        "pool": pool,
        "query": query,
        "posts": posts,
        "is_logged_in": True,
    })


@auth.level_required(LEVEL_CONTRIBUTOR)
def pool_copy(request, pool_id: int):
    """Moebooru ``pool#copy`` — GET form (default ``<name> (copy)``) / POST
    copy (contributor only): new pool, same description, members re-added at
    their sequences."""
    old_pool = _pool_or_404(pool_id)
    user = request.user
    default_name = f"{old_pool.name} (copy)"
    error = ""
    if request.method == "POST":
        name = (request.POST.get("name") or "").strip() or default_name
        if len(normalize_pool_name(name)) > 255:
            error = "Name is too long (max 255 characters)."
        else:
            from django.db import IntegrityError

            try:
                new_pool = copy_pool(old_pool, user, name=name)
            except IntegrityError:
                error = "Name has already been taken."
            else:
                return redirect(f"/pool/{new_pool.id}/?notice=Pool created")
    return render(request, "booru_ui/pool_copy.html", {
        "old_pool": old_pool,
        "default_name": normalize_pool_name(default_name).replace("_", " "),
        "error": error,
        "is_logged_in": True,
    })


@auth.level_required(LEVEL_CONTRIBUTOR)
def pool_transfer_metadata(request):
    """Moebooru ``pool#transfer_metadata`` — move one pool's posts' tags to
    another pool's posts, paired in pool order (contributor only).

    Without ``from``: the "from pool number" form. With ``from`` +
    ``to``: the editable preview (from tag, to tag, computed tag string)
    that posts to ``post/update_batch`` with ``url`` set to the target
    pool page. The computed tags carry ``rating:<r>`` / ``show|hide`` /
    ``child:<from id>`` metatags where the two posts differ (Moebooru
    parity — the to post receives the from tags and takes the from post
    as a child)."""
    to_id = _safe_pos_int(request.GET.get("to"))
    to_pool = Pool.objects.filter(id=to_id).first() if to_id is not None else None
    if to_pool is None:
        raise Http404("pool not found")

    if not (request.GET.get("from") or "").strip():
        return render(request, "booru_ui/pool_transfer_metadata.html", {
            "to_pool": to_pool,
            "from_pool": None,
            "pairs": [],
            "truncated": False,
        })

    from_id = _safe_pos_int(request.GET.get("from"))
    from_pool = Pool.objects.filter(id=from_id).first() if from_id is not None else None
    if from_pool is None:
        raise Http404("pool not found")

    from_posts = _pool_posts_ordered(from_pool.id)
    to_posts = _pool_posts_ordered(to_pool.id)
    truncated = len(from_posts) != len(to_posts)
    n = min(len(from_posts), len(to_posts))

    pairs = []
    for i in range(n):
        src = from_posts[i]
        dst = to_posts[i]
        tags = list(src.tag_list)
        if src.rating != dst.rating:
            tags.append(f"rating:{src.rating}")
        if src.is_shown_in_index != dst.is_shown_in_index:
            tags.append("show" if src.is_shown_in_index else "hide")
        if src.parent_id != dst.id:
            tags.append(f"child:{src.id}")
        pairs.append({"from": src, "to": dst, "tags": " ".join(tags)})

    return render(request, "booru_ui/pool_transfer_metadata.html", {
        "to_pool": to_pool,
        "from_pool": from_pool,
        "pairs": pairs,
        "truncated": truncated,
    })


def _pool_posts_ordered(pool_id: int) -> list[Post]:
    """A pool's member posts in pool order (the ``pool:`` metatag query,
    non-deleted — the same list the pool page shows)."""
    sq = SearchQuery.parse("")
    sq.pool = pool_id
    qs = Post.objects.exclude(status=Post.STATUS_DELETED)
    return list(sq.apply(qs))


@auth.login_required
def pool_zip(request, pool_id: int):
    """Moebooru ``pool#zip`` — download the pool's posts as a ZIP (member
    only). Modernised: a real streaming archive (stored entries, at most
    one image buffered, zip64 when needed) instead of the nginx zip module;
    missing media files and deleted posts are skipped."""
    from urllib.parse import quote

    pool = _pool_or_404(pool_id)
    # pool_zip_entries is a generator (files are streamed in chunks, see
    # pool_zip.py), so the emptiness check peeks the first entry.
    entries = pool_zip_entries(pool_zip_members(pool.id), Path(settings.MEDIA_ROOT))
    first = next(entries, None)
    if first is None:
        return HttpResponse("Pool has no downloadable posts", status=404)
    filename = pool.get_zip_filename()
    return StreamingHttpResponse(
        zip_stream(itertools.chain([first], entries)),
        content_type="application/zip",
        headers={
            "Content-Disposition": (
                "attachment; filename=\"pool.zip\"; "
                f"filename*=UTF-8''{quote(filename)}"
            ),
            "X-Archive-Files": "zip",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Wiki (Moebooru ``WikiController``)
# ---------------------------------------------------------------------------

WIKI_INDEX_PAGE_SIZE = 25
WIKI_RECENT_PAGE_SIZE = 25


def _like_escape(value: str) -> str:
    """Escape LIKE/ILIKE wildcards in a user-supplied pattern fragment
    (Moebooru's ``to_escaped_for_sql_like``)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _wiki_title_param(request) -> str:
    return (request.GET.get("title") or request.POST.get("title") or "").strip()


def _wiki_int_param(request, name: str) -> int | None:
    raw = (request.GET.get(name) or request.POST.get(name) or "").strip()
    return _safe_pos_int(raw, max_val=_PG_INT32_MAX)


def _wiki_display(page: WikiPage, version: WikiPageVersion | None):
    """The page as it should be displayed: the live page, or an older
    version snapshot (Moebooru ``revert_to`` on the found page)."""
    if version is not None:
        latest = page.version
        first = version.version == 1
        last = version.version == latest
    else:
        latest = page.version
        first = latest == 1
        last = True
    source = version if version is not None else page
    return SimpleNamespace(
        page=page,
        title=source.title,
        pretty_title=source.title.replace("_", " "),
        body=source.body,
        version=source.version,
        is_locked=source.is_locked,
        user=source.user,
        updated_at=source.updated_at,
        is_first=first,
        is_last=last,
    )


def wiki(request):
    """Moebooru ``wiki#index`` — with one youjo deviation: a ``?title=``
    parameter renders the page (the target of DText ``[[wiki]]`` links),
    which is Moebooru's separate ``wiki/show`` route. Without it, the
    index listing (with full-text or ``title:`` search) is rendered."""
    if _wiki_title_param(request):
        return wiki_show(request)
    return wiki_index(request)


def wiki_index(request):
    page = _page_param(request)
    try:
        limit = max(1, min(int(request.GET.get("limit", WIKI_INDEX_PAGE_SIZE)), 100))
    except (TypeError, ValueError):
        limit = WIKI_INDEX_PAGE_SIZE

    order = "date" if request.GET.get("order") == "date" else "title"
    query = (request.GET.get("query") or "").strip()
    qs = WikiPage.objects.all()
    if query:
        if query.startswith("title:"):
            # Moebooru: title ILIKE '%…%'; youjo additionally normalizes
            # spaces → underscores so "my page" finds "my_page".
            needle = normalize_wiki_title(query[6:])
            qs = qs.filter(title__ilike=f"%{_like_escape(needle)}%")
        else:
            qs = qs.annotate(
                _match=RawSQL(
                    "search_index @@ plainto_tsquery('english', %s)", [query]
                )
            ).filter(_match=True)
    if order == "date":
        qs = qs.order_by("-updated_at", "-id")
    else:
        qs = qs.order_by("title", "id")

    total = qs.count()
    total_pages = max(1, -(-total // limit))
    pages = list(qs[(page - 1) * limit:page * limit])
    recent_pages = list(WikiPage.objects.order_by("-updated_at", "-id")[:25])

    def wiki_url(p: int) -> str:
        u = f"/wiki/?page={p}"
        if query:
            u += f"&query={quote(query)}"
        if order:
            u += f"&order={order}"
        return u

    return render(request, "booru_ui/wiki_index.html", {
        "pages": pages,
        "query": query,
        "order": order,
        "limit": limit,
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * limit < total,
        "prev_url": wiki_url(page - 1) if page > 1 else None,
        "next_url": wiki_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, wiki_url),
        "recent_pages": recent_pages,
        "sidebar_tags": _popular_sidebar_tags(),
    })


def wiki_show(request):
    """Moebooru ``wiki#show`` — a page by title, optionally ``?version=N``."""
    title = _wiki_title_param(request)
    if not title:
        return HttpResponse("no title specified", status=400)

    page = find_wiki_page(title)
    version = None
    v = _wiki_int_param(request, "version")
    if page is not None and v is not None and v != page.version:
        version = page.versions.filter(version=v).first()
        if version is None:
            version = None  # fall through to the current version

    tag = Tag.objects.filter(name=normalize_wiki_title(title)).first()

    posts = []
    if tag is not None:
        posts = list(
            Post.objects.filter(tag_array__contains=[tag.name], is_held=False)
            .exclude(status=Post.STATUS_DELETED)
            .select_related("creator")
            .order_by("id")[:8]
        )
    # Moebooru ``wiki#show`` artist block: the registry entry (if any)
    # for the page title — an artist exists independently of any tag.
    artist = (
        Artist.objects.select_related("alias", "group")
        .filter(name=normalize_wiki_title(title))
        .first()
    )

    display = _wiki_display(page, version) if page is not None else None
    viewer = auth.get_current_user(request)
    profile = auth.get_profile(viewer)
    return render(request, "booru_ui/wiki_show.html", {
        "title": title,
        "pretty_title": title.replace("_", " "),
        "page": page,
        "display": display,
        "tag": tag,
        "artist": artist,
        "artist_is_artist_type": bool(
            tag is not None and tag.tag_type == Tag.TYPE_ARTIST
        ),
        "posts": posts,
        "is_logged_in": viewer is not None,
        "is_member": profile is not None and profile.level >= LEVEL_MEMBER,
        "is_privileged": profile is not None
        and profile.is_privileged_or_higher(),
        "is_mod": profile is not None and profile.is_mod_or_higher(),
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
def wiki_new(request):
    """Moebooru ``wiki#add`` + ``wiki#create`` (member)."""
    title = _wiki_title_param(request)
    body = ""
    error = ""
    if request.method == "POST":
        title = (request.POST.get("wiki_page[title]") or title).strip()
        body = request.POST.get("wiki_page[body]", "")
        if not title:
            error = "Title can't be blank"
        elif len(normalize_wiki_title(title)) > 255:
            error = "Title is too long (max 255 characters)"
        elif not body.strip():
            error = "Body can't be blank"
        elif find_wiki_page(title) is not None:
            error = "Title has already been taken"
        else:
            page = WikiPage(
                title=normalize_wiki_title(title),
                body=body,
                user=request.user,
                ip_addr=client_ip(request),
            )
            save_wiki_page(page)
            return redirect(f"/wiki/show/?title={quote(page.title, safe='')}")
    return render(request, "booru_ui/wiki_edit.html", {
        "mode": "new",
        "title": title,
        "body": body,
        "error": error,
        "reference": True,
        "recent_pages": list(WikiPage.objects.order_by("-updated_at", "-id")[:25]),
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
def wiki_edit(request):
    """Moebooru ``wiki#edit`` + ``wiki#update`` (member).

    youjo deviation: a locked page refuses the edit form outright (403)
    instead of showing it and failing the update with 422.
    """
    title = _wiki_title_param(request)
    if not title:
        return HttpResponse("no title specified", status=400)
    page = find_wiki_page(title)
    if page is None:
        return redirect(f"/wiki/new/?title={quote(title, safe='')}")
    if page.is_locked:
        return render(request, "booru_ui/error.html",
                      {"error": "Page is locked"}, status=403)

    version = None
    v = _wiki_int_param(request, "version")
    if v is not None and v != page.version:
        version = page.versions.filter(version=v).first()
    display = _wiki_display(page, version)

    if request.method == "POST":
        new_title = (request.POST.get("wiki_page[title]") or title).strip()
        body = request.POST.get("wiki_page[body]", "")
        new_norm = normalize_wiki_title(new_title)
        if new_norm != page.title and not auth.get_profile(request.user).is_mod_or_higher():
            return render(request, "booru_ui/error.html",
                          {"error": "Only moderators can rename wiki pages"}, status=403)
        if len(new_norm) > 255:
            return render(request, "booru_ui/error.html",
                          {"error": "Title is too long (max 255 characters)"}, status=400)
        page.title = new_norm
        page.body = body
        page.user = request.user
        if (
            WikiPage.objects.filter(title=new_norm)
            .exclude(id=page.id)
            .exists()
        ):
            return render(request, "booru_ui/error.html",
                          {"error": "Title has already been taken"}, status=400)
        try:
            snapshot = save_wiki_page(page)
        except WikiPageError as exc:
            # the is_locked check above ran on a pre-lock read; a mod
            # locking the page before the save's row lock wins
            return render(request, "booru_ui/error.html",
                          {"error": str(exc)}, status=403)
        if snapshot is None:
            return render(request, "booru_ui/error.html",
                          {"error": "No change"}, status=400)
        return redirect(f"/wiki/show/?title={quote(page.title, safe='')}")

    return render(request, "booru_ui/wiki_edit.html", {
        "mode": "edit",
        "title": page.title,
        "body": display.body,
        "error": "",
        "reference": True,
        "recent_pages": list(WikiPage.objects.order_by("-updated_at", "-id")[:25]),
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
def wiki_revert(request):
    """Moebooru ``wiki#revert`` — restore an older version (member)."""
    if request.method != "POST":
        return redirect("/wiki/")
    title = _wiki_title_param(request)
    if not title:
        return HttpResponse("no title specified", status=400)
    page = find_wiki_page(title)
    if page is None:
        return HttpResponse("Page not found", status=404)
    if page.is_locked:
        return HttpResponse("Page is locked", status=422)
    version = _wiki_int_param(request, "version")
    if version is None or page.versions.filter(version=version).first() is None:
        return HttpResponse("Version not found", status=404)
    page.user = request.user
    page.ip_addr = client_ip(request)
    try:
        revert_wiki_page(page, version)
    except WikiPageError as exc:
        # the is_locked check above ran on a pre-lock read; a mod
        # locking the page before the save's row lock wins
        return HttpResponse(str(exc), status=422)
    return redirect(f"/wiki/show/?title={quote(page.title, safe='')}")


@auth.level_required(LEVEL_MOD)
def wiki_lock(request):
    """Moebooru ``wiki#lock`` (mod). Unlike Moebooru's raw-SQL toggle, the
    lock is a normal versioned save so it shows in the page history."""
    if request.method != "POST":
        return redirect("/wiki/")
    title = _wiki_title_param(request)
    page = find_wiki_page(title) if title else None
    if page is None:
        return HttpResponse("Page not found", status=404)
    page.is_locked = True
    page.user = request.user
    save_wiki_page(page, allow_locked=True)
    return redirect(f"/wiki/show/?title={quote(page.title, safe='')}")


@auth.level_required(LEVEL_MOD)
def wiki_unlock(request):
    if request.method != "POST":
        return redirect("/wiki/")
    title = _wiki_title_param(request)
    page = find_wiki_page(title) if title else None
    if page is None:
        return HttpResponse("Page not found", status=404)
    page.is_locked = False
    page.user = request.user
    save_wiki_page(page, allow_locked=True)
    return redirect(f"/wiki/show/?title={quote(page.title, safe='')}")


@auth.level_required(LEVEL_MOD)
def wiki_rename(request):
    """Moebooru ``wiki#rename`` (mod) — a dedicated endpoint instead of
    Moebooru's rename-form-POSTing-to-update trick (which let any member
    rename by crafting the request)."""
    title = _wiki_title_param(request)
    page = find_wiki_page(title) if title else None
    if page is None:
        return HttpResponse("Page not found", status=404)

    new_title = page.pretty_title
    error = ""
    if request.method == "POST":
        new_title = (request.POST.get("wiki_page[title]") or "").strip()
        new_norm = normalize_wiki_title(new_title)
        if not new_title:
            error = "Title can't be blank"
        elif len(new_norm) > 255:
            error = "Title is too long (max 255 characters)"
        elif new_norm == page.title:
            error = "No change"
        elif WikiPage.objects.filter(title=new_norm).exclude(id=page.id).exists():
            error = "Title has already been taken"
        else:
            page.title = new_norm
            page.user = request.user
            # mod-only action: Moebooru's rename works on locked pages
            save_wiki_page(page, allow_locked=True)
            return redirect(f"/wiki/show/?title={quote(page.title, safe='')}")

    return render(request, "booru_ui/wiki_rename.html", {
        "title": title,
        "page": page,
        "new_title": new_title,
        "error": error,
    })


@auth.level_required(LEVEL_MOD)
def wiki_delete(request):
    """Moebooru ``wiki#destroy`` (mod) — deletes the page and all versions."""
    if request.method != "POST":
        return redirect("/wiki/")
    title = _wiki_title_param(request)
    page = find_wiki_page(title) if title else None
    if page is None:
        return HttpResponse("Page not found", status=404)
    page.delete()
    return redirect(f"/wiki/show/?title={quote(normalize_wiki_title(title), safe='')}")


def wiki_history(request):
    """Moebooru ``wiki#history`` — a page's versions, newest first, with
    From/To radios feeding the Compare (diff) form."""
    title = _wiki_title_param(request)
    page_id = _wiki_int_param(request, "id")
    page = None
    if title:
        page = find_wiki_page(title)
    elif page_id is not None:
        page = WikiPage.objects.filter(id=page_id).first()

    versions = []
    if page is not None:
        versions = list(
            page.versions.select_related("user").order_by("-version", "-id")
        )

    rows = []
    for i, ver in enumerate(versions):
        older = versions[i + 1] if i + 1 < len(versions) else None
        rows.append({
            "version": ver,
            "from_checked": i == 1,
            "to_checked": i == 0,
            "change": wiki_page_change(ver, older),
        })
    return render(request, "booru_ui/wiki_history.html", {
        "title": title or (page.title if page is not None else ""),
        "page": page,
        "rows": rows,
    })


def wiki_diff(request):
    """Moebooru ``wiki#diff`` — compare two versions of a page."""
    title = _wiki_title_param(request)
    if not title:
        return redirect("/wiki/?notice=No title was specified")
    page = find_wiki_page(title)
    if page is None:
        return redirect("/wiki/?notice=Page with specified title does not exist")
    from_v = _wiki_int_param(request, "from")
    to_v = _wiki_int_param(request, "to")
    if from_v is None or to_v is None or from_v >= to_v:
        return redirect(f"/wiki/history/?title={quote(title, safe='')}")
    old = page.versions.filter(version=from_v).first()
    new = page.versions.filter(version=to_v).first()
    if old is None or new is None:
        return redirect(f"/wiki/history/?title={quote(title, safe='')}")
    return render(request, "booru_ui/wiki_diff.html", {
        "title": title,
        "page": page,
        "old": old,
        "new": new,
        "diff_html": mark_safe(wiki_diff_bodies(old.body, new.body)),
    })


def wiki_recent_changes(request):
    """Moebooru ``wiki#recent_changes`` — pages by last edit, optionally
    filtered to one user (the user profile's "Wiki edits" link)."""
    page = _page_param(request)
    try:
        per_page = max(1, min(int(request.GET.get("per_page", WIKI_RECENT_PAGE_SIZE)), 100))
    except (TypeError, ValueError):
        per_page = WIKI_RECENT_PAGE_SIZE

    qs = WikiPage.objects.order_by("-updated_at", "-id")
    user_id = _wiki_int_param(request, "user_id")
    if user_id is not None:
        qs = qs.filter(user_id=user_id)

    total = qs.count()
    total_pages = max(1, -(-total // per_page))
    pages = list(qs[(page - 1) * per_page:page * per_page])

    def recent_url(n: int) -> str:
        extra = f"&user_id={user_id}" if user_id is not None else ""
        return f"/wiki/recent_changes/?page={n}{extra}"

    return render(request, "booru_ui/wiki_recent_changes.html", {
        "pages": pages,
        "user_id": user_id,
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * per_page < total,
        "prev_url": recent_url(page - 1) if page > 1 else None,
        "next_url": recent_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, recent_url),
        "sidebar_tags": _popular_sidebar_tags(),
    })


def wiki_preview(request):
    """Moebooru ``wiki#preview`` — render a body as DText (AJAX from the
    edit form's Preview button)."""
    body = request.POST.get("body", request.GET.get("body", ""))
    if not body and "wiki_page[body]" in request.POST:
        body = request.POST["wiki_page[body]"]
    resp = HttpResponse(dtext_parse(body), content_type="text/html")
    resp["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return resp


# ---------------------------------------------------------------------------
# Forum (Moebooru ``ForumController`` — flat topics/replies table)
# ---------------------------------------------------------------------------

FORUM_INDEX_PAGE_SIZE = 30
FORUM_REPLY_LIST_PAGE_SIZE = 100  # index?parent_id= reply list
FORUM_SEARCH_PAGE_SIZE = 30


def _forum_post_or_404(post_id: int) -> ForumPost:
    post = (
        ForumPost.objects.select_related(
            "creator",
            "creator__profile",
            "creator__profile__avatar_post",
            "parent",
            "parent__creator",
            "parent__creator__profile",
            "parent__creator__profile__avatar_post",
        )
        .filter(id=post_id)
        .first()
    )
    if post is None:
        raise Http404("forum post not found")
    return post


def _forum_can_edit(user, post: ForumPost) -> bool:
    """Moebooru ``has_permission?(post, :creator_id)``: mods may touch any
    post, everyone else only their own."""
    if user is None or not user.is_authenticated:
        return False
    profile = auth.get_profile(user)
    if profile is not None and profile.is_mod_or_higher():
        return True
    return post.creator_id == user.id


def _forum_topic_pages(topic: ForumPost) -> int:
    return topic.pages


def forum_index(request):
    """Moebooru ``forum#index`` — topics (sticky first, then last update),
    30/page. ``?parent_id=N`` lists one topic's replies, 100/page. JSON:
    the page's posts as a flat array (API contract per Moebooru
    ``ForumPost#api_attributes``)."""
    page = _page_param(request)

    user = auth.get_current_user(request)
    profile = auth.get_profile(user)
    last_read = profile.last_forum_topic_read_at if profile is not None else None

    parent_id = _safe_pos_int(request.GET.get("parent_id"))
    if parent_id is not None:
        qs = ForumPost.objects.filter(parent_id=parent_id).order_by("id")
        per_page = FORUM_REPLY_LIST_PAGE_SIZE
    elif request.GET.get("latest"):
        # Moebooru: params[:latest] → ForumPost.latest (topics,
        # updated_at desc, page 1, 10/page) — feeds the menu resync.
        page = 1
        qs = ForumPost.objects.filter(parent_id__isnull=True).order_by(
            "-updated_at", "-id"
        )
        per_page = 10
    else:
        qs = ForumPost.objects.filter(parent_id__isnull=True).order_by(
            "-is_sticky", "-updated_at", "-id"
        )
        per_page = FORUM_INDEX_PAGE_SIZE

    qs = qs.select_related("creator", "last_updated_by")
    total = qs.count()
    items = list(qs[(page - 1) * per_page:page * per_page])

    if _wants_json(request):
        from django.http import JsonResponse

        return JsonResponse(
            [
                {
                    "id": p.id,
                    "created_at": _iso(p.created_at),
                    "updated_at": _iso(p.updated_at),
                    "title": p.title,
                    "body": p.body,
                    "creator": p.creator.username,
                    "creator_id": p.creator_id,
                    "parent_id": p.parent_id,
                    "pages": p.pages,
                }
                for p in items
            ],
            safe=False,
        )

    rows = []
    for p in items:
        rows.append({
            "post": p,
            "is_unread": last_read is None or p.updated_at > last_read,
        })
    def forum_url(p: int) -> str:
        u = f"/forum/?page={p}"
        if parent_id is not None:
            u += f"&parent_id={parent_id}"
        return u

    total_pages = max(1, -(-total // per_page))
    return render(request, "booru_ui/forum_index.html", {
        "rows": rows,
        "parent_id": parent_id,
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * per_page < total,
        "prev_url": forum_url(page - 1) if page > 1 else None,
        "next_url": forum_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, forum_url),
        "sidebar_tags": _popular_sidebar_tags(),
    })


def forum_show(request, post_id: int):
    """Moebooru ``forum#show`` — a topic with its replies, 30/page.

    Viewing a post moves the viewer's ``last_forum_topic_read_at``
    forward (Moebooru ``show`` before-action, using the shown post's
    ``updated_at``). JSON: the post's API object (the quote button
    fetches it).

    Deep links (youjo modernization of Moebooru's per-post show page):
    every post — topic or reply — has a unique id and its URL
    (``/forum/<id>/``) reaches it. HTML requests for a reply redirect to
    the topic page that contains the reply, with the post's unique
    ``#forum-post-<id>`` fragment in the Location, so the browser lands
    on the post (scroll + :target highlight). JSON requests for a reply
    return the reply's own object (quoting a reply must quote the
    reply, not the topic).
    """
    post = _forum_post_or_404(post_id)
    topic = post if post.is_parent else post.parent

    user = auth.get_current_user(request)
    if user is not None and user.is_authenticated:
        profile = auth.get_profile(user)
        if (
            profile is not None
            and (profile.last_forum_topic_read_at is None
                 or profile.last_forum_topic_read_at < post.updated_at)
        ):
            profile.last_forum_topic_read_at = post.updated_at
            profile.save(update_fields=["last_forum_topic_read_at"])

    if _wants_json(request):
        from django.http import JsonResponse

        return JsonResponse({
            "id": post.id,
            "created_at": _iso(post.created_at),
            "updated_at": _iso(post.updated_at),
            "title": post.title,
            "body": post.body,
            "creator": post.creator.username,
            "creator_id": post.creator_id,
            "parent_id": post.parent_id,
            "pages": post.pages,
        })

    if not post.is_parent:
        # Deep link: land on the topic page containing this reply. The
        # fragment in the Location makes the browser scroll to (and
        # :target-highlight) the post — the modern equivalent of
        # Moebooru's per-post /forum/show/N page, with thread context.
        before = topic.children.filter(id__lt=post.id).count()
        return redirect(
            f"/forum/{topic.id}/?page={before // FORUM_REPLIES_PER_PAGE + 1}"
            f"#forum-post-{post.id}"
        )

    page = _page_param(request)

    children_qs = (
        topic.children.select_related(
            "creator",
            "creator__profile",
            "creator__profile__avatar_post",
            "last_updated_by",
        ).order_by("id")
    )
    total = children_qs.count()
    children = list(
        children_qs[(page - 1) * FORUM_REPLIES_PER_PAGE:
                    page * FORUM_REPLIES_PER_PAGE]
    )
    per_page = FORUM_REPLIES_PER_PAGE
    total_pages = max(1, -(-total // per_page))

    def show_url(n: int) -> str:
        return f"/forum/{topic.id}/?page={n}"

    return render(request, "booru_ui/forum_show.html", {
        "topic": topic,
        "children": children,
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * per_page < total,
        "prev_url": show_url(page - 1) if page > 1 else None,
        "next_url": show_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, show_url),
        "can_reply": user is not None and user.is_authenticated
        and not topic.is_locked,
        "can_edit_topic": _forum_can_edit(user, topic),
        "is_mod": bool(
            user is not None
            and auth.get_profile(user) is not None
            and auth.get_profile(user).is_mod_or_higher()
        ),
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
def forum_new(request):
    """Moebooru ``forum#new`` — the new-topic form (member).

    ``?type=alias`` / ``?type=impl`` prefill Moebooru's tag-alias /
    tag-implication request templates.
    """
    title = ""
    body = ""
    error = ""
    prefill = request.GET.get("type", "")
    if request.method == "POST":
        title = request.POST.get("forum_post[title]", "")
        body = request.POST.get("forum_post[body]", "")
        try:
            post = create_forum_post(
                creator=request.user, title=title, body=body, parent_id=None
            )
        except ForumError as exc:
            error = str(exc)
        else:
            return redirect(f"/forum/{post.id}/")
    else:
        if prefill == "alias":
            title = "Tag Alias: "
            body = "Aliasing ___ to ___.\n\nReason: "
        elif prefill == "impl":
            title = "Tag Implication: "
            body = "Implicating ___ to ___.\n\nReason: "
    return render(request, "booru_ui/forum_new.html", {
        "title": title,
        "body": body,
        "error": error,
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
def forum_create(request):
    """Moebooru ``forum#create`` (member) — new topic (``parent_id`` 0) or
    reply. Redirects to the topic; a reply lands on its last page."""
    if request.method != "POST":
        return redirect("/forum/new/")
    raw_parent = request.POST.get("forum_post[parent_id]", "0")
    try:
        parent_id = int(raw_parent)
    except (TypeError, ValueError):
        parent_id = 0
    title = request.POST.get("forum_post[title]", "")
    body = request.POST.get("forum_post[body]", "")
    try:
        post = create_forum_post(
            creator=request.user, title=title, body=body, parent_id=parent_id
        )
    except ForumError as exc:
        return HttpResponse(str(exc), status=400)
    if post.is_parent:
        return redirect(f"/forum/{post.id}/")
    topic = ForumPost.objects.filter(id=post.root_id).first()
    last_page = _forum_topic_pages(topic) if topic is not None else 1
    return redirect(f"/forum/{post.root_id}/?page={last_page}")


@auth.login_required
def forum_edit(request, post_id: int):
    """Moebooru ``forum#edit`` (creator or mod) — the edit form."""
    post = _forum_post_or_404(post_id)
    if not _forum_can_edit(request.user, post):
        return render(request, "booru_ui/error.html",
                      {"error": "Access denied."}, status=403)
    error = ""
    if request.method == "POST":
        title = request.POST.get("forum_post[title]", post.title)
        body = request.POST.get("forum_post[body]", "")
        root = post if post.is_parent else ForumPost.objects.filter(
            id=post.parent_id
        ).first()
        if root is not None and root.is_locked:
            error = "Thread is locked"
        elif post.is_parent and not title.strip():
            error = "Title can't be blank"
        elif post.is_parent and len(title.strip()) > 255:
            error = "Title is too long (max 255 characters)"
        elif not body.strip():
            error = "Body can't be blank"
        else:
            if post.is_parent:
                post.title = title.strip()
            post.body = body
            post.save()
            return _forum_post_redirect(post)
    return render(request, "booru_ui/forum_edit.html", {
        "post": post,
        "title": post.title,
        "body": post.body,
        "error": error,
        "sidebar_tags": _popular_sidebar_tags(),
    })


def _forum_post_redirect(post: ForumPost):
    topic = post if post.is_parent else ForumPost.objects.filter(
        id=post.parent_id
    ).first()
    if topic is None:
        return redirect("/forum/")
    return redirect(f"/forum/{topic.id}/?page={_forum_topic_pages(topic)}")


@auth.login_required
def forum_update(request):
    """Moebooru ``forum#update`` (creator or mod) — save edited title/body."""
    if request.method != "POST":
        return redirect("/forum/")
    post_id = _safe_pos_int(request.POST.get("id"))
    post = ForumPost.objects.filter(id=post_id).first() if post_id is not None else None
    if post is None:
        return HttpResponse("Post not found", status=404)
    if not _forum_can_edit(request.user, post):
        return HttpResponse("Access denied", status=403)
    root = post if post.is_parent else ForumPost.objects.filter(
        id=post.parent_id
    ).first()
    if root is not None and root.is_locked:
        return HttpResponse("Thread is locked", status=400)
    title = request.POST.get("forum_post[title]", post.title)
    body = request.POST.get("forum_post[body]", "")
    if not body.strip():
        return HttpResponse("You need to enter a body", status=400)
    if post.is_parent:
        clean_title = title.strip()
        if not clean_title:
            return HttpResponse("You need to enter a title", status=400)
        if len(clean_title) > 255:
            return HttpResponse("Title is too long (max 255 characters)", status=400)
        post.title = clean_title
    post.body = body
    post.save()
    from django.core.cache import cache

    cache.delete("youjo:forum_latest")
    return _forum_post_redirect(post)


@auth.login_required
def forum_destroy(request, post_id: int):
    """Moebooru ``forum#destroy`` (creator or mod)."""
    if request.method != "POST":
        return redirect("/forum/")
    post = ForumPost.objects.filter(id=post_id).first()
    if post is None:
        return HttpResponse("Post not found", status=404)
    if not _forum_can_edit(request.user, post):
        return HttpResponse("Access denied", status=403)
    target = delete_forum_post(post)
    if target == 0:
        return redirect("/forum/")
    return redirect(f"/forum/{target}/")


@auth.login_required
def _forum_topic_action(request, post_id: int, field: str, value: bool,
                        message: str):
    """Shared stick/unstick/lock/unlock (mod-only, topics only)."""
    if request.method != "POST":
        return redirect("/forum/")
    profile = auth.get_profile(request.user)
    if profile is None or not profile.is_mod_or_higher():
        return HttpResponse("Access denied", status=403)
    post = ForumPost.objects.filter(id=post_id).first()
    if post is None:
        return HttpResponse("Post not found", status=404)
    if not post.is_parent:
        return HttpResponse("Not a topic", status=400)
    ForumPost.objects.filter(id=post_id).update(**{field: value})
    return redirect(f"/forum/{post_id}/?notice={quote(message)}")


def forum_stick(request, post_id: int):
    return _forum_topic_action(request, post_id, "is_sticky", True,
                               "Topic stickied")


def forum_unstick(request, post_id: int):
    return _forum_topic_action(request, post_id, "is_sticky", False,
                               "Topic unstickied")


def forum_lock(request, post_id: int):
    return _forum_topic_action(request, post_id, "is_locked", True,
                               "Topic locked")


def forum_unlock(request, post_id: int):
    return _forum_topic_action(request, post_id, "is_locked", False,
                               "Topic unlocked")


@auth.login_required
@require_POST
def forum_mark_all_read(request):
    """Moebooru ``forum#mark_all_read`` — set the read marker to now."""
    profile = auth.get_profile(request.user)
    profile.last_forum_topic_read_at = timezone.now()
    profile.save(update_fields=["last_forum_topic_read_at"])
    if _wants_json(request):
        from django.http import HttpResponse

        return HttpResponse(status=204)
    return redirect("/forum/?notice=All topics marked as read")


def forum_preview(request):
    """Moebooru ``forum#preview`` — render the (title, body) as a post
    block (AJAX from the new/reply form's Preview button)."""
    if request.method != "POST":
        return HttpResponse("", content_type="text/html")
    title = request.POST.get("forum_post[title]", "")
    body = request.POST.get("forum_post[body]", "")
    user = auth.get_current_user(request)
    # Moebooru parity: the preview post is unsaved, so its id is nil — the
    # ``dtext:post.id`` filter in _forum_post.html falls back to "".
    preview = SimpleNamespace(
        id=None,
        title=title,
        body=body,
        creator=user if user is not None else None,
        creator_id=getattr(user, "id", None),
        created_at=timezone.now(),
    )
    html = render(request, "booru_ui/_forum_post.html", {
        "post": preview,
        "preview": True,
        "is_mod": False,
        "can_edit_topic": False,
    }).content.decode()
    resp = HttpResponse(html, content_type="text/html")
    resp["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return resp


def forum_search(request):
    """Moebooru ``forum#search`` — full-text over the tsvector index,
    newest first, 30/page (parents and replies)."""
    page = _page_param(request)
    query = (request.GET.get("query") or "").strip()
    qs = ForumPost.objects.select_related(
        "parent", "creator", "last_updated_by"
    ).order_by("-id")
    if query:
        qs = qs.annotate(
            _match=RawSQL(
                '"forum_post"."search_index" @@ plainto_tsquery(\'english\', %s)',
                [query],
            )
        ).filter(_match=True)
    total = qs.count()
    items = list(
        qs[(page - 1) * FORUM_SEARCH_PAGE_SIZE:page * FORUM_SEARCH_PAGE_SIZE]
    )
    total_pages = max(1, -(-total // FORUM_SEARCH_PAGE_SIZE))
    def forum_search_url(p: int) -> str:
        return f"/forum/search/?query={quote(query)}&page={p}"
    return render(request, "booru_ui/forum_search.html", {
        "items": items,
        "query": query,
        "searched": bool(query),
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * FORUM_SEARCH_PAGE_SIZE < total,
        "prev_url": forum_search_url(page - 1) if page > 1 else None,
        "next_url": forum_search_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, forum_search_url),
        "sidebar_tags": _popular_sidebar_tags(),
    })


def _iso(dt) -> str:
    from booru_core.models import _iso8601

    return _iso8601(dt)


# ---------------------------------------------------------------------------
# Notes / "Translations" (Moebooru NoteController)
# ---------------------------------------------------------------------------

NOTE_INDEX_PAGE_SIZE = 16  # posts ordered by last_noted_at
NOTE_INDEX_POST_PAGE_SIZE = 100  # with ?post_id=
NOTE_SEARCH_PAGE_SIZE = 25
NOTE_HISTORY_PAGE_SIZE = 25
NOTE_HISTORY_FILTERED_PAGE_SIZE = 50

#: Moebooru's Rails boolean cast for the ``is_active`` param.
_FALSEY = ("", "0", "false", "f", "n", "no")


def _note_error(message: str, request, status: int = 400):
    if _wants_json(request):
        from django.http import JsonResponse

        return JsonResponse({"reason": message}, status=status)
    from django.http import HttpResponse

    return HttpResponse(message, status=status)


def note_index(request):
    """Moebooru note#index — posts ordered by ``last_noted_at`` desc
    (16/page; 100/page with ``?post_id=``). JSON: the page's notes as a flat
    array of note API objects (per post, newest first)."""
    page = _page_param(request)

    qs = (
        Post.objects.select_related("creator")
        .filter(is_held=False)
        .exclude(status=Post.STATUS_DELETED)
        .exclude(last_noted_at=None)
        .order_by("-last_noted_at", "-id")
    )
    post_id_int = _safe_pos_int(request.GET.get("post_id"))
    if post_id_int is not None:
        qs = qs.filter(id=post_id_int)
        per_page = NOTE_INDEX_POST_PAGE_SIZE
    else:
        per_page = NOTE_INDEX_PAGE_SIZE

    total = qs.count()
    posts = list(
        qs[(page - 1) * per_page:page * per_page]
    )

    if _wants_json(request):
        from django.http import JsonResponse

        post_ids = [p.id for p in posts]
        notes_by_post: dict[int, list] = {}
        if post_ids:
            for n in Note.objects.filter(post_id__in=post_ids).order_by("-id"):
                notes_by_post.setdefault(n.post_id, []).append(n.api_attributes)
        data = []
        for p in posts:
            data.extend(notes_by_post.get(p.id, ()))
        return JsonResponse(data, safe=False)

    def note_url(p: int) -> str:
        url = f"/note/?page={p}"
        if post_id_int is not None:
            url += f"&post_id={post_id_int}"
        return url

    total_pages = max(1, -(-total // per_page))
    return render(request, "booru_ui/note_index.html", {
        "posts": posts,
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * per_page < total,
        "prev_url": note_url(page - 1) if page > 1 else None,
        "next_url": note_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, note_url),
    })


def note_search(request):
    """Moebooru note#search — full-text over the tsvector index
    (``plainto_tsquery``), ordered by id, 25/page."""
    page = _page_param(request)

    query = (request.GET.get("query") or "").strip()
    notes = None
    if query:
        notes = (
            Note.objects.select_related("post", "author")
            .filter(post__is_held=False)
            .exclude(post__status=Post.STATUS_DELETED)
            .annotate(
                _match=RawSQL(
                    "search_index @@ plainto_tsquery('english', %s)", [query]
                )
            )
            .filter(_match=True)
            .order_by("id")
        )

    total = 0 if notes is None else notes.count()
    items = [] if notes is None else list(
        notes[(page - 1) * NOTE_SEARCH_PAGE_SIZE:page * NOTE_SEARCH_PAGE_SIZE]
    )
    def note_url(p: int) -> str:
        return f"/note/search/?query={quote(query)}&page={p}"

    total_pages = max(1, -(-total // NOTE_SEARCH_PAGE_SIZE))
    return render(request, "booru_ui/note_search.html", {
        "notes": items,
        "query": query,
        "searched": bool(query),
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * NOTE_SEARCH_PAGE_SIZE < total,
        "prev_url": note_url(page - 1) if page > 1 else None,
        "next_url": note_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, note_url),
        "sidebar_tags": _popular_sidebar_tags(),
    })


def note_history(request):
    """Moebooru note#history — version snapshots (25/page; 50/page with an
    ``?id=`` note / ``?post_id=`` / ``?user_id=`` filter)."""
    page = _page_param(request)

    qs = (
        NoteVersion.objects.select_related("note", "post", "author")
        .filter(post__is_held=False)
        .exclude(post__status=Post.STATUS_DELETED)
        .order_by("-id")
    )
    per_page = NOTE_HISTORY_PAGE_SIZE
    id_int = _safe_pos_int(request.GET.get("id"))
    post_int = _safe_pos_int(request.GET.get("post_id"))
    user_int = _safe_pos_int(request.GET.get("user_id"))
    if id_int is not None:
        qs = qs.filter(note_id=id_int)
    elif post_int is not None:
        per_page = NOTE_HISTORY_FILTERED_PAGE_SIZE
        qs = qs.filter(post_id=post_int)
    elif user_int is not None:
        per_page = NOTE_HISTORY_FILTERED_PAGE_SIZE
        qs = qs.filter(author_id=user_int)

    total = qs.count()
    items = list(
        qs[(page - 1) * per_page:page * per_page]
    )

    def history_url(p: int) -> str:
        url = f"/note/history/?page={p}"
        if id_int is not None:
            url += f"&id={id_int}"
        elif post_int is not None:
            url += f"&post_id={post_int}"
        elif user_int is not None:
            url += f"&user_id={user_int}"
        return url

    total_pages = max(1, -(-total // per_page))
    return render(request, "booru_ui/note_history.html", {
        "versions": items,
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * per_page < total,
        "prev_url": history_url(page - 1) if page > 1 else None,
        "next_url": history_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, history_url),
    })


@auth.login_required
def note_update(request):
    """Moebooru note#update — the single create/edit action (AJAX endpoint).

    New notes arrive with a client-side negative ``id`` and ``note[post_id]``;
    existing notes with a positive ``id``. Missing geometry/body params keep
    their current values (the ``is_active=0`` soft-remove flow sends only
    ``note[is_active]``). A note-locked post is rejected with
    422 ``Post is locked`` (spec §3.3).
    """
    if request.method != "POST":
        if _wants_json(request):
            return _note_error("POST required", request, status=405)
        return redirect("/note/")

    note_params = {
        k[5:-1]: v
        for k, v in request.POST.items()
        if k.startswith("note[") and k.endswith("]")
    }
    param_id = _safe_int(request.POST.get("id", "0"), min_val=-_PG_INT64_MAX, max_val=_PG_INT64_MAX) or 0

    if "post_id" in note_params:
        post_id = _safe_pos_int(note_params["post_id"]) or 0
        post = Post.objects.filter(id=post_id).first()
        if post is None:
            return _note_error("Post not found", request, status=404)
        note = Note(post=post)
    else:
        note = Note.objects.filter(id=param_id).first() if param_id > 0 else None
        if note is None:
            return _note_error("Note not found", request, status=404)
        post = note.post

    profile = auth.get_profile(request.user)
    if post.status == Post.STATUS_DELETED and not profile.is_mod_or_higher():
        return _note_error("Post is locked", request, status=422)
    if post.is_note_locked and not profile.is_mod_or_higher():
        return _note_error("Post is locked", request, status=422)

    note.author = request.user
    for key in ("x", "y", "width", "height"):
        if key in note_params:
            try:
                fval = float(note_params[key])
                if math.isfinite(fval):
                    setattr(note, key, max(0, min(int(fval), _PG_INT32_MAX)))
            except (TypeError, ValueError, OverflowError):
                pass
    if "body" in note_params:
        note.body = note_params["body"]
    if "is_active" in note_params:
        note.is_active = note_params["is_active"] not in _FALSEY

    note.blank_body()
    save_note(note)

    if _wants_json(request):
        from django.http import JsonResponse

        return JsonResponse({
            "reason": "Note updated",
            "new_id": note.id,
            "old_id": param_id,
            "formatted_body": note.formatted_body,
        })
    return redirect("/note/")


@auth.login_required
def note_revert(request):
    """Moebooru note#revert — restore a version snapshot; the revert itself
    is saved as the next version (so it shows up in the history)."""
    if request.method != "POST":
        return redirect("/note/history/")
    # id/version arrive via the query string from the history page's
    # data-method="post" anchor (Moebooru: /note/revert/:id?version=N), or
    # as POST fields from tests/clients — merge both (the anchor's form
    # body carries only the CSRF token).
    params = request.GET.copy()
    params.update(request.POST)
    note_id = _safe_pos_int(params.get("id"))
    version = _safe_pos_int(params.get("version"))
    if note_id is None or version is None:
        return HttpResponse("Bad request", status=400)

    note = Note.objects.select_related("post").filter(id=note_id).first()
    if note is None:
        return HttpResponse("Note not found", status=404)
    profile = auth.get_profile(request.user)
    if note.post.status == Post.STATUS_DELETED and not profile.is_mod_or_higher():
        return HttpResponse("Post is locked", status=422)
    if note.post.is_note_locked and not profile.is_mod_or_higher():
        return HttpResponse("Post is locked", status=422)
    if note.versions.filter(version=version).first() is None:
        return HttpResponse("Version not found", status=404)

    note.author = request.user
    revert_note(note, version)
    return redirect(f"/note/history/?id={note.id}")


ARTIST_PAGE_SIZE = 25  # Moebooru artist#index: 25/page, 50 when filtered


def artists(request):
    """Legacy plural URL — Moebooru serves the artist index at /artist
    (bots scrape the singular), so /artists/ 302s there with the query
    string preserved."""
    qs = request.META.get("QUERY_STRING")
    return redirect("/artist/" + (f"?{qs}" if qs else ""))


def artist_index(request):
    """Moebooru ``artist#index`` — the artist registry: name-prefix
    search (normalized), URL search, name/date ordering, 25/page (50
    when filtered).

    Moebooru serves this action as ``artist(.:format)``: the JSON branch
    renders the page's artists as a bare array (the edit form's
    "Find artists" link posts ``{url, limit}`` to ``/artist.json``)."""
    if (
        request.path.endswith(".json")
        or "application/json" in (request.headers.get("Accept") or "")
    ):
        data = request.POST if request.method == "POST" else request.GET
        name = (data.get("name") or "").strip()
        url = (data.get("url") or "").strip()
        qs = Artist.objects.all()
        if url:
            pattern = artist_url_pattern(url)
            qs = qs.filter(urls__ilike=pattern) if pattern else qs.none()
        elif name:
            qs = qs.filter(name__startswith=normalize_artist_name(name))
        qs = qs.order_by("name")
        per_page = 50 if (name or url) else 25
        items = list(qs[:per_page])
        return JsonResponse([{"id": a.id, "name": a.name} for a in items], safe=False)

    name = (request.GET.get("name") or "").strip()
    url = (request.GET.get("url") or "").strip()
    order = (request.GET.get("order") or "").strip().lower()
    page = _page_param(request)

    qs = Artist.objects.select_related("alias", "group", "updater")
    if name:
        qs = qs.filter(name__startswith=normalize_artist_name(name))
    else:
        pattern = artist_url_pattern(url)
        if pattern:
            qs = qs.filter(urls__ilike=pattern)
    if order == "date":
        qs = qs.order_by("-updated_at", "name")
    else:
        qs = qs.order_by("name")

    per_page = 50 if (name or url) else 25
    total = qs.count()
    items = list(qs[(page - 1) * per_page : page * per_page])
    user = auth.get_current_user(request)
    profile = auth.get_profile(user) if user is not None else None

    def artist_url(p: int) -> str:
        u = f"/artist/?page={p}"
        if name:
            u += f"&name={quote(name)}"
        if url:
            u += f"&url={quote(url)}"
        if order:
            u += f"&order={order}"
        return u

    total_pages = max(1, -(-total // per_page))
    return render(request, "booru_ui/artist_index.html", {
        "artists": items,
        "name": name,
        "url": url,
        "order": order,
        "page": page,
        "total": total,
        "per_page": per_page,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * per_page < total,
        "prev_url": artist_url(page - 1) if page > 1 else None,
        "next_url": artist_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, artist_url),
        "is_logged_in": bool(user is not None and user.is_authenticated),
        "is_member": bool(profile is not None and profile.is_member_or_higher()),
        "is_privileged": bool(
            profile is not None and profile.is_privileged_or_higher()
        ),
        "sidebar_tags": _popular_sidebar_tags(),
    })


def _artist_or_404(artist_id: int) -> Artist:
    artist = Artist.objects.select_related("alias", "group", "updater").filter(
        id=artist_id
    ).first()
    if artist is None:
        raise Http404("artist not found")
    return artist


def artist_show(request, artist_id: int):
    """Moebooru ``artist#show`` — an artist's page IS its wiki page."""
    artist = _artist_or_404(artist_id)
    return redirect(f"/wiki/show/?title={quote(artist.name, safe='')}")


def artist_show_by_name(request):
    """Moebooru ``artist#show`` (name variant) — an artist-type tag with
    no registry entry bounces to the create form pre-filled with the
    name; a known artist goes to its wiki page."""
    name = normalize_artist_name(request.GET.get("name"))
    if not name:
        return redirect("/artist/")
    artist = Artist.objects.filter(name=name).first()
    if artist is None:
        return redirect(f"/artist/new/?name={quote(name, safe='')}")
    return redirect(f"/wiki/show/?title={quote(artist.name, safe='')}")


@auth.login_required
def artist_new(request):
    """Moebooru ``artist#create`` (member) — GET form, POST create.
    ``?name=`` pre-fills the name and (from the first matching post's
    source) the URL field."""
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    name = ""
    urls = ""
    alias_names = ""
    member_names = ""
    notes = ""
    error = ""
    alias_of = None
    alias_of_id = None
    if request.method == "GET":
        name = (request.GET.get("name") or "").strip()
        if name:
            urls = artist_url_prefill(name)
        alias_names = (request.GET.get("jp_name") or "").strip()
        alias_of_raw = request.GET.get("alias_of") or request.GET.get("alias_id")
        if alias_of_raw and str(alias_of_raw).isdigit():
            alias_of = Artist.objects.filter(id=int(alias_of_raw)).first()
    else:
        name = request.POST.get("artist[name]", "")
        urls = request.POST.get("artist[urls]", "")
        alias_names = request.POST.get("artist[alias_names]", "")
        member_names = request.POST.get("artist[member_names]", "")
        notes = request.POST.get("artist[notes]", "")
        alias_of_raw = request.POST.get("artist[alias_of]")
        if alias_of_raw and str(alias_of_raw).isdigit():
            alias_of_id = int(alias_of_raw)
        try:
            artist = create_artist(
                request.user,
                name,
                urls,
                alias_names,
                member_names,
                notes,
                alias_of_id,
            )
            return redirect(
                f"/artist/{artist.id}/?notice={quote('Artist created')}"
            )
        except ArtistError as exc:
            error = str(exc)
    return render(request, "booru_ui/artist_new.html", {
        "name": name,
        "urls": urls,
        "alias_names": alias_names,
        "member_names": member_names,
        "notes": notes,
        "error": error,
        "alias_of": alias_of,
        "sidebar_tags": _popular_sidebar_tags(),
    })


def _artist_form_values(request, artist: Artist) -> dict:
    page = find_wiki_page(artist.name)
    return {
        "name": artist.name,
        "urls": artist.urls,
        "alias_names": ", ".join(a.name for a in artist.aliases.order_by("name")),
        "member_names": ", ".join(m.name for m in artist.members.order_by("name")),
        "notes": page.body if page is not None else "",
        "notes_locked": bool(page is not None and page.is_locked),
    }


@auth.login_required
def artist_edit(request, artist_id: int):
    """Moebooru ``artist#update`` (GET) — the edit form (member)."""
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    artist = _artist_or_404(artist_id)
    values = _artist_form_values(request, artist)
    return render(request, "booru_ui/artist_edit.html", {
        "artist": artist,
        **values,
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
def artist_update(request, artist_id: int):
    """Moebooru ``artist#update`` (POST) — persist name/urls/aliases/
    members/notes (member)."""
    if request.method != "POST":
        return redirect(f"/artist/{artist_id}/edit/")
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    artist = _artist_or_404(artist_id)
    try:
        update_artist(
            artist,
            request.user,
            request.POST.get("artist[name]", ""),
            request.POST.get("artist[urls]", ""),
            request.POST.get("artist[alias_names]", ""),
            request.POST.get("artist[member_names]", ""),
            request.POST.get("artist[notes]", ""),
        )
        return redirect(
            f"/artist/{artist.id}/?notice={quote('Artist updated')}"
        )
    except ArtistError as exc:
        return redirect(
            f"/artist/{artist_id}/edit/?error={quote(str(exc))}"
        )


def artist_delete(request, artist_id: int):
    """Moebooru ``artist#destroy`` (privileged) — GET confirmation,
    POST commit=Yes deletes (aliases/members are unlinked via SET_NULL)."""
    user = auth.get_current_user(request)
    profile = auth.get_profile(user) if user is not None else None
    if profile is None or not profile.is_privileged_or_higher():
        if user is None:
            return redirect("/login/?url=/artist")
        return HttpResponse("Access denied", status=403)
    if auth.active_ban(profile) is not None:
        return HttpResponse("This account is blocked.", status=403)
    artist = _artist_or_404(artist_id)
    if request.method == "POST":
        if request.POST.get("commit") == "Yes":
            artist.delete()
            return redirect("/artist/?notice=Artist deleted")
        return redirect("/artist/")
    return render(request, "booru_ui/artist_delete.html", {
        "artist": artist,
        "sidebar_tags": _popular_sidebar_tags(),
    })


def artist_preview(request):
    """Moebooru ``artist#preview`` — DText-render the notes field
    (layout-less fragment for the edit form's Preview button)."""
    if request.method != "POST":
        return HttpResponse("method not allowed", status=405)
    notes = request.POST.get("artist[notes]", "")
    resp = HttpResponse(dtext_parse(notes), content_type="text/html")
    resp["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return resp


def help_artists(request):
    return render(request, "booru_ui/help_artists.html",
                  {"sidebar_tags": _popular_sidebar_tags()})


def more(request):
    """Legacy alias: the site map moved to ``/static/more/`` (Moebooru
    ``static#more``)."""
    return redirect("/static/more/")


def static_more(request):
    """``static#more`` — the board's site map: every section, with the
    not-yet-implemented Moebooru features linked to stub pages."""
    user = auth.get_current_user(request)
    profile = auth.get_profile(user)
    return render(request, "booru_ui/static_more.html", {
        "sidebar_tags": _popular_sidebar_tags(),
        "is_admin": bool(profile and profile.is_admin_or_higher()),
    })


def terms_of_service(request):
    """``static#terms_of_service`` — the board's terms of service
    (Moebooru's static controller serves it through its "bare" layout —
    youjo's ``base_bare.html``; no site header/menu/subnavbar).

    The "I Agree" link returns to the ``?url=`` target (the signup
    flow) after setting the ``tos`` cookie (Moebooru
    ``Cookies('tos', '1')``); ``url`` must be same-site, like the
    login view's redirect param."""
    url_param = _safe_redirect_url(request, request.GET.get("url") or "", "/")
    return render(request, "booru_ui/terms_of_service.html", {
        "agree_url": url_param,
    })


def static_500(request):
    """``static#500`` (GET/POST) — the custom 500 page.

    Moebooru renders ``static/500.html.erb`` — an
    "<h1>{@ex.class} exception raised</h1>" heading plus the message and
    each backtrace line in a monospace list; its ``@ex`` was never
    wired up, so hitting the route always produced a 500. youjo keeps
    the route (and its always-a-500 behaviour) but makes it
    deterministic: the view raises a sentinel exception and renders the
    page from it, so the route always demonstrates exactly what a real
    server error looks like. The same template serves as the site-wide
    custom 500 page (``server_error``, the ``handler500`` used when
    DEBUG is off).
    """
    if request.method not in ("GET", "POST"):
        raise Http404("no such route")
    try:
        raise RuntimeError("Simulated server error (Moebooru static#500)")
    except RuntimeError as ex:
        return _render_500(request, ex)


def server_error(request, exception=None):
    """Django ``handler500`` — the site-wide custom 500 page (Moebooru
    ``static/500`` template). Django 5.2 calls the handler with the
    request only, so real errors show the generic message; the full
    class/message/backtrace form is demonstrated by ``/static/500/``."""
    if exception is None:
        exception = RuntimeError("Internal server error")
    return _render_500(request, exception)


def _render_500(request, ex):
    lines: list[str] = []
    if settings.DEBUG and ex.__traceback__ is not None:
        lines = [
            line.rstrip("\n") for line in traceback.format_tb(ex.__traceback__)
        ]
    return render(
        request,
        "booru_ui/static_500.html",
        {
            "ex": ex,
            "ex_class": ex.__class__.__name__,
            "ex_lines": lines,
        },
        status=500,
    )


# ---------------------------------------------------------------------------
# Invites (Moebooru UserController#invites)
# ---------------------------------------------------------------------------

#: Levels the invite form offers (Moebooru: Contributor and Privileged only).
INVITE_LEVEL_CHOICES = (
    (LEVEL_CONTRIBUTOR, "Contributor"),
    (LEVEL_PRIVILEGED, "Privileged"),
)


@auth.level_required(LEVEL_JANITOR)
def user_invites(request):
    """``user#invites`` — a janitor+ vouches for existing members, raising
    their level to at most Contributor and spending one of the inviter's
    admin-maintained invites.

    POST takes ``member[name]`` + ``member[level]`` and redirects back with
    a notice (Moebooru parity: every outcome is a :notice flash).
    """
    if request.method == "POST":
        # Moebooru: every POST redirects back to the page (PRG), whether or
        # not a member[...] payload was present.
        notice = ""
        if "member[name]" in request.POST or "member[level]" in request.POST:
            name = request.POST.get("member[name]") or ""
            level = _parse_int_prefix(request.POST.get("member[level]") or "")
            try:
                services.invite_user(request.user, name, level)
                notice = "User was invited"
            except services.NoInvitesError:
                notice = "You have no invites for use"
            except services.AccountNotFoundError:
                notice = "Account not found"
            except services.HasNegativeRecordError:
                notice = (
                    "This use has a negative record and must be invited by an admin"
                )
            except services.InvalidInviteLevelError:
                notice = "Invalid member level"
        if notice:
            return redirect(f"/user/invites/?notice={notice}")
        return redirect("/user/invites/")
    return _user_invites_page(request)


def _user_invites_page(request):
    from django.db.models.functions import Lower

    user = request.user
    invited = [
        {
            "user": profile.user,
            # Moebooru: Post.where(user_id: user.id).count (any status)
            "posts": Post.objects.filter(creator=profile.user).count(),
            # Moebooru: user.post_votes.where(score: 3).count (favourites)
            "favorites": PostVote.objects.filter(user=profile.user, score=3).count(),
        }
        for profile in UserProfile.objects.filter(invited_by=user)
        .select_related("user")
        .order_by(Lower("user__username"), "id")
    ]
    return render(request, "booru_ui/user/invites.html", {
        "invited": invited,
        "level_choices": INVITE_LEVEL_CHOICES,
        "prefill_name": (request.GET.get("name") or "").strip(),
    })


# ---------------------------------------------------------------------------
# Admin user tools (Moebooru AdminController#edit_user / #reset_password)
# ---------------------------------------------------------------------------

#: Levels the admin may assign (Moebooru: every level above Blocked).
ADMIN_LEVEL_CHOICES = [
    (LEVEL_MEMBER, LEVEL_NAMES[LEVEL_MEMBER]),
    (LEVEL_PRIVILEGED, LEVEL_NAMES[LEVEL_PRIVILEGED]),
    (LEVEL_CONTRIBUTOR, LEVEL_NAMES[LEVEL_CONTRIBUTOR]),
    (LEVEL_JANITOR, LEVEL_NAMES[LEVEL_JANITOR]),
    (LEVEL_MOD, LEVEL_NAMES[LEVEL_MOD]),
    (LEVEL_ADMIN, LEVEL_NAMES[LEVEL_ADMIN]),
]


def _admin_random_password() -> str:
    """Cryptographically random pronounceable throwaway password
    (6 consonant-vowel pairs + 4 random digits via ``secrets``)."""
    consonants = "bcdfghjklmnpqrstvwxyz"
    vowels = "aeiou"
    return (
        "".join(secrets.choice(consonants) + secrets.choice(vowels) for _ in range(6))
        + f"{secrets.randbelow(10000):04d}"
    )


@auth.level_required(LEVEL_ADMIN)
def admin_index(request):
    """``admin#index`` — the admin dashboard: the link page to the admin
    tools (Moebooru routes ``get "admin"`` + ``get "admin/index"``).
    Moebooru has no nav link to it — admins find it by URL.

    Not ported: Moebooru's ``cache_stats`` / ``reset_post_stats``
    actions, which inspect ``Rails.cache`` keys for post-search
    performance stats that youjo does not compute (and which the index
    page itself never links).
    """
    return render(request, "booru_ui/admin/index.html", {})


@auth.level_required(LEVEL_ADMIN)
def admin_edit_user(request):
    """``admin#edit_user`` — the admin tool to change a user's level
    (Moebooru only offers levels above Blocked)."""
    if request.method == "POST":
        name = (request.POST.get("user[name]") or "").strip()
        level_raw = (request.POST.get("user[level]") or "").strip()
        user = auth.find_user_by_name(name)
        if user is None:
            return redirect("/admin/edit_user/?notice=User not found")
        if level_raw not in {str(value) for value, _ in ADMIN_LEVEL_CHOICES}:
            return _admin_edit_user_page(request, error="Invalid level selected.")
        profile = user.profile
        profile.level = int(level_raw)
        profile.save(update_fields=["level"])
        return redirect("/admin/edit_user/?notice=User updated")
    return _admin_edit_user_page(request)


def _admin_edit_user_page(request, *, user_name: str = "", level: str = "", error: str = ""):
    return render(request, "booru_ui/admin/edit_user.html", {
        "user_name": user_name,
        "level": level,
        "error": error,
        "level_choices": ADMIN_LEVEL_CHOICES,
    })


@auth.level_required(LEVEL_ADMIN)
def admin_reset_password(request):
    """``admin#reset_password`` — resets another user's password to a fresh
    random one and shows it in the notice (Moebooru's e-mail delivery is not
    ported — youjo sends no e-mail)."""
    if request.method == "POST":
        name = (request.POST.get("user[name]") or "").strip()
        user = auth.find_user_by_name(name)
        if user is None:
            return redirect("/admin/reset_password/?notice=That account does not exist")
        new_password = _admin_random_password()
        user.set_password(new_password)
        user.save(update_fields=["password"])
        # The throwaway password is shown in the page body only — a
        # redirect URL would leak it to the access log and to the
        # Referer of any same-origin request made from that page.
        return render(request, "booru_ui/admin/reset_password.html", {
            "notice": f"Password reset to {new_password}",
        })
    return render(request, "booru_ui/admin/reset_password.html", {})


@auth.level_required(LEVEL_ADMIN)
def admin_settings(request):
    """``admin#settings`` — runtime board settings (auto-tagger toggle,
    minimum user level, and per-user rate limit)."""
    from booru_core.site_settings import (
        TAGGER_LEVEL_CHOICES,
        VALID_TAGGER_LEVELS,
        get_tagger_policy,
        save_tagger_policy,
    )

    error = ""
    if request.method == "POST":
        enabled = request.POST.get("tagger_enabled") in ("1", "on", "true")
        raw_level = (request.POST.get("tagger_min_level") or "").strip()
        raw_rate = (request.POST.get("tagger_rate_limit") or "").strip()
        try:
            min_level = int(raw_level)
        except ValueError:
            min_level = -1
        try:
            rate_limit = int(raw_rate) if raw_rate else 0
        except ValueError:
            rate_limit = -1

        if min_level not in VALID_TAGGER_LEVELS:
            error = "Invalid minimum user level selected."
        elif rate_limit < 0 or rate_limit > 1000:
            error = "Rate limit must be between 0 and 1000."
        else:
            save_tagger_policy(
                enabled=enabled,
                min_level=min_level,
                rate_limit=rate_limit,
            )
            return redirect("/admin/settings/?notice=Settings saved")

    return render(request, "booru_ui/admin/settings.html", {
        "policy": get_tagger_policy(),
        "level_choices": TAGGER_LEVEL_CHOICES,
        "notice": (request.GET.get("notice") or "").strip(),
        "error": error,
    })


# ---------------------------------------------------------------------------
# Reports (Moebooru ReportController + lib/report.rb)
#
# Five public pages: tag_updates / note_updates / wiki_updates /
# post_uploads (one shared "common" layout: date+limit+level form, a
# top-N users table with an "Other" row, a percentage column and a
# Total tfoot) and votes (a star-breakdown table, no form).
# ---------------------------------------------------------------------------

REPORT_DEFAULT_LIMIT = 29  # Moebooru: (parse_int(params[:limit]) || 29).clamp(1, 100)
REPORT_MIN_LIMIT = 1
REPORT_MAX_LIMIT = 100
REPORT_VOTES_LIMIT = 29  # Moebooru: usage_by_user("post_votes", ..., 29, 0, ...)


def _parse_int_prefix(raw: str) -> int:
    """Moebooru's ``String#to_i``: the leading integer prefix, else 0
    (``"29abc"`` → 29, ``"abc"`` → 0)."""
    match = re.match(r"\s*[+-]?\d+", raw or "")
    return int(match.group()) if match else 0


def _report_date_param(request, name: str, default: date) -> date:
    """Moebooru's ``parse_date``: missing/unparseable → the default."""
    raw = (request.GET.get(name) or "").strip()
    if not raw:
        return default
    try:
        return date.fromisoformat(raw[:128])
    except ValueError:
        return default


def _report_params(request) -> tuple[date, date, int, int | None]:
    """Moebooru's ``set_dates``: start (default 3 days ago), end
    (default tomorrow), limit (default 29, clamped 1–100) and the
    exact-level filter (blank/0 = all levels)."""
    today = timezone.localdate()
    start = _report_date_param(request, "start_date", today - timedelta(days=3))
    end = _report_date_param(request, "end_date", today + timedelta(days=1))
    limit_raw = (request.GET.get("limit") or "").strip()
    limit = _parse_int_prefix(limit_raw) if limit_raw else REPORT_DEFAULT_LIMIT
    limit = max(REPORT_MIN_LIMIT, min(limit, REPORT_MAX_LIMIT))
    level_raw = (request.GET.get("level") or "").strip()
    level = _parse_int_prefix(level_raw) if level_raw else None
    if level == 0:
        level = None  # Moebooru: `if level && level != 0`
    elif level is not None and not (-32768 <= level <= 32767):
        # Clamp out-of-smallint levels to an impossible level value so PG
        # never raises DataError while still returning 0 matching rows.
        level = -1
    return start, end, limit, level


def _report_bounds(start: date, end: date):
    """Moebooru's ``column BETWEEN start_date AND end_date``: the dates
    cast to midnight timestamps, so the range is [start 00:00 UTC,
    end 00:00 UTC] inclusive."""
    return (
        datetime.combine(start, time.min, tzinfo=dt_timezone.utc),
        datetime.combine(end, time.min, tzinfo=dt_timezone.utc),
    )


def _report_add_sum(users: list[dict]) -> None:
    """Moebooru's ``Report.add_sum``: the grand total on every row (drives
    the percentage column and the Total tfoot)."""
    total = sum(u["change_count"] for u in users)
    for u in users:
        u["sum"] = total


def _report_rows(rows: list[dict], user_field: str, other_count: int) -> list[dict]:
    """Shape ``usage_by_user``'s result: one dict per top user plus the
    trailing ``Other`` row, each carrying the grand total."""
    id_map = {
        u.id: u for u in User.objects.filter(id__in=[r[user_field] for r in rows])
    }
    users = [
        {"id": uid, "name": id_map[uid].username, "change_count": r["change_count"]}
        for r in rows
        if (uid := r[user_field]) in id_map
    ]
    users.append({"id": None, "name": "Other", "change_count": other_count})
    _report_add_sum(users)
    return users


def _report_usage_by_user(model, user_field: str, start: date, end: date,
                          limit: int, level: int | None,
                          *, date_field: str = "created_at") -> list[dict]:
    """Moebooru's ``Report.usage_by_user``: the top ``limit`` users by row
    count in [start, end] plus an ``Other`` row for everyone else."""
    low, high = _report_bounds(start, end)
    base = model.objects.filter(
        **{
            f"{user_field}_id__isnull": False,
            f"{date_field}__gte": low,
            f"{date_field}__lte": high,
        }
    )
    if level is not None:
        base = base.filter(**{f"{user_field}__profile__level": level})
    rows = list(
        base.values(user_field)
            .annotate(change_count=Count("id"))
            .order_by("-change_count", user_field)[:limit]
    )
    top_ids = [r[user_field] for r in rows]
    other_count = (
        base.exclude(**{f"{user_field}_id__in": top_ids}).count() if top_ids else 0
    )
    return _report_rows(rows, user_field, other_count)


def _render_report(request, title: str, users: list[dict], change_href) -> HttpResponse:
    """The shared ``report#common`` layout: the date/limit/level form, the
    users table (user links, per-user change links, percentages, Total)
    and the Tags/Notes/Wiki/Uploads subnavbar anchored on the dates."""
    start, end, limit, level = _report_params(request)
    for u in users:
        u["user_href"] = f"/user/{u['name']}/" if u["id"] else None
        u["change_href"] = change_href(u) if u["id"] else None
        # Moebooru renders 100 * change_count / sum, so for tag_updates the
        # (post-upload-subtraction) count is over the unadjusted total.
        u["pct"] = 100.0 * u["change_count"] / u["sum"] if u["sum"] else 0.0
    return render(request, "booru_ui/report/common.html", {
        "report_title": title,
        "form_action": request.path,
        "start_date": start,
        "end_date": end,
        "limit": limit,
        "level": level,
        "users": users,
        "total": users[0]["sum"] if users else 0,
        "level_choices": sorted(LEVEL_NAMES.items()),
    })


def report_tag_updates(request):
    """``report#tag_updates`` — saves that changed a post's tags, per user
    (Moebooru's ``post_tag_histories``: one row per tag-changing save),
    minus each user's own uploads (an upload writes the post's first
    tag-history row, so subtracting it leaves tag *edits*)."""
    start, end, limit, level = _report_params(request)
    low, high = _report_bounds(start, end)
    base = PostHistory.objects.filter(
        user_id__isnull=False,
        tags__isnull=False,
        created_at__gte=low,
        created_at__lte=high,
    )
    if level is not None:
        base = base.filter(user__profile__level=level)
    rows = list(
        base.values("user")
            .annotate(change_count=Count("id"))
            .order_by("-change_count", "user")[:limit]
    )
    top_ids = [r["user"] for r in rows]
    other_count = base.exclude(user_id__in=top_ids).count() if top_ids else 0
    # Moebooru subtracts the uploads AFTER add_sum, so the sum / percentage
    # column stays on the unadjusted total (parity quirk kept).
    uploads: dict[int, int] = {}
    if top_ids:
        uploads = dict(
            Post.objects.filter(
                creator_id__in=top_ids,
                created_at__gte=low,
                created_at__lte=high,
            )
            .values("creator_id")
            .annotate(n=Count("id"))
            .values_list("creator_id", "n")
        )
    users = _report_rows(rows, "user", other_count)
    for u in users:
        if u["id"] is not None:
            u["change_count"] -= uploads.get(u["id"], 0)
    bottom = users.pop()
    users.sort(key=lambda u: -u["change_count"])
    users.append(bottom)

    def _change_href(u):
        return "/history/?search=" + quote(f"type:posts user:{u['name']}")

    return _render_report(request, "Tag Updates", users, _change_href)


def report_note_updates(request):
    """``report#note_updates`` — note version saves, per user."""
    start, end, limit, level = _report_params(request)
    users = _report_usage_by_user(NoteVersion, "author", start, end, limit, level)
    return _render_report(
        request, "Note Updates", users,
        lambda u: f"/note/history/?user_id={u['id']}",
    )


def report_wiki_updates(request):
    """``report#wiki_updates`` — wiki page version saves, per user."""
    start, end, limit, level = _report_params(request)
    users = _report_usage_by_user(WikiPageVersion, "user", start, end, limit, level)
    return _render_report(
        request, "Wiki Updates", users,
        lambda u: f"/wiki/recent_changes/?user_id={u['id']}",
    )


def report_post_uploads(request):
    """``report#post_uploads`` — posts created, per user."""
    start, end, limit, level = _report_params(request)
    users = _report_usage_by_user(Post, "creator", start, end, limit, level)
    return _render_report(
        request, "Post Uploads", users,
        lambda u: "/?tags=" + quote(f"user:{u['name']}"),
    )


def report_votes(request):
    """``report#votes`` — who voted in the period (``post_votes`` counted
    by ``updated_at``, score > 0), with a 1/2/3-star breakdown per user.
    Computed in 2 queries (top-N + Other) instead of an N+1 loop."""
    from django.core.cache import cache

    start, end, limit, level = _report_params(request)
    cache_key = f"youjo:report_votes:{start}:{end}"
    users = cache.get(cache_key)
    if users is None:
        low, high = _report_bounds(start, end)
        base = PostVote.objects.filter(
            user_id__isnull=False,
            score__gt=0,
            updated_at__gte=low,
            updated_at__lte=high,
        )
        rows = list(
            base.values("user")
                .annotate(
                    change_count=Count("id"),
                    s1=Count("id", filter=Q(score=1)),
                    s2=Count("id", filter=Q(score=2)),
                    s3=Count("id", filter=Q(score=3)),
                )
                .order_by("-change_count", "user")[:REPORT_VOTES_LIMIT]
        )
        top_ids = [r["user"] for r in rows]
        star_by_uid = {r["user"]: (r["s1"], r["s2"], r["s3"]) for r in rows}
        if top_ids:
            other_agg = base.exclude(user_id__in=top_ids).aggregate(
                total=Count("id"),
                s1=Count("id", filter=Q(score=1)),
                s2=Count("id", filter=Q(score=2)),
                s3=Count("id", filter=Q(score=3)),
            )
            other_count = other_agg["total"] or 0
            other_stars = (other_agg["s1"] or 0, other_agg["s2"] or 0, other_agg["s3"] or 0)
        else:
            other_count = 0
            other_stars = (0, 0, 0)
        users = _report_rows(rows, "user", other_count)
        for u in users:
            s1, s2, s3 = star_by_uid.get(u["id"], (0, 0, 0)) if u["id"] is not None else other_stars
            counts = {1: s1, 2: s2, 3: s3}
            u["user_href"] = f"/user/{u['name']}/" if u["id"] is not None else None
            u["stars"] = [
                (
                    score,
                    counts[score],
                    (
                        "/?tags=" + quote(f"vote:>={score}:{u['name']} order:vote")
                        if u["id"] is not None else None
                    ),
                )
                for score in (1, 2, 3)
            ]
            u["total_href"] = (
                "/?tags=" + quote(f"vote:>=1:{u['name']} order:vote")
                if u["id"] is not None else None
            )
        cache.set(cache_key, users, 300)
    return render(request, "booru_ui/report/votes.html", {"users": users})


def report_set_dates(request):
    """``report#set_dates`` — Moebooru's dead route, ported as such.

    Moebooru's route (``match "report/set_dates", via: [:post, :get]``)
    dispatches to the controller's *private* ``set_dates`` method (the
    date/limit/level parsing before_action, ported as
    ``_report_params``); Rails refuses to dispatch a private action
    (``AbstractController::ActionNotFound``), so the URL 404s on every
    request in Moebooru. youjo keeps the URL and its 404 behaviour.
    """
    raise Http404("no such action")


# ---------------------------------------------------------------------------
# Job tasks (Moebooru JobTaskController + the job_tasks queue)
# ---------------------------------------------------------------------------

JOB_TASKS_PER_PAGE = 25  # Moebooru: paginate(per_page: 25)


def _job_task_pretty(task: JobTask, *, preload: dict | None = None) -> str:
    # Moebooru: `job_task.pretty_data rescue "ERROR"`
    try:
        return jobs_module.pretty_data(task, preload=preload)
    except Exception:  # noqa: BLE001
        return "ERROR"


def _job_task_preload(tasks) -> dict | None:
    """Batch the per-row lookups ``pretty_data`` would otherwise do (one
    query each for the alias / implication / user referenced by the row's
    ``data``) into at most three queries for the whole page."""
    alias_ids: set = set()
    impl_ids: set = set()
    user_ids: set = set()
    for t in tasks:
        data = t.data or {}
        if t.task_type == "approve_tag_alias" and data.get("id") is not None:
            alias_ids.add(data.get("id"))
        elif t.task_type == "approve_tag_implication" and data.get("id") is not None:
            impl_ids.add(data.get("id"))
        elif (
            t.task_type == "upload_batch_posts"
            and t.status == JobTask.STATUS_PROCESSING
            and data.get("user_id") is not None
        ):
            user_ids.add(data.get("user_id"))
    if not (alias_ids or impl_ids or user_ids):
        return None
    from booru_core.models import TagAlias, TagImplication, User

    return {
        "alias": {a.id: a for a in TagAlias.objects.filter(id__in=alias_ids)}
        if alias_ids else {},
        "implication": {
            i.id: i for i in TagImplication.objects.filter(id__in=impl_ids)
        } if impl_ids else {},
        "user": {u.id: u for u in User.objects.filter(id__in=user_ids)}
        if user_ids else {},
    }


def job_task_index(request):
    """``job_task#index`` — the job queue (25/page, newest first). The
    Message column is mod+ only (Moebooru parity)."""
    profile = auth.get_profile(auth.get_current_user(request))
    not_banned = profile is not None and auth.active_ban(profile) is None
    show_message = bool(not_banned and profile.is_mod_or_higher())
    page = _page_param(request)
    qs = JobTask.objects.order_by("-id")
    total = qs.count()
    total_pages = max(1, -(-total // JOB_TASKS_PER_PAGE))
    tasks = list(qs[(page - 1) * JOB_TASKS_PER_PAGE : page * JOB_TASKS_PER_PAGE])
    preload = _job_task_preload(tasks)
    for t in tasks:
        t.pretty = _job_task_pretty(t, preload=preload)
    _jt_url = lambda p: f"/job_task/?page={p}"
    return render(request, "booru_ui/job_task_index.html", {
        "tasks": tasks,
        "page": page,
        "can_prev": page > 1,
        "can_next": page * JOB_TASKS_PER_PAGE < total,
        "prev_url": _jt_url(page - 1) if page > 1 else None,
        "next_url": _jt_url(page + 1) if page * JOB_TASKS_PER_PAGE < total else None,
        "page_links": _page_links(min(page, total_pages), total_pages, _jt_url),
        "show_message": show_message,
    })


def job_task_show(request, job_id: int):
    """``job_task#show`` — one job's details (subnavbar: List, plus
    Restart for admins while the job is in error; status_message is
    mod-only to match ``job_task_index``)."""
    task = JobTask.objects.filter(id=job_id).first()
    if task is None:
        raise Http404("job task not found")
    user = auth.get_current_user(request)
    profile = auth.get_profile(user) if user is not None else None
    not_banned = profile is not None and auth.active_ban(profile) is None
    return render(request, "booru_ui/job_task_show.html", {
        "task": task,
        "pretty": _job_task_pretty(task),
        "is_error": task.status == JobTask.STATUS_ERROR,
        "show_message": bool(not_banned and profile.is_mod_or_higher()),
        "is_admin": bool(not_banned and profile.is_admin_or_higher()),
    })


@auth.level_required(LEVEL_ADMIN)
def job_task_restart(request, job_id: int):
    """``job_task#restart`` (admin): confirmation on GET, the reset
    (status → pending, message cleared) on POST."""
    task = JobTask.objects.filter(id=job_id).first()
    if task is None:
        raise Http404("job task not found")
    if request.method == "POST":
        task.status = JobTask.STATUS_PENDING
        task.status_message = ""
        task.save(update_fields=["status", "status_message", "updated_at"])
        return redirect(f"/job_task/{task.id}/")
    return render(request, "booru_ui/job_task_restart.html", {"task": task})


@auth.level_required(LEVEL_ADMIN)
@require_POST
def job_task_destroy(request, job_id: int):
    """``job_task#destroy`` (admin): remove a job task record."""
    task = JobTask.objects.filter(id=job_id).first()
    if task is None:
        raise Http404("job task not found")
    task.delete()
    return redirect("/job_task/?notice=Job+deleted")


# Escapes for embedding JSON in a <script> element (the standard
# json_script_escaper set — this trimmed Django build lacks the public
# helper): & < > ' and the U+2028/U+2029 line separators.
_JSON_SCRIPT_ESCAPES = {
    ord("&"): "\\u0026",
    ord("<"): "\\u003c",
    ord(">"): "\\u003e",
    ord("'"): "\\u0027",
    ord("\u2028"): "\\u2028",
    ord("\u2029"): "\\u2029",
}


def _json_script(value) -> str:
    return json.dumps(value).translate(_JSON_SCRIPT_ESCAPES)


def _browse_href(tags: str = "", post_id: int | None = None) -> str:
    """Moebooru ``post/_footer.html.erb``: the post pages' subnavbar
    Browse link carries the current search into the browser hash —
    ``#<post id>/<tags>`` (no id on list pages), so clicking Browse
    after a ``?tags=angel`` search lands on ``/post/browse#/angel``.
    Tags are percent-encoded; the browser decodes the hash."""
    return f"/post/browse/#{post_id or ''}/{quote(tags, safe='')}"


def post_browse(request):
    """Moebooru ``post#browse`` — the fullscreen single-post browser.

    Moebooru serves a bare client-side page (``post/browse.html.erb`` +
    ``browser_view.js`` / ``thumbnail_view.js`` / ``post_loader.js``):
    the current post's sample image fitted to the viewport, an info
    panel (id, dimensions, rating, poster, score, tags, source,
    downloads, parent/children, status boxes), a thumbnail strip of
    the current search, a bottom tag-search bar, and a URL hash of the
    form ``#<id>[-F|-<frame>][/<tags>]``. Posts are fetched from
    ``/post.json`` (``holds:false <tags> limit:<100>``; extending to
    1000 when paging to the end, 1000 up front for ``pool:<id>``
    searches). youjo ports the same page and flows as a vanilla-JS
    module (``booru_ui/js/browse.js``) over the same ``/post.json``
    contract.

    The viewer's tag blacklist lines are passed to the client verbatim
    (one query per line); the browse overlay applies Moebooru's post.js
    match_tags semantics (tags + rating: + status: metas) — the same
    matching main.js applies on the post index.

    # Omitted only: none — browse.js implements zoom, minimap navigator,
    # inline post editing, mod actions (approve/flag/delete/undelete/
    # activate/reparent), voting, and interactive PostFrames viewing & editing.
    """
    if request.method != "GET":
        raise Http404("no such route")
    user = auth.get_current_user(request)
    profile = auth.get_profile(user)
    blacklist = (
        [
            line.strip()
            for line in profile.blacklisted_tags.splitlines()
            if line.strip()
        ]
        if profile is not None and profile.blacklisted_tags
        else []
    )
    not_banned = profile is not None and auth.active_ban(profile) is None
    viewer = {
        "user_id": user.id if user is not None else None,
        "level": profile.level if profile is not None else None,
        "is_member": bool(not_banned and profile.is_member_or_higher()),
        "is_privileged": bool(not_banned and profile.is_privileged_or_higher()),
        "is_janitor": bool(not_banned and profile.is_janitor_or_higher()),
        "is_mod": bool(not_banned and profile.is_mod_or_higher()),
        "show_advanced_editing": bool(not_banned and profile.show_advanced_editing),
        "blacklisted_tags": blacklist,
    }
    if user is not None:
        # Ensure direct authenticated visits to /post/browse/ receive the CSRF
        # cookie for browse.js POST mutations, without adding Set-Cookie to
        # cacheable anonymous responses.
        from django.middleware.csrf import get_token

        get_token(request)
    resp = render(
        request, "booru_ui/post_browse.html",
        {"viewer_json": _json_script(viewer)},
    )
    resp["Vary"] = "Cookie"
    if user is not None:
        # Authenticated response embeds private viewer state & blacklist.
        resp["Cache-Control"] = "private, no-store"
    else:
        # Moebooru: response.headers["Cache-Control"] = "max-age=300"
        resp["Cache-Control"] = "max-age=300"
    return resp


def similar(request, id: str | None = None):
    """Moebooru ``post#similar`` — the image-search page.

    Moebooru fans the query image out to separate image *services* and
    merges their XML; youjo keeps the same page and flows but matches
    in-process — 64-bit dHash per post preview, Hamming rank (see
    :mod:`booru_core.similar`). The shared source-resolution/ranking core
    lives in :func:`booru_media.similar_search.run_similar_search`
    (the JSON API, /post/similar.json, uses the same core).

    Sources (Moebooru parity, same params): ``id=``/``/post/similar/<id>/``
    a post, ``file=`` an upload (stored as a shareable saved search),
    ``url=`` a remote image (downloaded, then treated as a file),
    ``search_id=`` a previous upload. ``threshold=`` drops the
    similarity floor ("Show more" passes 0); ``initial=1`` (the upload
    dupe flow) redirects back to the post page when nothing matched.
    """
    from booru_media import similar_search
    from booru_core.models import Post as PostModel

    data = request.POST if request.method == "POST" else request.GET
    id_raw = id or data.get("id") or ""
    url_raw = (data.get("url") or "").strip()
    search_id_raw = (data.get("search_id") or "").strip()
    threshold_raw = (data.get("threshold") or "").strip()
    initial = data.get("initial") == "1"
    upload = None
    upload_error = ""
    if request.method == "POST" and request.FILES.get("file") is not None:
        # A similarity query is hashed, not ingested: cap the buffered
        # upload at the tighter similarity limit (the 256 MiB board cap
        # × concurrent requests would OOM a worker tier).
        limit = similar_search.SIMILAR_MAX_IMAGE_SIZE

        declared = getattr(request.FILES["file"], "size", None)
        if declared is not None and declared > limit:
            upload_error = "file exceeds the 50 MiB limit"
        else:
            parts = []
            total = 0
            for chunk in request.FILES["file"].chunks():
                total += len(chunk)
                if total > limit:
                    upload_error = "file exceeds the 50 MiB limit"
                    break
                parts.append(chunk)
            if not upload_error:
                upload = b"".join(parts)

    from booru_core.similar import (
        DEFAULT_THRESHOLD,
        DUPLICATE_RAW_THRESHOLD,
        DUPLICATE_THRESHOLD,
        HIGH_SIMILARITY_THRESHOLD,
    )
    threshold = DEFAULT_THRESHOLD
    if threshold_raw:
        try:
            candidate = float(threshold_raw)
            # float("nan")/float("inf") would slip through min/max
            # (max(nan, 0) is nan) and reach the similarity SQL as
            # int(nan) → 500 (the JSON API applies the same guard)
            if math.isfinite(candidate):
                threshold = min(max(candidate, 0.0), 1.0)
        except ValueError:
            pass
    if initial:
        # Upload dupe-check flow: only true duplicates surface (Danbooru's
        # duplicate tier, >= 85 calibrated); below the raw floor the page
        # bounces back to the post page.
        threshold = max(threshold, DUPLICATE_RAW_THRESHOLD / 100)

    if upload_error:
        res = {
            "status": "error",
            "error": upload_error,
            "ranked": [],
            "source_post": None,
            "source_url": None,
            "source_thumb": None,
            "source_width": None,
            "source_height": None,
            "search_id": None,
        }
    else:
        try:
            res = similar_search.run_similar_search(
                id_raw=id_raw,
                url_raw=url_raw,
                search_id_raw=search_id_raw,
                upload_data=upload,
                threshold=threshold,
                media_root=Path(settings.MEDIA_ROOT),
            )
        except similar_search.UnknownPostError:
            raise Http404("post not found")

    error = res["error"] if res["status"] in ("error", "deleted") else ""
    searched = res["status"] == "ok"
    source_post = res["source_post"]
    ranked = res["ranked"]

    if searched and initial and not ranked and source_post is not None:
        # Moebooru: initial searches with no matches go back to the
        # post page (the upload dupe-check flow)
        return redirect(f"/post/{source_post.id}/")

    items: list[tuple] = []
    if searched:
        if source_post is not None:
            items.append((source_post, "Original"))
        if ranked:
            matches = {
                p.id: p
                for p in PostModel.objects.select_related("creator", "flag_detail", "flag_detail__user").filter(
                    id__in=[pid for pid, _ in ranked])
            }
            for pid, sim in ranked:
                items.append((matches[pid], sim))

    user = auth.get_current_user(request)
    posts_in_items = [p for p, _ in items]
    return render(request, "booru_ui/post_similar.html", {
        "error": error,
        "browse_href": _browse_href(request.GET.get("tags", "")),
        "searched": searched,
        "initial": initial,
        "items": items,
        "posts_meta": _serialize_posts_hover_meta(posts_in_items),
        "source_post": source_post,
        "can_delete_source": (
            _can_user_delete(source_post, user)
            if source_post is not None and user is not None
            else False
        ),
        "source_thumb": res["source_thumb"],
        "source_width": res["source_width"],
        "source_height": res["source_height"],
        "search_id": res["search_id"],
        "url_value": url_raw,
        "upload_tags": data.get("tags", ""),
        "upload_rating": data.get("rating", ""),
        "upload_parent": data.get("parent", ""),
        "threshold": threshold,
        "threshold_set": threshold_raw != "",
        "post_id": id_raw,
        # Danbooru SimilarImagesComponent display tiers (calibrated scores)
        "sim_high": HIGH_SIMILARITY_THRESHOLD,
        "sim_dup": DUPLICATE_THRESHOLD,
        "sidebar_tags": _popular_sidebar_tags(),
    })


def _parse_history_search(raw: str) -> dict:
    """Moebooru search grammar: post:N, pool:N, tag:N, user:NAME, change:N,
    type:posts|type:pools|type:tags, free keywords (AND, matched against
    the change values)."""
    out = {"post_id": None, "pool_id": None, "tag_id": None, "user_name": None,
           "change_id": None, "type": None, "keywords": []}
    for term in (raw or "").split():
        key, sep, value = term.partition(":")
        if not sep:
            out["keywords"].append(term)
            continue
        if key == "post":
            pid = _safe_pos_int(value)
            if pid is not None:
                out["post_id"] = pid
                out["type"] = "posts"
        elif key == "pool":
            plid = _safe_pos_int(value)
            if plid is not None:
                out["pool_id"] = plid
                out["type"] = "pools"
        elif key == "tag":
            tid = _safe_pos_int(value)
            if tid is not None:
                out["tag_id"] = tid
                out["type"] = "tags"
        elif key == "user" and value:
            out["user_name"] = value
        elif key == "change":
            cid = _safe_pos_int(value)
            if cid is not None:
                out["change_id"] = cid
        elif key == "type" and value in ("posts", "pools", "tags"):
            out["type"] = value
    return out


def _history_branches(parsed: dict):
    """The two table branches of the merged history (Moebooru's single
    ``histories`` table, split by type): each filter is applied to its own
    table before the union, so keyword matching stays type-specific."""
    post_qs = PostHistory.objects.all()
    pool_qs = PoolHistory.objects.all()
    if parsed["post_id"] is not None:
        post_qs = post_qs.filter(post_id=parsed["post_id"])
        pool_qs = pool_qs.filter(post_id=parsed["post_id"])
    elif parsed["pool_id"] is not None:
        pool_qs = pool_qs.filter(pool_id=parsed["pool_id"])
        post_qs = PostHistory.objects.none()
    elif parsed["tag_id"] is not None:
        pool_qs = PoolHistory.objects.none()
        tag_obj = Tag.objects.filter(id=parsed["tag_id"]).only("name").first()
        if tag_obj is None:
            post_qs = PostHistory.objects.none()
        else:
            tname = tag_obj.name
            post_qs = post_qs.filter(
                Q(tags__icontains=tname) | Q(tags_previous__icontains=tname)
            )
    elif parsed["type"] == "posts":
        pool_qs = PoolHistory.objects.none()
    elif parsed["type"] == "pools":
        post_qs = PostHistory.objects.none()
    elif parsed["type"] == "tags":
        pool_qs = PoolHistory.objects.none()
        post_qs = post_qs.exclude(tags__isnull=True)
    if parsed["user_name"] is not None:
        user_cond = Q(user__username=parsed["user_name"])
        post_qs = post_qs.filter(user_cond)
        pool_qs = pool_qs.filter(user_cond)
    if parsed["change_id"] is not None:
        post_qs = post_qs.filter(id=parsed["change_id"])
        pool_qs = pool_qs.filter(id=parsed["change_id"])
    for kw in parsed["keywords"]:
        kw_id = _safe_pos_int(kw)
        numeric = Q(post_id=kw_id) if kw_id is not None else Q()
        post_qs = post_qs.filter(
            Q(tags__icontains=kw) | Q(rating=kw) | Q(source__icontains=kw)
            | numeric
        )
        pool_qs = pool_qs.filter(
            Q(name__icontains=kw) | Q(pool_name__icontains=kw)
            | Q(description__icontains=kw) | numeric
        )
    return post_qs, pool_qs


def _latest_field_values_bulk(post_ids) -> dict:
    """Latest non-NULL value of every versioned field per post, for obsolete
    detection (Moebooru HistoryChange#is_obsolete?).

    Aggregates per post_id in PostgreSQL (returns <= 20 rows instead of
    streaming every historical edit across the wire)."""
    ids = list(post_ids)
    out = {pid: {} for pid in ids}
    if not ids:
        return out
    select_exprs = ", ".join(
        f"(array_agg({f} ORDER BY id DESC) FILTER (WHERE {f} IS NOT NULL))[1]"
        for f in POST_HISTORY_FIELDS
    )
    with connection.cursor() as cur:
        cur.execute(
            f"SELECT post_id, {select_exprs} FROM post_history "
            "WHERE post_id = ANY(%s) GROUP BY post_id",
            [ids],
        )
        for row in cur.fetchall():
            bucket = out[row[0]]
            for field, val in zip(POST_HISTORY_FIELDS, row[1:]):
                if val is not None:
                    bucket[field] = val
    return out


def _hist_part(html: str, obsolete: bool = False) -> str:
    """Moebooru HistoryHelper#format_change wrapper: every part is wrapped
    in ``<span class="obsolete">`` (empty class when current)."""
    cls = "obsolete" if obsolete else ""
    return f'<span class="{cls}">{html}</span>'


def _join_parts(parts: list) -> str:
    """Moebooru join: parts sorted by (primary_order, field); ``", "``
    appended to a part before a part from a different field, parts joined
    with a space. ``parts`` is a list of (order, field, html)."""
    parts = sorted(parts, key=lambda p: (p[0], p[1]))
    htmls = [html for _, _, html in parts]
    for i in range(1, len(parts)):
        if parts[i][1] != parts[i - 1][1]:
            htmls[i - 1] += ", "
    return " ".join(htmls)


def _hist_tag_link(name: str, tag_types: dict, obsolete: bool = False, prefix: str = "") -> str:
    """Moebooru TagHelper#tag_link: optional coloured +/− mark plus the tag
    in a tag-type-<type> span, linking to the post search."""
    from django.utils.html import escape

    cls = "obsolete" if obsolete else ""
    css = Tag.css_class(tag_types.get(name, Tag.TYPE_GENERAL))
    mark = f'<span class="{cls}">{escape(prefix)}</span>' if prefix else ""
    href_tag = escape(quote(name, safe=""))
    return f'{mark}<span class="{css} {cls}"><a href="/?tags={href_tag}">{escape(name)}</a></span>'


def _source_link(value: str) -> str:
    """Moebooru PostHelper#source_link: empty → ``none``; ``^http`` gets a
    no-follow anchor; the whole thing is wrapped in name-change by the
    caller's format string."""
    from django.utils.html import escape

    if not value:
        return "<span class='name-change'>none</span>"
    v = escape(value)
    if value.startswith("http"):
        return f'<span class=\'name-change\'><a rel="nofollow" href="{v}">{v}</a></span>'
    return f"<span class='name-change'>{v}</span>"


def _pool_desc_html(value: str, previous, specific: bool) -> str:
    """Moebooru pool description rendering: inline for new/single-line,
    diff-style text behind a (show changes) toggle for multi-line changes
    in the general views (expanded in the specific-object view)."""
    from django.utils.html import escape

    if value == "":
        return "description removed"
    if previous is None:
        prefix = "description: "
    elif previous == "":
        prefix = "description added: "
    else:
        prefix = "description changed: "
    text = escape(value).replace("\n", "<br>")
    if "<br>" not in text:
        return f"{prefix}{text}"
    # Multi-line: Moebooru wraps it in a text-block div (initial-diff when
    # there is no previous text to diff against) and hides it behind a
    # (show changes) toggle outside the specific-object view.
    cls = "initial-diff" if previous in (None, "") else "diff"
    display = f"<div class='{cls} text-block'>{text}</div>"
    if specific:
        return f"{prefix}{display}"
    return (
        f"{prefix}<a onclick='this.style.display=\"none\"; "
        f"this.nextElementSibling.style.display=\"block\"' href='#'>(show changes)</a>"
        f"<div style='display: none;'>{display}</div>"
    )


def _render_history_change(row: PostHistory, latest: dict, show_all_tags: bool,
                           tag_types: dict) -> str:
    """Moebooru HistoryHelper#format_changes for one PostHistory row.

    Part order follows Moebooru's primary_order (Post fields alphabetically
    at order 1, tags at 2, source at 3); parts from different fields are
    separated by ", ". Initial values equal to the field default are
    suppressed ("don't show parent:none for every new post").
    """
    from django.utils.html import escape

    changed = row.changed_fields()

    def obsolete(field: str) -> bool:
        return field != "tags" and latest.get(field) not in (None, changed[field][0])

    parts: list = []

    if "rating" in changed:
        value, previous = changed["rating"]
        if previous is not None or value != POST_HISTORY_DEFAULTS["rating"]:
            html = f'<span class="changed-post-rating">rating:{escape(value)}'
            if previous is not None:
                html += f"&larr;{escape(previous)}"
            html += "</span>"
            parts.append((1, "rating", _hist_part(html, obsolete("rating"))))

    if "parent_id" in changed:
        value, previous = changed["parent_id"]
        if previous is not None or value is not None:
            new = f'<a href="/post/{value}/">{value}</a>' if value is not None else "none"
            html = f"parent:{new}"
            if previous is not None:
                html += "&larr;" + (
                    f'<a href="/post/{previous}/">{previous}</a>'
                    if previous is not None else "none"
                )
            parts.append((1, "parent_id", _hist_part(html, obsolete("parent_id"))))

    for field, label in (
        ("is_note_locked", "note-locked"),
        ("is_rating_locked", "rating-locked"),
        ("is_shown_in_index", "shown"),
    ):
        if field not in changed:
            continue
        value, previous = changed[field]
        if previous is None and value == POST_HISTORY_DEFAULTS[field]:
            continue
        mark = '<span class="added">+</span>' if value else '<span class="removed">-</span>'
        parts.append((1, field, _hist_part(f"{mark}{label}", obsolete(field))))

    if "tags" in changed:
        # Moebooru Post.tag_changes: set arithmetic that keeps the original
        # tag order; per-tag obsolete is computed against the post's latest
        # recorded tag set (never_obsolete on the part itself).
        new_tags = changed["tags"][0].split()
        old_tags = (changed["tags"][1] or "").split()
        latest_tags = set((latest.get("tags") or "").split())
        added = [t for t in new_tags if t not in old_tags]
        removed = [t for t in old_tags if t not in new_tags]
        unchanged = [t for t in new_tags if t in old_tags]
        spans = []
        if added:
            spans.append(
                '<span class="added">'
                + " ".join(_hist_tag_link(t, tag_types, t not in latest_tags, "+") for t in added)
                + "</span>"
            )
        if removed:
            spans.append(
                '<span class="removed">'
                + " ".join(_hist_tag_link(t, tag_types, t in latest_tags, "-") for t in removed)
                + "</span>"
            )
        if show_all_tags and unchanged:
            spans.append(
                '<span class="unchanged">'
                + " ".join(_hist_tag_link(t, tag_types, False, "") for t in unchanged)
                + "</span>"
            )
        if spans:
            parts.append((2, "cached_tags", _hist_part(" ".join(spans))))

    if "source" in changed:
        value, previous = changed["source"]
        if previous is None and value == POST_HISTORY_DEFAULTS["source"]:
            pass  # initial default — suppressed
        else:
            if previous is not None:
                # previous == "" renders as "none" (Moebooru source_link)
                html = f"source changed from {_source_link(previous)} to {_source_link(value)}"
            else:
                html = f"source: {_source_link(value)}"
            parts.append((3, "source", _hist_part(html, obsolete("source"))))

    if not parts:
        return ""
    return _join_parts(parts)


def _render_pool_history_change(row: PoolHistory, pools: dict, members: dict,
                                specific: bool) -> str:
    """format_changes equivalent for one :class:`PoolHistory` row (Moebooru
    pools/pools_posts markup): ``+post #N`` / ``-post #N`` /
    ``order:N:M&larr;P`` membership parts, ``name``/``description``/
    ``public``/``active`` pool parts, each wrapped for obsolescence
    (Moebooru Pool primary_order 0, description 5; PoolPost active 2,
    sequence 1).

    ``members`` maps (pool_id, post_id) → (active, sequence) so stale
    membership parts can be greyed out; ``specific`` (the pool:N view)
    expands multi-line description diffs, like Moebooru's
    :specific_object."""
    from django.utils.html import escape

    action = row.action
    pool = pools.get(row.pool_id)

    if action == PoolHistory.ACTION_POOL_CREATE:
        parts = []
        if row.name:
            obsolete = pool is not None and pool.name != row.name
            parts.append((0, "name", _hist_part(
                f"name: <span class='name-change'>{escape(row.name)}</span>", obsolete)))
        if row.description:
            parts.append((5, "description", _hist_part(
                _pool_desc_html(row.description, None, specific))))
        if row.is_public is False:
            parts.append((0, "is_public", _hist_part(
                '<span class="removed">-</span>public',
                pool is not None and pool.is_public)))
        if row.is_active is False:
            parts.append((0, "is_active", _hist_part(
                '<span class="removed">-</span>active',
                pool is not None and pool.is_active)))
        return _join_parts(parts)

    if action == PoolHistory.ACTION_POOL_DELETE:
        # youjo deviation: Moebooru logs no history for a hard delete; the
        # audit row is rendered in the same -active/-public style Moebooru
        # uses for deactivating a pool.
        parts = []
        if row.is_public:
            parts.append((0, "is_public", _hist_part('<span class="removed">-</span>public')))
        if row.is_active:
            parts.append((0, "is_active", _hist_part('<span class="removed">-</span>active')))
        return _join_parts(parts)

    if action == PoolHistory.ACTION_POOL_UPDATE:
        parts = []
        if row.name_previous is not None and row.name_previous != row.name:
            obsolete = pool is not None and pool.name != row.name
            parts.append((0, "name", _hist_part(
                f"name changed from <span class='name-change'>{escape(row.name_previous)}</span> "
                f"to <span class='name-change'>{escape(row.name or '')}</span>", obsolete)))
        if row.description_previous is not None and row.description_previous != row.description:
            parts.append((5, "description", _hist_part(
                _pool_desc_html(row.description, row.description_previous, specific))))
        if row.is_public_previous is not None and row.is_public_previous != row.is_public:
            obsolete = pool is not None and pool.is_public != row.is_public
            mark = "added" if row.is_public else "removed"
            parts.append((0, "is_public", _hist_part(
                f'<span class="{mark}">{"+" if row.is_public else "-"}</span>public', obsolete)))
        if row.is_active_previous is not None and row.is_active_previous != row.is_active:
            obsolete = pool is not None and pool.is_active != row.is_active
            mark = "added" if row.is_active else "removed"
            parts.append((0, "is_active", _hist_part(
                f'<span class="{mark}">{"+" if row.is_active else "-"}</span>active', obsolete)))
        return _join_parts(parts)

    # membership events (Moebooru pools_posts: active / sequence changes)
    if row.post_id is None:
        return ""
    post_link = f'<a href="/post/{row.post_id}/">post #{row.post_id}</a>'
    cur = members.get((row.pool_id, row.post_id))
    if action == PoolHistory.ACTION_MEMBER_ADD:
        obsolete = cur is None or not cur[0]  # not active in the pool now
        return _join_parts([(2, "active", _hist_part(
            f'<span class="added">+</span>{post_link}', obsolete))])
    if action == PoolHistory.ACTION_MEMBER_REMOVE:
        obsolete = cur is not None and cur[0]  # re-added since
        return _join_parts([(2, "active", _hist_part(
            f'<span class="removed">-</span>{post_link}', obsolete))])
    if action == PoolHistory.ACTION_MEMBER_REORDER:
        obsolete = cur is None or cur[1] != row.sequence
        seq = f"order:{row.post_id}:{escape(row.sequence)}"
        if row.sequence_previous is not None:
            seq += f"&larr;{escape(row.sequence_previous)}"
        return _join_parts([(1, "sequence", _hist_part(
            f'<a href="/post/{row.post_id}/">{seq}</a>', obsolete))])
    return ""




#: Moebooru history#index page size (20 rows per page)
HISTORY_PAGE_SIZE = 20


def _clip(text: str, limit: int = 40) -> str:
    text = (text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def history_index(request):
    """Moebooru history#index — the audit log (post + pool saves),
    filterable by post/pool/user/change/type/keywords (20 per page,
    newest first).

    The two tables are unioned on a common column set so PG does the
    filtering, ordering and pagination (``UNION ALL``), and only the
    page's rows are then loaded in full from their home table.
    """
    from django.db.models import F, Value, CharField

    parsed = _parse_history_search(request.GET.get("search", ""))
    post_qs, pool_qs = _history_branches(parsed)

    show_post = parsed["post_id"] is not None
    show_pool = parsed["pool_id"] is not None

    common = "id", "created_at", "user_id", "target_id", "hist_type"
    post_common = post_qs.annotate(
        hist_type=Value("posts", output_field=CharField(max_length=8)),
        target_id=F("post_id"),
    ).values(*common)
    pool_common = pool_qs.annotate(
        hist_type=Value("pools", output_field=CharField(max_length=8)),
        target_id=F("pool_id"),
    ).values(*common)
    merged = post_common.union(pool_common, all=True).order_by("-created_at", "-id")

    page = _page_param(request)
    total = post_qs.count() + pool_qs.count()
    total_pages = max(1, (total + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE)
    page = min(page, total_pages)
    offset = (page - 1) * HISTORY_PAGE_SIZE
    page_rows = list(merged[offset : offset + HISTORY_PAGE_SIZE])

    post_ids = [r["id"] for r in page_rows if r["hist_type"] == "posts"]
    pool_ids = [r["id"] for r in page_rows if r["hist_type"] == "pools"]
    post_rows = {
        r.id: r for r in PostHistory.objects.filter(id__in=post_ids).select_related("post", "user")
    } if post_ids else {}
    pool_rows = {
        r.id: r for r in PoolHistory.objects.filter(id__in=pool_ids).select_related("user")
    } if pool_ids else {}
    pool_targets = {r.pool_id for r in pool_rows.values() if r.pool_id is not None}
    pools = Pool.objects.filter(id__in=pool_targets).in_bulk() if pool_targets else {}

    latest_cache = _latest_field_values_bulk(
        {r.post_id for r in post_rows.values()}
    )
    show_all_tags = request.GET.get("show_all_tags") == "1"

    # Tag types for every tag name in this page's tag changes (Moebooru
    # tag_link's tag-type-<type> class).
    tag_names: set = set()
    for row in post_rows.values():
        for value in (row.tags, row.tags_previous):
            if value:
                tag_names.update(value.split())
    tag_types = dict(
        Tag.objects.filter(name__in=tag_names).values_list("name", "tag_type")
    ) if tag_names else {}

    # Live pool membership for ONLY the (pool_id, post_id) pairs on this page.
    member_pool_ids = {r.pool_id for r in pool_rows.values() if r.pool_id and r.post_id}
    member_post_ids = {r.post_id for r in pool_rows.values() if r.pool_id and r.post_id}
    members = {
        (pp["pool_id"], pp["post_id"]): (pp["active"], pp["sequence"])
        for pp in PoolPost.objects.filter(
            pool_id__in=member_pool_ids, post_id__in=member_post_ids
        ).values("pool_id", "post_id", "active", "sequence")
    } if member_pool_ids and member_post_ids else {}

    # Moebooru specific_object view: one object, id column omitted, the
    # object named in the header instead.
    specific = show_post or show_pool
    specific_label = None
    specific_url = None
    if show_post:
        specific_label = str(parsed["post_id"])
        specific_url = f"/post/{parsed['post_id']}/"
    elif show_pool:
        spool = pools.get(parsed["pool_id"])
        specific_label = (
            spool.pretty_name if spool is not None else str(parsed["pool_id"])
        )
        specific_url = f"/pool/{parsed['pool_id']}/"

    rendered = []
    for meta in page_rows:
        if meta["hist_type"] == "posts":
            row = post_rows[meta["id"]]
            new_user = (
                row.user is not None
                and timezone.now() - row.user.date_joined < timedelta(days=3)
            )
            rendered.append({
                "row": row,
                "hist_type": "posts",
                "row_id": f"r{row.id}",
                "target_id": row.post_id,
                "target_url": f"/post/{row.post_id}/",
                "target_label": str(row.post_id),
                "post_status": row.post.status,
                "preview_url": (
                    row.post.preview_url
                    if row.post.status != Post.STATUS_DELETED and not row.post.is_held
                    else ""
                ),
                "preview_width": row.post.actual_preview_width or row.post.preview_width or 150,
                "preview_height": row.post.actual_preview_height or row.post.preview_height or 150,
                "new_user": new_user,
                "change_html": _render_history_change(
                    row, latest_cache[row.post_id], show_all_tags, tag_types
                ),
            })
        else:
            row = pool_rows[meta["id"]]
            pool = pools.get(row.pool_id)
            label = str(row.pool_id or "?")
            if pool is not None and parsed["type"] == "pools":
                label = pool.pretty_name  # Moebooru show_name for type views
            new_user = (
                row.user is not None
                and timezone.now() - row.user.date_joined < timedelta(days=3)
            )
            rendered.append({
                "row": row,
                "hist_type": "pools",
                "row_id": f"rp{row.id}",
                "target_id": row.pool_id,
                "target_url": f"/pool/{row.pool_id}/" if pool is not None else None,
                "target_label": label,
                "new_user": new_user,
                "change_html": _render_pool_history_change(
                    row, pools, members,
                    specific or parsed["change_id"] is not None,
                ),
            })

    search_url_params = request.GET.get("search", "")
    base_params = {"search": search_url_params} if search_url_params else {}
    if show_all_tags:
        base_params["show_all_tags"] = "1"
    toggle_params = dict(base_params)
    if show_all_tags:
        toggle_params.pop("show_all_tags", None)
    else:
        toggle_params["show_all_tags"] = "1"
    toggle_query = urlencode(toggle_params)

    def page_url(n: int) -> str:
        params = dict(base_params)
        params["page"] = n
        return "/history/?" + urlencode(params)

    return render(
        request,
        "booru_ui/history.html",
        {
            "rows": rendered,
            "search": search_url_params,
            "show_post": show_post,
            "show_pool": show_pool,
            "filter_post_id": parsed["post_id"],
            "filter_pool_id": parsed["pool_id"],
            "filter_type": parsed["type"],
            "show_all_tags": show_all_tags,
            "toggle_url": "/history/?" + toggle_query,
            "specific": specific,
            "specific_label": specific_label,
            "specific_url": specific_url,
            "prev_url": page_url(page - 1),
            "next_url": page_url(page + 1),
            "page": page,
            "total_pages": total_pages,
            "can_prev": page > 1,
            "can_next": page < total_pages,
            "page_links": _page_links(page, total_pages, page_url),
            "sidebar_tags": _popular_sidebar_tags(),
        },
    )


@auth.login_required
@require_POST
def history_undo(request):
    """Moebooru history#undo — revert (or re-apply) the selected saves.

    ``id`` is a comma-separated list of PostHistory row ids. Undoing more
    than one save at once is privileged+ (Moebooru rule)."""
    profile = request.user.profile
    ids_raw = request.POST.get("id", "")
    ids = [pid for part in ids_raw.split(",") if (pid := _safe_pos_int(part)) is not None]
    if not ids:
        return _history_json(request, {"reason": "No changes selected."}, 400)
    rows = list(PostHistory.objects.filter(id__in=ids).order_by("-id"))
    if len(rows) > 1 and not profile.is_privileged_or_higher():
        return _history_json(
            request,
            {"reason": "Only privileged users can undo more than one change at once"},
            403,
        )
    redo = request.POST.get("redo") == "1"
    successful = 0
    errors: list[str] = []
    for row in rows:
        applied, denied = undo_post_history(row, request.user, redo=redo)
        successful += len(applied)
        for field in denied:
            errors.append(
                f"You do not have permission to change {field} on post {row.post_id}."
            )
    if not _wants_json(request):
        return redirect("/history/")
    return _history_json(
        request,
        {"reason": "Changes made.", "successful": successful,
         "failed": len(errors), "errors": errors},
    )


def _history_json(request, payload: dict, status: int = 200) -> HttpResponse:
    return HttpResponse(
        json.dumps(payload), content_type="application/json", status=status
    )


_PIXIV_ARTWORK_RE = re.compile(r"(\d+)(_s|_m|(_big)?_p\d+)?\.\w+(\?\d+)?\Z")


def _normalized_source(source: str) -> str:
    """Moebooru ``Post#normalized_source`` — pixiv image URLs (img/pximg
    hosts) rewrite to their /artworks/ page; http(s) sources pass
    through; anything else gets an ``http://`` prefix."""
    if re.search(r"(pixiv\.net|pximg\.net)/img", source):
        match = _PIXIV_ARTWORK_RE.search(source)
        if match:
            return f"https://www.pixiv.net/artworks/{match.group(1)}"
    if re.match(r"\Ahttps?://", source, re.I):
        return source
    return f"http://{source}"


def _post_sidebar_tags(post: Post, search_tags: str = "") -> list[dict]:
    """The post's own tags for the show-page sidebar (Moebooru
    ``TagHelper#tag_links`` with count_sorting off: type order, then
    name)."""
    rows = [
        {"name": t["name"], "post_count": t["post_count"], "tag_type": t["tag_type"]}
        for t in Tag.objects.filter(name__in=post.tag_list).values(
            "name", "post_count", "tag_type"
        )
    ]
    return _shape_sidebar(rows, search_tags, count_sorting=False)




def post_detail(request, post_id: int):
    post = (
        Post.objects.select_related("creator", "parent", "flag_detail", "flag_detail__user", "approver")
        .filter(id=post_id)
        .first()
    )
    if post is None:
        raise Http404("post not found")

    # Moebooru renders only active notes on the show page.
    notes = list(post.notes.filter(is_active=True).order_by("id"))
    comments = list(
        post.comments.filter(deleted=False)
        .select_related("author", "author__profile", "author__profile__avatar_post")
        .order_by("id")
    )

    child_ids = (
        list(
            Post.objects.filter(parent=post, status=Post.STATUS_ACTIVE, is_held=False)
            .order_by("id").values_list("id", flat=True)[:10]
        )
        if post.has_children
        else []
    )

    # Pools containing this post (active memberships, natural sequence order).
    post_pools = list(
        post.pool_posts.filter(active=True)
        .select_related("pool")
        .order_by(*pool_sequence_order())
    )

    # Moebooru ?pool_id= following: resolve pool prev/next FIRST so we skip
    # the 2 global prev/next Post queries when following a pool.
    user = auth.get_current_user(request)
    profile = auth.get_profile(user)
    pool_param = (request.GET.get("pool_id") or "").strip()
    pool_param_id = _safe_pos_int(pool_param)
    following_pool_post = None
    prev_id = None
    next_id = None
    if pool_param_id is not None:
        following_pool_post = next(
            (pp for pp in post_pools if pp.pool_id == pool_param_id), None
        )
        if following_pool_post is not None:
            prev_id = following_pool_post.prev_post_id
            next_id = following_pool_post.next_post_id
    if following_pool_post is None:
        prev_id = (
            Post.objects.filter(id__lt=post.id, status=Post.STATUS_ACTIVE, is_held=False)
            .order_by("-id").values_list("id", flat=True).first()
        )
        next_id = (
            Post.objects.filter(id__gt=post.id, status=Post.STATUS_ACTIVE, is_held=False)
            .order_by("id").values_list("id", flat=True).first()
        )

    # Pool status-notice banners (Moebooru _pool.html.erb): one per active
    # membership, with the remove/change/transfer actions when the user may
    # update the pool.
    pool_banners = [
        {
            "pool": pp.pool,
            "sequence": pp.sequence,
            "prev_post_id": pp.prev_post_id,
            "next_post_id": pp.next_post_id,
            "can_edit": (
                can_user_update_pool(pp.pool, user)
                if user is not None and user.is_authenticated
                else False
            ),
        }
        for pp in post_pools
        if pp.pool_id is not None
    ]

    # Moebooru display behaviour: serve the sample image when the post has
    # a smaller sample derivative and the viewer has show_samples enabled, or
    # when the original is a non-universal raster format (JXL/TIFF/BMP) that
    # needs a WebP sample for browser display.
    want_sample = True if profile is None else bool(profile.show_samples)
    is_non_universal_raster = post.file_ext.lower() in ("jxl", "tif", "tiff", "bmp")
    is_smaller_sample = bool(
        post.sample_url
        and post.sample_width
        and (post.sample_width < post.width or post.sample_height < post.height)
    )
    use_sample = bool(
        post.sample_url
        and post.sample_width
        and ((want_sample and is_smaller_sample) or is_non_universal_raster)
    )
    resized = bool(want_sample and is_smaller_sample)
    parent_has_parent = bool(post.parent and post.parent.parent_id)

    # Viewer privilege context (Moebooru show.html.erb option/edit gating).
    flag = getattr(post, "flag_detail", None)
    flag_reason = flag.reason if flag is not None else ""
    flag_user = flag.flagged_by if flag is not None else ""

    # The viewer's current vote (0 when unvoted) drives the widget state.
    user_vote = vote_score_for(user, post.id) if user else 0

    # Moebooru Post#favorited_by — score-3 voters, most recent first
    # (rendered as "Favorited by: ..." in the Statistics block).
    favorited_by = list(
        PostVote.objects.filter(post=post, score=3)
        .select_related("user")
        .order_by("-updated_at")
        .values_list("user__username", flat=True)[:200]
    )

    search_tags = (
        (request.GET.get("tags") or "").strip()
        or request.COOKIES.get(SCRATCH_SEARCH_KEY, "")
        or request.session.get(SCRATCH_SEARCH_KEY, "")
    )
    sidebar_tags = _post_sidebar_tags(post, search_tags)

    alias_names = (
        list(
            TagAlias.objects.filter(dest__in=post.tag_list)
            .order_by("name")
            .values_list("name", flat=True)
        )
        if post.tag_list
        else []
    )
    tag_aliases_display = " ".join(n.replace("_", " ") for n in alias_names)

    # Moebooru Post#title_tags — the type-sorted tag names (still
    # underscored; the view tr's them to spaces). Doubles as the edit
    # form's textarea value (Moebooru tag_string(@tags[:include])).
    post_title_tags = " ".join(t["name"] for t in sidebar_tags)

    # Moebooru _statistics_panel: Size is shown only for raster images
    # (Post#image?); the Source link strips the scheme, truncates to 20
    # chars + "..." and points at normalized_source.
    is_image_file = post.file_ext.lower() in (
        "jpg", "jpeg", "gif", "png", "webp", "avif", "jxl", "bmp", "tif", "tiff",
    )
    # Moebooru parity: AnonymousUser defaults always_resize_images=True,
    # while registered users default to False unless enabled in settings.
    always_resize_images = True if profile is None else bool(profile.always_resize_images)
    can_activate = bool(
        post.is_held
        and user is not None
        and profile is not None
        and auth.active_ban(profile) is None
        and (post.creator_id == user.id or profile.is_janitor_or_higher())
    )
    source_display = ""
    normalized_source = ""
    if post.source:
        normalized_source = _normalized_source(post.source)
        if post.source[:4] == "http":
            source_display = re.sub(r"\Ahttps?://", "", post.source)[:20] + "..."

    from booru_core.site_settings import can_use_tagger

    return render(request, "booru_ui/post_detail.html", {
        "is_image_file": is_image_file,
        "can_suggest_tags": can_use_tagger(user, profile),
        "always_resize_images": always_resize_images,
        "has_jpeg": post.has_jpeg,
        "can_activate": can_activate,
        "source_display": source_display,
        "normalized_source": normalized_source,
        "user_vote": user_vote,
        "favorited_by": favorited_by,
        "post": post,
        "browse_href": _browse_href(request.GET.get("tags", ""), post.id),
        "notes": notes,
        "comments": comments,
        "sidebar_tags": sidebar_tags,
        "tag_aliases_display": tag_aliases_display,
        "post_title_tags": post_title_tags,
        "edit_tags_display": post_title_tags,
        "prev_id": prev_id,
        "next_id": next_id,
        "child_ids": child_ids,
        "post_pools": post_pools,
        "pool_banners": pool_banners,
        "pool_param": pool_param if following_pool_post is not None else "",
        "use_sample": use_sample,
        "resized": resized,
        "parent_has_parent": parent_has_parent,
        "user": user,
        "profile": profile,
        "flag_reason": flag_reason,
        "flag_user": flag_user,
        "can_delete": _can_user_delete(post, user) if user else False,
    })


#: "Favorited by" / voted_by cap per score group (Moebooru's p.voted_by
#: is unbounded; see post_vote).
VOTED_BY_CAP = 50


@auth.login_required
def post_vote(request, post_id: int):
    """Moebooru ``post#vote`` — record / change / remove the member's vote
    (score 1–3; 0 removes). Responds JSON so the vote widget and the index
    favourite button can update in place.

    Response shape (Moebooru ``respond_to_success`` with
    ``Post.batch_api_data`` + ``p.voted_by``): the widget reads
    ``posts[0].score`` and re-renders "Favorited by" from
    ``voted_by["3"]`` (users grouped by vote score, most recent first).
    A blank score returns the voter's current vote (Moebooru's
    ``api: { vote: score }`` branch); an out-of-range score from a
    non-mod is 424 "Invalid score"."""
    if request.method != "POST":
        return redirect(f"/post/{post_id}/")
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    post = Post.objects.filter(id=post_id).first()
    if post is None:
        raise Http404("post not found")
    score_raw = request.POST.get("score")
    if score_raw is None or str(score_raw).strip() == "":
        return JsonResponse({"vote": vote_score_for(request.user, post.id)})
    try:
        cast_vote(request.user, post, score_raw)
    except VoteError:
        return HttpResponse("Invalid score", status=424)
    post.refresh_from_db(fields=["score"])
    # Moebooru p.voted_by — users grouped by vote score (Rails JSON keys
    # "0".."3"), each group in updated_at DESC order.
    voted_by = {str(score): [] for score in range(4)}
    # Moebooru's p.voted_by is unbounded — a popular post's whole vote
    # table would cross the wire on every single vote. Keep the shape
    # (groups "0".."3", most recent first) but bound the fetch: the
    # widget's "Favorited by" line renders the score-3 group, capped at
    # the newest 50 per group.
    rows = list(
        PostVote.objects.filter(post=post)
        .order_by("-updated_at")
        .values_list("score", "user__username")[: VOTED_BY_CAP * 4]
    )
    for vote_score, username in rows:
        bucket = voted_by[str(vote_score)]
        if len(bucket) < VOTED_BY_CAP:
            bucket.append({"name": username})
    return JsonResponse({
        "message": "Vote saved",
        # youjo sends a slimmed api_attributes object (the widget only
        # consumes the score).
        "posts": [{"id": post.id, "score": post.score}],
        "voted_by": voted_by,
    })


FAVORITES_PAGE_SIZE = 30


def _favorites_page(request, user, *, is_own: bool):
    """Shared renderer for "My Favourites" (/favorites/) and a member's
    public favourites list (/user/<name>/favorites/): score-3 votes,
    most recently voted first, 30/page (Moebooru ``vote:3:<user>``)."""
    page = _page_param(request)
    qs = (
        PostVote.objects.filter(user=user, score=3, post__is_held=False)
        .exclude(post__status=Post.STATUS_DELETED)
        .select_related("post", "post__creator")
        .order_by("-updated_at", "-post_id")
    )
    total = qs.count()
    total_pages = max(1, -(-total // FAVORITES_PAGE_SIZE))
    items = list(qs[(page - 1) * FAVORITES_PAGE_SIZE : page * FAVORITES_PAGE_SIZE])
    base_url = "/favorites/" if is_own else f"/user/{user.username}/favorites/"

    def _fav_url(p: int) -> str:
        return f"{base_url}?page={p}"

    return render(request, "booru_ui/favorites.html", {
        "is_own": is_own,
        "browse_href": _browse_href(),
        "owner_name": user.username,
        "votes": items,
        "total": total,
        "page": page,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * FAVORITES_PAGE_SIZE < total,
        "prev_url": _fav_url(page - 1),
        "next_url": _fav_url(page + 1),
        "page_links": _page_links(page, total_pages, _fav_url),
        "account_url": "/account/" if is_own else f"/user/{user.username}/",
        "account_label": "My Account" if is_own else "Profile",
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
def favorites(request):
    """Moebooru "My Favorites" — the member's favourite posts (score-3
    votes), most recently voted first (30/page)."""
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    return _favorites_page(request, request.user, is_own=True)


def user_favorites(request, name: str):
    """A member's public favourites list (Moebooru shows these through
    the ``vote:3:<user>`` search; youjo gives it an explicit URL)."""
    user = auth.find_user_by_name(name)
    if user is None:
        raise Http404("user not found")
    return _favorites_page(request, user, is_own=False)


# ---------------------------------------------------------------------------
# Favourite tags (yande.re profile "Favorite Tags" row)
# ---------------------------------------------------------------------------
FAVORITE_TAG_CAP = 25


def _favorite_tag_redirect(request) -> HttpResponse:
    next_url = _safe_redirect_url(
        request, request.POST.get("next"), f"/user/{request.user.username}/"
    )
    return redirect(next_url)


@auth.login_required
@require_POST
def favorite_tag_add(request):
    """Pin a tag to the member's profile (existing tags only)."""
    name = normalize_tag(request.POST.get("name", ""))
    if not name:
        return HttpResponse("Tag name required", status=400)
    if FavoriteTag.objects.filter(user=request.user).count() >= FAVORITE_TAG_CAP:
        return HttpResponse(
            f"At most {FAVORITE_TAG_CAP} favourite tags", status=400
        )
    tag = Tag.objects.filter(name=name).first()
    if tag is None:
        return HttpResponse("Tag not found", status=404)
    FavoriteTag.objects.get_or_create(user=request.user, tag=tag)
    return _favorite_tag_redirect(request)


@auth.login_required
@require_POST
def favorite_tag_remove(request):
    """Unpin a tag from the member's profile."""
    name = normalize_tag(request.POST.get("name", ""))
    FavoriteTag.objects.filter(user=request.user, tag__name=name).delete()
    return _favorite_tag_redirect(request)


# ---------------------------------------------------------------------------
# Avatars (Moebooru UserController#set_avatar / #remove_avatar)
#
# youjo renders the avatar post's sample (or the 300px preview) directly
# into the 125x125 avatar box with CSS object-fit:cover — Moebooru's
# pre-cropped data/avatars/<id>.jpg files and crop region are not ported.
# ---------------------------------------------------------------------------


def _can_manage_user_avatar(viewer, user) -> bool:
    """Moebooru ``User#has_permission?``: the viewer is a mod or higher,
    or it is the user themselves. Banned viewers manage nothing — the ban
    does not demote the level, and remove_avatar has no login_required
    decorator to catch it."""
    if viewer is None:
        return False
    profile = auth.get_profile(viewer)
    if profile is not None and auth.active_ban(profile) is not None:
        return False
    if viewer.id == user.id:
        return True
    return profile is not None and profile.is_mod_or_higher()


def _parse_avatar_crop(data) -> tuple[dict | None, str]:
    """Moebooru ``User#set_avatar`` validation for the crop region:
    left/right/top/bottom are fractions of the source image, each in
    [0..1] with top < bottom and left < right. Returns
    ``(values, error)``."""
    try:
        left = float(data.get("left") or 0)
        right = float(data.get("right") or 0)
        top = float(data.get("top") or 0)
        bottom = float(data.get("bottom") or 0)
    except (TypeError, ValueError):
        return None, "Invalid avatar crop"
    if (
        not all(math.isfinite(v) for v in (left, right, top, bottom))
        or top < 0 or top > 1
        or bottom < 0 or bottom > 1
        or left < 0 or left > 1
        or right < 0 or right > 1
        or top >= bottom
        or left >= right
    ):
        return None, "Invalid avatar crop"
    return {
        "avatar_left": left,
        "avatar_right": right,
        "avatar_top": top,
        "avatar_bottom": bottom,
    }, ""


@auth.login_required
def set_avatar(request, post_id: int):
    """``user#set_avatar`` (member only) — pick a post as an avatar.

    GET renders the post image with a Set/Remove form; POST stores
    ``UserProfile.avatar_post``. The post's options panel links here for
    the logged-in member; a mod may also target another account via the
    optional ``user_id`` param (the profile's avatar Edit link).
    """
    post = Post.objects.filter(id=post_id).first()
    if post is None or post.status == Post.STATUS_DELETED:
        raise Http404("post not found")

    target = request.user
    user_id = request.POST.get("user_id") or request.GET.get("user_id")
    if user_id:
        uid = _safe_pos_int(user_id)
        target = User.objects.filter(id=uid).first() if uid is not None else None
        if target is None:
            raise Http404("user not found")
        if not _can_manage_user_avatar(request.user, target):
            return HttpResponse("Access denied", status=403)

    if not auth.get_profile(request.user).is_member_or_higher():
        return HttpResponse("Access denied", status=403)

    target_profile = auth.get_profile(target)
    is_current_avatar = (
        target_profile.avatar_post_id is not None
        and target_profile.avatar_post_id == post.id
    )

    if request.method == "POST":
        crop, error = _parse_avatar_crop(request.POST)
        if error:
            # Moebooru re-renders set_avatar with @errors on bad params.
            return render(request, "booru_ui/user/set_avatar.html", {
                "post": post,
                "target_user": target,
                "image_url": post.sample_url or post.preview_url,
                "is_current_avatar": is_current_avatar,
                "crop_error": error,
                "crop": _saved_crop(target_profile, post),
            }, status=400)
        target_profile.avatar_post = post
        for field, value in crop.items():
            setattr(target_profile, field, value)
        target_profile.save(
            update_fields=[
                "avatar_post",
                "avatar_left",
                "avatar_right",
                "avatar_top",
                "avatar_bottom",
            ]
        )
        return redirect(f"/user/{target.username}/")

    return render(request, "booru_ui/user/set_avatar.html", {
        "post": post,
        "target_user": target,
        "image_url": post.sample_url or post.preview_url,
        "is_current_avatar": is_current_avatar,
        "crop": _saved_crop(target_profile, post),
    })


def _saved_crop(target_profile, post) -> dict:
    """Moebooru ``set_avatar.html.erb``: the form is pre-filled with the
    stored crop region only when this post is the user's current avatar;
    otherwise all zeros (the cropper then shows its default box)."""
    if (
        target_profile.avatar_post_id is not None
        and target_profile.avatar_post_id == post.id
        and target_profile.has_avatar_crop()
    ):
        return {
            "left": target_profile.avatar_left,
            "right": target_profile.avatar_right,
            "top": target_profile.avatar_top,
            "bottom": target_profile.avatar_bottom,
        }
    return {"left": 0, "right": 0, "top": 0, "bottom": 0}


@auth.login_required
@require_POST
def remove_avatar(request, user_id: int):
    """``user#remove_avatar`` — clear ``avatar_post``; self or mod only.

    login_required catches anonymous and banned viewers (the ban does
    not demote the level); the manual guard is the remaining permission
    rule, with its ban check kept as defense-in-depth."""
    user = User.objects.filter(id=user_id).first()
    if user is None:
        raise Http404("user not found")
    if not _can_manage_user_avatar(auth.get_current_user(request), user):
        return HttpResponse("Access denied", status=403)
    profile = auth.get_profile(user)
    profile.avatar_post = None
    profile.save(update_fields=["avatar_post"])
    next_url = _safe_redirect_url(
        request, request.POST.get("next"), f"/user/{user.username}/"
    )
    return redirect(next_url)


# ---------------------------------------------------------------------------
# User records (Moebooru UserRecordController — positive/negative
# reputation marks; the Moebooru dmail notification on save is not
# ported, youjo has no dmail system)
# ---------------------------------------------------------------------------

USER_RECORDS_PER_PAGE = 20


def _user_record_redirect(request):
    uid = _safe_pos_int(request.POST.get("user_id"))
    if uid is not None:
        return redirect(f"/user_record/?user_id={uid}")
    return redirect("/user_record/")


def user_record_index(request):
    """``user_record#index`` — the record table, optionally filtered by
    ``?user_id=``; delete links for mods or the reporter; an Add-record
    link for privileged viewers (subnavbar, Moebooru parity)."""
    viewer = auth.get_current_user(request)
    viewer_profile = auth.get_profile(viewer)

    user = None
    user_id = request.GET.get("user_id")
    if user_id:
        uid = _safe_pos_int(user_id)
        user = User.objects.filter(id=uid).first() if uid is not None else None
        if user is None:
            raise Http404("user not found")

    qs = UserRecord.objects.select_related("user", "record_by").order_by(
        "-created_at", "-id"
    )
    if user is not None:
        qs = qs.filter(user=user)

    page = _page_param(request)
    total = qs.count()
    total_pages = max(1, -(-total // USER_RECORDS_PER_PAGE))
    records = list(
        qs[(page - 1) * USER_RECORDS_PER_PAGE:page * USER_RECORDS_PER_PAGE + 1]
    )
    has_more = len(records) == USER_RECORDS_PER_PAGE + 1
    records = records[:USER_RECORDS_PER_PAGE]

    not_banned = viewer_profile is not None and auth.active_ban(viewer_profile) is None
    # Moebooru footer subnavbar: privileged users may add a record for the
    # shown user (never for themselves).
    can_add = (
        user is not None
        and not_banned
        and viewer_profile.is_privileged_or_higher()
        and (viewer is None or viewer.id != user.id)
    )

    def _rec_page_url(p: int) -> str:
        if user is not None:
            return f"/user_record/?user_id={user.id}&page={p}"
        return f"/user_record/?page={p}"

    return render(request, "booru_ui/user_record/index.html", {
        "records": records,
        "user": user,
        "page": page,
        "has_more": has_more,
        "can_prev": page > 1,
        "can_next": has_more,
        "prev_url": _rec_page_url(page - 1) if page > 1 else None,
        "next_url": _rec_page_url(page + 1) if has_more else None,
        "page_links": _page_links(min(page, total_pages), total_pages, _rec_page_url),
        "can_add": can_add,
        "is_mod": bool(not_banned and viewer_profile.is_mod_or_higher()),
    })


def _send_user_record_dmail(record: UserRecord, request=None) -> None:
    """Moebooru ``DMailer.user_record_notification`` — the recorded user
    receives a dmail linking to their record page (DText ``<<url|label>>``
    link, like the Ruby original)."""
    rel = f"/user_record/?user_id={record.user_id}"
    url = request.build_absolute_uri(rel) if request is not None else rel
    mark = "positive" if record.is_positive else "negative"
    Dmail.objects.create(
        to=record.user,
        sender=record.record_by,
        title="Your user record has been updated",
        body=(
            f"{record.record_by.username} created a {mark} record for "
            f"your account. <<{url}|View your record>>."
        ),
    )
    profile = auth.get_profile(record.user)
    profile.has_mail = True
    profile.save(update_fields=["has_mail"])


@auth.login_required
def user_record_create(request):
    """``user_record#create`` — POST a record for a user (privileged
    only; you cannot create a record for yourself). GET renders the form."""
    uid = _safe_pos_int(request.POST.get("user_id") or request.GET.get("user_id"))
    user = User.objects.filter(id=uid).first() if uid is not None else None
    if user is None:
        raise Http404("user not found")
    if not auth.get_profile(request.user).is_privileged_or_higher():
        return HttpResponse("Access denied", status=403)

    if request.method == "POST":
        if user.id == request.user.id:
            return render(
                request,
                "booru_ui/user_record/create.html",
                {"user": user, "error": "You cannot create a record for yourself"},
                status=400,
            )
        is_positive = request.POST.get("is_positive") in ("1", "on", "true")
        record = UserRecord.objects.create(
            user=user,
            record_by=request.user,
            is_positive=is_positive,
            comment=(request.POST.get("comment") or "").strip()[:2000],
        )
        # Moebooru UserRecord after_save :notify_user (DMailer.user_record_
        # notification) — the recorded user gets a dmail about it.
        _send_user_record_dmail(record, request=request)
        return _user_record_redirect(request)

    return render(request, "booru_ui/user_record/create.html", {
        "user": user,
        "can_add": user.id != request.user.id,
    })


@auth.login_required
@require_POST
def user_record_destroy(request):
    """``user_record#destroy`` — mod or the reporter may delete a record."""
    rid = _safe_pos_int(request.POST.get("id"))
    record = UserRecord.objects.filter(id=rid).first() if rid is not None else None
    if record is None:
        raise Http404("record not found")
    viewer_profile = auth.get_profile(request.user)
    if not (
        viewer_profile is not None and viewer_profile.is_mod_or_higher()
    ) and record.record_by_id != request.user.id:
        return HttpResponse("Access denied", status=403)
    record.delete()
    return _user_record_redirect(request)


# ---------------------------------------------------------------------------
# Dmail (Moebooru DmailController — direct messages)
#
# Moebooru's before_action here is :blocked_only: anonymous visitors are
# redirected to login, but BLOCKED users may still use dmail — it is their
# only channel left to contact moderators (and they may only write to
# mods). Moebooru's email delivery on send is not ported (youjo sends no
# email; the receive_dmails preference is inert).
# ---------------------------------------------------------------------------

DMAILS_PER_PAGE = 25
DMAILS_PER_HOUR = 10


def _dmail_login_required(view_func):
    """Moebooru ``DmailController`` before_action :blocked_only — login
    redirect for anonymous users, reject inactive/unactivated accounts,
    but blocked activated accounts are allowed through to reach mods."""

    @functools.wraps(view_func)
    def wrapper(request, *args, **kwargs):
        user = auth.get_current_user(request)
        if user is None:
            return auth._login_redirect(request)
        profile = auth.get_profile(user)
        if not user.is_active:
            return render(request, "booru_ui/error.html",
                          {"error": "This account is blocked."}, status=403)
        if profile is None or profile.level <= LEVEL_UNACTIVATED:
            return render(request, "booru_ui/error.html",
                          {"error": "Your account has not been activated yet."}, status=403)
        request.user = user
        return view_func(request, *args, **kwargs)

    return wrapper


def _dmail_thread_before(dmail, viewer) -> list:
    """Moebooru ``show_previous_messages`` query, server-rendered: the
    earlier messages of the dmail's conversation (the root plus earlier
    replies), oldest first. Only messages the viewer participates in."""
    from django.db.models import Q

    anchor = dmail.parent_id or dmail.id
    return list(
        Dmail.objects.filter(
            Q(to_id=viewer.id) | Q(sender_id=viewer.id),
            Q(id=anchor) | Q(parent_id=anchor),
            id__lt=dmail.id,
        ).order_by("id")
    )


def _dmail_compose_page(request, *, to_name: str = "", parent_id=None, error: str = "",
                        title: str = "", body: str = ""):
    to_user = None
    if to_name:
        to_user = auth.find_user_by_name(to_name)
    return render(request, "booru_ui/dmail/compose.html", {
        "to_name": to_user.username if to_user else to_name,
        "to_user_found": to_user is not None,
        "parent_id": parent_id,
        "error": error,
        "title": title,
        "body": body,
    })


@_dmail_login_required
def dmail_inbox(request):
    """``dmail#inbox`` — the viewer's sent + received messages, newest
    first, 25/page."""
    from django.db.models import Q

    user = request.user
    qs = Dmail.objects.select_related("to", "sender").filter(
        Q(to_id=user.id) | Q(sender_id=user.id)
    )
    page = _page_param(request)
    total = qs.count()
    total_pages = max(1, -(-total // DMAILS_PER_PAGE))
    # fetch one spare row (page_items parity — see user_index above)
    dmails = list(
        qs[(page - 1) * DMAILS_PER_PAGE:page * DMAILS_PER_PAGE + 1]
    )
    has_more = len(dmails) == DMAILS_PER_PAGE + 1
    dmails = dmails[:DMAILS_PER_PAGE]
    _dm_url = lambda p: f"/dmail/inbox/?page={p}"
    return render(request, "booru_ui/dmail/inbox.html", {
        "dmails": dmails,
        "page": page,
        "has_more": has_more,
        "can_prev": page > 1,
        "can_next": has_more,
        "prev_url": _dm_url(page - 1) if page > 1 else None,
        "next_url": _dm_url(page + 1) if has_more else None,
        "page_links": _page_links(min(page, total_pages), total_pages, _dm_url),
    })


@_dmail_login_required
def dmail_compose(request):
    """``dmail#compose`` + ``dmail#create``.

    GET renders the form (``?to=name`` pre-fills the recipient, as the
    profile's "Send message" link does); POST creates the message.
    Limits (Moebooru parity): at most 10 dmails per hour; blocked users
    may only message mods or higher.
    """
    user = request.user
    if request.method == "POST":
        to_name = (request.POST.get("dmail[to_name]") or "").strip()
        title = (request.POST.get("dmail[title]") or "").strip()
        body = (request.POST.get("dmail[body]") or "").strip()
        parent_raw = request.POST.get("dmail[parent_id]") or ""

        if Dmail.objects.filter(
            sender=user, created_at__gte=timezone.now() - timedelta(hours=1)
        ).count() >= DMAILS_PER_HOUR:
            return _dmail_compose_page(
                request,
                to_name=to_name,
                error="You can't send more than 10 dmails per hour.",
                title=title,
                body=body,
            )

        to_user = auth.find_user_by_name(to_name) if to_name else None
        if to_user is None:
            return _dmail_compose_page(
                request,
                to_name=to_name,
                error=f"User {to_name!r} not found",
                title=title,
                body=body,
            )

        profile = auth.get_profile(user)
        if profile.active_ban is not None and not (
            auth.get_profile(to_user).is_mod_or_higher()
        ):
            return _dmail_compose_page(
                request,
                to_name=to_name,
                error="You can only send message to moderators when blocked.",
                title=title,
                body=body,
            )

        if not title or len(title) > 100:
            return _dmail_compose_page(
                request,
                to_name=to_name,
                error="Title is required (max 100 characters)",
                title=title,
                body=body,
            )
        if not body:
            return _dmail_compose_page(
                request, to_name=to_name, error="Body is required",
                title=title, body=body,
            )

        parent = None
        parent_id_int = _safe_pos_int(parent_raw)
        if parent_id_int is not None:
            candidate = Dmail.objects.filter(
                id=parent_id_int,
            ).filter(Q(to_id=user.id) | Q(sender_id=user.id)).first()
            if candidate is not None and to_user.id in (candidate.to_id, candidate.sender_id):
                parent = candidate

        dmail = Dmail.objects.create(
            to=to_user,
            sender=user,
            title=title,
            body=body,
            parent=parent,
        )
        # Moebooru Dmail after_create :update_recipient
        to_profile = auth.get_profile(to_user)
        to_profile.has_mail = True
        to_profile.save(update_fields=["has_mail"])
        if to_profile.receive_dmails and (to_user.email or "").strip():
            import logging
            from booru_core import mailer

            try:
                mailer.send_dmail_notification(
                    dmail,
                    dmail_url=mailer.site_url(request, f"/dmail/{dmail.id}/"),
                )
            except Exception:
                logging.getLogger(__name__).exception(
                    "Failed sending dmail notification %s", dmail.id
                )
        return redirect(f"/dmail/inbox/?notice=Message sent to {to_user.username}")

    return _dmail_compose_page(
        request, to_name=request.GET.get("to", "")
    )


@_dmail_login_required
def dmail_show(request, dmail_id: int):
    """``dmail#show`` — a message plus its earlier conversation and a
    reply form (when the viewer is the recipient). Reading a message you
    received marks it read (and clears the New Mail badge when it was
    the last unread one)."""
    dmail = Dmail.objects.select_related("to", "sender").filter(
        id=dmail_id
    ).first()
    if dmail is None:
        raise Http404("dmail not found")
    user = request.user
    if dmail.to_id != user.id and dmail.sender_id != user.id:
        return HttpResponse("Access denied", status=403)
    if dmail.to_id == user.id:
        dmail.mark_as_read(user)
    previous = _dmail_thread_before(dmail, user)
    is_recipient = dmail.to_id == user.id
    # reply form anchor: the thread root (Moebooru's
    # @dmail.parent_id || @dmail.id in _compose.html.erb)
    reply_parent = dmail.parent_id or dmail.id
    return render(request, "booru_ui/dmail/show.html", {
        "dmail": dmail,
        "previous": previous,
        "is_recipient": is_recipient,
        "reply_parent": reply_parent,
        "has_previous": bool(previous),
    })


@_dmail_login_required
def dmail_mark_all_read(request):
    """``dmail#confirm_mark_all_read`` + ``dmail#mark_all_read`` — GET
    shows the confirm page; POST with commit=Yes marks everything read."""
    user = request.user
    if request.method == "POST":
        if request.POST.get("commit") == "Yes":
            Dmail.objects.filter(to=user, has_seen=False).update(
                has_seen=True
            )
            profile = auth.get_profile(user)
            profile.has_mail = False
            profile.save(update_fields=["has_mail"])
            return redirect("/dmail/inbox/?notice=All messages marked as read")
        return redirect("/dmail/inbox/")
    return render(request, "booru_ui/dmail/confirm_mark_all_read.html", {})


@_dmail_login_required
def dmail_preview(request):
    """``dmail#preview`` — the DText rendering of a draft body, no
    layout (Moebooru renders layout: false)."""
    from booru_core.dtext import dtext_parse

    body = request.GET.get("body") or request.GET.get("dmail[body]") or ""
    resp = HttpResponse(dtext_parse(body), content_type="text/html")
    resp["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return resp


def _tag_name_pattern(raw: str) -> str:
    """Moebooru ``tag#index`` name filter — ``*`` is a wildcard (LIKE
    ``%``) and every other LIKE metacharacter is escaped (a literal
    ``_`` must not match one character); a plain term is a contains
    match. Served by the trigram GIN index."""
    escaped = raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    if "*" in raw:
        return escaped.replace("*", "%")
    return f"%{escaped}%"


def _tag_index_limit(raw) -> int:
    """Moebooru ``tag#index`` limit: unset → 50/page, ``0`` → 30 (the
    HTML page size), otherwise the value clamped to 1..250."""
    if raw is None or str(raw).strip() == "":
        return 50
    try:
        value = int(str(raw).strip())
    except ValueError:
        return 50
    if value == 0:
        return 30
    return min(max(value, 1), 250)


def _cloud_size(count: int, divisor: float) -> str:
    """Moebooru ``cloud_view`` font step: ``ln(count) / divisor`` (natural
    log), floored at 0.8, one decimal place."""
    size = math.log(count) / divisor
    return "0.8" if size < 0.8 else f"{size:.1f}"


# Moebooru ``CONFIG["tag_types"]`` — the tag-type names the related-tags
# API accepts (both cases) plus the short aliases ``art`` / ``copy`` /
# ``char``; youjo additionally accepts its own type names (circle, faults).
_RELATED_TAG_TYPE_NAMES = {
    name.lower(): value for value, name in Tag.TYPE_CHOICES
}
_RELATED_TAG_TYPE_NAMES.update({
    "art": Tag.TYPE_ARTIST,
    "copy": Tag.TYPE_COPYRIGHT,
    "char": Tag.TYPE_CHARACTER,
})


def _related_tag_type(raw: str) -> int | None:
    """Moebooru ``CONFIG["tag_types"][params[:type]]`` — None for an
    unknown type (Moebooru then matches ``tag_type IS NULL`` → empty)."""
    return _RELATED_TAG_TYPE_NAMES.get(raw.strip().lower())


def _scan_related_tags(raw: str) -> list[str]:
    """Moebooru ``Tag.scan_tags`` — strip ``%`` and commas, downcase,
    split on whitespace, dedupe (order preserved)."""
    cleaned = raw.lower().replace("%", "").replace(",", "")
    return list(dict.fromkeys(re.findall(r"\S+", cleaned)))


def _related_name_pattern(raw: str) -> str:
    """Moebooru ``String#to_escaped_for_sql_like`` — escape the LIKE
    metacharacters (``\\``, ``%``, ``_``) and turn ``*`` into ``%``.
    Unlike ``_tag_name_pattern`` no surrounding ``%`` is added: a
    wildcard term is an exact-with-wildcards match."""
    escaped = raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped.replace("*", "%")


#: Input cap for tag#related (each tag runs one heavy per-tag query —
#: a full post-table co-occurrence join in the type= branch).
TAG_RELATED_MAX_TAGS = 50


def tag_related(request):
    """Moebooru ``tag#related`` — the related-tags JSON API (Moebooru
    accepts GET and POST; the tag-edit widget posts it).

    ``tags=`` is a raw tag string (``Tag.scan_tags`` normalizes it).
    Two branches, exactly as Moebooru:

    * ``type=`` given (a tag-type name, case-insensitive): each tag maps
      to its co-occurring tags *of that type*
      (``Tag.calculate_related_by_type`` → ``[{"name", "post_count"}]``);
      an unknown type yields empty lists.
    * otherwise: each tag maps to ``Tag.find_related`` (a known single
      tag → its cached ``Tag#related`` pairs; unknown tags → ``[]``;
      several tags → posts carrying all of them), and wildcard patterns
      (``*``) map to the tags whose names LIKE-match
      (``[[name, post_count]]``).

    Tags are alias-resolved first (Moebooru ``TagAlias.to_aliased``).
    JSON only (``.json`` path or an ``application/json`` Accept header) —
    Moebooru's ``respond_to`` declares only xml/json, so an HTML request
    gets a 406 here (the XML branch has no youjo consumer).
    """
    if not (
        request.path.endswith(".json")
        or "application/json" in (request.headers.get("Accept") or "")
    ):
        return HttpResponse(status=406)

    data = request.POST if request.method == "POST" else request.GET
    # Moebooru is uncapped here; an anonymous tag list of hundreds of
    # tags would fan out to hundreds of heavy per-tag queries in one
    # request, so the input is bounded.
    tags = _scan_related_tags(data.get("tags") or "")[:TAG_RELATED_MAX_TAGS]
    result: dict[str, list] = {}

    if (data.get("type") or "").strip():
        # Moebooru alias-resolves every tag in this branch (patterns too,
        # which simply have no alias and pass through).
        tag_type = _related_tag_type(data.get("type") or "")
        for tag in apply_tag_aliases(tags):
            if tag_type is None:
                result[tag] = []
            else:
                result[tag] = Tag.calculate_related_by_type(tag, tag_type)
        return JsonResponse(result)
    # Moebooru partitions wildcards first: only the plain tags are
    # alias-resolved; bulk-fetch all Tag rows in 1 query instead of N.
    plain_tags = apply_tag_aliases([t for t in tags if "*" not in t])
    if plain_tags:
        tags_by_name = {
            t.name: t for t in Tag.objects.filter(name__in=set(plain_tags))
        }
        for tag in plain_tags:
            t_obj = tags_by_name.get(tag)
            result[tag] = t_obj.related() if t_obj is not None else []
    for pattern in [t for t in tags if "*" in t]:
        # Moebooru's pluck has no explicit order; name order keeps the
        # response deterministic.
        result[pattern] = [
            list(row)
            for row in Tag.objects.filter(name__ilike=_related_name_pattern(pattern))
            .order_by("name")
            .values_list("name", "post_count")[:100]
        ]
    return JsonResponse(result)


_TAGGER_MAX_IMAGE_BYTES = 25 * 1024 * 1024
_TAGGER_POST_CACHE_TTL = 600


def _tagger_rate_limit_ok(user_id: int, limit: int) -> bool:
    """Fixed 1-minute per-user counter in Django's cache (Redis in prod)."""
    if limit <= 0:
        return True
    from django.core.cache import cache

    bucket = int(time_mod.time() // 60)
    key = f"youjo:tagger_rl:{user_id}:{bucket}"
    cache.add(key, 0, timeout=65)
    try:
        count = cache.incr(key)
    except ValueError:
        count = 1
        cache.set(key, 1, timeout=65)
    return count <= limit


def _read_bounded_bytes(stream, max_bytes: int) -> bytes | None:
    """Read up to ``max_bytes`` from a binary stream; return ``None`` if exceeded."""
    buf = bytearray()
    while True:
        chunk = stream.read(min(65536, max_bytes - len(buf) + 1))
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None
    return bytes(buf)


def _load_post_image_bytes(post: Post) -> tuple[bytes, str] | tuple[None, str]:
    """Read a raster post's local sample (or original) bytes from ``MEDIA_ROOT``."""
    from pathlib import Path

    media_root = Path(settings.MEDIA_ROOT).resolve()
    candidates = [p for p in (post.sample_path, post.file_path) if p]
    for rel in candidates:
        path = (media_root / rel).resolve()
        if media_root not in path.parents and path != media_root:
            continue
        if not path.is_file():
            continue
        if path.stat().st_size > _TAGGER_MAX_IMAGE_BYTES:
            return None, "Image is too large for auto-tagging."
        return path.read_bytes(), path.name
    return None, "Post image file is not available on disk."


def tag_suggest(request):
    """POST /tag/suggest.json — proxy an uploaded image, source URL, or
    existing ``post_id`` to the configured ``youjo-tagger serve`` service.

    Access policy (enabled toggle, minimum user level, per-user rate limit)
    is resolved live from ``SiteSetting`` (/admin/settings/) with server
    environment defaults.
    """
    if request.method != "POST":
        return HttpResponse(status=405)

    from django.core.cache import cache

    from booru_core.site_settings import can_use_tagger, get_tagger_policy
    from booru_core.tagger_client import TaggerClientError, evaluate_image

    policy = get_tagger_policy()
    if not policy.is_active:
        return JsonResponse(
            {"success": False, "reason": "Auto-tagger is disabled."},
            status=403,
        )

    user = request.user
    if not user.is_authenticated:
        return JsonResponse(
            {"success": False, "reason": "Login required."},
            status=401,
        )

    profile = auth.get_profile(user)
    if not can_use_tagger(user, profile, policy=policy):
        return JsonResponse(
            {"success": False, "reason": "You do not have permission to use tag suggestions."},
            status=403,
        )

    if not profile.is_mod_or_higher():
        if not _tagger_rate_limit_ok(user.id, policy.rate_limit):
            return JsonResponse(
                {
                    "success": False,
                    "reason": f"Rate limit exceeded ({policy.rate_limit}/min). Please wait a moment.",
                },
                status=429,
            )

    raw_post_id = (request.POST.get("post_id") or "").strip()
    uploaded = request.FILES.get("file")
    source_url = (request.POST.get("url") or "").strip()

    upstream: dict | None = None
    post_cache_key: str | None = None
    image_bytes: bytes | None = None
    filename = "image.jpg"
    content_type = "application/octet-stream"

    if raw_post_id:
        try:
            pid = int(raw_post_id)
            if pid <= 0:
                raise ValueError
        except ValueError:
            return JsonResponse({"success": False, "reason": "Invalid post_id."}, status=400)

        post = Post.objects.filter(id=pid).first()
        if post is None:
            return JsonResponse({"success": False, "reason": "Post not found."}, status=404)
        if post.status == Post.STATUS_DELETED and not profile.is_mod_or_higher():
            return JsonResponse({"success": False, "reason": "Post is deleted."}, status=422)
        if post.file_ext.lower() in ("mp4", "webm"):
            return JsonResponse(
                {"success": False, "reason": "Auto-tagging is not supported for video posts."},
                status=400,
            )

        post_cache_key = f"youjo:tagger_post:{post.id}"
        upstream = cache.get(post_cache_key)
        if upstream is None:
            image_bytes, fname_or_err = _load_post_image_bytes(post)
            if image_bytes is None:
                return JsonResponse({"success": False, "reason": fname_or_err}, status=404)
            filename = fname_or_err
    elif uploaded is not None:
        if uploaded.size is not None and uploaded.size > _TAGGER_MAX_IMAGE_BYTES:
            return JsonResponse(
                {"success": False, "reason": "Image is too large for auto-tagging."},
                status=413,
            )
        image_bytes = _read_bounded_bytes(uploaded, _TAGGER_MAX_IMAGE_BYTES)
        if image_bytes is None:
            return JsonResponse(
                {"success": False, "reason": "Image is too large for auto-tagging."},
                status=413,
            )
        if not image_bytes:
            return JsonResponse({"success": False, "reason": "Uploaded file is empty."}, status=400)
        filename = uploaded.name or "upload.jpg"
        content_type = uploaded.content_type or "application/octet-stream"
    elif source_url:
        if not source_url.lower().startswith(("http://", "https://")):
            return JsonResponse(
                {"success": False, "reason": "Source URL must start with http:// or https://."},
                status=400,
            )
        from booru_media.download import SourceDownloadError, download_to_tempfile

        tmp_path = None
        try:
            tmp_path = download_to_tempfile(source_url)
            if os.path.getsize(tmp_path) > _TAGGER_MAX_IMAGE_BYTES:
                return JsonResponse(
                    {"success": False, "reason": "Image is too large for auto-tagging."},
                    status=413,
                )
            with open(tmp_path, "rb") as fh:
                image_bytes = fh.read(_TAGGER_MAX_IMAGE_BYTES + 1)
            if len(image_bytes) > _TAGGER_MAX_IMAGE_BYTES:
                return JsonResponse(
                    {"success": False, "reason": "Image is too large for auto-tagging."},
                    status=413,
                )
            if not image_bytes:
                return JsonResponse(
                    {"success": False, "reason": "Downloaded file is empty."},
                    status=400,
                )
            filename = os.path.basename(source_url.split("?", 1)[0]) or "source.jpg"
        except SourceDownloadError as exc:
            return JsonResponse(
                {"success": False, "reason": f"Could not fetch source URL: {exc}"},
                status=400,
            )
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    else:
        return JsonResponse(
            {"success": False, "reason": "Select an image file or enter a source URL first."},
            status=400,
        )

    if upstream is None:
        try:
            upstream = evaluate_image(
                image_bytes,
                policy=policy,
                filename=filename,
                content_type=content_type,
            )
        except TaggerClientError as exc:
            return JsonResponse({"success": False, "reason": str(exc)}, status=exc.status)
        if post_cache_key is not None:
            cache.set(post_cache_key, upstream, _TAGGER_POST_CACHE_TTL)

    raw_scores: dict[str, float] = {}
    for raw_name, raw_score in (upstream.get("tags") or {}).items():
        norm = normalize_tag(str(raw_name))
        if not norm:
            continue
        try:
            score = round(float(raw_score), 4)
        except (TypeError, ValueError):
            continue
        prev = raw_scores.get(norm)
        if prev is None or score > prev:
            raw_scores[norm] = score

    # Resolve approved aliases so suggestions match canonical board tags.
    canonical_scores: dict[str, float] = {}
    if raw_scores:
        names_list = list(raw_scores.keys())
        aliased_list = apply_tag_aliases(names_list)
        for orig, dest in zip(names_list, aliased_list):
            score = raw_scores[orig]
            prev = canonical_scores.get(dest)
            if prev is None or score > prev:
                canonical_scores[dest] = score

    types_by_name = (
        dict(
            Tag.objects.filter(name__in=canonical_scores.keys()).values_list(
                "name", "tag_type"
            )
        )
        if canonical_scores
        else {}
    )
    items = [
        {
            "name": name,
            "score": score,
            "tag_type": Tag.type_name(types_by_name.get(name, Tag.TYPE_GENERAL)),
            "_order": _TYPE_SORT_ORDER.get(
                types_by_name.get(name, Tag.TYPE_GENERAL), len(_TYPE_SORT_ORDER)
            ),
        }
        for name, score in canonical_scores.items()
    ]
    items.sort(key=lambda item: (item["_order"], item["name"]))
    for item in items:
        item.pop("_order", None)

    return JsonResponse({
        "success": True,
        "tags": items,
        "threshold": upstream.get("threshold"),
        "elapsed_ms": upstream.get("elapsed_ms"),
    })


def tag_cloud(request):
    """Moebooru ``tag#cloud`` — the top 100 tags by post count, shown
    alphabetically as a size-weighted cloud (font size is
    ``ln(post_count) / 6``, floored at 0.8em)."""
    tags = list(
        Tag.objects.filter(post_count__gt=0)
        .order_by("-post_count", "name")
        .values_list("name", "post_count")[:100]
    )
    # Moebooru: `.order(post_count: :desc).limit(100).sort { |a, b| a.name <=> b.name }`
    tags.sort(key=lambda tag: tag[0])
    cloud = [
        (name, _cloud_size(count, 6), count)  # Moebooru: cloud_view(@tags, 6)
        for name, count in tags
    ]
    return render(request, "booru_ui/tag_cloud.html", {"cloud": cloud})


@auth.level_required(LEVEL_MOD)
def tag_mass_edit(request):
    """Moebooru ``tag#mass_edit`` (mod+): one edit applied to every post
    matching a search query — remove the ``start`` tags, add the
    ``result`` tags (both alias-expanded; the start query's metatags
    only affect matching).

    Queued as a ``mass_tag_edit`` job task (Moebooru's async path —
    youjo always queues: the server process runs the worker). Missing
    start → 424 with the form re-rendered (Moebooru parity)."""
    error = ""
    start_value = ""
    result_value = ""
    if request.method == "POST":
        start_value = (request.POST.get("start") or "").strip()
        result_value = request.POST.get("result") or ""
        if not start_value:
            error = "Start tag missing"
        else:
            JobTask.objects.create(
                task_type="mass_tag_edit",
                data={
                    "start_tags": start_value,
                    "result_tags": result_value,
                    "updater_id": request.user.id,
                },
            )
            return redirect("/job_task/?notice=Mass tag edit job created")
    return render(
        request,
        "booru_ui/tag_mass_edit.html",
        {
            "start_value": start_value,
            "result_value": result_value,
            "error": error,
        },
        status=424 if error else 200,
    )


@auth.level_required(LEVEL_MOD)
def tag_edit_preview(request):
    """Moebooru ``tag#edit_preview`` — the mass-edit preview fragment:
    up to 500 posts matching ``?tags=``, newest first, no layout (the
    page's Preview button fetches it into #preview)."""
    tags_query = request.GET.get("tags", "")
    posts: list = []
    if tags_query.strip():
        try:
            sq = SearchQuery.parse(tags_query)
        except SearchError:
            pass
        else:
            qs = Post.objects.all()
            # index-search defaults (same as the mass edit itself)
            if not (sq.id_specified or sq.include_deleted):
                qs = qs.exclude(status=Post.STATUS_DELETED)
                if not sq.shown_specified:
                    qs = qs.filter(is_shown_in_index=True)
                if not sq.holds_specified:
                    qs = qs.filter(is_held=False)
            posts = list(sq.apply(qs)[:500])
    return render(request, "booru_ui/tag_edit_preview.html", {"posts": posts})


TAG_POPULAR_LIMIT = 50  # Moebooru Tag.count_by_period: options[:limit] ||= 50


def _tag_period_counts(start: datetime, end: datetime) -> list[tuple[str, int]]:
    """Moebooru ``Tag.count_by_period``: per-tag post counts for posts
    created in [start, end) (any status — Moebooru joins the unscored
    ``_posts`` association, deleted posts included), top 50 by count,
    returned in alphabetical order (Moebooru's ``cloud_view`` sorts by
    name; the name tiebreaker only makes the top-50 cut deterministic).

    youjo stores tags in ``post.tag_array`` (no join table), so the
    posts_tags join becomes an array containment check.
    """
    from django.db import connection, transaction

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT t.name, COUNT(*)
            FROM post p
            CROSS JOIN LATERAL unnest(p.tag_array) AS tag_name(name)
            JOIN tag t ON t.name = tag_name.name
            WHERE p.created_at >= %s AND p.created_at < %s
            GROUP BY t.name
            ORDER BY COUNT(*) DESC, t.name
            LIMIT 50
            """,
            [start, end],
        )
        rows = cursor.fetchall()
    return [(name, count) for name, count in sorted(rows, key=lambda row: row[0])]


def _tag_popular_page(
    request,
    template: str,
    window_start: datetime,
    window_end: datetime,
    divisor: float,
    subnav_date: date,
    **context,
):
    cloud = [
        (name, _cloud_size(count, divisor), count)
        for name, count in _tag_period_counts(window_start, window_end)
    ]
    context.update({
        "cloud": cloud,
        "subnav_date": subnav_date,
        "today": timezone.localdate(),
    })
    return render(request, template, context)


def tag_popular_by_day(request):
    """``tag#popular_by_day`` — the top 50 tags by post count of one day
    (``?year=&month=&day=``, default today), as a size-weighted cloud."""
    day = _query_date(request)
    if day is None:
        return HttpResponse("Bad Request", status=400)
    start = datetime.combine(day, time.min, tzinfo=dt_timezone.utc)
    return _tag_popular_page(
        request,
        "booru_ui/tag_popular_by_day.html",
        start,
        start + timedelta(days=1),
        1.5,  # Moebooru: cloud_view(@tags, 1.5)
        day,
        day=day,
        prev_date=day - timedelta(days=1),
        next_date=day + timedelta(days=1),
    )


def tag_popular_by_week(request):
    """``tag#popular_by_week`` — the top 50 tags of the week containing
    ``?year=&month=&day=`` (weeks start on Sunday, Moebooru parity)."""
    anchor = _query_date(request)
    if anchor is None:
        return HttpResponse("Bad Request", status=400)
    week_start = anchor - timedelta(days=(anchor.weekday() + 1) % 7)
    start = datetime.combine(week_start, time.min, tzinfo=dt_timezone.utc)
    return _tag_popular_page(
        request,
        "booru_ui/tag_popular_by_week.html",
        start,
        start + timedelta(weeks=1),
        3,  # Moebooru: cloud_view(@tags, 3)
        week_start,
        start=week_start,
        end=week_start + timedelta(days=6),
        prev_start=week_start - timedelta(weeks=1),
        next_start=week_start + timedelta(weeks=1),
    )


def tag_popular_by_month(request):
    """``tag#popular_by_month`` — the top 50 tags of one month
    (``?year=&month=``, default this month)."""
    anchor = _query_date(request)
    if anchor is None:
        return HttpResponse("Bad Request", status=400)
    month_start = anchor.replace(day=1)
    if month_start.month == 12:
        next_month = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month = month_start.replace(month=month_start.month + 1)
    if month_start.month == 1:
        prev_month = month_start.replace(year=month_start.year - 1, month=12)
    else:
        prev_month = month_start.replace(month=month_start.month - 1)
    start = datetime.combine(month_start, time.min, tzinfo=dt_timezone.utc)
    return _tag_popular_page(
        request,
        "booru_ui/tag_popular_by_month.html",
        start,
        datetime.combine(next_month, time.min, tzinfo=dt_timezone.utc),
        4,  # Moebooru: cloud_view(@tags, 4)
        month_start,
        start=month_start,
        end=next_month - timedelta(days=1),
        prev_start=prev_month,
        next_start=next_month,
    )


def tag_list(request):
    """Moebooru ``tag#index`` — the tag table: name filter with ``*``
    wildcards, type filter, name/count/date ordering (default: name),
    50/page (``?limit=0`` → 30). Moebooru serves this at /tag; youjo
    keeps the /tags/ URL (the /tag/<name>/ family is the detail side)."""
    name = (request.GET.get("name") or "").strip()
    order = (request.GET.get("order") or "").strip().lower()
    type_raw = (request.GET.get("type") or "").strip()
    page = _page_param(request)
    limit = _tag_index_limit(request.GET.get("limit"))

    qs = Tag.objects.all()
    if name:
        qs = qs.filter(name__ilike=_tag_name_pattern(name))
    tag_type = None
    if type_raw:
        try:
            candidate = int(type_raw)
        except ValueError:
            candidate = None
        if candidate in dict(Tag.TYPE_CHOICES):
            tag_type = candidate
    if tag_type is not None:
        qs = qs.filter(tag_type=tag_type)

    if order == "count":
        qs = qs.order_by("-post_count", "name")
    elif order == "date":
        qs = qs.order_by("-created_at", "name")
    else:
        qs = qs.order_by("name")  # Moebooru default

    total = qs.count()
    items = list(qs[(page - 1) * limit : page * limit])
    user = auth.get_current_user(request)
    profile = auth.get_profile(user) if user is not None else None

    def tag_url(p: int) -> str:
        u = f"/tag/?page={p}"
        if name:
            u += f"&name={quote(name)}"
        if type_raw:
            u += f"&type={type_raw}"
        if order:
            u += f"&order={order}"
        u += f"&limit={limit}"
        return u

    total_pages = max(1, -(-total // limit))
    return render(request, "booru_ui/tag_list.html", {
        "tags": items,
        "name": name,
        "type": type_raw,
        "order": order,
        "limit": limit,
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * limit < total,
        "prev_url": tag_url(page - 1) if page > 1 else None,
        "next_url": tag_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, tag_url),
        "is_logged_in": bool(user is not None and user.is_authenticated),
        "is_member": bool(profile is not None and profile.level >= LEVEL_MEMBER),
        "is_mod": bool(profile is not None and profile.is_mod_or_higher()),
        "sidebar_tags": _popular_sidebar_tags(),
    })


def tag_list_by_id(request, tag_id: int):
    tag = Tag.objects.filter(id=tag_id).only("name").first()
    if tag is None:
        raise Http404("tag not found")
    return redirect(f"/?tags={quote(tag.name, safe='')}")


def _tag_or_404(name: str) -> Tag:
    tag = Tag.objects.filter(name=normalize_tag(name)).first()
    if tag is None:
        raise Http404("tag not found")
    return tag


def tag_show(request, name: str):
    """Moebooru ``tag#show`` — a tag's detail page IS its wiki page:
    resolve the name and redirect (youjo is name-centric, so the URL
    carries the tag name rather than a DB id)."""
    tag = _tag_or_404(name)
    return redirect(f"/wiki/show/?title={quote(tag.name, safe='')}")


def tag_autocomplete_name(request):
    """Moebooru ``tag#autocomplete_name`` — JSON list of up to 20 tag names."""
    if request.method != "GET":
        raise Http404("no such route")
    term = (request.GET.get("term") or "").strip().lower()
    if len(term) < 2:
        return JsonResponse([], safe=False)
    esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    names = list(
        Tag.objects.filter(name__ilike=f"%{esc}%")
        .order_by("-post_count", "name")
        .values_list("name", flat=True)[:20]
    )
    return JsonResponse(names, safe=False)


@auth.login_required
def tag_edit_standalone(request):
    """Moebooru standalone ``/tag/edit/`` form with tag-name autocomplete."""
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    error = ""
    name_param = (request.GET.get("name") or request.POST.get("tag[name]") or "").strip()
    tag = None
    if name_param:
        tag = Tag.objects.filter(name=normalize_tag(name_param)).first()
    if request.method == "POST":
        norm = normalize_tag(name_param)
        if not norm:
            error = "Tag name is required."
        else:
            tag = Tag.objects.filter(name=norm).first()
            if tag is None:
                error = f"Tag '{norm}' not found."
            else:
                try:
                    tag_type = int(request.POST.get("tag[tag_type]", ""))
                except (TypeError, ValueError):
                    tag_type = Tag.TYPE_GENERAL
                if tag_type not in dict(Tag.TYPE_CHOICES):
                    tag_type = Tag.TYPE_GENERAL
                old_type = tag.tag_type
                tag.tag_type = tag_type
                tag.ambiguous = request.POST.get("tag[is_ambiguous]") in ("1", "on", "true")
                tag.save(update_fields=["tag_type", "ambiguous", "updated_at"])
                if old_type != tag.tag_type:
                    from booru_core.models import TagDataVersion

                    TagDataVersion.bump()
                return redirect("/tag/?notice=Tag updated")
    return render(request, "booru_ui/tag_edit.html", {
        "tag": tag,
        "standalone": True,
        "name_value": name_param,
        "error": error,
        "type_choices": Tag.TYPE_CHOICES,
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
def tag_edit(request, name: str):
    """Moebooru ``tag#edit`` (member) — tag type + ambiguity form. The
    name is fixed by the URL: Moebooru's editable name field only acts
    as the update action's lookup key, so an inline rename is not
    exposed (it would rewrite every post carrying the tag)."""
    tag = _tag_or_404(name)
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    return render(request, "booru_ui/tag_edit.html", {
        "tag": tag,
        "type_choices": Tag.TYPE_CHOICES,
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
def tag_update(request, name: str):
    """Moebooru ``tag#update`` (member) — persists type + ambiguity.
    Explicit endpoint instead of Moebooru's commit-multiplexed form."""
    if request.method != "POST":
        return redirect(f"/tag/{quote(normalize_tag(name), safe='')}/edit/")
    tag = _tag_or_404(name)
    if not request.user.profile.is_member_or_higher():
        return HttpResponse("Access denied", status=403)
    try:
        tag_type = int(request.POST.get("tag[tag_type]", ""))
    except (TypeError, ValueError):
        tag_type = Tag.TYPE_GENERAL
    if tag_type not in dict(Tag.TYPE_CHOICES):
        tag_type = Tag.TYPE_GENERAL
    old_type = tag.tag_type
    tag.tag_type = tag_type
    tag.ambiguous = request.POST.get("tag[is_ambiguous]") in ("1", "on", "true")
    tag.save(update_fields=["tag_type", "ambiguous", "updated_at"])
    if old_type != tag.tag_type:
        from booru_core.models import TagDataVersion

        TagDataVersion.bump()
    return redirect("/tag/?notice=Tag updated")


# ---------------------------------------------------------------------------
# Inline images (Moebooru InlineController)
#
# User-owned groups of images referenced from DText bodies as
# ``image #<id>``. Moebooru parity: index is public (the viewer's own
# groups sort first), create/copy are member-only, and every other
# mutation requires has_permission (mod+ or owner). The edit page is
# publicly readable like Moebooru's (its before_action covers only
# :create and :copy).
# ---------------------------------------------------------------------------

INLINE_PER_PAGE = 20  # Moebooru: per_page: 20


def _inline_or_404(inline_id: int):
    from booru_core.models import Inline

    inline = (
        Inline.objects.filter(id=inline_id)
        .select_related("user")
        .prefetch_related("inline_images")
        .first()
    )
    if inline is None:
        raise Http404("inline not found")
    return inline


def _inline_manage_guard(request, inline):
    """Moebooru ``access_denied`` parity: anonymous → login redirect,
    banned → 403, non-permitted → 403. Returns the user when permitted."""
    user = auth.get_current_user(request)
    if user is None:
        return auth._login_redirect(request)
    if auth.active_ban(auth.get_profile(user)) is not None:
        return render(request, "booru_ui/error.html",
                      {"error": "This account is blocked."}, status=403)
    if not services.can_manage_inline(user, inline):
        return render(request, "booru_ui/error.html",
                      {"error": "Access denied."}, status=403)
    return user


@auth.login_required
def inline_create(request):
    """``inline#create`` — reuse the member's existing empty group (or
    make one) and land on its edit page."""
    if request.method != "POST":
        return HttpResponse("Method Not Allowed", status=405)
    inline = services.create_inline(request.user)
    return redirect(f"/inline/{inline.id}/edit/")


def inline_index(request):
    """``inline#index`` — 20/page; the viewer's own groups first, then
    newest (Moebooru's ``user_id = @me DESC, created_at DESC``)."""
    from django.db.models import BooleanField, Case, IntegerField, Value, When

    from booru_core.models import Inline

    qs = Inline.objects.select_related("user").prefetch_related("inline_images")
    user = auth.get_current_user(request)
    if user is not None:
        qs = qs.order_by(
            Case(
                When(user_id=user.id, then=0),
                default=1,
                output_field=IntegerField(),
            ),
            "-created_at",
            "-id",
        )
    else:
        qs = qs.order_by("-created_at", "-id")
    page = _page_param(request)
    total = qs.count()
    total_pages = max(1, -(-total // INLINE_PER_PAGE))
    inlines = list(
        qs[(page - 1) * INLINE_PER_PAGE:page * INLINE_PER_PAGE + 1]
    )
    has_next = len(inlines) == INLINE_PER_PAGE + 1
    inlines = inlines[:INLINE_PER_PAGE]
    _in_url = lambda p: f"/inline/?page={p}"
    return render(request, "booru_ui/inline/index.html", {
        "inlines": inlines,
        "page": page,
        "has_next": has_next,
        "can_prev": page > 1,
        "can_next": has_next,
        "prev_url": _in_url(page - 1) if page > 1 else None,
        "next_url": _in_url(page + 1) if has_next else None,
        "page_links": _page_links(min(page, total_pages), total_pages, _in_url),
        "is_logged_in": user is not None,
    })


def inline_edit(request, inline_id: int):
    """``inline#edit`` — publicly readable; the add/remove/move/description
    controls only appear for has_permission viewers (Moebooru parity)."""
    inline = _inline_or_404(inline_id)
    user = auth.get_current_user(request)
    can_manage = user is not None and services.can_manage_inline(user, inline)
    # Moebooru edit.html: the group's own render + register script,
    # owner id = the inline's id, num 0.
    from booru_core.inlines import format_inlines

    # NOTE: the context key must not be "block" — Django resolves ``{{ block }}``
    # inside a ``{% block %}`` tag to the BlockNode itself, not the context var.
    inline_block = mark_safe(format_inlines(f"image #{inline.id}", inline.id))
    return render(request, "booru_ui/inline/edit.html", {
        "inline": inline,
        "inline_block": inline_block,
        "can_manage": can_manage,
        "is_logged_in": user is not None,
    })


def inline_add_image(request, inline_id: int):
    """``inline#add_image`` — multipart file and/or an http:// source URL;
    errors re-render the edit page (Moebooru ``respond_to_error``)."""
    inline = _inline_or_404(inline_id)
    guard = _inline_manage_guard(request, inline)
    if not isinstance(guard, User):
        return guard
    if request.method != "POST":
        return redirect(f"/inline/{inline.id}/edit/")
    file = request.FILES.get("image[file]")
    source = (request.POST.get("image[source]") or "").strip() or None
    if file is not None:
        from booru_media.download import MAX_IMAGE_SIZE

        declared = getattr(file, "size", None)
        if declared is not None and declared > MAX_IMAGE_SIZE:
            return _inline_edit_error(
                request, inline, "file exceeds the 256 MiB limit"
            )
    try:
        services.add_inline_image(inline, request.user, file=file, source=source)
    except services.InlineImageError as exc:
        return _inline_edit_error(request, inline, str(exc))
    return redirect(f"/inline/{inline.id}/edit/")


def inline_delete_image(request, image_id: int):
    """``inline#delete_image`` — removes one image (and GCs its files)."""
    from booru_core.models import InlineImage

    image = InlineImage.objects.filter(id=image_id).select_related("inline").first()
    if image is None:
        raise Http404("image not found")
    inline = image.inline
    guard = _inline_manage_guard(request, inline)
    if not isinstance(guard, User):
        return guard
    if request.method != "POST":
        return redirect(f"/inline/{inline.id}/edit/")
    services.delete_inline_image(image)
    return redirect(f"/inline/{inline.id}/edit/")


def inline_update(request, inline_id: int):
    """``inline#update`` — group description + per-image description/
    sequence (the edit form's move up/down swap hidden sequences), then
    renumber (Moebooru ``renumber_sequences``)."""
    inline = _inline_or_404(inline_id)
    guard = _inline_manage_guard(request, inline)
    if not isinstance(guard, User):
        return guard
    if request.method != "POST":
        return redirect(f"/inline/{inline.id}/edit/")
    description = request.POST.get("inline[description]", "")
    image_updates: dict[int, dict] = {}
    for key, value in request.POST.items():
        match = re.match(r"^image\[(\d+)\]\[(description|sequence)\]$", key)
        if match:
            image_updates.setdefault(int(match.group(1)), {})[match.group(2)] = value
    services.update_inline(inline, description, image_updates)
    return redirect(f"/inline/{inline.id}/edit/?notice=Image updated")


def inline_copy(request, inline_id: int):
    """``inline#copy`` — any member may copy any group (files are shared
    by md5); lands on the copy's edit page."""
    inline = _inline_or_404(inline_id)
    user = auth.get_current_user(request)
    if user is None:
        return auth._login_redirect(request)
    if auth.active_ban(auth.get_profile(user)) is not None:
        return HttpResponse("This account is blocked.", status=403)
    if request.method != "POST":
        return redirect(f"/inline/{inline.id}/edit/")
    try:
        new_inline = services.copy_inline(inline, user)
    except services.InlineImageError as exc:
        return _inline_edit_error(request, inline, str(exc))
    return redirect(f"/inline/{new_inline.id}/edit/?notice=Image copied")


def inline_delete(request, inline_id: int):
    """``inline#delete`` — the group and its images (with file GC)."""
    inline = _inline_or_404(inline_id)
    guard = _inline_manage_guard(request, inline)
    if not isinstance(guard, User):
        return guard
    if request.method != "POST":
        return redirect(f"/inline/{inline.id}/edit/")
    services.delete_inline(inline)
    return redirect("/inline/?notice=Image group deleted")


def inline_crop(request, inline_id: int):
    """``inline#crop`` — crop every image in the group to one region.
    GET shows the first image in the drag-rect widget (Moebooru's
    ``take!``); POST applies the normalised region to all images.
    """
    inline = _inline_or_404(inline_id)
    guard = _inline_manage_guard(request, inline)
    if not isinstance(guard, User):
        return guard
    # prefetched related managers hand back a list
    images = list(inline.inline_images.all())
    image = images[0] if images else None
    error = ""
    if request.method == "POST":
        try:
            top = float(request.POST.get("top", 0))
            bottom = float(request.POST.get("bottom", 0))
            left = float(request.POST.get("left", 0))
            right = float(request.POST.get("right", 0))
            if not all(math.isfinite(v) for v in (top, bottom, left, right)):
                raise ValueError("non-finite crop coordinate")
        except ValueError:
            top = bottom = left = right = 0.0
        try:
            services.crop_inline(
                inline, top=top, bottom=bottom, left=left, right=right
            )
            return redirect(f"/inline/{inline.id}/edit/?notice=Image cropped")
        except (services.InlineError, ValueError) as exc:
            error = str(exc)
    # Moebooru: the sample stands in for the original in the UI (same
    # aspect ratio); the region is always applied to the original.
    if image is not None and image.sample_width:
        display_url, display_w, display_h = (
            image.sample_url, image.sample_width, image.sample_height
        )
    elif image is not None:
        display_url, display_w, display_h = image.file_url, image.width, image.height
    else:
        display_url, display_w, display_h = "", 0, 0
    return render(request, "booru_ui/inline/crop.html", {
        "inline": inline,
        "image": image,
        "display_url": display_url,
        "display_w": display_w,
        "display_h": display_h,
        "crop_error": error,
    })


def _inline_edit_error(request, inline, message: str):
    """Moebooru ``respond_to_error(new_image, action: "edit")`` parity:
    back on the edit page with the error shown."""
    from booru_core.inlines import format_inlines

    inline_block = mark_safe(format_inlines(f"image #{inline.id}", inline.id))
    user = auth.get_current_user(request)
    can_manage = user is not None and services.can_manage_inline(user, inline)
    return render(request, "booru_ui/inline/edit.html", {
        "inline_block": inline_block,
        "inline": inline,
        "can_manage": can_manage,
        "is_logged_in": user is not None,
        "add_error": message,
    }, status=200)


# ---------------------------------------------------------------------------
# Tag aliases + implications — Moebooru TagAliasController /
# TagImplicationController (youjo URL modernization: /tag/alias/...,
# explicit delete/approve endpoints instead of one commit-multiplexed
# update action; DMail notifications on delete are deferred with DMail).
# ---------------------------------------------------------------------------

TAG_ALIAS_PAGE_SIZE = 20
TAG_IMPLICATION_PAGE_SIZE = 20


def _checked_rule_ids(request) -> list[int]:
    """Repeated ``ids`` POST parameters (the checked table rows)."""
    out: list[int] = []
    for value in request.POST.getlist("ids"):
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


def _tag_counts(names) -> dict[str, int]:
    rows = Tag.objects.filter(name__in=list(set(names))).values(
        "name", "post_count"
    )
    return {r["name"]: r["post_count"] for r in rows}


def tag_alias_index(request):
    """Moebooru ``tag_alias#index`` — aliases pending-first, 20/page,
    optional ``?query=`` over source/destination names."""
    page = _page_param(request)
    query = (request.GET.get("query") or "").strip()
    qs = TagAlias.objects.select_related("creator")
    if query:
        from django.db.models import Q

        qs = qs.filter(Q(name__icontains=query) | Q(dest__icontains=query))
    total = qs.count()
    items = list(qs[(page - 1) * TAG_ALIAS_PAGE_SIZE: page * TAG_ALIAS_PAGE_SIZE])
    counts = _tag_counts([a.name for a in items] + [a.dest for a in items])
    user = auth.get_current_user(request)
    profile = auth.get_profile(user) if user is not None else None
    def alias_url(p: int) -> str:
        return f"/tag/alias/?page={p}" + (f"&query={quote(query)}" if query else "")

    total_pages = max(1, -(-total // TAG_ALIAS_PAGE_SIZE))
    return render(request, "booru_ui/tag_alias_index.html", {
        "aliases": items,
        "tag_counts": counts,
        "query": query,
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * TAG_ALIAS_PAGE_SIZE < total,
        "prev_url": alias_url(page - 1) if page > 1 else None,
        "next_url": alias_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, alias_url),
        "is_logged_in": bool(user is not None and user.is_authenticated),
        "is_mod": bool(profile is not None and profile.is_mod_or_higher()),
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
@require_POST
def tag_alias_create(request):
    """Moebooru ``tag_alias#create`` — member submits, pending until a mod
    approves (approval re-tags matching posts)."""
    try:
        create_tag_alias(
            request.user,
            request.POST.get("tag_alias[name]", ""),
            request.POST.get("tag_alias[alias]", ""),
            request.POST.get("tag_alias[reason]", ""),
        )
        notice = "Tag alias created"
    except TagRuleError as exc:
        notice = f"Error: {exc}"
    return redirect(f"/tag/alias/?notice={quote(notice)}")


@auth.login_required
def tag_alias_delete(request):
    """Moebooru ``tag_alias#update`` (commit: Delete) — a mod may delete
    anything; otherwise only rows that are all the user's own pending."""
    if request.method != "POST":
        return redirect("/tag/alias/")
    ids = _checked_rule_ids(request)
    if not ids:
        return redirect("/tag/alias/")
    profile = request.user.profile
    selected = TagAlias.objects.filter(id__in=ids)
    count = selected.count()
    if not profile.is_mod_or_higher():
        own_pending = selected.filter(
            is_pending=True, creator=request.user
        ).count()
        if count == 0 or own_pending != count:
            return HttpResponse("Access denied", status=403)
    selected.delete()
    return redirect("/tag/alias/?notice=Tag aliases deleted")


@auth.login_required
def tag_alias_approve(request):
    """Moebooru ``tag_alias#update`` (commit: Approve) — mod only; approves
    and re-tags all active/pending posts carrying the source tag (Moebooru
    queues this as a job task; done inline here)."""
    if request.method != "POST":
        return redirect("/tag/alias/")
    if not request.user.profile.is_mod_or_higher():
        return HttpResponse("Access denied", status=403)
    ids = _checked_rule_ids(request)
    if not ids:
        return redirect("/tag/alias/")
    if getattr(settings, "ASYNC_TAG_RULE_APPROVAL", False):
        valid_ids = list(
            TagAlias.objects.filter(id__in=ids).values_list("id", flat=True)
        )
        for aid in valid_ids:
            jobs_module.enqueue_task("approve_tag_alias", data={"id": aid})
        return redirect(
            f"/tag/alias/?notice={quote(str(len(valid_ids)) + ' tag alias approvals queued')}"
        )
    approved = approve_tag_aliases(ids, request.user)
    return redirect(
        f"/tag/alias/?notice={quote(str(approved) + ' tag aliases approved')}"
    )


def tag_implication_index(request):
    """Moebooru ``tag_implication#index`` — implications pending-first
    (then by predicate/consequent name), 20/page, optional ``?query=`` over
    either side's name."""
    page = _page_param(request)
    query = (request.GET.get("query") or "").strip()
    qs = TagImplication.objects.select_related("creator")
    if query:
        from django.db.models import Q

        qs = qs.filter(Q(predicate__icontains=query) | Q(consequent__icontains=query))
    total = qs.count()
    items = list(qs[(page - 1) * TAG_IMPLICATION_PAGE_SIZE: page * TAG_IMPLICATION_PAGE_SIZE])
    counts = _tag_counts([i.predicate for i in items] + [i.consequent for i in items])
    user = auth.get_current_user(request)
    profile = auth.get_profile(user) if user is not None else None
    def implication_url(p: int) -> str:
        return (
            f"/tag/implication/?page={p}"
            + (f"&query={quote(query)}" if query else "")
        )

    total_pages = max(1, -(-total // TAG_IMPLICATION_PAGE_SIZE))
    return render(request, "booru_ui/tag_implication_index.html", {
        "implications": items,
        "tag_counts": counts,
        "query": query,
        "page": page,
        "total": total,
        "total_pages": total_pages,
        "can_prev": page > 1,
        "can_next": page * TAG_IMPLICATION_PAGE_SIZE < total,
        "prev_url": implication_url(page - 1) if page > 1 else None,
        "next_url": implication_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, implication_url),
        "is_logged_in": bool(user is not None and user.is_authenticated),
        "is_mod": bool(profile is not None and profile.is_mod_or_higher()),
        "sidebar_tags": _popular_sidebar_tags(),
    })


@auth.login_required
@require_POST
def tag_implication_create(request):
    """Moebooru ``tag_implication#create`` — member submits, pending until
    approved; cycles of any length are rejected up front."""
    try:
        create_tag_implication(
            request.user,
            request.POST.get("tag_implication[predicate]", ""),
            request.POST.get("tag_implication[consequent]", ""),
            request.POST.get("tag_implication[reason]", ""),
        )
        notice = "Tag implication created"
    except TagRuleError as exc:
        notice = f"Error: {exc}"
    return redirect(f"/tag/implication/?notice={quote(notice)}")


@auth.login_required
def tag_implication_delete(request):
    """Moebooru ``tag_implication#update`` (commit: Delete)."""
    if request.method != "POST":
        return redirect("/tag/implication/")
    ids = _checked_rule_ids(request)
    if not ids:
        return redirect("/tag/implication/")
    profile = request.user.profile
    selected = TagImplication.objects.filter(id__in=ids)
    count = selected.count()
    if not profile.is_mod_or_higher():
        own_pending = selected.filter(
            is_pending=True, creator=request.user
        ).count()
        if count == 0 or own_pending != count:
            return HttpResponse("Access denied", status=403)
    selected.delete()
    return redirect("/tag/implication/?notice=Tag implications deleted")


@auth.login_required
def tag_implication_approve(request):
    """Moebooru ``tag_implication#update`` (commit: Approve) — mod only;
    approves and re-tags all active/pending posts carrying the predicate
    tag with their full implied tag set."""
    if request.method != "POST":
        return redirect("/tag/implication/")
    if not request.user.profile.is_mod_or_higher():
        return HttpResponse("Access denied", status=403)
    ids = _checked_rule_ids(request)
    if not ids:
        return redirect("/tag/implication/")
    if getattr(settings, "ASYNC_TAG_RULE_APPROVAL", False):
        valid_ids = list(
            TagImplication.objects.filter(id__in=ids).values_list("id", flat=True)
        )
        for iid in valid_ids:
            jobs_module.enqueue_task("approve_tag_implication", data={"id": iid})
        return redirect(
            f"/tag/implication/?notice={quote(str(len(valid_ids)) + ' tag implication approvals queued')}"
        )
    approved = approve_tag_implication_ids(ids, request.user)
    return redirect(
        f"/tag/implication/?notice={quote(str(approved) + ' tag implications approved')}"
    )


def help_alias(request):
    return render(request, "booru_ui/help_alias.html",
                  {"sidebar_tags": _popular_sidebar_tags()})


def help_implication(request):
    return render(request, "booru_ui/help_implication.html",
                  {"sidebar_tags": _popular_sidebar_tags()})


# Moebooru Post#download_source: ``source !~ /^https?:\/\//`` skips the
# download (a non-URL source with no file → "File not found, try
# uploading again").
_SOURCE_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


class _UrlFile:
    """A file-less "source upload" materialized to a temp file.

    ``ingest._materialize`` accepts an upload whose ``.file.name`` is an
    existing path (Django uploads materialize the same way), so the
    downloaded tempfile flows through the identical pipeline.
    """

    def __init__(self, path: str):
        self.file = SimpleNamespace(name=path)


@auth.login_required
def upload(request):
    """``post#upload`` + ``post#create`` (spec §3.1 lifecycle).

    * member-or-lower accounts are subject to the 24h ``member_post_limit``
      quota (421 User Throttled on exceed),
    * privileged+ uploads start ``active``, everyone else starts
      ``pending``,
    * the uploader is recorded as ``creator``,
    * an optional ``parent`` post id links the new post as a child
      (yande.re upload-page parity; invalid ids are ignored),
    * a file-less submission downloads the ``source`` URL server-side
      (Moebooru ``Post#download_source`` — the "upload from URL" path).
    """
    user = request.user
    profile = user.profile

    def _render(error: str | None = None, status_code: int = 200,
                **form) -> HttpResponse:
        if error and _wants_json(request):
            return JsonResponse({"success": False, "reason": error}, status=status_code)
        recent_count = 0
        if not profile.is_privileged_or_higher():
            recent_count = Post.objects.filter(
                creator=user, created_at__gte=timezone.now() - timedelta(days=1)
            ).count()
        effective_post_limit = (
            profile.post_limit if profile.post_limit is not None else MEMBER_POST_LIMIT
        )
        from booru_core.site_settings import can_use_tagger

        ctx = {
            "user": user,
            "can_suggest_tags": can_use_tagger(user, profile),
            "tags_value": form.get("tags", ""),
            "source_value": form.get("source", ""),
            "rating_value": form.get("rating", "q"),
            "parent_value": form.get("parent", ""),
            "preview_url": form.get("preview_url", ""),
            "remaining_quota": max(0, effective_post_limit - recent_count),
            # Moebooru post#upload: @deleted_posts badge on the form.
            "deleted_count": Flag.new_deleted_posts(user),
            # Moebooru renders post/_footer.html.erb on the upload page
            # (no post id / search here, so the hash is bare)
            "browse_href": _browse_href(),
        }
        if error:
            ctx["error"] = error
        return render(request, "booru_ui/upload.html", ctx,
                      status=status_code)

    def _form_values() -> dict:
        d = request.POST
        rating = d.get("rating", "q")
        if rating not in ("s", "q", "e"):
            rating = "q"
        return {
            "tags": d.get("tags", ""),
            "source": d.get("source", ""),
            "rating": rating,
            "parent": d.get("parent", ""),
        }

    if request.method != "POST":
        # Moebooru post#upload: ?url=<image> (the bookmarklet) pre-fills
        # the source field and renders the URL as an image preview;
        # ?ref=<image> pre-fills the source without a preview;
        # ?tags/?parent/?rating pre-fill the form.
        url = request.GET.get("url", "").strip()
        source = url or request.GET.get("ref", "").strip()
        rating = request.GET.get("rating", "")
        if rating not in ("s", "q", "e"):
            rating = "q"
        return _render(
            source=source,
            preview_url=url,
            tags=request.GET.get("tags", ""),
            parent=request.GET.get("parent", ""),
            rating=rating,
        )

    file = request.FILES.get("file")

    # Moebooru CONFIG["max_image_size"] (256 MiB) — reject oversized
    # uploads before they reach the processor.
    if file is not None:
        from booru_media.download import MAX_IMAGE_SIZE

        declared = getattr(file, "size", None)
        if declared is not None and declared > MAX_IMAGE_SIZE:
            return _render("File exceeds the 256 MiB limit.", 400,
                           **_form_values())

    # Quota: posts created within the last 24h (Moebooru post#create) —
    # checked before Post.new, i.e. before the source download of a
    # file-less "source upload" too.
    if profile.level <= LEVEL_MEMBER:
        effective_post_limit = (
            profile.post_limit if profile.post_limit is not None else MEMBER_POST_LIMIT
        )
        recent = Post.objects.filter(
            creator=user, created_at__gte=timezone.now() - timedelta(days=1)
        ).count()
        if recent >= effective_post_limit:
            return _render("Daily limit exceeded", 421, **_form_values())

    parsed_tags = parse_tag_string(request.POST.get("tags", ""))
    rating = request.POST.get("rating", "q")
    if rating not in ("s", "q", "e"):
        rating = "q"
    source = request.POST.get("source", "").strip()[:5000]
    parent_raw = request.POST.get("parent", "").strip()

    status = Post.STATUS_ACTIVE if profile.is_privileged_or_higher() else Post.STATUS_PENDING
    is_shown = True
    is_held = (
        request.POST.get("post[is_held]") in ("1", "on", "true", "yes")
        or request.POST.get("is_held") in ("1", "on", "true", "yes")
    )

    # Moebooru Post#download_source (before_validation on create): a
    # file-less submission ("source upload" — PostUploadForm.js falls back
    # to a regular form submit when no file is chosen) streams the source
    # URL to the upload tempfile server-side. The download uses the raw
    # form source: source:… metatags apply afterwards (Moebooru
    # commit_metatags is a before_save, after before_validation).
    downloaded_path: str | None = None
    if file is None:
        if not _SOURCE_URL_RE.match(source):
            # Moebooru ensure_tempfile_exists: no tempfile was written
            # (the file= setter no-ops on empty uploads; download_source
            # skipped a non-URL source) → "File not found, try uploading
            # again".
            return _render("File not found, try uploading again.", 400,
                           **_form_values())
        try:
            downloaded_path = download_to_tempfile(source)
        except SourceDownloadError as exc:
            # Moebooru: errors.add("source", "couldn't be opened: #{x}")
            return _render(f"Source couldn't be opened: {exc}", 400,
                           **_form_values())
        file = _UrlFile(downloaded_path)

    # spec §3.1 (Moebooru before_save commit_metatags): the hold/unhold/
    # show/hide/+flag/source: metatags shape the NEW post's initial state.
    # unhold is a no-op here — the initial status already reflects the
    # uploader's privilege (self-approval is not possible).
    source_from_meta = False
    for meta in parsed_tags.metas:
        if meta == "hold":
            is_held = True
        elif meta == "show":
            is_shown = True
        elif meta == "hide":
            is_shown = False
        elif meta == "+flag":
            status = Post.STATUS_FLAGGED
        elif meta.startswith("source:"):
            source = meta[len("source:"):].strip()[:5000]
            source_from_meta = True

    # Moebooru download_source: after a successful download the source is
    # cleared to "" (kept for pixiv.net/pximg.net URLs) — unless a
    # source:… metatag supplied a replacement above.
    if downloaded_path is not None and not source_from_meta:
        source = source if PIXIV_SOURCE_RE.search(source) else ""

    post_creator = (
        None
        if profile.is_contributor_or_higher() and request.POST.get("anonymous") == "1"
        else user
    )

    try:
        post, created, _proc = ingest_upload(
            file, tags=parsed_tags.tags, rating=rating, source=source,
            creator=post_creator, status=status, is_shown_in_index=is_shown,
            is_held=is_held,
        )
    except UnsupportedImageError as exc:
        return _render(str(exc), 400, **_form_values())
    except VideoProcessingError as exc:
        return _render(str(exc), 400, **_form_values())
    except Exception:
        return _render("Ingestion failed.", 500, **_form_values())
    finally:
        # process_source consumes (moves) the file on success; the
        # duplicate/error paths leave the downloaded tempfile behind.
        if downloaded_path is not None and os.path.exists(downloaded_path):
            os.unlink(downloaded_path)

    if created and post.status == Post.STATUS_FLAGGED:
        Flag.objects.update_or_create(
            post=post,
            defaults={
                "user": user,
                "reason": "flagged on upload",
                "is_resolved": False,
            },
        )
    if created and post.status in (Post.STATUS_PENDING, Post.STATUS_FLAGGED):
        invalidate_mod_pending_cache()

    if not created and post.status == Post.STATUS_DELETED:
        if _wants_json(request):
            return JsonResponse(
                {"success": False, "reason": "Post already exists", "post_id": post.id, "location": f"/post/{post.id}/?duplicate=1"},
                status=409,
            )
        return redirect(f"/post/{post.id}/?duplicate=1")

    dup_snapshot = snapshot_post_history(post) if not created else None

    # Parent link (only on newly created posts: duplicate uploads must not
    # overwrite an existing post's parent_id). Only active/pending posts can
    # be parents; ``set_post_parent`` maintains has_children.
    parent_id = _safe_pos_int(parent_raw) if created else None
    if parent_id is not None and parent_id != post.id:
        new_parent = Post.objects.filter(
            id=parent_id,
            status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING),
        ).values_list("id", flat=True).first()
        if new_parent is not None:
            set_post_parent(post, new_parent)
            post.save(update_fields=["parent"])

    # spec §3.1/§3.2: the after_save metatags (rating:q|s|e, bare q|s|e,
    # parent:…/child:…, pool:…/-pool:…) and the type prefixes run after the
    # form fields — like Moebooru, the tag string wins when both are given.
    # Duplicates get them too (Moebooru merges tags on MD5 collision). The
    # before_save group (hold/show/…) was already applied to the initial
    # state above; re-running it here is a natural no-op.
    apply_tag_directives(set(post.tag_list), parsed_tags.directives)
    if parsed_tags.metas:
        apply_post_metatags(post, user, parsed_tags.metas)

    if not created:
        post.refresh_from_db()
        if dup_snapshot is not None:
            log_post_history(post, user, dup_snapshot)
        if _wants_json(request):
            return JsonResponse(
                {"success": False, "reason": "Post already exists", "post_id": post.id, "location": f"/post/{post.id}/?duplicate=1"},
                status=409,
            )
        return redirect(f"/post/{post.id}/?duplicate=1")
    # Moebooru post#create (CONFIG["dupe_check_on_upload"]): a fresh raster
    # upload (Post#image?, no parent) lands on
    # /post/similar/<id>/?initial=1 — the page bounces back to the post page
    # when nothing matches, otherwise the uploader sees near-dupes
    # immediately. The `possible_duplicate` tag Moebooru adds there is
    # JSON/XML-API-only (no JSON upload here).
    from booru_core.similar import DUPE_CHECK_EXTS

    if (settings.DUPE_CHECK_ON_UPLOAD
            and post.file_ext in DUPE_CHECK_EXTS
            and post.parent_id is None):
        dest = f"/post/similar/{post.id}/?initial=1"
    else:
        dest = f"/post/{post.id}/"
    if _wants_json(request):
        response = JsonResponse({"success": True, "post_id": post.id, "location": dest})
    else:
        response = redirect(dest)
    # Moebooru save_tags_to_cookie (after_action only: [:update, :create]).
    _save_recent_tags_cookie(request, response, request.POST.get("tags", ""))
    return response


# ---------------------------------------------------------------------------
# Batch uploads (Moebooru ``BatchController``)
# ---------------------------------------------------------------------------

#: Moebooru ``batch#index``: 25 per page.
BATCH_PAGE_SIZE = 25

#: Moebooru ``ExtractUrls.extract_image_urls``: ``/\.(png|jpe?g)\z/i`` on
#: the raw href (a query string disqualifies, as in Moebooru). Python's
#: ``\Z`` is Ruby's ``\z`` (absolute end of string).
_BATCH_IMAGE_HREF_RE = re.compile(r"\.(png|jpe?g)\Z", re.IGNORECASE)


class _BatchLinkParser(html.parser.HTMLParser):
    """Collect every ``<a href>`` (Moebooru Nokogiri ``//a[@href]``)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):  # noqa: ANN001
        if tag == "a":
            for key, value in attrs:
                if key == "href" and value:
                    self.hrefs.append(value)


def _extract_image_urls(base_url: str, body: str) -> list[str]:
    """Moebooru ``ExtractUrls.extract_image_urls``: the image-looking hrefs
    of a page, resolved to absolute URLs.

    Moebooru joins against ``url + "/"`` (it treats the source as a
    directory), so relative hrefs are resolved below the page URL.
    """
    from urllib.parse import urljoin

    parser = _BatchLinkParser()
    try:
        parser.feed(body)
        parser.close()
    except Exception:  # noqa: BLE001 — malformed HTML yields what parsed
        pass
    return [
        urljoin(base_url + "/", href)
        for href in parser.hrefs
        if _BATCH_IMAGE_HREF_RE.search(href)
    ]


def _batch_user_scope(user, user_id_param: str) -> int | None:
    """Moebooru's scoping in every batch action: a mod sees
    ``user_id=all`` (everyone) or one specific user; everyone else sees
    only their own queue."""
    profile = user.profile
    if profile is None:
        return user.id
    if profile.is_mod_or_higher() and user_id_param == "all":
        return None
    if profile.is_mod_or_higher():
        uid = _safe_pos_int(user_id_param)
        if uid is not None:
            return uid
    return user.id


@auth.level_required(LEVEL_CONTRIBUTOR)
def batch_index(request):
    """Moebooru ``batch#index`` — the batch upload queue (25/page, oldest
    first)."""
    user = request.user
    user_id_param = (request.GET.get("user_id") or "").strip()
    user_id = _batch_user_scope(user, user_id_param)

    page = _page_param(request)
    qs = BatchUpload.objects.select_related("user")
    if user_id is not None:
        qs = qs.filter(user_id=user_id)
    qs = qs.order_by("created_at", "id")
    total = qs.count()
    total_pages = max(1, -(-total // BATCH_PAGE_SIZE))
    page = min(max(1, page), total_pages)
    items = list(qs[(page - 1) * BATCH_PAGE_SIZE: page * BATCH_PAGE_SIZE])

    def _page_url(p: int) -> str:
        # will_paginate parity: keep the active user filter in the page
        # links (a plain user has none).
        extra = f"&user_id={user_id_param}" if user_id_param else ""
        return f"/batch/?page={p}{extra}"

    return render(request, "booru_ui/batch_index.html", {
        "items": items,
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "can_prev": page > 1,
        "can_next": page < total_pages,
        "prev_url": _page_url(page - 1) if page > 1 else None,
        "next_url": _page_url(page + 1) if page < total_pages else None,
        "page_links": _page_links(page, total_pages, _page_url),
        "notice": request.GET.get("notice", ""),
    })


@auth.level_required(LEVEL_CONTRIBUTOR)
def batch_create(request):
    """Moebooru ``batch#create`` — fetch a page of image links.

    Without ``url``: the "Load file index" form. With ``url``: fetch the
    page, extract the image links, and render the file picker (the tags
    textarea and rating survive the round trip, Moebooru parity).
    """
    user = request.user
    source = (request.GET.get("url") or "").strip()
    urls: list[str] = []
    error = ""
    if source:
        from booru_media.similar_search import download_image_url

        try:
            batch_max_bytes = 5 * 1024 * 1024
            try:
                raw_html = download_image_url(source, max_size=batch_max_bytes)
            except TypeError:
                raw_html = download_image_url(source)[:batch_max_bytes]
            body = raw_html.decode("utf-8", errors="replace")
            urls = _extract_image_urls(source, body)
            if not urls:
                error = f"No image links found at {source}."
        except Exception as exc:  # noqa: BLE001
            error = f"Failed to load {source}: {exc}"
    rating = request.GET.get("rating", "q")
    if rating not in ("e", "q", "s"):
        rating = "q"
    return render(request, "booru_ui/batch_create.html", {
        "source": source,
        "urls": urls,
        "error": error,
        "tags_value": request.GET.get("tags", ""),
        "rating_value": rating,
    })


#: Cap on one queued URL — real image links are short. The field is a
#: TextField, so without a cap a contributor could store a multi-MB
#: URL that then bloats the /batch/ page, the job's data JSON, and
#: every error string carrying the URL (tracebacks into the server
#: log).
BATCH_URL_MAX_LEN = 2048

#: Cap on URLs per enqueue POST — one entry per selected link; 500 is
#: beyond any real page and bounds the rows (and the per-row
#: filter+create round trips) a single request can mint.
BATCH_MAX_FILES_PER_ENQUEUE = 500


@auth.level_required(LEVEL_CONTRIBUTOR)
def batch_enqueue(request):
    """Moebooru ``batch#enqueue`` — queue the selected files.

    The stored tag string is ``[rating:<rating>] + tags + [hold]``
    (deduplicated, order kept) — every batch upload starts held. A URL a
    user queued before is just re-tagged (unique per user+url).

    youjo validates each URL at enqueue (Moebooru stores it raw):
    http(s) only, host present, length-capped, no control chars — the
    URL reaches the server log via error tracebacks, and the fetch
    policy (httpfetch) would reject the rest at run time anyway.
    Invalid lines are skipped and counted in the notice.
    """
    if request.method != "POST":
        return redirect("/batch/create/")
    user = request.user
    files = [u.strip() for u in request.POST.getlist("files[]") if u.strip()]
    valid: list[str] = []
    skipped = max(0, len(files) - BATCH_MAX_FILES_PER_ENQUEUE)
    for url in files[:BATCH_MAX_FILES_PER_ENQUEUE]:
        try:
            parsed = urlparse(url)
            host = parsed.hostname
        except ValueError:
            skipped += 1
            continue
        if (
            len(url) > BATCH_URL_MAX_LEN
            or parsed.scheme not in ("http", "https")
            or not host
            or any(c == " " or ord(c) < 0x20 for c in url)
        ):
            skipped += 1
            continue
        valid.append(url)
    raw_tags = request.POST.get("post[tags]", "") or ""
    rating = request.POST.get("post[rating]", "") or ""
    ip = client_ip(request)

    tags = raw_tags.split()
    if rating in ("e", "q", "s"):
        # Moebooru: prepended, so a rating: typed in the tags wins
        # (metas execute in input order, last one wins).
        tags = ["rating:" + rating] + tags
    tags.append("hold")
    seen_tags: set[str] = set()
    tag_string = " ".join(
        t for t in tags if not (t in seen_tags or seen_tags.add(t))
    )

    count = len(valid)
    if valid:
        # Deduplicate repeated URLs within the same submission (preserve order).
        unique_urls = list(dict.fromkeys(valid))
        with transaction.atomic():
            existing = {
                row.url: row
                for row in BatchUpload.objects.filter(
                    user=user, url__in=unique_urls
                )
            }
            to_create = [
                BatchUpload(user=user, url=u, tags=tag_string, ip=ip)
                for u in unique_urls
                if u not in existing
            ]
            if to_create:
                BatchUpload.objects.bulk_create(to_create, ignore_conflicts=True)
            to_update = []
            for u in unique_urls:
                row = existing.get(u)
                if row is not None:
                    row.tags = tag_string
                    row.ip = ip
                    to_update.append(row)
            if to_update:
                BatchUpload.objects.bulk_update(to_update, ["tags", "ip"])
    notice = f"Queued {count} files"
    if skipped:
        notice += f" ({skipped} invalid)"
    return redirect(f"/batch/?notice={quote(notice)}")


@auth.level_required(LEVEL_CONTRIBUTOR)
def batch_update(request):
    """Moebooru ``batch#update`` — the queue buttons: pause / resume /
    retry / clear finished / cancel queued. Rows being processed
    (``active``) are never touched — this can race with the worker.
    """
    if request.method != "POST":
        return redirect("/batch/")
    user = request.user
    user_id = _batch_user_scope(user, request.POST.get("user_id", ""))
    do = request.POST.get("do", "")

    qs = BatchUpload.objects.filter(active=False)
    if user_id is not None:
        qs = qs.filter(user_id=user_id)

    notice = ""
    if do == "pause":
        count = qs.filter(status=BatchUpload.STATUS_PENDING).count()
        qs.filter(status=BatchUpload.STATUS_PENDING).update(
            status=BatchUpload.STATUS_PAUSED
        )
        notice = f"Paused {count} uploads."
    elif do == "unpause":
        count = qs.filter(status=BatchUpload.STATUS_PAUSED).count()
        qs.filter(status=BatchUpload.STATUS_PAUSED).update(
            status=BatchUpload.STATUS_PENDING
        )
        notice = f"Resumed {count} uploads."
    elif do == "retry":
        count = qs.filter(status=BatchUpload.STATUS_ERROR).count()
        qs.filter(status=BatchUpload.STATUS_ERROR).update(
            status=BatchUpload.STATUS_PENDING
        )
        notice = f"Retrying {count} uploads."
    elif do == "clear_finished":
        finished = qs.filter(status__in=(
            BatchUpload.STATUS_FINISHED, BatchUpload.STATUS_ERROR
        ))
        count = finished.count()
        finished.delete()
        notice = f"Cleared {count} finished uploads."
    elif do == "abort_all":
        queued = qs.filter(status__in=(
            BatchUpload.STATUS_PENDING, BatchUpload.STATUS_PAUSED
        ))
        count = queued.count()
        queued.delete()
        notice = f"Cancelled {count} uploads."
    return redirect(f"/batch/?notice={quote(notice)}")


def _save_recent_tags_cookie(request, response: HttpResponse, raw_tags: str) -> None:
    """Moebooru ``application_controller#save_tags_to_cookie`` (an
    ``after_action`` on post ``update``/``create`` only): the submitted
    tag string is lowercased and alias-resolved, then prepended to the
    ``recent_tags`` cookie (20 max) — the "Recent Tags" column of the
    edit form's related-tags list reads it."""
    from booru_core.tag_rules import apply_tag_aliases

    tags = [t for t in apply_tag_aliases([x.lower() for x in (raw_tags or "").split()]) if t]
    old = [t for t in (request.COOKIES.get("recent_tags") or "").split()]
    response.set_cookie(
        "recent_tags",
        " ".join(list(dict.fromkeys(tags + old))[:20]),
        secure=not settings.DEBUG,
        samesite="Lax",
    )


@auth.login_required
@require_POST
def post_update(request, post_id: int):
    """Moebooru post#update: full tag string + rating + source + parent.

    Moebooru routes this to POST/PUT behind ``post_member_only``; the
    unported decorator was a hole — GET was accepted (CSRF-immune) and
    anonymous visitors 500'd on ``AnonymousUser.profile``.

    Privilege rules (ported):
    * deleted posts are locked for non-mods (422 "Post Locked"),
    * a rating-locked post's rating may only change for the creator or
      mod+ (``Post#can_change_rating?``),
    * the note/rating lock flags are privileged+ only.
    """
    user = request.user
    profile = user.profile
    post = Post.objects.filter(id=post_id).first()
    if post is None:
        raise Http404("post not found")
    if post.status == Post.STATUS_DELETED and not profile.is_mod_or_higher():
        return HttpResponse("Post Locked", status=422)

    history_snapshot = snapshot_post_history(post)

    # spec §3.2: metatags are actions, not tags — parse_tag_string pulls
    # them out of the raw tag string (otherwise ``pool:foo`` would be stored
    # as the literal tag ``pool_foo``) and records type prefixes as
    # directives.
    raw_tags = request.POST.get("post[tags]", "")
    parsed_tags = parse_tag_string(raw_tags)

    old_tags = set(post.tag_list)
    new_tags = set(parsed_tags.tags) or {"tagme"}  # spec §3.2 step 3 fallback
    replace_post_tags(post, new_tags - old_tags, old_tags - new_tags)

    # Type prefixes (artist:/ambiguous:/…) are applied to the post's final,
    # canonical tag names (Moebooru does it in find_or_create_by_name).
    apply_tag_directives(post.tag_array, parsed_tags.directives)

    # Moebooru Post::RatingMethods#rating= — the form submits the pretty
    # labels ("Explicit"/...); the setter folds them to the first
    # letter. youjo keeps the stricter "ignore unknown values" branch
    # (Moebooru's setter would silently default unknowns to "q").
    rating = (request.POST.get("post[rating]") or "").strip().lower()[:1]
    if rating in ("s", "q", "e"):
        rating_allowed = (
            not post.is_rating_locked
            or post.creator_id == user.id
            or profile.is_mod_or_higher()
        )
        if rating_allowed and rating != post.rating:
            post.rating = rating
            post.save(update_fields=["rating"])

    shown = request.POST.get("post[is_shown_in_index]") == "on"
    if shown != post.is_shown_in_index:
        post.is_shown_in_index = shown
        post.save(update_fields=["is_shown_in_index"])

    if profile.is_privileged_or_higher():
        locked_fields = []
        for field in ("is_note_locked", "is_rating_locked"):
            new_value = request.POST.get(f"post[{field}]") == "on"
            if new_value != getattr(post, field):
                setattr(post, field, new_value)
                locked_fields.append(field)
        if locked_fields:
            post.save(update_fields=locked_fields)
        if "post[frames_pending_string]" in request.POST:
            from booru_core.frames import sync_post_frames

            sync_post_frames(post, request.POST.get("post[frames_pending_string]", ""))

    if "post[is_held]" in request.POST:
        want_hold = request.POST.get("post[is_held]") in ("1", "on", "true", "yes")
        if want_hold != post.is_held:
            is_creator_recent = (
                post.creator_id == user.id
                and post.created_at is not None
                and (timezone.now() - post.created_at).total_seconds() <= 60
            )
            allowed = (
                profile.is_janitor_or_higher()
                or (not want_hold and post.creator_id == user.id)
                or (want_hold and is_creator_recent)
            )
            if allowed:
                post.is_held = want_hold
                post.save(update_fields=["is_held", "updated_at"])

    source = request.POST.get("post[source]", "").strip()[:5000]
    if source != post.source:
        post.source = source
        post.save(update_fields=["source"])

    parent_id_candidate = _safe_pos_int(request.POST.get("post[parent_id]"))
    new_parent = None
    if parent_id_candidate is not None and parent_id_candidate != post.id:
        new_parent = (
            Post.objects.filter(
                id=parent_id_candidate,
                status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING),
            )
            .values_list("id", flat=True).first()
        )
    if post.parent_id != new_parent:
        set_post_parent(post, new_parent)
        post.save(update_fields=["parent"])

    # spec §3.2 step 2: execute the tag-string metatags now — after the
    # form fields, so the tag string wins when both are given (Moebooru's
    # commit_tags runs after the controller's field assignments), and after
    # the parent change, so -pool:<n>:parent substitutes the fresh parent.
    if parsed_tags.metas:
        apply_post_metatags(post, user, parsed_tags.metas)

    log_post_history(post, user, history_snapshot)
    response = redirect(f"/post/{post.id}/")
    # Moebooru save_tags_to_cookie (after_action only: [:update, :create]).
    _save_recent_tags_cookie(request, response, raw_tags)
    return response


# ---------------------------------------------------------------------------
# Bulk post updates (Moebooru ``post#update_batch``)
# ---------------------------------------------------------------------------

#: The single-post update's fields (Moebooru
#: ``post_params_for_update_single``); ``old_tags`` is accepted for form
#: parity but unused, exactly like post#update. ``frames_pending_string``
#: has no youjo equivalent (no video frames).
_BATCH_UPDATE_FIELDS = (
    "tags",
    "old_tags",
    "rating",
    "source",
    "parent_id",
    "is_held",
    "is_shown_in_index",
    "is_note_locked",
    "is_rating_locked",
    "frames_pending_string",
)

_BATCH_ENTRY_RE = re.compile(r"^post\[(\d+)\]\[(\w+)\]$")

_BATCH_TRUE = ("on", "true", "1", "yes")


def _parse_batch_entries(request) -> dict[int, dict]:
    """``post[<id>][<field>]=value`` pairs → ``{post_id: {field: value}}``
    (Moebooru's "what we'll get from HTML forms" format)."""
    entries: dict[int, dict] = {}
    for key, value in request.POST.items():
        m = _BATCH_ENTRY_RE.match(key)
        if not m:
            continue
        field = m.group(2)
        if field not in _BATCH_UPDATE_FIELDS:
            continue
        pid = _safe_pos_int(m.group(1))
        if pid is None:
            continue
        entries.setdefault(pid, {})[field] = value
    return entries


def _batch_flag(value: str) -> bool:
    return (value or "").strip().lower() in _BATCH_TRUE


def _apply_post_update_fields(post: Post, user, data: dict) -> None:
    """Apply one update_batch entry with post#update's per-field rules:
    deleted posts locked for non-mods, rating-locked ratings only for the
    creator or mod+, is_held janitor+, the note/rating locks privileged+.
    Unauthorized fields are skipped silently (Moebooru's bulk path has no
    per-entry error reporting)."""
    profile = user.profile

    if post.status == Post.STATUS_DELETED and not profile.is_mod_or_higher():
        return

    parsed = None
    if "tags" in data:
        parsed = parse_tag_string(data["tags"])
        old_tags = set(post.tag_list)
        new_tags = set(parsed.tags) or {"tagme"}
        replace_post_tags(post, new_tags - old_tags, old_tags - new_tags)
        apply_tag_directives(set(post.tag_list), parsed.directives)

    if data.get("rating") in ("s", "q", "e"):
        rating_allowed = (
            not post.is_rating_locked
            or post.creator_id == user.id
            or profile.is_mod_or_higher()
        )
        if rating_allowed and data["rating"] != post.rating:
            post.rating = data["rating"]
            post.save(update_fields=["rating"])

    if "is_shown_in_index" in data:
        shown = _batch_flag(data["is_shown_in_index"])
        if shown != post.is_shown_in_index:
            post.is_shown_in_index = shown
            post.save(update_fields=["is_shown_in_index"])

    if "is_held" in data:
        want_hold = _batch_flag(data["is_held"])
        is_creator_recent = (
            post.creator_id == user.id
            and post.created_at is not None
            and (timezone.now() - post.created_at).total_seconds() <= 60
        )
        allowed = (
            profile.is_janitor_or_higher()
            or (not want_hold and post.creator_id == user.id)
            or (want_hold and is_creator_recent)
        )
        if allowed and want_hold != post.is_held:
            post.is_held = want_hold
            post.save(update_fields=["is_held", "updated_at"])

    if profile.is_privileged_or_higher():
        locked_fields = []
        for field in ("is_note_locked", "is_rating_locked"):
            if field in data and _batch_flag(data[field]) != getattr(post, field):
                setattr(post, field, _batch_flag(data[field]))
                locked_fields.append(field)
        if locked_fields:
            post.save(update_fields=locked_fields)
        if "frames_pending_string" in data:
            from booru_core.frames import sync_post_frames

            sync_post_frames(post, data["frames_pending_string"])

    if "source" in data:
        source = data["source"].strip()[:5000]
        if source != post.source:
            post.source = source
            post.save(update_fields=["source"])

    if "parent_id" in data:
        candidate_parent = _safe_pos_int(data["parent_id"])
        new_parent = None
        if candidate_parent is not None and candidate_parent != post.id:
            new_parent = Post.objects.filter(
                id=candidate_parent,
                status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING),
            ).values_list("id", flat=True).first()
        if post.parent_id != new_parent:
            set_post_parent(post, new_parent)
            post.save(update_fields=["parent"])

    # post#update parity: metatags run last (after the fields, so the tag
    # string wins; after the parent change, for -pool:<n>:parent).
    if parsed is not None and parsed.metas:
        apply_post_metatags(post, user, parsed.metas)


@auth.login_required
@require_POST
def post_update_batch(request):
    """Moebooru ``post#update_batch`` — bulk post updates.

    Payload: ``post[<id>][<field>]=value`` (the format the pool metadata
    transfer form posts). Fields are applied with post#update's
    per-field permission rules; unknown ids and unauthorized fields are
    skipped silently (Moebooru's bulk path reports no per-entry errors).
    Parent changes add both parents to the response set (their child
    counts change, Moebooru parity).

    HTML: redirect to ``url`` (a site-relative path; the transfer form
    passes the pool page) with a notice. JSON (``.json`` path or an
    ``application/json`` Accept header): the batch API payload
    (``posts``/``tags``/``votes``/``pools``/``pool_posts``) plus
    ``success`` — Moebooru's ``respond_to_success(api: batch_api_data)``.
    """
    user = request.user
    entries = _parse_batch_entries(request)
    response_ids: set[int] = set()

    for post_id, data in entries.items():
        post = Post.objects.filter(id=post_id).first()
        if post is None:
            continue
        response_ids.add(post.id)
        if not data:
            # id-only entry: included so the response carries the post
            # (Moebooru: "just included in the list to receive changes
            # to a post without changing it")
            continue
        old_parent_id = post.parent_id
        history_snapshot = snapshot_post_history(post)
        _apply_post_update_fields(post, user, data)
        # Moebooru: reload — not all changes are reflected in the in-memory
        # object after the metatag pass.
        post.refresh_from_db()
        if post.parent_id != old_parent_id:
            if post.parent_id:
                response_ids.add(post.parent_id)
            if old_parent_id:
                response_ids.add(old_parent_id)
        log_post_history(post, user, history_snapshot)

    posts_qs = Post.objects.filter(id__in=response_ids).order_by("id")

    if request.path.endswith(".json") or "application/json" in (
        request.headers.get("Accept") or ""
    ):
        from api import serializers
        from api.views import _request_origin

        payload = json.loads(
            serializers.posts_payload(
                posts_qs, api_version=2, viewer=user, origin=_request_origin(request)
            )
        )
        payload["success"] = True
        payload["message"] = "Posts updated"
        return JsonResponse(payload)

    url = _safe_redirect_url(
        request, request.POST.get("url") or request.GET.get("url") or "", "/"
    )
    sep = "&" if "?" in url else "?"
    return redirect(f"{url}{sep}notice=Posts updated")


@auth.login_required
@require_POST
def comment_create(request):
    """Moebooru comment#create — requires login (``member_only``); members
    at or below level 20 get an hourly quota (421), and posts past
    ``COMMENT_THRESHOLD`` comments stop bumping ``last_commented_at``.

    Redirects to the post (``#c<id>``) by default, or back to the comment
    index when the request came from the index's inline reply form
    (``comment[return_to]=index``), as in Moebooru.
    """
    post_id = _safe_pos_int(request.POST.get("comment[post_id]")) or 0
    post = Post.objects.filter(
        id=post_id, status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING)
    ).first()
    if post is None:
        raise Http404("post not found")

    profile = auth.get_profile(request.user)
    if profile.level <= LEVEL_MEMBER:
        recent = Comment.objects.filter(
            author=request.user,
            deleted=False,
            created_at__gte=timezone.now() - timedelta(hours=1),
        ).count()
        if recent >= MEMBER_COMMENT_LIMIT:
            return HttpResponse("Hourly limit exceeded", status=421)

    body = (request.POST.get("comment[body]") or "").strip()[:5000]
    if not body:
        return redirect(f"/post/{post.id}/#comments")

    comment = Comment.objects.create(post=post, author=request.user, body=body)
    do_not_bump = (
        request.POST.get("comment[do_not_bump_post]") in ("1", "on", "true")
        or (request.POST.get("commit") or "").strip().lower() == "post without bumping"
    )
    if not do_not_bump and Comment.objects.filter(post=post, deleted=False).count() <= COMMENT_THRESHOLD:
        post.last_commented_at = timezone.now()
        post.save(update_fields=["last_commented_at"])
    if request.POST.get("comment[return_to]") == "index":
        # replied from the comment index's inline form — stay there
        # (Moebooru comment#create redirects to the index)
        return redirect("/comment/")
    return redirect(f"/post/{post.id}/#c{comment.id}")


# ---------------------------------------------------------------------------
# Moebooru HTML route redirects (URL parsers, gallery-dl, "Open in browser")
# ---------------------------------------------------------------------------

def moebooru_post_index_redirect(request):
    qs = request.META.get("QUERY_STRING", "")
    return HttpResponseRedirect(f"/?{qs}" if qs else "/")


def moebooru_post_show_redirect(request, post_id: int, slug: str = ""):
    return redirect(f"/post/{post_id}/", permanent=True)


def moebooru_pool_show_redirect(request, pool_id: int):
    return redirect(f"/pool/{pool_id}/", permanent=True)


def moebooru_user_show_redirect(request, user_id: int | None = None):
    uid = user_id
    if uid is None:
        raw_name = (request.GET.get("name") or "").strip()
        if raw_name:
            u = auth.find_user_by_name(raw_name)
            if u is None:
                raise Http404("user not found")
            return redirect(f"/user/{quote(u.username)}/", permanent=True)
        uid = _safe_pos_int(request.GET.get("id"))
    u = User.objects.filter(id=uid).only("username").first() if uid else None
    if u is None:
        raise Http404("user not found")
    return redirect(f"/user/{quote(u.username)}/", permanent=True)


# ---------------------------------------------------------------------------
# Post activate (unhold), revert_tags, and PicLens MediaRSS feed
# ---------------------------------------------------------------------------


@auth.login_required
@require_POST
def post_activate(request):
    """Moebooru ``post#activate`` (HTML & JSON): unhold one or more posts.

    Accepts ``post_ids[]``, ``post_ids`` (comma-separated or repeated), or
    ``id``. Moderators can activate any held post; regular users can activate
    only their own held posts.
    """
    raw_ids: list[str] = []
    for key in ("post_ids[]", "post_ids", "id"):
        vals = request.POST.getlist(key) or request.GET.getlist(key)
        raw_ids.extend(vals)
    ids: list[int] = []
    for item in raw_ids:
        for part in str(item).split(","):
            pid = _safe_pos_int(part)
            if pid is not None:
                ids.append(pid)
    if not ids:
        if _wants_json(request):
            return JsonResponse({"success": True, "count": 0})
        return HttpResponse(status=204)

    changed = batch_activate_posts(request.user, ids)
    if _wants_json(request):
        return JsonResponse({"success": True, "count": changed})
    if len(ids) == 1:
        suffix = "?notice=Post activated" if changed > 0 else ""
        return redirect(f"/post/{ids[0]}/{suffix}")
    suffix = "?notice=Posts activated" if changed > 0 else ""
    return redirect(f"/post/moderate/{suffix}")


@auth.login_required
@require_POST
def post_revert_tags(request, post_id: int | None = None):
    """Moebooru ``post#revert_tags`` (HTML & JSON): revert a post's tags to
    the snapshot recorded in ``PostHistory(id=history_id)``."""
    pid = (
        post_id
        if post_id is not None
        else _safe_pos_int(request.POST.get("id") or request.GET.get("id"))
    )
    history_id = _safe_pos_int(
        request.POST.get("history_id") or request.GET.get("history_id")
    )
    post = Post.objects.filter(id=pid).first() if pid else None
    if post is None:
        if _wants_json(request):
            return JsonResponse({"success": False, "reason": "Post not found"}, status=404)
        raise Http404("post not found")
    profile = request.user.profile
    if post.status == Post.STATUS_DELETED and not profile.is_mod_or_higher():
        if _wants_json(request):
            return JsonResponse({"success": False, "reason": "Post Locked"}, status=422)
        return HttpResponse("Post Locked", status=422)
    if history_id is None:
        if _wants_json(request):
            return JsonResponse({"success": False, "reason": "history_id required"}, status=400)
        return HttpResponse("history_id required", status=400)

    reverted = revert_post_tags(post, history_id, request.user)
    if reverted is None:
        if _wants_json(request):
            return JsonResponse({"success": False, "reason": "History entry not found"}, status=404)
        raise Http404("history entry not found")
    if _wants_json(request):
        return JsonResponse({"success": True, "post_id": post.id, "tags": reverted.cached_tags})
    return redirect(f"/post/{post.id}/?notice=Tags reverted")


def post_piclens(request):
    """Moebooru ``post#piclens``: MediaRSS 2.0 feed (16 posts per page)."""
    tags_query = (request.GET.get("tags") or "").strip()
    page = _page_param(request)
    try:
        sq = SearchQuery.parse(tags_query)
    except SearchError:
        sq = SearchQuery()
    # Never expose deleted posts or their media URLs in the public MediaRSS feed.
    qs = Post.objects.exclude(status=Post.STATUS_DELETED)
    if not sq.id_specified:
        if not sq.shown_specified:
            qs = qs.filter(is_shown_in_index=True)
        if not sq.holds_specified:
            qs = qs.filter(is_held=False)
    qs = sq.apply(qs)
    items, has_more = page_items(qs, PICLENS_PER_PAGE, page=page)
    xml_body = post_piclens_feed(
        items,
        request=request,
        tags_query=tags_query,
        page=page,
        has_next=has_more,
        app_name=APP_NAME,
    )
    resp = HttpResponse(xml_body, content_type="application/rss+xml; charset=utf-8")
    resp["Cache-Control"] = "public, max-age=300"
    return resp
