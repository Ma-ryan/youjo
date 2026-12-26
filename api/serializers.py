"""
orjson serializers for the Moebooru-compatible JSON API.

Querysets are consumed via ``.values()`` — no model instances are
instantiated in the hot path, and ``orjson`` serializes the result without
reflection overhead. Key order matches the yande.re payload field order.
"""
from __future__ import annotations

import re
import orjson
from datetime import datetime, timezone
from xml.sax.saxutils import escape as xml_escape, quoteattr as xml_quoteattr
from django.db.models.functions import Extract

from booru_core.models import Tag

# XML 1.0 forbids C0 control characters other than HT (\x09), LF (\x0a), CR (\x0d).
_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _xml_clean(val) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    return _XML_CTRL_RE.sub("", str(val))


def _xml_attrs(mapping: dict) -> str:
    parts = []
    for k, v in mapping.items():
        if v is None:
            continue
        parts.append(f"{k}={xml_quoteattr(_xml_clean(v))}")
    return " ".join(parts)


def _abs(origin: str, path: str) -> str:
    if origin and path.startswith("/"):
        return f"{origin}{path}"
    return path


# ---------------------------------------------------------------------------
# Posts
# ---------------------------------------------------------------------------
POST_FIELDS = (
    "id",
    "created_at",
    "updated_at",
    "cached_tags",
    "creator_id",
    "approver_id",
    "creator__username",
    "source",
    "score",
    "md5",
    "file_size",
    "file_ext",
    "sample_width",
    "sample_height",
    "sample_file_size",
    "jpeg_width",
    "jpeg_height",
    "jpeg_file_size",
    "preview_width",
    "preview_height",
    "actual_preview_width",
    "actual_preview_height",
    "rating",
    "has_children",
    "parent_id",
    "status",
    "is_rating_locked",
    "is_note_locked",
    "is_shown_in_index",
    "is_held",
    "change_seq",
    "frames",
    "frames_pending",
    "last_noted_at",
    "last_commented_at",
    "width",
    "height",
)


def _epoch(row: dict, key: str) -> int:
    v = row[key]
    return int(v) if v is not None else 0


def _iso8601(epoch_int: int) -> str:
    return datetime.fromtimestamp(int(epoch_int), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


# spec \u00a71.2.5 \u2014 tag type labels for the api_version=2 tags map
TAG_TYPE_JSON = {
    Tag.TYPE_GENERAL: "general",
    Tag.TYPE_ARTIST: "artist",
    Tag.TYPE_COPYRIGHT: "copyright",
    Tag.TYPE_CHARACTER: "character",
    Tag.TYPE_CIRCLE: "circle",
    Tag.TYPE_FAULTS: "faults",
}


def post_dict(row: dict, *, origin: str = "") -> dict:
    from booru_core.frames import frames_api_data

    md5 = row["md5"]
    shard = md5[:2]
    status = row["status"]
    is_deleted = status == "deleted"
    w, h = row["width"], row["height"]
    has_sample = row["sample_width"] is not None
    has_jpeg = row.get("jpeg_width") is not None
    image_url = _abs(origin, f"/data/image/{shard}/{md5}.{row['file_ext']}")
    # spec §1.2.2: sample_url is a string (omitted only when deleted) —
    # when no downscaled sample was generated it serves the image itself
    sample_url = (
        _abs(origin, f"/data/sample/{shard}/{md5}.webp")
        if has_sample
        else image_url
    )
    jpeg_url = (
        _abs(origin, f"/data/jpeg/{shard}/{md5}.jpg")
        if has_jpeg
        else image_url
    )
    frames_str = row.get("frames") or ""
    frames_pending_str = row.get("frames_pending") or ""

    data = {
        "id": row["id"],
        "tags": row["cached_tags"],
        "created_at": int(row["_epoch"]),
        "updated_at": _epoch(row, "_updated"),
        "creator_id": row["creator_id"],
        "approver_id": row["approver_id"],
        "author": row["creator__username"] or "Anonymous",
        "change": int(row.get("change_seq") or 0),
        "source": row["source"],
        "score": row["score"],
        "md5": md5,
        "file_size": row["file_size"],
        "file_ext": row["file_ext"],
    }
    # spec \u00a71.1: media URL keys are entirely omitted for deleted posts
    if not is_deleted:
        data["file_url"] = image_url
    # the maintained column, not a status guess — an index-hidden active
    # post is still hidden
    data["is_shown_in_index"] = bool(row["is_shown_in_index"])
    data["preview_url"] = _abs(origin, f"/data/preview/{shard}/{md5}.webp")
    data["preview_width"] = row["preview_width"]
    data["preview_height"] = row["preview_height"]
    data["actual_preview_width"] = row["actual_preview_width"]
    data["actual_preview_height"] = row["actual_preview_height"]
    if not is_deleted:
        data["sample_url"] = sample_url
    # spec \u00a71.2.2: sample dimensions fall back to native dimensions
    data["sample_width"] = row["sample_width"] if has_sample else w
    data["sample_height"] = row["sample_height"] if has_sample else h
    data["sample_file_size"] = row["sample_file_size"] or 0
    if not is_deleted:
        data["jpeg_url"] = jpeg_url
    data["jpeg_width"] = row["jpeg_width"] if has_jpeg else w
    data["jpeg_height"] = row["jpeg_height"] if has_jpeg else h
    data["jpeg_file_size"] = (row["jpeg_file_size"] or 0) if has_jpeg else row["file_size"]
    data["rating"] = row["rating"]
    data["is_rating_locked"] = row["is_rating_locked"]
    data["has_children"] = row["has_children"]
    data["parent_id"] = row["parent_id"]
    data["status"] = status
    data["is_pending"] = status == "pending"  # spec: redundant status flag
    data["width"] = w
    data["height"] = h
    data["is_held"] = bool(row.get("is_held", False))
    data["frames_pending_string"] = frames_pending_str
    data["frames_pending"] = frames_api_data(row["id"], frames_pending_str, origin=origin) if frames_pending_str else []
    data["frames_string"] = frames_str
    data["frames"] = frames_api_data(row["id"], frames_str, origin=origin) if frames_str else []
    data["is_note_locked"] = row["is_note_locked"]
    data["last_noted_at"] = _epoch(row, "_last_noted")
    data["last_commented_at"] = _epoch(row, "_last_commented")
    # flag_detail (spec \u00a71.2.3) is attached in posts_payload() \u2014 it
    # needs the Flag rows and the viewer's privilege level.
    return data


def _flag_detail(post_id: int, status: str, flag, updated_epoch: int,
                 viewer_is_mod: bool) -> dict:
    """Build the spec \u00a71.2.3 flag_detail object.

    * present iff status is flagged / pending / deleted,
    * for *deleted* posts the flagger identity (user_id / flagged_by) is
      only exposed to mod-or-higher viewers,
    * system actions serialize as user_id=None / flagged_by="system".
    """
    if flag is not None:
        reason = flag["reason"]
        created = _iso8601(flag["created"])
        user_id = flag["user_id"]
        flagged_by = flag["flagged_by"]
    else:
        reason = ""
        created = _iso8601(updated_epoch)
        user_id = None
        flagged_by = "system"

    detail = {
        "post_id": post_id,
        "reason": reason,
        "created_at": created,
    }
    if status != "deleted" or viewer_is_mod:
        detail["user_id"] = user_id
        detail["flagged_by"] = flagged_by
    return detail


def _tags_type_map(posts: list[dict]) -> dict:
    """api_version=2 `tags` map: tag name \u2192 type label (page tags only)."""
    names: set[str] = set()
    for p in posts:
        names.update(p["tags"].split())
    if not names:
        return {}
    types = dict(
        Tag.objects.filter(name__in=list(names)).values_list("name", "tag_type")
    )
    return {n: TAG_TYPE_JSON.get(t, "general") for n, t in types.items()}


def _pools_payload(posts: list[dict]) -> tuple[list, list]:
    """api_version=2 ``pools``/``pool_posts`` (spec \u00a71.2.5).

    Mirrors Moebooru ``Post.batch_api_data``: the page's posts' ACTIVE pool
    memberships, and the pool object repeated once per membership
    (``pools = pool_posts.map(&:pool)``).
    """
    if not posts:
        return [], []
    from booru_core.models import PoolPost
    from booru_core.search import pool_sequence_order

    post_ids = [p["id"] for p in posts]
    pps = list(
        PoolPost.objects.filter(post_id__in=post_ids, active=True)
        .select_related("pool")
        .order_by("pool_id", *pool_sequence_order())
    )
    pool_posts = []
    pools = []
    for pp in pps:
        pool_posts.append({
            "id": pp.id,
            "pool_id": pp.pool_id,
            "post_id": pp.post_id,
            "active": pp.active,
            "sequence": pp.sequence,
            "next_post_id": pp.next_post_id,
            "prev_post_id": pp.prev_post_id,
        })
        pools.append(pp.pool.api_attributes())
    return pools, pool_posts


def post_rows(qs):
    """The ``.values()`` rows :func:`post_dict` consumes (epoch
    annotations included) — shared by every post-serialising endpoint."""
    return (
        qs.annotate(
            _epoch=Extract("created_at", "epoch"),
            _updated=Extract("updated_at", "epoch"),
            _last_noted=Extract("last_noted_at", "epoch"),
            _last_commented=Extract("last_commented_at", "epoch"),
        )
        .values(*POST_FIELDS, "_epoch", "_updated", "_last_noted", "_last_commented")
    )


def _attach_flag_detail(posts: list[dict], rows_by_id: dict[int, dict],
                        viewer) -> None:
    """spec \u00a71.2.3: flag_detail for flagged / pending / deleted posts.

    One batched Flag lookup (never N+1); posts without a Flag row fall
    back to the system/default representation.
    """
    needs_flag = [p for p in posts
                  if p["status"] in ("flagged", "pending", "deleted")]
    if not needs_flag:
        return
    from booru_core.models import Flag

    flags = {
        f["post_id"]: {
            "reason": f["reason"],
            "created": int(f["created_at"].timestamp()),
            "user_id": f["user_id"],
            "flagged_by": f["user__username"] or "system",
        }
        for f in Flag.objects.filter(
            post_id__in=[p["id"] for p in needs_flag]
        ).select_related("user").values(
            "post_id", "reason", "created_at", "user_id", "user__username"
        )
    }
    viewer_profile = getattr(viewer, "profile", None) if viewer is not None else None
    viewer_is_mod = bool(
        viewer_profile is not None
        and viewer_profile.is_mod_or_higher()
        and viewer_profile.active_ban is None
    )
    for p in needs_flag:
        row = rows_by_id[p["id"]]
        p["flag_detail"] = _flag_detail(
            p["id"], p["status"], flags.get(p["id"]),
            row["_updated"], viewer_is_mod,
        )


def post_similar_payload(rows_by_id: dict[int, dict],
                         ranked: list[tuple[int, float]],
                         source: dict, search_id: str | None,
                         viewer=None, *, origin: str = "") -> bytes:
    """Moebooru ``post#similar`` JSON (``respond_to_success`` with the
    ``api:`` payload): ``{{"posts": [...], "source": {{...}}, "search_id":
    ..., "success": true}}``.

    ``ranked`` is ``[(post_id, similarity_percent), ...]`` best first (the
    rows come from :func:`post_rows`); ``source`` is the already-serialised
    source post (``"similarity": "Original"`` set by the caller) or the
    external-source dict for upload/url searches. spec \u00a71.1:
    ``similarity`` is present iff the endpoint was invoked as a similarity
    search — i.e. on every object in this payload.
    """
    posts = []
    for pid, sim in ranked:
        row = rows_by_id.get(pid)
        if row is None:
            continue
        data = post_dict(row, origin=origin)
        data["similarity"] = sim
        posts.append(data)
    _attach_flag_detail(posts, rows_by_id, viewer)
    if source.get("id") in rows_by_id:
        _attach_flag_detail([source], rows_by_id, viewer)
    return orjson.dumps({
        "posts": posts,
        "source": source,
        "search_id": search_id,
        "success": True,
    })


def _viewer_votes(posts: list[dict], viewer) -> dict:
    """Moebooru ``batch_api_data`` ``:votes`` — the *viewer's own*
    ``PostVote`` score per post (not the post's global score); anonymous
    viewers get an empty map."""
    if viewer is None or not getattr(viewer, "is_authenticated", False):
        return {}
    from booru_core.models import PostVote

    ids = [p["id"] for p in posts]
    if not ids:
        return {}
    return {
        str(post_id): score
        for post_id, score in PostVote.objects.filter(
            user=viewer, post_id__in=ids
        ).values_list("post_id", "score")
    }


def posts_payload(qs, api_version: int = 1, *, include_tags: bool = True,
                  include_votes: bool = True, include_pools: bool = True,
                  viewer=None, origin: str = "") -> bytes:
    """Serialize a (sliced) post queryset to a moebouru JSON payload.

    ``viewer`` is the authenticated Django user (or None); it controls the
    flagger-identity exposure on deleted posts (spec \u00a71.2.3).
    """
    rows = list(post_rows(qs))
    posts = [post_dict(r, origin=origin) for r in rows]

    # spec \u00a71.2.3: flag_detail for flagged / pending / deleted posts.
    _attach_flag_detail(posts, {r["id"]: r for r in rows}, viewer)

    if api_version == 2:
        # spec \u00a71.2.5 \u2014 wrapper object instead of a bare array
        payload: dict = {"posts": posts}
        if include_tags:
            payload["tags"] = _tags_type_map(posts)
        if include_votes:
            payload["votes"] = _viewer_votes(posts, viewer)
        if include_pools:
            pools, pool_posts = _pools_payload(posts)
            payload["pools"] = pools
            payload["pool_posts"] = pool_posts
        return orjson.dumps(payload)

    return orjson.dumps(posts)


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------
def tags_payload(qs) -> bytes:
    rows = (
        qs.annotate(
            _created=Extract("created_at", "epoch"),
            _updated=Extract("updated_at", "epoch"),
        ).values("id", "name", "tag_type", "post_count", "ambiguous", "_created", "_updated")
    )
    out = [
        {
            "id": r["id"],
            "name": r["name"],
            "count": r["post_count"],       # moebooru field name
            "post_count": r["post_count"],  # kept as an alias for compatibility
            "type": r["tag_type"],
            "created_at": int(r["_created"]),
            "updated_at": int(r["_updated"]),
            "ambiguous": r["ambiguous"],
            "change": 1,
        }
        for r in rows
    ]
    return orjson.dumps(out)


# ---------------------------------------------------------------------------
# Tag subscriptions (Moebooru /tag_subscription/index.json)
# ---------------------------------------------------------------------------
def tag_subscriptions_payload(qs) -> bytes:
    rows = qs.select_related("user").values(
        "id", "user_id", "name", "tag_query", "is_visible_on_profile"
    )
    return orjson.dumps(list(rows))


# ---------------------------------------------------------------------------
# Additional Moebooru JSON & XML serializers (pools, notes, comments, users,
# artists, posts/tags XML)
# ---------------------------------------------------------------------------

def _post_xml_attrs(p: dict) -> dict:
    """Flatten a post_dict into Moebooru XML <post .../> attributes."""
    attrs = {}
    for k, v in p.items():
        if isinstance(v, (dict, list)):
            continue
        attrs[k] = v
    return attrs


def posts_xml_payload(qs, *, origin: str = "", count: int = 0, offset: int = 0,
                      viewer=None) -> bytes:
    rows = list(post_rows(qs))
    posts = [post_dict(r, origin=origin) for r in rows]
    _attach_flag_detail(posts, {r["id"]: r for r in rows}, viewer)
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<posts count="{int(count)}" offset="{int(offset)}">',
    ]
    for p in posts:
        parts.append(f"  <post {_xml_attrs(_post_xml_attrs(p))}/>")
    parts.append("</posts>")
    return "\n".join(parts).encode("utf-8")


def tags_xml_payload(qs) -> bytes:
    rows = (
        qs.annotate(
            _created=Extract("created_at", "epoch"),
            _updated=Extract("updated_at", "epoch"),
        ).values("id", "name", "tag_type", "post_count", "ambiguous", "_created", "_updated")
    )
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<tags>"]
    for r in rows:
        attrs = {
            "id": r["id"],
            "name": r["name"],
            "count": r["post_count"],
            "type": r["tag_type"],
            "ambiguous": r["ambiguous"],
        }
        parts.append(f"  <tag {_xml_attrs(attrs)}/>")
    parts.append("</tags>")
    return "\n".join(parts).encode("utf-8")


def _pool_dict_from_row(r: dict) -> dict:
    return {
        "id": r["id"],
        "name": r["name"],
        "created_at": _iso8601(int(r["_created"])),
        "updated_at": _iso8601(int(r["_updated"])),
        "user_id": r["creator_id"],
        "is_public": bool(r["is_public"]),
        "post_count": r["post_count"],
        "description": r["description"],
    }


def _pool_rows(qs):
    return qs.annotate(
        _created=Extract("created_at", "epoch"),
        _updated=Extract("updated_at", "epoch"),
    ).values(
        "id", "name", "creator_id", "is_public", "post_count", "description",
        "_created", "_updated",
    )


def pools_payload(qs) -> bytes:
    return orjson.dumps([_pool_dict_from_row(r) for r in _pool_rows(qs)])


def pools_xml_payload(qs) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<pools>"]
    for r in _pool_rows(qs):
        d = _pool_dict_from_row(r)
        desc = d.pop("description", "")
        parts.append(f"  <pool {_xml_attrs(d)}>")
        parts.append(f"    <description>{xml_escape(_xml_clean(desc))}</description>")
        parts.append("  </pool>")
    parts.append("</pools>")
    return "\n".join(parts).encode("utf-8")


def pool_show_payload(pool, posts_qs, *, origin: str = "", viewer=None) -> bytes:
    rows = list(post_rows(posts_qs))
    posts = [post_dict(r, origin=origin) for r in rows]
    _attach_flag_detail(posts, {r["id"]: r for r in rows}, viewer)
    data = pool.api_attributes()
    data["posts"] = posts
    return orjson.dumps(data)


def pool_show_xml_payload(pool, posts_qs, *, origin: str = "", viewer=None) -> bytes:
    rows = list(post_rows(posts_qs))
    posts = [post_dict(r, origin=origin) for r in rows]
    _attach_flag_detail(posts, {r["id"]: r for r in rows}, viewer)
    attrs = pool.api_attributes()
    desc = attrs.pop("description", "")
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f"<pool {_xml_attrs(attrs)}>",
        f"  <description>{xml_escape(_xml_clean(desc))}</description>",
        "  <posts>",
    ]
    for p in posts:
        parts.append(f"    <post {_xml_attrs(_post_xml_attrs(p))}/>")
    parts.append("  </posts>")
    parts.append("</pool>")
    return "\n".join(parts).encode("utf-8")


def _note_rows(qs):
    return qs.annotate(
        _created=Extract("created_at", "epoch"),
        _updated=Extract("updated_at", "epoch"),
    ).values(
        "id", "author_id", "x", "y", "width", "height",
        "is_active", "post_id", "body", "version", "_created", "_updated",
    )


def _note_dict(r: dict) -> dict:
    return {
        "id": r["id"],
        "created_at": _iso8601(int(r["_created"])),
        "updated_at": _iso8601(int(r["_updated"])),
        "creator_id": r["author_id"],
        "x": r["x"],
        "y": r["y"],
        "width": r["width"],
        "height": r["height"],
        "is_active": bool(r["is_active"]),
        "post_id": r["post_id"],
        "body": r["body"],
        "version": r["version"],
    }


def notes_payload(qs) -> bytes:
    return orjson.dumps([_note_dict(r) for r in _note_rows(qs)])


def notes_xml_payload(qs) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<notes>"]
    for r in _note_rows(qs):
        parts.append(f"  <note {_xml_attrs(_note_dict(r))}/>")
    parts.append("</notes>")
    return "\n".join(parts).encode("utf-8")


def _comment_rows(qs):
    return qs.annotate(_created=Extract("created_at", "epoch")).values(
        "id", "post_id", "author_id", "author__username", "body", "_created"
    )


def _comment_dict(r: dict) -> dict:
    return {
        "id": r["id"],
        "created_at": _iso8601(int(r["_created"])),
        "post_id": r["post_id"],
        "creator": r["author__username"] or "Anonymous",
        "creator_id": r["author_id"],
        "body": r["body"],
    }


def comments_payload(qs) -> bytes:
    return orjson.dumps([_comment_dict(r) for r in _comment_rows(qs)])


def comment_single_payload(comment_qs) -> bytes | None:
    row = _comment_rows(comment_qs).first()
    if row is None:
        return None
    return orjson.dumps(_comment_dict(row))


def comments_xml_payload(qs) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<comments>"]
    for r in _comment_rows(qs):
        parts.append(f"  <comment {_xml_attrs(_comment_dict(r))}/>")
    parts.append("</comments>")
    return "\n".join(parts).encode("utf-8")


def users_payload(qs) -> bytes:
    """Strict public allowlist for ``/user.json`` — never exposes email,
    api_key, password hash, or IP addresses."""
    rows = qs.values("id", "username", "profile__level")
    return orjson.dumps([
        {
            "id": r["id"],
            "name": r["username"],
            "level": r["profile__level"] if r["profile__level"] is not None else 20,
        }
        for r in rows
    ])


def artists_xml_payload(qs) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<artists>"]
    for r in qs.values("id", "name", "alias_id", "group_id", "urls"):
        urls_joined = " ".join(u.strip() for u in (r["urls"] or "").splitlines() if u.strip())
        attrs = {
            "id": r["id"],
            "name": r["name"],
            "alias_id": r["alias_id"],
            "group_id": r["group_id"],
            "urls": urls_joined,
        }
        parts.append(f"  <artist {_xml_attrs(attrs)}/>")
    parts.append("</artists>")
    return "\n".join(parts).encode("utf-8")


# ---------------------------------------------------------------------------
# Secondary Moebooru JSON/XML serializers (wiki, forum, note history,
# tag aliases, tag implications)
# ---------------------------------------------------------------------------


def _wiki_page_dict(r: dict) -> dict:
    return {
        "id": r["id"],
        "created_at": _iso8601(int(r["_created"])),
        "updated_at": _iso8601(int(r["_updated"])),
        "title": r["title"],
        "body": r["body"],
        "updater_id": r["user_id"],
        "locked": bool(r["is_locked"]),
        "version": r["version"],
    }


def _wiki_rows(qs):
    return qs.annotate(
        _created=Extract("created_at", "epoch"),
        _updated=Extract("updated_at", "epoch"),
    ).values(
        "id", "_created", "_updated", "title", "body",
        "user_id", "is_locked", "version",
    )


def wiki_pages_payload(qs) -> bytes:
    return orjson.dumps([_wiki_page_dict(r) for r in _wiki_rows(qs)])


def wiki_page_single_payload(qs) -> bytes | None:
    row = _wiki_rows(qs).first()
    if row is None:
        return None
    return orjson.dumps(_wiki_page_dict(row))


def wiki_pages_xml_payload(qs) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<wiki_pages>"]
    for r in _wiki_rows(qs):
        parts.append(f"  <wiki_page {_xml_attrs(_wiki_page_dict(r))}/>")
    parts.append("</wiki_pages>")
    return "\n".join(parts).encode("utf-8")


def wiki_page_single_xml_payload(qs) -> bytes | None:
    row = _wiki_rows(qs).first()
    if row is None:
        return None
    d = _wiki_page_dict(row)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f"<wiki_page {_xml_attrs(d)}/>"
    ).encode("utf-8")


def _wiki_version_dict(r: dict) -> dict:
    return {
        "id": r["id"],
        "created_at": _iso8601(int(r["_created"])),
        "updated_at": _iso8601(int(r["_updated"])),
        "title": r["title"],
        "body": r["body"],
        "updater_id": r["user_id"],
        "locked": bool(r["is_locked"]),
        "version": r["version"],
        "wiki_page_id": r["wiki_page_id"],
    }


def _wiki_version_rows(qs):
    return qs.annotate(
        _created=Extract("created_at", "epoch"),
        _updated=Extract("updated_at", "epoch"),
    ).values(
        "id", "_created", "_updated", "title", "body",
        "user_id", "is_locked", "version", "wiki_page_id",
    )


def wiki_versions_payload(qs) -> bytes:
    return orjson.dumps([_wiki_version_dict(r) for r in _wiki_version_rows(qs)])


def wiki_versions_xml_payload(qs) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<wiki_page_versions>"]
    for r in _wiki_version_rows(qs):
        parts.append(f"  <wiki_page_version {_xml_attrs(_wiki_version_dict(r))}/>")
    parts.append("</wiki_page_versions>")
    return "\n".join(parts).encode("utf-8")


def _forum_dict(r: dict) -> dict:
    return {
        "id": r["id"],
        "body": r["body"],
        "creator": r["creator__username"] or "Anonymous",
        "creator_id": r["creator_id"],
        "pages": (
            max(1, (r["response_count"] + 29) // 30)
            if r["parent_id"] is None
            else 1
        ),
        "parent_id": r["parent_id"],
        "title": r["title"],
        "updated_at": _iso8601(int(r["_updated"])),
        "created_at": _iso8601(int(r["_created"])),
        "is_sticky": bool(r["is_sticky"]),
        "is_locked": bool(r["is_locked"]),
    }


def _forum_rows(qs):
    return qs.annotate(
        _created=Extract("created_at", "epoch"),
        _updated=Extract("updated_at", "epoch"),
    ).values(
        "id", "body", "creator__username", "creator_id", "response_count",
        "parent_id", "title", "_updated", "_created", "is_sticky", "is_locked",
    )


def forum_posts_payload(qs) -> bytes:
    return orjson.dumps([_forum_dict(r) for r in _forum_rows(qs)])


def forum_posts_xml_payload(qs) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<forum_posts>"]
    for r in _forum_rows(qs):
        parts.append(f"  <forum_post {_xml_attrs(_forum_dict(r))}/>")
    parts.append("</forum_posts>")
    return "\n".join(parts).encode("utf-8")


def _note_version_dict(r: dict) -> dict:
    return {
        "id": r["id"],
        "note_id": r["note_id"],
        "post_id": r["post_id"],
        "created_at": _iso8601(int(r["_created"])),
        "updated_at": _iso8601(int(r["_created"])),
        "x": r["x"],
        "y": r["y"],
        "width": r["width"],
        "height": r["height"],
        "is_active": bool(r["is_active"]),
        "body": r["body"],
        "version": r["version"],
        "user_id": r["author_id"],
    }


def _note_version_rows(qs):
    return qs.annotate(_created=Extract("created_at", "epoch")).values(
        "id", "note_id", "post_id", "_created", "x", "y", "width", "height",
        "is_active", "body", "version", "author_id",
    )


def note_versions_payload(qs) -> bytes:
    return orjson.dumps([_note_version_dict(r) for r in _note_version_rows(qs)])


def note_versions_xml_payload(qs) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<note_versions>"]
    for r in _note_version_rows(qs):
        parts.append(f"  <note_version {_xml_attrs(_note_version_dict(r))}/>")
    parts.append("</note_versions>")
    return "\n".join(parts).encode("utf-8")


def _tag_alias_dict(r: dict) -> dict:
    return {
        "id": r["id"],
        "name": r["name"],
        "alias_id": r["alias_id"],
        "pending": bool(r["is_pending"]),
        "reason": r["reason"] or "",
        "dest": r["dest"],
    }


def tag_aliases_payload(qs) -> bytes:
    rows = qs.values("id", "name", "dest", "is_pending", "reason")
    dest_names = list({r["dest"] for r in rows})
    dest_ids = dict(Tag.objects.filter(name__in=dest_names).values_list("name", "id"))
    out = []
    for r in rows:
        d = dict(r)
        d["alias_id"] = dest_ids.get(r["dest"])
        out.append(_tag_alias_dict(d))
    return orjson.dumps(out)


def tag_aliases_xml_payload(qs) -> bytes:
    rows = list(qs.values("id", "name", "dest", "is_pending", "reason"))
    dest_names = list({r["dest"] for r in rows})
    dest_ids = dict(Tag.objects.filter(name__in=dest_names).values_list("name", "id"))
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<tag_aliases>"]
    for r in rows:
        d = dict(r)
        d["alias_id"] = dest_ids.get(r["dest"])
        parts.append(f"  <tag_alias {_xml_attrs(_tag_alias_dict(d))}/>")
    parts.append("</tag_aliases>")
    return "\n".join(parts).encode("utf-8")


def _tag_implication_dict(r: dict) -> dict:
    return {
        "id": r["id"],
        "predicate": r["predicate"],
        "consequent": r["consequent"],
        "predicate_id": r["predicate_id"],
        "consequent_id": r["consequent_id"],
        "pending": bool(r["is_pending"]),
        "reason": r["reason"] or "",
    }


def tag_implications_payload(qs) -> bytes:
    rows = list(qs.values("id", "predicate", "consequent", "is_pending", "reason"))
    names = list({r["predicate"] for r in rows} | {r["consequent"] for r in rows})
    id_map = dict(Tag.objects.filter(name__in=names).values_list("name", "id"))
    out = []
    for r in rows:
        d = dict(r)
        d["predicate_id"] = id_map.get(r["predicate"])
        d["consequent_id"] = id_map.get(r["consequent"])
        out.append(_tag_implication_dict(d))
    return orjson.dumps(out)


def tag_implications_xml_payload(qs) -> bytes:
    rows = list(qs.values("id", "predicate", "consequent", "is_pending", "reason"))
    names = list({r["predicate"] for r in rows} | {r["consequent"] for r in rows})
    id_map = dict(Tag.objects.filter(name__in=names).values_list("name", "id"))
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<tag_implications>"]
    for r in rows:
        d = dict(r)
        d["predicate_id"] = id_map.get(r["predicate"])
        d["consequent_id"] = id_map.get(r["consequent"])
        parts.append(f"  <tag_implication {_xml_attrs(_tag_implication_dict(d))}/>")
    parts.append("</tag_implications>")
    return "\n".join(parts).encode("utf-8")
