"""
Moebooru-compatible JSON endpoints.

    GET /post/index.json  (alias: /post.json)
    GET /tag/index.json   (alias: /tag.json)
    GET /tag/autocomplete.json  (fuzzy tag autocomplete)
    GET /tag/summary.json (Moebooru-parity tag blob for client-side completion)
    GET /tag_subscription/index.json  (alias: /tag_subscription.json)
    GET /help/api

Responses are ``orjson`` bytes — no ``dumps``/``json`` module overhead, no
model instantiation (``.values()`` only).
"""
from __future__ import annotations

from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import render

from booru_core.models import Post, Tag
from booru_core.pagination import MAX_PAGE_SIZE, apply_pagination
from booru_core.search import (
    MAX_PAGE_NUMBER,
    SearchError,
    SearchQuery,
    parse_page_param,
)

from . import serializers

DEFAULT_LIMIT = 16
# /tag/index.json bulk-sync cap (limit=0 maps here)
TAG_SYNC_LIMIT = 1000

#: PostgreSQL BIGINT ceiling — unbounded page/keyset params used to reach
#: the backend as out-of-range integers (DataError 500) and, when in range,
#: as arbitrary-deep OFFSET scans.
_BIGINT_MAX = (1 << 63) - 1


def _json(payload: bytes, status: int = 200) -> HttpResponse:
    return HttpResponse(payload, content_type="application/json", status=status)


def _xml(payload: bytes, status: int = 200) -> HttpResponse:
    return HttpResponse(payload, content_type="application/xml; charset=utf-8", status=status)


def _request_origin(request) -> str:
    """Compute ``scheme://host`` once per request for absolute media URLs."""
    return f"{request.scheme}://{request.get_host()}"


def _api_error(reason: str, status: int) -> HttpResponse:
    """Moebooru ``respond_to_error`` JSON: ``{"success": false, "reason"}``."""
    import orjson

    return _json(orjson.dumps({"success": False, "reason": reason}), status=status)


def _get_limit(request, default: int = DEFAULT_LIMIT) -> int:
    try:
        limit = int(request.GET.get("limit", default))
    except (TypeError, ValueError):
        limit = default
    return max(1, min(limit, MAX_PAGE_SIZE))


def _get_page(request) -> int:
    # Capped: an unbounded page param is an arbitrary-deep OFFSET scan (and
    # >2^63-1 overflowed to a backend DataError 500).
    try:
        return min(max(1, int(request.GET.get("page", 1))), MAX_PAGE_NUMBER)
    except (TypeError, ValueError):
        return 1


def _before_id(request) -> int | None:
    raw = request.GET.get("before_id")
    if raw is None:
        return None
    raw = str(raw).strip()
    if raw[:1] in ("b", "B"):
        raw = raw[1:]
    if not (raw and raw.isascii() and raw.isdigit()):
        return None
    stripped = raw.lstrip("0") or "0"
    if len(stripped) > 19:
        return _BIGINT_MAX
    return min(int(stripped), _BIGINT_MAX)


def _post_index_queryset(request):
    """Parse search/paging params shared by ``/post.json`` and ``/post.xml``."""
    sq = SearchQuery.parse(request.GET.get("tags", ""))
    # the `limit:` metatag (≤1000) wins over the ?limit= param
    limit = sq.limit_value if sq.limit_value is not None else _get_limit(request)
    before_id, page = parse_page_param(request.GET.get("page"))
    if before_id is None:
        before_id = _before_id(request)
    qs = Post.objects.all()
    if not (sq.id_specified or sq.include_deleted):
        qs = qs.exclude(status=Post.STATUS_DELETED)
    qs = sq.apply(qs)
    keyset_ok = sq.ordering == ["-id"]
    cap = 1000 if sq.limit_value is not None else MAX_PAGE_SIZE
    paged_qs = apply_pagination(
        qs, limit, page=page, before_id=before_id, keyset_ok=keyset_ok, cap=cap
    )
    offset = 0 if before_id is not None else (page - 1) * min(limit, cap)
    return qs, paged_qs, offset


def post_index_json(request) -> HttpResponse:
    """GET /post/index.json — moebouru post listing (scrapers).

    Supports ``api_version=2`` (spec §1.2.5: wrapper object with
    ``posts``/``tags``/``votes``/``pools``/``pool_posts``; ``include_tags``,
    ``include_votes`` and ``include_pools`` set to ``0`` omit their keys).
    """
    try:
        api_version = int(request.GET.get("api_version", 1) or 1)
        if api_version not in (1, 2):
            raise ValueError(f"unsupported api_version: {api_version}")
        _base_qs, qs, _offset = _post_index_queryset(request)
    except (SearchError, ValueError) as exc:
        return _api_error(f"Invalid query: {exc}", 400)

    return _json(serializers.posts_payload(
        qs,
        api_version=api_version,
        include_tags=request.GET.get("include_tags", "1") != "0",
        include_votes=request.GET.get("include_votes", "1") != "0",
        include_pools=request.GET.get("include_pools", "1") != "0",
        viewer=getattr(request, "user", None),
        origin=_request_origin(request),
    ))


def post_index_xml(request) -> HttpResponse:
    """GET /post.xml / /post/index.xml — Moebooru XML post listing.

    Uses ``bounded_count`` (cap 10,000) for the ``<posts count="...">``
    attribute so scrapers cannot trigger unbounded full-table counts.
    """
    from booru_core.pagination import bounded_count

    try:
        base_qs, paged_qs, offset = _post_index_queryset(request)
    except (SearchError, ValueError) as exc:
        resp = HttpResponse(
            f"Invalid query: {exc}",
            content_type="text/plain; charset=utf-8",
            status=400,
        )
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    total = bounded_count(base_qs, cap=10000)
    return _xml(serializers.posts_xml_payload(
        paged_qs,
        origin=_request_origin(request),
        count=total,
        offset=offset,
        viewer=getattr(request, "user", None),
    ))


def post_similar_json(request) -> HttpResponse:
    """GET/POST /post/similar.json — image-similarity search (Moebooru
    ``post#similar`` JSON).

    Sources (Moebooru parity, same params): ``id=`` a post, ``url=`` a
    remote image, ``file=`` an upload (POST), ``search_id=`` a saved
    search. Every post in the payload carries ``similarity`` (percent,
    or ``"Original"`` on the source); the wrapper also has ``source``
    (the source post, or an ExternalPost-shaped dict for file/url
    searches) and ``search_id`` (null for id searches).
    """
    import math

    from django.conf import settings

    from booru_core.similar import DEFAULT_THRESHOLD
    from booru_media import similar_search
    from booru_media.similar_search import SIMILAR_MAX_IMAGE_SIZE

    data = request.POST if request.method == "POST" else request.GET
    id_raw = (data.get("id") or "").strip()
    url_raw = (data.get("url") or "").strip()
    search_id_raw = (data.get("search_id") or "").strip()
    threshold_raw = (data.get("threshold") or "").strip()
    upload_data = None
    if request.method == "POST" and request.FILES.get("file") is not None:
        # cap before buffering: a similarity query is hashed, not
        # ingested, so the tighter similarity limit bounds the per-request
        # RAM peak (chunks + joined copy) under concurrent searches
        declared = getattr(request.FILES["file"], "size", None)
        if declared is not None and declared > SIMILAR_MAX_IMAGE_SIZE:
            return _api_error("file exceeds the 50 MiB limit", 400)
        parts = []
        total = 0
        for chunk in request.FILES["file"].chunks():
            total += len(chunk)
            if total > SIMILAR_MAX_IMAGE_SIZE:
                return _api_error("file exceeds the 50 MiB limit", 400)
            parts.append(chunk)
        upload_data = b"".join(parts)

    threshold = DEFAULT_THRESHOLD
    if threshold_raw:
        try:
            candidate = float(threshold_raw)
            # float("nan")/float("inf") would slip through min/max
            # (max(nan, 0) is nan) and reach the similarity SQL
            if math.isfinite(candidate):
                threshold = min(max(candidate, 0.0), 1.0)
        except ValueError:
            pass

    try:
        res = similar_search.run_similar_search(
            id_raw=id_raw,
            url_raw=url_raw,
            search_id_raw=search_id_raw,
            upload_data=upload_data,
            threshold=threshold,
            media_root=settings.MEDIA_ROOT,
        )
    except similar_search.UnknownPostError:
        return _api_error("Post not found", 404)
    if res["status"] == "no_search":
        return _api_error("no search supplied", 503)
    if res["status"] in ("error", "deleted"):
        return _api_error(res["error"], 503)

    ranked = res["ranked"]
    source_post = res["source_post"]
    ids = [pid for pid, _ in ranked]
    if source_post is not None:
        ids.append(source_post.id)
    rows_by_id = {
        r["id"]: r
        for r in serializers.post_rows(Post.objects.filter(id__in=ids))
    }
    origin = _request_origin(request)
    if source_post is not None:
        source = serializers.post_dict(rows_by_id[source_post.id], origin=origin)
        source["similarity"] = "Original"
    else:
        # Moebooru's ExternalPost for file/url/saved-search sources
        # (nils serialized, as in Ruby's to_json)
        src_thumb = serializers._abs(origin, res["source_thumb"]) if res["source_thumb"] else ""
        src_url = serializers._abs(origin, res["source_url"]) if res["source_url"] else ""
        source = {
            "md5": None,
            "url": src_url,
            "preview_url": src_thumb,
            "sample_url": None,
            "service": "",
            "width": res["source_width"],
            "height": res["source_height"],
            "tags": None,
            "rating": None,
            "id": "source",
            "similarity": "Original",
        }
    return _json(serializers.post_similar_payload(
        rows_by_id,
        ranked,
        source,
        res["search_id"] or None,
        viewer=getattr(request, "user", None),
        origin=origin,
    ))


def _tag_index_queryset(request):
    name = (request.GET.get("name") or "").strip()
    order = (request.GET.get("order") or "date").strip().lower()

    # Tag limits: default 16, 0 → 1000 (exhaustive sync), max 1000.
    limit_raw = request.GET.get("limit")
    if limit_raw is None:
        limit = DEFAULT_LIMIT
    else:
        try:
            limit = int(limit_raw)
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT
        if limit == 0:
            limit = TAG_SYNC_LIMIT
        else:
            limit = max(1, min(limit, TAG_SYNC_LIMIT))

    after_id_raw = (request.GET.get("after_id") or "").strip()
    after_id = None
    if after_id_raw.isascii() and after_id_raw.isdigit():
        stripped = after_id_raw.lstrip("0") or "0"
        after_id = _BIGINT_MAX if len(stripped) > 19 else min(int(stripped), _BIGINT_MAX)

    qs = Tag.objects.all()
    if after_id is not None:
        qs = qs.filter(id__gt=after_id)
    if name:
        esc = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        qs = qs.filter(name__ilike=f"%{esc}%")

    if after_id is not None:
        qs = qs.order_by("id")
    elif order == "count":
        qs = qs.order_by("-post_count", "name")
    elif order == "name":
        qs = qs.order_by("name")
    else:  # date (default)
        qs = qs.order_by("-created_at", "name")

    if after_id is not None:
        return qs[:limit]
    page = _get_page(request)
    offset = (page - 1) * limit
    return qs[offset:offset + limit]


def tag_index_json(request) -> HttpResponse:
    """GET /tag/index.json — moebooru tag listing."""
    return _json(serializers.tags_payload(_tag_index_queryset(request)))


def tag_index_xml(request) -> HttpResponse:
    """GET /tag.xml / /tag/index.xml — moebooru XML tag listing."""
    return _xml(serializers.tags_xml_payload(_tag_index_queryset(request)))


# /tag/autocomplete.json limits: the upload-page widget asks for 12.
TAG_AUTOCOMPLETE_DEFAULT_LIMIT = 12
TAG_AUTOCOMPLETE_MAX_LIMIT = 25
TAG_AUTOCOMPLETE_MIN_LEN = 2


def tag_autocomplete_json(request) -> HttpResponse:
    """GET /tag/autocomplete.json — fuzzy tag autocomplete for tag inputs.

    Query params:
      ``q`` (aliases ``query`` / ``name``) — the fragment being typed
      ``limit`` — max results (default 12, capped at 25)

    Matching is three-tier, every tier index-backed (no seq scan):

    1. prefix    ``name LIKE 'q%'``    (btree — tag names are stored
                                        normalised lowercase, so a plain
                                        ``startswith``/``LIKE`` is exact
                                        and indexable)
    2. substring ``name ILIKE '%q%'``  (pg_trgm GIN ``tag_name_trgm_gin``)
    3. fuzzy     ``name % q``          (pg_trgm GIN, similarity ≥ 0.3)

    Tiers are concatenated in that order (prefix wins), de-duplicated by
    name and capped at ``limit``; a tier that the earlier tiers already
    filled is skipped entirely (its queries used to run anyway).
    Fragment shorter than 2 chars → empty.
    """
    q = (
        request.GET.get("q")
        or request.GET.get("query")
        or request.GET.get("name")
        or ""
    ).strip().lower()

    limit_raw = request.GET.get("limit")
    if limit_raw is None:
        limit = TAG_AUTOCOMPLETE_DEFAULT_LIMIT
    else:
        try:
            limit = int(limit_raw)
        except (TypeError, ValueError):
            limit = TAG_AUTOCOMPLETE_DEFAULT_LIMIT
        limit = max(1, min(limit, TAG_AUTOCOMPLETE_MAX_LIMIT))

    results: list[dict] = []
    seen: set[str] = set()

    def _add(tag_id: int, name: str, tag_type: int, post_count: int,
             match: str) -> None:
        if name in seen or len(results) >= limit:
            return
        seen.add(name)
        results.append({
            "id": tag_id,
            "name": name,
            "count": post_count,       # moebooru field name
            "type": tag_type,
            "match": match,
        })

    if len(q) >= TAG_AUTOCOMPLETE_MIN_LEN:
        # Tier 1 — exact prefix (cheapest, strongest signal).
        for r in Tag.objects.filter(name__startswith=q).order_by(
                "-post_count", "name")[:limit].values(
                "id", "name", "tag_type", "post_count"):
            _add(r["id"], r["name"], r["tag_type"], r["post_count"], "prefix")

        # Tier 2 — substring (name__ilike activates pg_trgm GIN tag_name_trgm_gin;
        # Django's name__icontains emits UPPER(name) LIKE which bypasses the GIN!).
        if len(results) < limit:
            q_esc2 = (
                q.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            for r in Tag.objects.filter(name__ilike=f"%{q_esc2}%").exclude(
                    name__startswith=q).order_by("-post_count", "name")[:limit] \
                    .values("id", "name", "tag_type", "post_count"):
                _add(r["id"], r["name"], r["tag_type"], r["post_count"],
                     "substring")

        # Tier 3 — fuzzy: the pg_trgm `%` operator (GIN-indexed, uses the
        # extension's similarity_threshold GUC, default 0.3). Raw SQL
        # because Django has no lookup for the trigram operator, and the
        # similarity() ranking needs the function anyway. The NOT-ILIKE
        # clauses must exclude what tiers 1+2 already matched (prefix and
        # SUBSTRING), and %/_ in the fragment are escaped for LIKE.
        if len(results) < limit:
            from django.db import connection

            q_esc = (
                q.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            with connection.cursor() as cur:
                cur.execute(
                    "SELECT id, name, tag_type, post_count FROM tag "
                    "WHERE name %% %s "
                    "AND name NOT ILIKE %s "
                    "AND name NOT ILIKE %s "
                    "ORDER BY similarity(name, %s) DESC, name ASC LIMIT %s",
                    [q, q_esc + "%", "%" + q_esc + "%", q, limit],
                )
                rows = cur.fetchall()
            for tag_id, name, tag_type, post_count in rows:
                _add(tag_id, name, tag_type, post_count, "fuzzy")

    return _json(serializers.orjson.dumps({"tags": results}))


# Single-entry summary cache: (version, payload). The blob only changes
# when TagDataVersion advances, so one full Tags+TagAliases recompute per
# worker per version suffices (previously every version-mismatched
# request from any client re-scanned the whole tag table in Python).
# The entry is only replaced when the version moves *forward*: a slow
# request finishing for an older version used to `clear()` the dict and
# evict the newer entry, forcing redundant recomputes.
import threading

_summary_cache_lock = threading.Lock()
_summary_cache: tuple[int, bytes] | None = None


def tag_summary_json(request) -> HttpResponse:
    """GET /tag/summary.json — Moebooru-parity tag summary (Tag#summary)
    with ETag/304 support, Redis shared cache, and singleflight lock."""
    global _summary_cache

    from django.core.cache import cache

    from booru_core.models import TagAlias, TagDataVersion

    version = TagDataVersion.current_version()
    etag = f'"tag-summary-{version}"'
    if request.GET.get("version") == str(version):
        return _json(
            serializers.orjson.dumps({"version": version, "unchanged": True})
        )
    if request.headers.get("If-None-Match") == etag:
        resp = HttpResponse(status=304)
        resp["ETag"] = etag
        return resp

    def _resp(body: bytes) -> HttpResponse:
        r = _json(body)
        r["ETag"] = etag
        r["Cache-Control"] = "public, max-age=60"
        return r

    cached = _summary_cache
    if cached is not None and cached[0] == version:
        return _resp(cached[1])

    redis_key = f"youjo:tag_summary:{version}"
    redis_blob = cache.get(redis_key)
    if redis_blob is not None:
        if _summary_cache is None or version > _summary_cache[0]:
            _summary_cache = (version, redis_blob)
        return _resp(redis_blob)

    with _summary_cache_lock:
        cached = _summary_cache
        if cached is not None and cached[0] == version:
            return _resp(cached[1])

        tags = (
            Tag.objects.filter(post_count__gt=0)
            .order_by("id")
            .values_list("tag_type", "name")
        )
        aliases_by_dest: dict[str, list[str]] = {}
        for dest, alias in TagAlias.objects.filter(
                is_pending=False).order_by("dest", "name").values_list(
                "dest", "name"):
            aliases_by_dest.setdefault(dest, []).append(alias)

        parts: list[str] = []
        for tag_type, name in tags:
            entry = f"{tag_type}`{name}`"
            for alias in aliases_by_dest.get(name, ()):
                entry += f"{alias}`"
            parts.append(entry)
        data = " ".join(parts) + " "

        payload = serializers.orjson.dumps({"version": version, "data": data})
        cache.set(redis_key, payload, 3600)
        if _summary_cache is None or version > _summary_cache[0]:
            _summary_cache = (version, payload)
        return _resp(payload)


def help_api(request) -> HttpResponse:
    """GET /help/api — API documentation (yande.re/help/api style)."""
    return render(request, "booru_ui/help_api.html")


def tag_subscription_index_json(request) -> HttpResponse:
    """GET /tag_subscription/index.json — Moebooru parity endpoint.

    Returns the viewer's visible tag subscriptions as a flat JSON list so
    clients can render profiles / the subscribe UI without per-user round
    trips.

    Visibility (Moebooru TagSubscription ``visible`` scope parity):
    * anonymous  → only ``is_visible_on_profile`` rows;
    * member     → own rows (hidden included) + other users' public rows;
    * janitor+   → every row (mod tooling).

    Paginated (``page``/``limit``, limit ≤ 100): the unpaginated version
    dumped every public subscription on the board in one response.
    """
    from django.db.models import Q

    from booru_core.models import TagSubscription

    user = getattr(request, "user", None)
    profile = None
    if user is not None and user.is_authenticated:
        try:
            profile = user.profile
        except Exception:
            profile = None
    is_mod = bool(
        profile is not None
        and profile.is_janitor_or_higher()
        and profile.active_ban is None
    )
    qs = TagSubscription.objects.all().select_related("user")
    if is_mod:
        pass
    elif user is None or not user.is_authenticated:
        qs = qs.filter(is_visible_on_profile=True)
    else:
        qs = qs.filter(Q(user_id=user.id) | Q(is_visible_on_profile=True))
    qs = qs.order_by("id")
    try:
        limit = int(request.GET.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, 100))
    page = _get_page(request)
    return _json(serializers.tag_subscriptions_payload(qs[(page - 1) * limit:page * limit]))


# ---------------------------------------------------------------------------
# Popular posts JSON / XML (Moebooru post/popular_*.{json,xml})
# ---------------------------------------------------------------------------

def _popular_posts_qs(start, end):
    return (
        Post.objects.filter(
            status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING, Post.STATUS_FLAGGED),
            is_held=False,
            created_at__gte=start,
            created_at__lt=end,
        )
        .order_by("-score", "-id")[:40]
    )


def _render_popular(request, start, end, *, fmt: str = "json", cache_tag: str = "") -> HttpResponse:
    from django.core.cache import cache

    origin = _request_origin(request)
    viewer = getattr(request, "user", None)
    is_anon = viewer is None or not getattr(viewer, "is_authenticated", False)
    try:
        api_version = int(request.GET.get("api_version", 1) or 1)
        if api_version not in (1, 2):
            raise ValueError(f"unsupported api_version: {api_version}")
    except ValueError as exc:
        return _api_error(str(exc), 400)

    cache_key = None
    if is_anon and cache_tag and api_version == 1:
        cache_key = f"youjo:api_pop:{fmt}:{origin}:{cache_tag}"
        cached = cache.get(cache_key)
        if cached is not None:
            return _xml(cached) if fmt == "xml" else _json(cached)

    qs = _popular_posts_qs(start, end)
    if fmt == "xml":
        rows_count = qs.count()
        body = serializers.posts_xml_payload(
            qs, origin=origin, count=rows_count, offset=0, viewer=viewer
        )
        if cache_key:
            cache.set(cache_key, body, 60)
        return _xml(body)

    body = serializers.posts_payload(
        qs,
        api_version=api_version,
        include_tags=request.GET.get("include_tags", "1") != "0",
        include_votes=request.GET.get("include_votes", "1") != "0",
        include_pools=request.GET.get("include_pools", "1") != "0",
        viewer=viewer,
        origin=origin,
    )
    if cache_key:
        cache.set(cache_key, body, 60)
    return _json(body)


def post_popular_recent_api(request, fmt: str = "json") -> HttpResponse:
    from datetime import timedelta
    from django.utils import timezone
    from booru_ui.views import POPULAR_PERIODS

    period = (request.GET.get("period") or "").strip()
    if period not in POPULAR_PERIODS:
        period = "1d"
    delta, _name = POPULAR_PERIODS[period]
    end = timezone.now()
    return _render_popular(
        request, end - delta, end, fmt=fmt, cache_tag=f"recent:{period}"
    )


def post_popular_by_day_api(request, fmt: str = "json") -> HttpResponse:
    from datetime import datetime, time, timedelta, timezone as dt_timezone
    from booru_ui.views import _query_date

    day = _query_date(request)
    if day is None:
        return _api_error("Invalid date", 400)
    start = datetime.combine(day, time.min, tzinfo=dt_timezone.utc)
    return _render_popular(
        request, start, start + timedelta(days=1), fmt=fmt, cache_tag=f"day:{day.isoformat()}"
    )


def post_popular_by_week_api(request, fmt: str = "json") -> HttpResponse:
    from datetime import datetime, time, timedelta, timezone as dt_timezone
    from booru_ui.views import _query_date

    anchor = _query_date(request)
    if anchor is None:
        return _api_error("Invalid date", 400)
    days_since_sunday = (anchor.weekday() + 1) % 7
    week_start = anchor - timedelta(days=days_since_sunday)
    start = datetime.combine(week_start, time.min, tzinfo=dt_timezone.utc)
    return _render_popular(
        request, start, start + timedelta(days=7), fmt=fmt, cache_tag=f"week:{week_start.isoformat()}"
    )


def post_popular_by_month_api(request, fmt: str = "json") -> HttpResponse:
    from datetime import date, datetime, time, timezone as dt_timezone
    from booru_ui.views import _query_date

    anchor = _query_date(request)
    if anchor is None:
        return _api_error("Invalid date", 400)
    first = date(anchor.year, anchor.month, 1)
    next_month = date(anchor.year + 1, 1, 1) if anchor.month == 12 else date(anchor.year, anchor.month + 1, 1)
    start = datetime.combine(first, time.min, tzinfo=dt_timezone.utc)
    end = datetime.combine(next_month, time.min, tzinfo=dt_timezone.utc)
    return _render_popular(
        request, start, end, fmt=fmt, cache_tag=f"month:{first.isoformat()}"
    )


# ---------------------------------------------------------------------------
# Pools JSON / XML (Moebooru pool.{json,xml} & pool/show.{json,xml})
# ---------------------------------------------------------------------------

def pool_index_api(request, fmt: str = "json") -> HttpResponse:
    from booru_core.models import Pool
    from booru_core.search import natural_sort_key

    query = (request.GET.get("query") or "").strip()
    order = (request.GET.get("order") or "").strip().lower()
    qs = Pool.objects.filter(is_active=True)
    if query:
        esc = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        qs = qs.filter(name__ilike=f"%{esc}%")
    if not order:
        order = "name" if query else "date"
    if order == "name":
        qs = qs.order_by(natural_sort_key("pools", "name"))
    elif order == "updated":
        qs = qs.order_by("-updated_at", "-id")
    elif order == "id":
        qs = qs.order_by("-id")
    else:
        qs = qs.order_by("-created_at", "-id")
    limit = _get_limit(request, default=20)
    page = _get_page(request)
    sliced = qs[(page - 1) * limit:page * limit]
    if fmt == "xml":
        return _xml(serializers.pools_xml_payload(sliced))
    return _json(serializers.pools_payload(sliced))


def pool_show_api(request, pool_id: int | None = None, fmt: str = "json") -> HttpResponse:
    from booru_core.models import Pool
    from booru_core.search import pool_sequence_order

    pid = _parse_pos_int(pool_id if pool_id is not None else request.GET.get("id"))
    if pid is None:
        return _api_error("Pool not found", 404)
    pool = Pool.objects.filter(id=pid, is_active=True).first()
    if pool is None:
        return _api_error("Pool not found", 404)

    limit = _get_limit(request, default=100)
    page = _get_page(request)
    posts_qs = (
        Post.objects.exclude(status=Post.STATUS_DELETED)
        .filter(is_held=False, pool_posts__pool_id=pool.id, pool_posts__active=True)
        .order_by(*pool_sequence_order())
    )[(page - 1) * limit:page * limit]
    origin = _request_origin(request)
    viewer = getattr(request, "user", None)
    if fmt == "xml":
        return _xml(serializers.pool_show_xml_payload(pool, posts_qs, origin=origin, viewer=viewer))
    return _json(serializers.pool_show_payload(pool, posts_qs, origin=origin, viewer=viewer))


# ---------------------------------------------------------------------------
# Notes, Comments, Users, Favorites & Artists XML
# ---------------------------------------------------------------------------

def note_index_api(request, fmt: str = "json") -> HttpResponse:
    from booru_core.models import Note

    qs = Note.objects.filter(is_active=True, post__is_held=False).exclude(
        post__status=Post.STATUS_DELETED
    )
    post_id_raw = (request.GET.get("post_id") or "").strip()
    if post_id_raw:
        pid = _parse_pos_int(post_id_raw)
        if pid is None:
            return _api_error("Invalid post_id", 400)
        qs = qs.filter(post_id=pid)
    qs = qs.order_by("-updated_at", "-id")
    limit = _get_limit(request, default=100)
    page = _get_page(request)
    sliced = qs[(page - 1) * limit:page * limit]
    if fmt == "xml":
        return _xml(serializers.notes_xml_payload(sliced))
    return _json(serializers.notes_payload(sliced))


def comment_index_api(request, fmt: str = "json") -> HttpResponse:
    from booru_core.models import Comment

    qs = Comment.objects.filter(deleted=False, post__is_held=False).exclude(
        post__status=Post.STATUS_DELETED
    )
    post_id_raw = (request.GET.get("post_id") or "").strip()
    if post_id_raw:
        pid = _parse_pos_int(post_id_raw)
        if pid is None:
            return _api_error("Invalid post_id", 400)
        qs = qs.filter(post_id=pid)
    qs = qs.order_by("-id")
    limit = _get_limit(request, default=25)
    page = _get_page(request)
    sliced = qs[(page - 1) * limit:page * limit]
    if fmt == "xml":
        return _xml(serializers.comments_xml_payload(sliced))
    return _json(serializers.comments_payload(sliced))


def comment_show_api(request, comment_id: int | None = None) -> HttpResponse:
    from booru_core.models import Comment

    cid = _parse_pos_int(comment_id if comment_id is not None else request.GET.get("id"))
    if cid is None:
        return _api_error("Comment not found", 404)
    body = serializers.comment_single_payload(
        Comment.objects.filter(id=cid, deleted=False, post__is_held=False).exclude(
            post__status=Post.STATUS_DELETED
        )
    )
    if body is None:
        return _api_error("Comment not found", 404)
    return _json(body)


def user_index_api(request) -> HttpResponse:
    """GET /user.json / /user/index.json — public user lookup (strict
    allowlist: id, name, level only)."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    qs = User.objects.all()
    uid_raw = (request.GET.get("id") or "").strip()
    if uid_raw:
        uid = _parse_pos_int(uid_raw)
        if uid is None:
            return _api_error("Invalid id", 400)
        qs = qs.filter(id=uid)
    name = (request.GET.get("name") or "").strip()
    if name:
        qs = qs.filter(username__iexact=name)
    qs = qs.order_by("id")
    limit = _get_limit(request, default=20)
    page = _get_page(request)
    return _json(serializers.users_payload(qs[(page - 1) * limit:page * limit]))


def favorite_list_users_api(request) -> HttpResponse:
    """GET /favorite/list_users.json?id=<post_id> — Moebooru parity."""
    from booru_core.models import PostVote

    post_id = _parse_pos_int(request.GET.get("id"))
    if post_id is None:
        return _api_error("Post not found", 404)
    if not Post.objects.filter(id=post_id).exists():
        return _api_error("Post not found", 404)
    names = list(
        PostVote.objects.filter(post_id=post_id, score=3)
        .order_by("id")
        .values_list("user__username", flat=True)[:200]
    )
    return _json(serializers.orjson.dumps({"favorited_users": ",".join(names)}))


def artist_index_xml(request) -> HttpResponse:
    from booru_core.artists import artist_url_pattern, normalize_artist_name
    from booru_core.models import Artist

    name = (request.GET.get("name") or "").strip()
    url = (request.GET.get("url") or "").strip()
    qs = Artist.objects.all()
    if url:
        pat = artist_url_pattern(url)
        if pat:
            qs = qs.filter(urls__ilike=f"%{pat}%")
    elif name:
        norm = normalize_artist_name(name)
        if norm:
            qs = qs.filter(name__startswith=norm)
    qs = qs.order_by("name")
    limit = _get_limit(request, default=25)
    page = _get_page(request)
    return _xml(serializers.artists_xml_payload(qs[(page - 1) * limit:page * limit]))


# ---------------------------------------------------------------------------
# Moebooru Write JSON API endpoints (no trailing slash so POST never hits
# APPEND_SLASH 301; protected by Django CSRF for browser sessions and
# token-only CSRF exemption via ApiKeyAuthMiddleware for API clients).
# ---------------------------------------------------------------------------

def _param(request, *keys: str) -> str | None:
    """Return the first present value across POST then GET for any of ``keys``."""
    for k in keys:
        if k in request.POST:
            return request.POST.get(k)
    for k in keys:
        if k in request.GET:
            return request.GET.get(k)
    return None


def _parse_pos_int(raw) -> int | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not (s and s.isascii() and s.isdigit()) or len(s) > 19:
        return None
    val = int(s)
    return val if 0 < val <= _BIGINT_MAX else None


def _parse_bool_flag(raw: str) -> bool:
    return str(raw).strip().lower() in ("1", "true", "on", "yes")


def _single_post_dict(post_id: int, request) -> dict | None:
    row = serializers.post_rows(Post.objects.filter(id=post_id)).first()
    if row is None:
        return None
    d = serializers.post_dict(row, origin=_request_origin(request))
    serializers._attach_flag_detail([d], {row["id"]: row}, getattr(request, "user", None))
    return d


def post_vote_api(request, post_id: int | None = None) -> HttpResponse:
    """POST /post/vote.json & /post/vote/<id>.json — Moebooru post#vote."""
    from booru_core.voting import VoteError, cast_vote, vote_score_for

    user, _profile, err = _require_api_user(request)
    if err is not None:
        return err

    pid = _parse_pos_int(post_id if post_id is not None else _param(request, "id"))
    post = Post.objects.filter(id=pid).first() if pid else None
    if post is None:
        return _api_error("Post not found", 404)

    score_raw = _param(request, "score")
    if score_raw is None or str(score_raw).strip() == "":
        return _json(serializers.orjson.dumps({
            "success": True,
            "vote": vote_score_for(user, post.id),
        }))
    try:
        cast_vote(user, post, score_raw)
    except VoteError:
        return _api_error("Invalid score", 424)
    pdict = _single_post_dict(post.id, request)
    cur_vote = vote_score_for(user, post.id)
    return _json(serializers.orjson.dumps({
        "success": True,
        "posts": [pdict] if pdict is not None else [],
        "votes": {str(post.id): cur_vote},
    }))


def post_update_api(request, post_id: int | None = None) -> HttpResponse:
    """POST /post/update.json & /post/update/<id>.json — partial update."""
    from booru_core.services import (
        apply_post_metatags,
        apply_tag_directives,
        log_post_history,
        parse_tag_string,
        replace_post_tags,
        set_post_parent,
        snapshot_post_history,
    )

    user, profile, err = _require_api_user(request)
    if err is not None:
        return err

    pid = _parse_pos_int(post_id if post_id is not None else _param(request, "id"))
    post = Post.objects.filter(id=pid).first() if pid else None
    if post is None:
        return _api_error("Post not found", 404)
    if post.status == Post.STATUS_DELETED and not profile.is_mod_or_higher():
        return _api_error("Post Locked", 422)

    history_snapshot = snapshot_post_history(post)
    parsed_tags = None
    if "post[tags]" in request.POST:
        parsed_tags = parse_tag_string(request.POST.get("post[tags]", ""))
        old_tags = set(post.tag_list)
        new_tags = set(parsed_tags.tags) or {"tagme"}
        replace_post_tags(post, new_tags - old_tags, old_tags - new_tags)
        apply_tag_directives(post.tag_array, parsed_tags.directives)

    if "post[rating]" in request.POST:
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

    if "post[is_shown_in_index]" in request.POST:
        shown = _parse_bool_flag(request.POST.get("post[is_shown_in_index]", ""))
        if shown != post.is_shown_in_index:
            post.is_shown_in_index = shown
            post.save(update_fields=["is_shown_in_index"])

    if "post[is_held]" in request.POST:
        from django.utils import timezone as _tz

        want_hold = _parse_bool_flag(request.POST.get("post[is_held]", ""))
        is_creator_recent = (
            post.creator_id == user.id
            and post.created_at is not None
            and (_tz.now() - post.created_at).total_seconds() <= 60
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
            key = f"post[{field}]"
            if key in request.POST:
                val = _parse_bool_flag(request.POST.get(key, ""))
                if val != getattr(post, field):
                    setattr(post, field, val)
                    locked_fields.append(field)
        if locked_fields:
            post.save(update_fields=locked_fields)
        if "post[frames_pending_string]" in request.POST:
            from booru_core.frames import sync_post_frames

            sync_post_frames(post, request.POST.get("post[frames_pending_string]", ""))

    if "post[source]" in request.POST:
        source = (request.POST.get("post[source]") or "").strip()[:5000]
        if source != post.source:
            post.source = source
            post.save(update_fields=["source"])

    if "post[parent_id]" in request.POST:
        raw_parent = (request.POST.get("post[parent_id]") or "").strip()
        if raw_parent == "":
            new_parent = None
        else:
            cand = _parse_pos_int(raw_parent)
            new_parent = None
            if cand is not None and cand != post.id:
                new_parent = (
                    Post.objects.filter(
                        id=cand,
                        status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING),
                    )
                    .values_list("id", flat=True)
                    .first()
                )
        if post.parent_id != new_parent:
            set_post_parent(post, new_parent)
            post.save(update_fields=["parent"])

    if parsed_tags is not None and parsed_tags.metas:
        apply_post_metatags(post, user, parsed_tags.metas)
    log_post_history(post, user, history_snapshot)

    pdict = _single_post_dict(post.id, request)
    return _json(serializers.orjson.dumps({
        "success": True,
        "posts": [pdict] if pdict is not None else [],
    }))


def post_create_api(request) -> HttpResponse:
    """POST /post/create.json — Moebooru post#create."""
    from datetime import timedelta
    import os
    import re
    from types import SimpleNamespace
    from django.utils import timezone
    from booru_core.models import MEMBER_POST_LIMIT
    from booru_core.services import (
        apply_post_metatags,
        apply_tag_directives,
        parse_tag_string,
        set_post_parent,
    )
    from booru_media.download import (
        MAX_IMAGE_SIZE,
        PIXIV_SOURCE_RE,
        SourceDownloadError,
        download_to_tempfile,
    )
    from booru_media.ingest import ingest_upload
    from booru_media.processor import UnsupportedImageError
    from booru_media.video import VideoProcessingError
    from booru_ui.middleware import invalidate_mod_pending_cache

    user, profile, err = _require_api_user(request)
    if err is not None:
        return err

    if not profile.is_privileged_or_higher():
        recent = Post.objects.filter(
            creator=user,
            created_at__gte=timezone.now() - timedelta(hours=24),
        ).count()
        limit = profile.post_limit if profile.post_limit is not None else MEMBER_POST_LIMIT
        if recent >= limit:
            return _api_error("Daily upload limit reached.", 421)

    upload_file = request.FILES.get("post[file]") or request.FILES.get("file")
    source = (request.POST.get("post[source]") or request.POST.get("source") or "").strip()[:5000]
    downloaded_path: str | None = None

    if upload_file is None:
        if not re.match(r"^https?://", source, re.IGNORECASE):
            return _api_error("No file uploaded.", 400)
        try:
            downloaded_path = download_to_tempfile(source)
        except SourceDownloadError as exc:
            return _api_error(f"Source couldn't be opened: {exc}", 400)

        class _UrlUploadFile:
            def __init__(self, path: str):
                self._path = path
                self.file = SimpleNamespace(name=path)

            def chunks(self, chunk_size: int = 65536):
                with open(self._path, "rb") as fh:
                    while True:
                        buf = fh.read(chunk_size)
                        if not buf:
                            break
                        yield buf

            def seek(self, pos: int) -> None:
                pass

        upload_file = _UrlUploadFile(downloaded_path)
    elif getattr(upload_file, "size", 0) > MAX_IMAGE_SIZE:
        return _api_error("File exceeds maximum upload size.", 400)

    raw_tags = request.POST.get("post[tags]") or request.POST.get("tags") or ""
    parsed_tags = parse_tag_string(raw_tags)
    rating = (request.POST.get("post[rating]") or request.POST.get("rating") or "q").strip().lower()[:1]
    if rating not in ("s", "q", "e"):
        rating = "q"
    is_held = _parse_bool_flag(
        request.POST.get("post[is_held]") or request.POST.get("is_held") or ""
    )
    status = (
        Post.STATUS_ACTIVE
        if profile.is_privileged_or_higher()
        else Post.STATUS_PENDING
    )
    is_shown = True
    source_from_meta = False
    for meta in parsed_tags.metas:
        if meta.startswith("rating:"):
            r = meta[len("rating:"):][:1]
            if r in ("s", "q", "e"):
                rating = r
        elif meta == "hold":
            is_held = True
        elif meta == "hide":
            is_shown = False
        elif meta.startswith("source:"):
            source = meta[len("source:"):].strip()[:5000]
            source_from_meta = True

    # Moebooru download_source clears non-pixiv source URLs after downloading
    # unless a source: metatag explicitly supplied one.
    if downloaded_path is not None and not source_from_meta:
        source = source if PIXIV_SOURCE_RE.search(source) else ""

    expected_md5 = (request.POST.get("md5") or "").strip().lower()
    want_flag = "+flag" in parsed_tags.metas
    try:
        if expected_md5:
            import hashlib as _hashlib

            h = _hashlib.md5()
            for chunk in upload_file.chunks():
                h.update(chunk)
            try:
                upload_file.seek(0)
            except Exception:
                pass
            if h.hexdigest() != expected_md5:
                return _api_error("MD5 mismatch", 400)

        post, created, _proc = ingest_upload(
            upload_file,
            tags=parsed_tags.tags,
            rating=rating,
            source=source,
            creator=user,
            status=status,
            is_shown_in_index=is_shown,
            is_held=is_held,
        )
    except (UnsupportedImageError, VideoProcessingError) as exc:
        return _api_error(str(exc), 400)
    except Exception:
        return _api_error("Ingestion failed.", 500)
    finally:
        if downloaded_path is not None and os.path.exists(downloaded_path):
            try:
                os.unlink(downloaded_path)
            except OSError:
                pass

    origin = _request_origin(request)
    location = f"{origin}/post/{post.id}/"
    if not created:
        return _json(serializers.orjson.dumps({
            "success": False,
            "reason": "Post already exists",
            "post_id": post.id,
            "location": location,
        }), status=409)

    apply_tag_directives(post.tag_array, parsed_tags.directives)
    parent_id = _parse_pos_int(
        request.POST.get("post[parent_id]") or request.POST.get("parent_id")
    )
    if parent_id is not None and parent_id != post.id:
        if Post.objects.filter(
            id=parent_id, status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING)
        ).exists():
            set_post_parent(post, parent_id)
            post.save(update_fields=["parent"])
    if parsed_tags.metas:
        apply_post_metatags(post, user, parsed_tags.metas)
    if want_flag and post.status != Post.STATUS_FLAGGED:
        from booru_core.models import Flag

        post.status = Post.STATUS_FLAGGED
        post.save(update_fields=["status"])
        Flag.objects.update_or_create(
            post=post,
            defaults={
                "user": user,
                "reason": "Flagged via metatag",
                "created_at": timezone.now(),
                "is_resolved": False,
            },
        )
    if post.status in (Post.STATUS_PENDING, Post.STATUS_FLAGGED):
        invalidate_mod_pending_cache()

    return _json(serializers.orjson.dumps({
        "success": True,
        "post_id": post.id,
        "location": location,
    }))


def post_flag_api(request, post_id: int | None = None) -> HttpResponse:
    """POST /post/flag.json & /post/flag/<id>.json — Moebooru post#flag."""
    from django.utils import timezone
    from booru_core.models import Flag
    from booru_ui.middleware import invalidate_mod_pending_cache

    user, _profile, err = _require_api_user(request)
    if err is not None:
        return err

    pid = _parse_pos_int(post_id if post_id is not None else _param(request, "id"))
    post = Post.objects.filter(
        id=pid, status__in=(Post.STATUS_ACTIVE, Post.STATUS_FLAGGED)
    ).first() if pid else None
    if post is None:
        return _api_error("Post not found", 404)
    reason = (_param(request, "reason") or "").strip()
    if not reason:
        return _api_error("A reason is required.", 400)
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
    return _json(serializers.orjson.dumps({
        "success": True,
        "post_id": post.id,
        "status": post.status,
    }))


def post_destroy_api(request, post_id: int | None = None) -> HttpResponse:
    """POST /post/destroy.json & /post/destroy/<id>.json — Moebooru post#destroy."""
    from django.utils import timezone
    from booru_core.models import Flag
    from booru_ui.middleware import invalidate_mod_pending_cache
    from booru_ui.views import _can_user_delete

    user, _profile, err = _require_api_user(request)
    if err is not None:
        return err

    pid = _parse_pos_int(post_id if post_id is not None else _param(request, "id"))
    post = Post.objects.filter(id=pid).first() if pid else None
    if post is None:
        return _api_error("Post not found", 404)
    if not _can_user_delete(post, user):
        return _api_error("Access denied.", 403)

    reason = (_param(request, "reason") or "").strip()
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
    return _json(serializers.orjson.dumps({
        "success": True,
        "post_id": post.id,
        "status": post.status,
    }))


def comment_create_api(request) -> HttpResponse:
    """POST /comment/create.json — Moebooru comment#create."""
    from datetime import timedelta
    from django.utils import timezone
    from booru_core.models import (
        COMMENT_THRESHOLD,
        LEVEL_MEMBER,
        MEMBER_COMMENT_LIMIT,
        Comment,
    )

    user, profile, err = _require_api_user(request)
    if err is not None:
        return err

    post_id = _parse_pos_int(_param(request, "comment[post_id]", "post_id"))
    post = Post.objects.filter(
        id=post_id, status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING)
    ).first() if post_id else None
    if post is None:
        return _api_error("Post not found", 404)

    if profile.level <= LEVEL_MEMBER:
        recent = Comment.objects.filter(
            author=user,
            deleted=False,
            created_at__gte=timezone.now() - timedelta(hours=1),
        ).count()
        if recent >= MEMBER_COMMENT_LIMIT:
            return _api_error("Hourly limit exceeded", 421)

    body = (_param(request, "comment[body]", "body") or "").strip()[:5000]
    if not body:
        return _api_error("Comment body cannot be blank", 400)

    comment = Comment.objects.create(post=post, author=user, body=body)
    do_not_bump = (
        _parse_bool_flag(_param(request, "comment[do_not_bump_post]", "do_not_bump_post") or "")
        or (_param(request, "commit") or "").strip().lower() == "post without bumping"
    )
    if not do_not_bump and Comment.objects.filter(post=post, deleted=False).count() <= COMMENT_THRESHOLD:
        post.last_commented_at = timezone.now()
        post.save(update_fields=["last_commented_at"])

    row = serializers._comment_rows(Comment.objects.filter(id=comment.id)).first()
    return _json(serializers.orjson.dumps({
        "success": True,
        "comment": serializers._comment_dict(row) if row else {"id": comment.id},
    }))


def pool_add_post_api(request) -> HttpResponse:
    """POST /pool/add_post.json — Moebooru pool#add_post."""
    from booru_core.models import Pool
    from booru_core.services import (
        PoolAccessDeniedError,
        PoolPostAlreadyExistsError,
        add_pool_post,
    )

    user, _profile, err = _require_api_user(request)
    if err is not None:
        return err

    pool_id = _parse_pos_int(_param(request, "pool_id"))
    post_id = _parse_pos_int(_param(request, "post_id"))
    pool = Pool.objects.filter(id=pool_id, is_active=True).first() if pool_id else None
    post = Post.objects.filter(id=post_id).first() if post_id else None
    if pool is None or post is None:
        return _api_error("Pool or post not found", 404)

    sequence = (_param(request, "pool[sequence]", "sequence") or "").strip()[:255] or None
    try:
        add_pool_post(pool, post.id, sequence=sequence, user=user)
    except PoolAccessDeniedError:
        return _api_error("Access denied.", 403)
    except PoolPostAlreadyExistsError:
        return _api_error("Post already exists", 423)
    return _json(serializers.orjson.dumps({
        "success": True,
        "pool_id": pool.id,
        "post_id": post.id,
    }))


def pool_remove_post_api(request) -> HttpResponse:
    """POST /pool/remove_post.json — Moebooru pool#remove_post."""
    from booru_core.models import Pool
    from booru_core.services import can_user_update_pool, remove_pool_post

    user, _profile, err = _require_api_user(request)
    if err is not None:
        return err

    pool_id = _parse_pos_int(_param(request, "pool_id"))
    post_id = _parse_pos_int(_param(request, "post_id"))
    pool = Pool.objects.filter(id=pool_id, is_active=True).first() if pool_id else None
    post = Post.objects.filter(id=post_id).first() if post_id else None
    if pool is None or post is None:
        return _api_error("Pool or post not found", 404)
    if not can_user_update_pool(pool, user):
        return _api_error("Access denied.", 403)

    removed = remove_pool_post(pool, post.id, user=user)
    resp = _json(serializers.orjson.dumps({
        "success": True,
        "reason": "Post removed" if removed else "Post is not in the pool",
    }))
    resp["X-Post-Id"] = str(post.id)
    return resp


# ---------------------------------------------------------------------------
# Secondary Moebooru JSON & XML Read/Write Endpoints
# (wiki, forum, notes history/search/revert, tag update, tag_alias,
#  tag_implication, artist write, pool write, comment destroy)
# ---------------------------------------------------------------------------


def _require_api_user(request, *, min_level: int | None = None):
    """Shared auth, active-account, ban, and level gate for JSON write APIs."""
    from booru_core.models import LEVEL_MEMBER, LEVEL_UNACTIVATED
    from booru_ui import auth

    required = LEVEL_MEMBER if min_level is None else min_level
    if request.method != "POST":
        return None, None, _api_error("POST required", 405)
    user = auth.get_current_user(request)
    if user is None:
        return None, None, _api_error("Access denied", 403)
    profile = auth.get_profile(user)
    if not user.is_active or auth.active_ban(profile) is not None:
        return None, None, _api_error("This account is blocked.", 403)
    if profile.level <= LEVEL_UNACTIVATED:
        return None, None, _api_error("Account not activated.", 403)
    if profile.level < required:
        return None, None, _api_error("Access denied.", 403)
    return user, profile, None


# --- Wiki API ---


def wiki_index_api(request, fmt: str = "json") -> HttpResponse:
    """GET /wiki.json | /wiki/index.json | .xml — Moebooru wiki#index."""
    from booru_core.models import WikiPage

    query = (request.GET.get("query") or "").strip()
    order = (request.GET.get("order") or "title").strip().lower()
    limit = _get_limit(request, default=25)
    page = _get_page(request)

    qs = WikiPage.objects.all()
    if query:
        qs = qs.filter(Q(title__icontains=query) | Q(body__icontains=query))
    qs = qs.order_by("-updated_at", "-id") if order == "date" else qs.order_by("title", "id")
    offset = (page - 1) * limit
    sliced = qs[offset:offset + limit]
    if fmt == "xml":
        return _xml(serializers.wiki_pages_xml_payload(sliced))
    return _json(serializers.wiki_pages_payload(sliced))


def wiki_show_api(request, fmt: str = "json") -> HttpResponse:
    """GET /wiki/show.json | .xml — Moebooru wiki#show."""
    from booru_core.models import WikiPage, WikiPageVersion
    from booru_core.services import normalize_wiki_title

    raw_title = (request.GET.get("title") or "").strip()
    if not raw_title:
        return _api_error("title required", 400)
    norm = normalize_wiki_title(raw_title)
    version = _parse_pos_int(request.GET.get("version"))
    if version is not None:
        qs = WikiPageVersion.objects.filter(wiki_page__title=norm, version=version)
        if fmt == "xml":
            rows = list(qs[:1])
            if not rows:
                return _api_error("Wiki page not found", 404)
            return _xml(serializers.wiki_versions_xml_payload(qs[:1]))
        payload = serializers.wiki_versions_payload(qs[:1])
        if payload == b"[]":
            return _api_error("Wiki page not found", 404)
        # Return single object (Moebooru wiki#show returns a single page dict)
        return _json(serializers.orjson.dumps(serializers.orjson.loads(payload)[0]))

    qs = WikiPage.objects.filter(title=norm)
    if fmt == "xml":
        body = serializers.wiki_page_single_xml_payload(qs)
        if body is None:
            return _api_error("Wiki page not found", 404)
        return _xml(body)
    body = serializers.wiki_page_single_payload(qs)
    if body is None:
        return _api_error("Wiki page not found", 404)
    return _json(body)


def wiki_history_api(request, title: str | None = None, fmt: str = "json") -> HttpResponse:
    """GET /wiki/history.json | .xml — Moebooru wiki#history."""
    from booru_core.models import WikiPageVersion
    from booru_core.services import normalize_wiki_title

    raw_title = (title or request.GET.get("title") or "").strip()
    if not raw_title:
        return _api_error("title required", 400)
    norm = normalize_wiki_title(raw_title)
    limit = _get_limit(request, default=50)
    page = _get_page(request)
    offset = (page - 1) * limit
    qs = WikiPageVersion.objects.filter(wiki_page__title=norm).order_by("-version", "-id")[offset:offset + limit]
    if fmt == "xml":
        return _xml(serializers.wiki_versions_xml_payload(qs))
    return _json(serializers.wiki_versions_payload(qs))


def wiki_create_api(request) -> HttpResponse:
    """POST /wiki/create.json — Moebooru wiki#create."""
    from django.db import IntegrityError
    from booru_core.models import WikiPage
    from booru_core.services import (
        WikiPageError,
        find_wiki_page,
        normalize_wiki_title,
        save_wiki_page,
    )

    user, _profile, err = _require_api_user(request)
    if err is not None:
        return err
    raw_title = (_param(request, "wiki_page[title]", "title") or "").strip()
    body = _param(request, "wiki_page[body]", "body") or ""
    norm = normalize_wiki_title(raw_title)
    if not norm:
        return _api_error("Title is required", 400)
    if len(norm) > 255:
        return _api_error("Title is too long (max 255 characters)", 400)
    if find_wiki_page(norm) is not None:
        return _api_error("Page already exists", 422)
    page_obj = WikiPage(title=norm, body=body, user=user)
    try:
        save_wiki_page(page_obj)
    except (WikiPageError, IntegrityError) as exc:
        return _api_error(str(exc), 422)
    payload = serializers.wiki_page_single_payload(WikiPage.objects.filter(id=page_obj.id))
    return _json(payload or b"{}")


def wiki_update_api(request) -> HttpResponse:
    """POST /wiki/update.json — Moebooru wiki#update."""
    from django.db import IntegrityError
    from booru_core.models import WikiPage
    from booru_core.services import (
        WikiPageError,
        find_wiki_page,
        normalize_wiki_title,
        save_wiki_page,
    )

    user, profile, err = _require_api_user(request)
    if err is not None:
        return err
    orig_title = (_param(request, "title", "wiki_page[title]") or "").strip()
    new_title_raw = (_param(request, "wiki_page[title]", "title") or "").strip()
    body = _param(request, "wiki_page[body]", "body")
    if not orig_title:
        return _api_error("Title is required", 400)
    existing = find_wiki_page(orig_title)
    if existing is not None and existing.is_locked and not profile.is_mod_or_higher():
        return _api_error("Page is locked", 422)
    target_title = normalize_wiki_title(new_title_raw or orig_title)
    if not target_title:
        return _api_error("Title is required", 400)
    if len(target_title) > 255:
        return _api_error("Title is too long (max 255 characters)", 400)
    if existing is not None and target_title != existing.title and not profile.is_mod_or_higher():
        return _api_error("Access denied.", 403)
    collision = find_wiki_page(target_title)
    if collision is not None and (existing is None or collision.id != existing.id):
        return _api_error("Page already exists", 422)
    if existing is None:
        page_obj = WikiPage(title=target_title, body=body or "", user=user)
    else:
        page_obj = existing
        page_obj.title = target_title
        if body is not None:
            page_obj.body = body
        page_obj.user = user
    try:
        save_wiki_page(page_obj, allow_locked=profile.is_mod_or_higher())
    except (WikiPageError, IntegrityError) as exc:
        return _api_error(str(exc), 422)
    payload = serializers.wiki_page_single_payload(WikiPage.objects.filter(id=page_obj.id))
    return _json(payload or b"{}")


def wiki_destroy_api(request) -> HttpResponse:
    """POST /wiki/destroy.json — Moebooru wiki#destroy (mod+)."""
    from booru_core.models import LEVEL_MOD
    from booru_core.services import find_wiki_page

    _user, _profile, err = _require_api_user(request, min_level=LEVEL_MOD)
    if err is not None:
        return err
    title = (_param(request, "title") or "").strip()
    page_obj = find_wiki_page(title) if title else None
    if page_obj is None:
        return _api_error("Wiki page not found", 404)
    page_obj.delete()
    return _json(serializers.orjson.dumps({"success": True}))


def wiki_lock_api(request, lock: bool = True) -> HttpResponse:
    """POST /wiki/lock.json | /wiki/unlock.json — Moebooru wiki#lock/unlock (mod+)."""
    from booru_core.models import LEVEL_MOD
    from booru_core.services import find_wiki_page, save_wiki_page

    user, _profile, err = _require_api_user(request, min_level=LEVEL_MOD)
    if err is not None:
        return err
    title = (_param(request, "title") or "").strip()
    page_obj = find_wiki_page(title) if title else None
    if page_obj is None:
        return _api_error("Wiki page not found", 404)
    if page_obj.is_locked != lock:
        page_obj.is_locked = lock
        page_obj.user = user
        save_wiki_page(page_obj, allow_locked=True)
    return _json(serializers.orjson.dumps({"success": True, "locked": lock}))


def wiki_revert_api(request) -> HttpResponse:
    """POST /wiki/revert.json — Moebooru wiki#revert."""
    from booru_core.models import WikiPage
    from booru_core.services import WikiPageError, find_wiki_page, revert_wiki_page

    user, profile, err = _require_api_user(request)
    if err is not None:
        return err
    title = (_param(request, "title") or "").strip()
    version = _parse_pos_int(_param(request, "version"))
    page_obj = find_wiki_page(title) if title else None
    if page_obj is None:
        return _api_error("Wiki page not found", 404)
    if page_obj.is_locked and not profile.is_mod_or_higher():
        return _api_error("Page is locked", 422)
    if version is None:
        return _api_error("version required", 400)
    page_obj.user = user
    try:
        reverted = revert_wiki_page(
            page_obj, version, allow_locked=profile.is_mod_or_higher()
        )
    except WikiPageError as exc:
        return _api_error(str(exc), 422)
    if reverted is None:
        return _api_error("Version not found", 404)
    payload = serializers.wiki_page_single_payload(WikiPage.objects.filter(id=page_obj.id))
    return _json(payload or b"{}")


# --- Forum API ---


def forum_index_api(request, fmt: str = "json") -> HttpResponse:
    """GET /forum.json | /forum/index.json | .xml — Moebooru forum#index."""
    from booru_core.models import ForumPost

    parent_id = _parse_pos_int(request.GET.get("parent_id"))
    limit = _get_limit(request, default=30)
    page = _get_page(request)

    if parent_id is not None:
        qs = ForumPost.objects.filter(
            Q(id=parent_id) | Q(parent_id=parent_id)
        ).order_by("created_at", "id")
    else:
        qs = ForumPost.objects.filter(parent_id__isnull=True).order_by(
            "-is_sticky", "-updated_at", "-id"
        )
    offset = (page - 1) * limit
    sliced = qs[offset:offset + limit]
    if fmt == "xml":
        return _xml(serializers.forum_posts_xml_payload(sliced))
    return _json(serializers.forum_posts_payload(sliced))


# --- Notes secondary API (history, search, revert) ---


def note_history_api(request, note_id: int | None = None, fmt: str = "json") -> HttpResponse:
    """GET /note/history.json | .xml — Moebooru note#history."""
    from booru_core.models import NoteVersion

    nid = note_id if note_id is not None else _parse_pos_int(request.GET.get("id"))
    post_id = _parse_pos_int(request.GET.get("post_id"))
    limit = _get_limit(request, default=25)
    page = _get_page(request)

    qs = NoteVersion.objects.filter(post__is_held=False).exclude(
        post__status=Post.STATUS_DELETED
    )
    if nid is not None:
        qs = qs.filter(note_id=nid)
    if post_id is not None:
        qs = qs.filter(post_id=post_id)
    qs = qs.order_by("-id")
    offset = (page - 1) * limit
    sliced = qs[offset:offset + limit]
    if fmt == "xml":
        return _xml(serializers.note_versions_xml_payload(sliced))
    return _json(serializers.note_versions_payload(sliced))


def note_search_api(request, fmt: str = "json") -> HttpResponse:
    """GET /note/search.json | .xml — Moebooru note#search."""
    from booru_core.models import Note

    query = (request.GET.get("query") or "").strip()
    limit = _get_limit(request, default=25)
    page = _get_page(request)

    qs = Note.objects.filter(is_active=True, post__is_held=False).exclude(
        post__status=Post.STATUS_DELETED
    )
    if query:
        qs = qs.filter(body__icontains=query)
    qs = qs.order_by("-updated_at", "-id")
    offset = (page - 1) * limit
    sliced = qs[offset:offset + limit]
    if fmt == "xml":
        return _xml(serializers.notes_xml_payload(sliced))
    return _json(serializers.notes_payload(sliced))


def note_revert_api(request, note_id: int | None = None) -> HttpResponse:
    """POST /note/revert.json | /note/revert/<id>.json — Moebooru note#revert."""
    from booru_core.models import Note
    from booru_core.services import revert_note

    user, profile, err = _require_api_user(request)
    if err is not None:
        return err
    nid = _parse_pos_int(note_id if note_id is not None else _param(request, "id"))
    version = _parse_pos_int(_param(request, "version"))
    note = Note.objects.select_related("post").filter(id=nid).first() if nid else None
    if note is None:
        return _api_error("Note not found", 404)
    if note.post.status == Post.STATUS_DELETED and not profile.is_mod_or_higher():
        return _api_error("Post is locked", 422)
    if note.post.is_note_locked and not profile.is_mod_or_higher():
        return _api_error("Post is note locked", 422)
    if version is None:
        return _api_error("version required", 400)
    note.author = user
    snap = revert_note(note, version)
    if snap is None:
        return _api_error("Note version not found", 404)
    return _json(serializers.orjson.dumps({"success": True, "note_id": note.id, "version": note.version}))


# --- Tag update, TagAlias index, TagImplication index APIs ---


def tag_update_api(request) -> HttpResponse:
    """POST /tag/update.json — Moebooru tag#update."""
    from booru_core.models import TagDataVersion, normalize_tag

    _user, profile, err = _require_api_user(request)
    if err is not None:
        return err
    raw_name = (_param(request, "tag[name]", "name") or "").strip()
    if not raw_name:
        return _api_error("Tag name is required", 400)
    name = normalize_tag(raw_name)
    tag = Tag.objects.filter(name=name).first()
    if tag is None:
        return _api_error("Tag not found", 404)
    update_fields: list[str] = []
    raw_type = _param(request, "tag[tag_type]", "tag_type")
    if raw_type is not None and raw_type.strip() != "":
        try:
            t_type = int(raw_type.strip())
        except ValueError:
            return _api_error("Invalid tag_type", 400)
        if t_type not in (
            Tag.TYPE_GENERAL,
            Tag.TYPE_ARTIST,
            Tag.TYPE_COPYRIGHT,
            Tag.TYPE_CHARACTER,
            Tag.TYPE_CIRCLE,
            Tag.TYPE_FAULTS,
        ):
            return _api_error("Invalid tag_type", 400)
        if tag.tag_type != t_type:
            tag.tag_type = t_type
            update_fields.append("tag_type")
    raw_amb = _param(request, "tag[is_ambiguous]", "is_ambiguous")
    if raw_amb is not None:
        amb = _parse_bool_flag(raw_amb)
        if tag.ambiguous != amb:
            tag.ambiguous = amb
            update_fields.append("ambiguous")
    if update_fields:
        tag.save(update_fields=update_fields)
        TagDataVersion.bump()
    return _json(serializers.orjson.dumps({
        "success": True,
        "id": tag.id,
        "name": tag.name,
        "type": tag.tag_type,
        "ambiguous": tag.ambiguous,
    }))


def tag_alias_index_api(request, fmt: str = "json") -> HttpResponse:
    """GET /tag_alias.json | /tag_alias/index.json | .xml."""
    from booru_core.models import TagAlias

    query = (request.GET.get("query") or "").strip()
    order = (request.GET.get("order") or "pending").strip().lower()
    limit = _get_limit(request, default=50)
    page = _get_page(request)

    qs = TagAlias.objects.all()
    if query:
        qs = qs.filter(Q(name__icontains=query) | Q(dest__icontains=query))
    if order == "name":
        qs = qs.order_by("name", "id")
    elif order == "dest":
        qs = qs.order_by("dest", "name")
    else:
        qs = qs.order_by("-is_pending", "name", "id")
    offset = (page - 1) * limit
    sliced = qs[offset:offset + limit]
    if fmt == "xml":
        return _xml(serializers.tag_aliases_xml_payload(sliced))
    return _json(serializers.tag_aliases_payload(sliced))


def tag_implication_index_api(request, fmt: str = "json") -> HttpResponse:
    """GET /tag_implication.json | /tag_implication/index.json | .xml."""
    from booru_core.models import TagImplication

    query = (request.GET.get("query") or "").strip()
    order = (request.GET.get("order") or "pending").strip().lower()
    limit = _get_limit(request, default=50)
    page = _get_page(request)

    qs = TagImplication.objects.all()
    if query:
        qs = qs.filter(Q(predicate__icontains=query) | Q(consequent__icontains=query))
    if order == "predicate":
        qs = qs.order_by("predicate", "consequent")
    elif order == "consequent":
        qs = qs.order_by("consequent", "predicate")
    else:
        qs = qs.order_by("-is_pending", "predicate", "consequent")
    offset = (page - 1) * limit
    sliced = qs[offset:offset + limit]
    if fmt == "xml":
        return _xml(serializers.tag_implications_xml_payload(sliced))
    return _json(serializers.tag_implications_payload(sliced))


# --- Artist write APIs ---


def _artist_dict(artist) -> dict:
    return {
        "id": artist.id,
        "name": artist.name,
        "alias_id": artist.alias_id,
        "group_id": artist.group_id,
        "urls": [u.strip() for u in (artist.urls or "").splitlines() if u.strip()],
    }


def artist_create_api(request) -> HttpResponse:
    """POST /artist/create.json — Moebooru artist#create."""
    from booru_core.artists import ArtistError, create_artist

    user, _profile, err = _require_api_user(request)
    if err is not None:
        return err
    name = (_param(request, "artist[name]", "name") or "").strip()
    urls = _param(request, "artist[urls]", "urls") or ""
    alias_names = (_param(request, "artist[alias_names]", "artist[alias_name]", "alias_names", "alias_name") or "").strip()
    member_names = (_param(request, "artist[member_names]", "artist[group_name]", "member_names", "group_name") or "").strip()
    notes = _param(request, "artist[notes]", "notes") or ""
    alias_of_id = _parse_pos_int(_param(request, "artist[alias_id]", "alias_id"))
    try:
        artist = create_artist(
            user,
            name,
            urls,
            alias_names,
            member_names,
            notes,
            alias_of_id=alias_of_id,
        )
    except ArtistError as exc:
        return _api_error(str(exc), 422)
    return _json(serializers.orjson.dumps(_artist_dict(artist)))


def artist_update_api(request, artist_id: int | None = None) -> HttpResponse:
    """POST /artist/update.json | /artist/update/<id>.json — Moebooru artist#update."""
    from booru_core.artists import ArtistError, update_artist
    from booru_core.models import Artist

    user, _profile, err = _require_api_user(request)
    if err is not None:
        return err
    aid = artist_id if artist_id is not None else _parse_pos_int(_param(request, "id"))
    artist = Artist.objects.filter(id=aid).first() if aid else None
    if artist is None:
        return _api_error("Artist not found", 404)
    name = _param(request, "artist[name]", "name")
    urls = _param(request, "artist[urls]", "urls")
    alias_names = _param(request, "artist[alias_names]", "artist[alias_name]", "alias_names", "alias_name")
    member_names = _param(request, "artist[member_names]", "artist[group_name]", "member_names", "group_name")
    notes = _param(request, "artist[notes]", "notes")
    existing_aliases = ", ".join(Artist.objects.filter(alias=artist).values_list("name", flat=True))
    existing_members = ", ".join(Artist.objects.filter(group=artist).values_list("name", flat=True))
    try:
        artist = update_artist(
            artist,
            user,
            name if name is not None else artist.name,
            urls if urls is not None else artist.urls,
            alias_names if alias_names is not None else existing_aliases,
            member_names if member_names is not None else existing_members,
            notes if notes is not None else "",
        )
    except ArtistError as exc:
        return _api_error(str(exc), 422)
    return _json(serializers.orjson.dumps(_artist_dict(artist)))


def artist_destroy_api(request, artist_id: int | None = None) -> HttpResponse:
    """POST /artist/destroy.json | /artist/destroy/<id>.json (privileged+)."""
    from booru_core.models import LEVEL_PRIVILEGED, Artist

    _user, _profile, err = _require_api_user(request, min_level=LEVEL_PRIVILEGED)
    if err is not None:
        return err
    aid = artist_id if artist_id is not None else _parse_pos_int(_param(request, "id"))
    artist = Artist.objects.filter(id=aid).first() if aid else None
    if artist is None:
        return _api_error("Artist not found", 404)
    artist.delete()
    return _json(serializers.orjson.dumps({"success": True}))


# --- Pool write APIs ---


def pool_create_api(request) -> HttpResponse:
    """POST /pool/create.json — Moebooru pool#create."""
    from django.db import IntegrityError
    from booru_core.models import Pool, PoolHistory
    from booru_core.services import log_pool_history, normalize_pool_name

    user, _profile, err = _require_api_user(request)
    if err is not None:
        return err
    raw_name = (_param(request, "pool[name]", "name") or "").strip()
    norm = normalize_pool_name(raw_name)
    if not norm:
        return _api_error("Pool name is required", 400)
    if len(norm) > 255:
        return _api_error("Pool name is too long (max 255 characters)", 400)
    if Pool.objects.filter(name__iexact=norm).exists():
        return _api_error("Pool name already exists", 422)
    description = (_param(request, "pool[description]", "description") or "").strip()
    raw_pub = _param(request, "pool[is_public]", "is_public")
    is_public = True if raw_pub is None else _parse_bool_flag(raw_pub)
    try:
        pool = Pool.objects.create(
            name=norm,
            description=description,
            is_public=is_public,
            creator=user,
        )
    except IntegrityError:
        return _api_error("Pool name already exists", 422)
    log_pool_history(pool, user, action=PoolHistory.ACTION_POOL_CREATE)
    return _json(serializers.orjson.dumps(pool.api_attributes()))


def pool_update_api(request, pool_id: int | None = None) -> HttpResponse:
    """POST /pool/update.json | /pool/update/<id>.json — Moebooru pool#update."""
    from django.db import IntegrityError
    from booru_core.models import Pool, PoolHistory
    from booru_core.services import (
        can_user_update_pool,
        log_pool_history,
        normalize_pool_name,
        snapshot_pool,
    )

    user, profile, err = _require_api_user(request)
    if err is not None:
        return err
    pid = _parse_pos_int(pool_id if pool_id is not None else _param(request, "id"))
    pool = Pool.objects.filter(id=pid, is_active=True).first() if pid else None
    if pool is None:
        return _api_error("Pool not found", 404)
    if not can_user_update_pool(pool, user):
        return _api_error("Access denied.", 403)
    can_manage = profile.is_mod_or_higher() or pool.creator_id == user.id
    before = snapshot_pool(pool)
    raw_name = _param(request, "pool[name]", "name")
    if raw_name is not None:
        norm = normalize_pool_name(raw_name)
        if not norm:
            return _api_error("Pool name is required", 400)
        if len(norm) > 255:
            return _api_error("Pool name is too long (max 255 characters)", 400)
        if Pool.objects.filter(name__iexact=norm).exclude(id=pool.id).exists():
            return _api_error("Pool name already exists", 422)
        pool.name = norm
    desc = _param(request, "pool[description]", "description")
    if desc is not None:
        pool.description = desc.strip()
    raw_pub = _param(request, "pool[is_public]", "is_public")
    if raw_pub is not None:
        want_pub = _parse_bool_flag(raw_pub)
        if want_pub != pool.is_public:
            if not can_manage:
                return _api_error("Access denied.", 403)
            pool.is_public = want_pub
    raw_act = _param(request, "pool[is_active]", "is_active")
    if raw_act is not None:
        want_act = _parse_bool_flag(raw_act)
        if want_act != pool.is_active:
            if not can_manage:
                return _api_error("Access denied.", 403)
            pool.is_active = want_act
    try:
        pool.save()
    except IntegrityError:
        return _api_error("Pool name already exists", 422)
    log_pool_history(
        pool, user, action=PoolHistory.ACTION_POOL_UPDATE, previous_pool=before
    )
    return _json(serializers.orjson.dumps(pool.api_attributes()))


def pool_destroy_api(request, pool_id: int | None = None) -> HttpResponse:
    """POST /pool/destroy.json | /pool/destroy/<id>.json — Moebooru pool#destroy."""
    from booru_core.models import Pool

    user, profile, err = _require_api_user(request)
    if err is not None:
        return err
    pid = _parse_pos_int(pool_id if pool_id is not None else _param(request, "id"))
    pool = Pool.objects.filter(id=pid).first() if pid else None
    if pool is None:
        return _api_error("Pool not found", 404)
    if not (profile.is_mod_or_higher() or pool.creator_id == user.id):
        return _api_error("Access denied.", 403)
    pool.delete()
    return _json(serializers.orjson.dumps({"success": True}))


# --- Comment destroy API ---


def comment_destroy_api(request, comment_id: int | None = None) -> HttpResponse:
    """POST /comment/destroy.json | /comment/destroy/<id>.json — Moebooru comment#destroy."""
    from booru_core.models import Comment
    from booru_core.services import refresh_last_commented_at

    user, profile, err = _require_api_user(request)
    if err is not None:
        return err
    cid = comment_id if comment_id is not None else _parse_pos_int(_param(request, "id"))
    comment = Comment.objects.filter(id=cid, deleted=False).first() if cid else None
    if comment is None:
        return _api_error("Comment not found", 404)
    if not (profile.is_mod_or_higher() or comment.author_id == user.id):
        return _api_error("Access denied.", 403)
    comment.deleted = True
    comment.save(update_fields=["deleted"])
    refresh_last_commented_at(comment.post_id)
    return _json(serializers.orjson.dumps({"success": True, "id": comment.id}))
