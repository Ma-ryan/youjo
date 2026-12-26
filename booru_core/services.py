"""
Atomic tag counter-cache maintenance.

Never recompute counts with ``COUNT(*)`` over posts — counts are maintained
with ``F()`` updates inside transactions so concurrent uploads/edits cannot
lose increments.
"""
from __future__ import annotations

import os
import re
import socket
import tempfile
import time
import urllib
import urllib.error
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models import Count, F, Max, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from booru_core.models import (
    LEVEL_CONTRIBUTOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    Comment,
    Flag,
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
    TagDataVersion,
    UserRecord,
    UserProfile,
    WikiPage,
    WikiPageVersion,
    normalize_tag,
)
from booru_core.search import natural_sort_key, pool_sequence_order
from booru_core.tag_rules import canonicalize_tags

User = get_user_model()


def refresh_last_commented_at(post_id: int) -> None:
    """Moebooru ``Comment#update_last_commented_at``.

    Re-derive the post's ``last_commented_at`` from its newest non-deleted
    comment (NULL when the post has no comments left).
    """
    latest = (
        Comment.objects.filter(post_id=post_id, deleted=False)
        .order_by("-created_at", "-id")
        .values_list("created_at", flat=True)
        .first()
    )
    Post.objects.filter(id=post_id).update(last_commented_at=latest)


# ---------------------------------------------------------------------------
# Notes (Moebooru ``note`` table + ``note_versions`` + acts_as_versioned)
# ---------------------------------------------------------------------------

#: Note fields that produce a version row when they change (Moebooru
#: ``versioned :is_active, :x, :y, :width, :height, :body``).
NOTE_VERSIONED_FIELDS = ("x", "y", "width", "height", "body", "is_active")


def save_note(note: Note) -> NoteVersion | None:
    """Moebooru ``Note#save`` (acts_as_versioned) + ``Note#update_post``.

    * create  → ``version = 1``, a version row is always written;
    * update  → ``version`` increments and a version row is written only when
      a versioned field actually changed (a no-op save writes no history,
      exactly like Moebooru);
    * afterwards the post's ``last_noted_at`` is re-synced.

    Returns the version row (or None when nothing versioned changed).
    """
    # Lock the row: a concurrent save bumping the version between our
    # read and write used to collide on the unique (note, version)
    # snapshot after the page was already saved.
    with transaction.atomic():
        if note._state.adding:
            note.version = 1
            changed = True
        else:
            fresh = (
                Note.objects.select_for_update().get(pk=note.pk)
            )
            changed = any(
                getattr(fresh, f) != getattr(note, f)
                for f in NOTE_VERSIONED_FIELDS
            )
            if changed:
                note.version = fresh.version + 1
        note.save()
        snapshot = None
        if changed:
            snapshot = NoteVersion.objects.create(
                note=note,
                post=note.post,
                author=note.author,
                version=note.version,
                x=note.x,
                y=note.y,
                width=note.width,
                height=note.height,
                body=note.body,
                is_active=note.is_active,
            )
    sync_last_noted_at(note.post_id)
    return snapshot


def sync_last_noted_at(post_id: int) -> None:
    """Moebooru ``Note#update_post``.

    The post's ``last_noted_at`` tracks the newest *active* note (NULL when
    no active notes remain).
    """
    latest = (
        Note.objects.filter(post_id=post_id, is_active=True)
        .order_by("-updated_at", "-id")
        .values_list("updated_at", flat=True)
        .first()
    )
    Post.objects.filter(id=post_id).update(last_noted_at=latest)


def revert_note(note: Note, version: int) -> NoteVersion | None:
    """Moebooru ``Note#revert_to`` — restore a snapshot's values; the revert
    itself is saved as the next version (so it appears in the history)."""
    snapshot = note.versions.filter(version=version).first()
    if snapshot is None:
        return None
    note.x, note.y = snapshot.x, snapshot.y
    note.width, note.height = snapshot.width, snapshot.height
    note.body = snapshot.body
    note.is_active = snapshot.is_active
    return save_note(note)


def touch_tags(names: list[str] | set[str], delta: int = 1) -> None:
    """Ensure tag rows exist and bump their counter cache by ``delta``.

    Race-safe: ``bulk_create(ignore_conflicts=True)`` + ``F()`` update means
    two concurrent uploads of the same new tag both create-at-most-once and
    both increment exactly once.
    """
    if not names:
        return
    unique = list(dict.fromkeys(str(n) for n in names if n))
    if not unique:
        return
    # The completion blob (/tag/summary.json) lists exactly the tags with
    # post_count > 0 — a counter bump alone never changes it, so the
    # version is only bumped when membership can: a tag appearing
    # (counter 0 → 1, including brand-new rows) or disappearing
    # (counter 1 → 0). Bumping on every upload would thrash every
    # client's localStorage cache. Snapshot counters before the change;
    # a missing row counts as 0.
    counts = dict(
        Tag.objects.filter(name__in=unique).values_list("name", "post_count")
    )
    if delta > 0:
        crossing = any(counts.get(n, 0) == 0 for n in unique)
    else:
        crossing = any(counts.get(n) == 1 for n in unique)
    missing = [n for n in unique if n not in counts]
    if missing:
        Tag.objects.bulk_create([Tag(name=n) for n in missing], ignore_conflicts=True)
    # Lock target tag rows in deterministic PK order before updating to
    # prevent concurrent upload/edit lock-order deadlocks (40P01).
    ordered_ids = list(
        Tag.objects.filter(name__in=unique)
        .order_by("id")
        .values_list("id", flat=True)
    )
    if ordered_ids:
        with connection.cursor() as cur:
            if delta > 0:
                cur.execute(
                    "UPDATE tag SET post_count = post_count + %s "
                    "WHERE id IN ("
                    "  SELECT id FROM tag WHERE id = ANY(%s) ORDER BY id FOR UPDATE"
                    ")",
                    [delta, ordered_ids],
                )
            else:
                cur.execute(
                    "UPDATE tag SET post_count = post_count + %s "
                    "WHERE post_count > 0 AND id IN ("
                    "  SELECT id FROM tag WHERE id = ANY(%s) ORDER BY id FOR UPDATE"
                    ")",
                    [delta, ordered_ids],
                )
    if crossing:
        TagDataVersion.bump()


# ---------------------------------------------------------------------------
# Profile tag lists (Moebooru user#show: Favorite / Uploaded <Type>)
# ---------------------------------------------------------------------------

#: Moebooru user#show: the 8 most popular general tags are excluded from
#: the typed profile lists (they would drown out the interesting tags).
PROFILE_POPULAR_GENERAL_EXCLUDE = 8
PROFILE_TYPED_TAG_LIMIT = 6


def _popular_general_names() -> set[str]:
    return set(
        Tag.objects.filter(tag_type=Tag.TYPE_GENERAL)
        .order_by("-post_count", "name")
        .values_list("name", flat=True)[:PROFILE_POPULAR_GENERAL_EXCLUDE]
    )


def _rank_typed_tags(counter: "Counter[str]", tag_type: int, *, limit: int) -> list[dict]:
    """Rank a user's tag counter down to one tag type (Moebooru
    ``User#uploaded_tags(type:)`` / ``voted_tags(type:)``: top-N by weight,
    popular general tags excluded, deterministic name tie-break)."""
    if not counter:
        return []
    popular = _popular_general_names()
    names = [n for n in counter if n not in popular]
    if not names:
        return []
    typed = set(
        Tag.objects.filter(tag_type=tag_type, name__in=names).values_list("name", flat=True)
    )
    ranked = sorted(((n, counter[n]) for n in typed), key=lambda kv: (-kv[1], kv[0]))
    return [{"name": n, "count": c} for n, c in ranked[:limit]]


def user_uploaded_tags(user, tag_type: int | None = None, *, limit: int = PROFILE_TYPED_TAG_LIMIT) -> list[dict]:
    """The user's most-used tags across their posts (Moebooru
    ``User#uploaded_tags``). Untyped: top-12 (the profile's "Uploaded Tags"
    row, existing behaviour). Typed: top-6 of that tag type with the 8 most
    popular general tags excluded. Capped 500-post scan — the profile page
    must stay cheap."""
    counts: Counter = Counter()
    for arr in (
        Post.objects.filter(creator=user).values_list("tag_array", flat=True)[:500]
    ):
        counts.update(arr)
    if tag_type is None:
        return [{"name": n, "count": c} for n, c in counts.most_common(12)]
    return _rank_typed_tags(counts, tag_type, limit=limit)


def user_favorited_tags(user, tag_type: int, *, limit: int = PROFILE_TYPED_TAG_LIMIT) -> list[dict]:
    """Tags touched by the user's votes, weighted by vote score (Moebooru
    ``User#voted_tags(type:)`` — ``SUM(v.score)`` per tag over the user's
    post_votes rows), top-6 of that tag type, popular general tags excluded.
    Capped: 1000 votes / 500 posts (profile-page budget)."""
    scores = dict(
        PostVote.objects.filter(user=user).values_list("post_id", "score")[:1000]
    )
    if not scores:
        return []
    counts: Counter = Counter()
    for arr, pid in (
        Post.objects.filter(id__in=scores).values_list("tag_array", "id")[:500]
    ):
        weight = scores[pid]
        for t in arr:
            counts[t] += weight
    return _rank_typed_tags(counts, tag_type, limit=limit)


def user_profile_tag_summaries(user, *, limit: int = PROFILE_TYPED_TAG_LIMIT) -> dict[str, list[dict]]:
    """Compute all 9 tag-summary rows for ``user#show`` in at most 4 queries
    (1 upload scan + 1 vote scan + 1 voted-posts scan + 1 Tag lookup) instead
    of 29 separate scans."""
    uploaded_counts: Counter = Counter()
    for arr in (
        Post.objects.filter(creator=user)
        .order_by("-id")
        .values_list("tag_array", flat=True)[:500]
    ):
        if arr:
            uploaded_counts.update(arr)

    fav_counts: Counter = Counter()
    scores = dict(
        PostVote.objects.filter(user=user)
        .order_by("-updated_at")
        .values_list("post_id", "score")[:1000]
    )
    if scores:
        for arr, pid in (
            Post.objects.filter(id__in=scores).values_list("tag_array", "id")[:500]
        ):
            weight = scores[pid]
            if arr:
                for t in arr:
                    fav_counts[t] += weight

    all_names = set(uploaded_counts) | set(fav_counts)
    type_by_name: dict[str, int] = {}
    if all_names:
        type_by_name = dict(
            Tag.objects.filter(name__in=all_names)
            .exclude(tag_type=Tag.TYPE_GENERAL)
            .values_list("name", "tag_type")
        )

    def _bucket(counter: Counter, ttype: int) -> list[dict]:
        ranked = sorted(
            ((n, c) for n, c in counter.items() if type_by_name.get(n) == ttype),
            key=lambda kv: (-kv[1], kv[0]),
        )
        return [{"name": n, "count": c} for n, c in ranked[:limit]]

    return {
        "uploaded_tags": [{"name": n, "count": c} for n, c in uploaded_counts.most_common(12)],
        "uploaded_artists": _bucket(uploaded_counts, Tag.TYPE_ARTIST),
        "uploaded_copyrights": _bucket(uploaded_counts, Tag.TYPE_COPYRIGHT),
        "uploaded_characters": _bucket(uploaded_counts, Tag.TYPE_CHARACTER),
        "uploaded_circles": _bucket(uploaded_counts, Tag.TYPE_CIRCLE),
        "favorite_artists": _bucket(fav_counts, Tag.TYPE_ARTIST),
        "favorite_copyrights": _bucket(fav_counts, Tag.TYPE_COPYRIGHT),
        "favorite_characters": _bucket(fav_counts, Tag.TYPE_CHARACTER),
        "favorite_circles": _bucket(fav_counts, Tag.TYPE_CIRCLE),
    }


# ---------------------------------------------------------------------------
# Tag-string metatags (Moebooru commit_metatags / commit_tags, spec §3.1/§3.2)
# ---------------------------------------------------------------------------

#: Moebooru CONFIG["tag_types"] — the type prefixes accepted by
#: ``Tag.find_or_create_by_name`` (cheat sheet: general:/artist:|art:/
#: character:|char:/copyright:|copy:/circle:/faults:).
TAG_TYPE_PREFIXES: dict[str, int] = {
    "general": Tag.TYPE_GENERAL,
    "artist": Tag.TYPE_ARTIST,
    "art": Tag.TYPE_ARTIST,
    "copyright": Tag.TYPE_COPYRIGHT,
    "copy": Tag.TYPE_COPYRIGHT,
    "character": Tag.TYPE_CHARACTER,
    "char": Tag.TYPE_CHARACTER,
    "circle": Tag.TYPE_CIRCLE,
    "faults": Tag.TYPE_FAULTS,
}

#: Action metatags in a tag string — the before_save group (hold, unhold,
#: show, hide, +flag, source:…) plus the after_save group (rating:q|s|e,
#: bare q|s|e, parent:…, child:…, pool:… / -pool:…).
_TAG_METATAG_RE = re.compile(
    r"^(?:hold|unhold|show|hide|\+flag|source:.+|rating:[qse]"
    r"|parent:.+|child:.+|-?pool:.+|[qse])$"
)


@dataclass
class ParsedTags:
    """Result of :func:`parse_tag_string`.

    * ``tags`` — normalized plain tag names (type prefixes stripped);
    * ``metas`` — action metatags, in input order (executed in that order);
    * ``directives`` — tag name → (tag_type, ambiguous) from type prefixes.
    """

    tags: list[str]
    metas: list[str]
    directives: dict[str, tuple[int | None, bool]]


def _split_type_prefix(token: str) -> tuple[str, int | None, bool]:
    """Moebooru ``Tag.find_or_create_by_name`` prefix handling.

    ``artist:miku`` → ("miku", TYPE_ARTIST, False); ``ambiguous:foo`` /
    ``amb:foo`` → ("foo", None, True); a plain token → (token, None, False).
    Unknown prefixes are left intact (normalisation then turns them into a
    literal tag, matching Moebooru's fallback).
    """
    ambiguous = False
    if token.startswith(("ambiguous:", "amb:")):
        ambiguous = True
        token = token.partition(":")[2]
    if ":" in token:
        prefix, _, rest = token.partition(":")
        tag_type = TAG_TYPE_PREFIXES.get(prefix)
        if tag_type is not None and rest:
            return rest, tag_type, ambiguous
    return token, None, ambiguous


def parse_tag_string(raw: str, *, limit: int = 100) -> ParsedTags:
    """Moebooru ``Tag.scan_tags`` + metatag partitioning + type prefixes.

    Splits a raw tag string into plain tags, action metatags and per-tag
    type directives (see :class:`ParsedTags`). Tokens are lowercased first
    (Moebooru lowercases the whole string before metatag detection).

    Type prefixes are stripped *before* aliasing so ``artist:miku`` follows
    miku's alias — a deliberate improvement over Moebooru, where the
    prefixed token bypasses the alias table entirely (no alias can contain
    a colon, so it always landed on a bare same-named tag).
    """
    tags: list[str] = []
    metas: list[str] = []
    directives: dict[str, tuple[int | None, bool]] = {}
    for tok in (raw or "").replace(",", " ").split():
        tok = tok.lower()
        if _TAG_METATAG_RE.match(tok):
            metas.append(tok)
            continue
        name, tag_type, ambiguous = _split_type_prefix(tok)
        name = normalize_tag(name)
        if not name:
            continue
        if name not in tags:
            tags.append(name)
        if tag_type is not None or ambiguous:
            prev_type, prev_amb = directives.get(name, (None, False))
            directives[name] = (
                tag_type if tag_type is not None else prev_type,
                ambiguous or prev_amb,
            )
        if len(tags) >= limit:
            break
    return ParsedTags(tags=tags, metas=metas, directives=directives)


def parse_tag_input(raw: str, *, limit: int = 100) -> list[str]:
    """Split/normalize user-entered tags (space or comma separated).

    Backwards-compatible wrapper: metatags and type prefixes are stripped,
    see :func:`parse_tag_string` for the full pipeline.
    """
    return parse_tag_string(raw, limit=limit).tags


def apply_tag_directives(
    final_tags: "set[str] | list[str]",
    directives: dict[str, tuple[int | None, bool]],
) -> bool:
    """Apply type-prefix / ambiguous directives to a post's final tags.

    Moebooru applies the type inside ``Tag.find_or_create_by_name`` — i.e.
    after alias/implication resolution — so each directive name is re-keyed
    through :func:`canonicalize_tags` and only the names actually on the
    post are touched. Returns True when any Tag row changed (the completion
    blob then carries a new type character → version bump).
    """
    if not directives:
        return False
    final = set(final_tags)
    by_type: dict[int, list[str]] = {}
    ambiguous_names: list[str] = []
    # Batch alias lookup once for all directive keys instead of per-key queries.
    from booru_core.tag_rules import apply_tag_aliases, apply_tag_implications

    keys = list(directives.keys())
    aliased_keys = apply_tag_aliases(keys)
    # Only expand implications if any aliased key could imply other tags on the post.
    for orig_name, aliased_name in zip(keys, aliased_keys):
        tag_type, ambiguous = directives[orig_name]
        targets = apply_tag_implications([aliased_name])
        for dest in targets:
            if dest not in final:
                continue
            if tag_type is not None:
                by_type.setdefault(tag_type, []).append(dest)
            if ambiguous:
                ambiguous_names.append(dest)
    changed = False
    for tag_type, names in by_type.items():
        changed |= bool(
            Tag.objects.filter(name__in=sorted(set(names)))
            .exclude(tag_type=tag_type)
            .update(tag_type=tag_type)
        )
    if ambiguous_names:
        changed |= bool(
            Tag.objects.filter(name__in=sorted(set(ambiguous_names)))
            .exclude(ambiguous=True)
            .update(ambiguous=True)
        )
    if changed:
        TagDataVersion.bump()
    return changed


def apply_post_metatags(post: Post, user, metas: list[str]) -> list[str]:
    """Execute tag-string action metatags on an existing post.

    Moebooru's ``commit_metatags`` (hold/unhold/show/hide/+flag/source:)
    and ``commit_tags`` (rating:q|s|e, bare q|s|e, parent:…, child:…,
    pool:… / -pool:…) for the post#update / upload paths.

    Permissions (youjo's status model equates "held" with ``pending``):

    * hold / unhold — janitor+ (moderation queue, cf. post_approve);
    * show / hide — any logged-in user (edit-form checkbox parity);
    * +flag — any logged-in user, active posts only (post#flag parity);
    * source: — any logged-in user (edit-form parity);
    * rating: / bare qse — edit-form parity: on a rating-locked post only
      the creator or mod+ may change the rating;
    * parent: / child: — edit-form parity (a self-parent clears);
    * pool: / -pool: — per-pool permissions (apply_pool_metatags).

    Failures are swallowed (Moebooru ``rescue … end``); returns the list of
    applied operations.
    """
    applied: list[str] = []
    pool_metas = [m for m in metas if m.startswith(("pool:", "-pool:"))]
    profile = user.profile

    for meta in metas:
        if meta.startswith(("pool:", "-pool:")):
            continue
        if meta == "hold":
            # Moebooru Post#is_held=: creator (within 1 min of posting) or janitor+/mod+
            now_dt = timezone.now()
            is_creator_recent = (
                post.creator_id == user.id
                and post.created_at is not None
                and (now_dt - post.created_at).total_seconds() <= 60
            )
            if (profile.is_janitor_or_higher() or is_creator_recent) and not post.is_held:
                post.is_held = True
                post.save(update_fields=["is_held", "updated_at"])
                applied.append("hold")
        elif meta == "unhold":
            if (profile.is_janitor_or_higher() or post.creator_id == user.id) and post.is_held:
                post.is_held = False
                post.save(update_fields=["is_held", "updated_at"])
                applied.append("unhold")
        elif meta == "show":
            if not post.is_shown_in_index:
                post.is_shown_in_index = True
                post.save(update_fields=["is_shown_in_index"])
                applied.append("show")
        elif meta == "hide":
            if post.is_shown_in_index:
                post.is_shown_in_index = False
                post.save(update_fields=["is_shown_in_index"])
                applied.append("hide")
        elif meta == "+flag":
            if post.status == Post.STATUS_ACTIVE:
                post.status = Post.STATUS_FLAGGED
                post.save(update_fields=["status"])
                # Moebooru commit_flag!: +flag records a FlaggedPostDetail
                # ("moderator flagged", the applying user) so the flagger
                # identity is real instead of the "system" fallback.
                Flag.objects.update_or_create(
                    post=post,
                    defaults={
                        "reason": "moderator flagged",
                        "user": user,
                        "is_resolved": False,
                    },
                )
                from booru_ui.middleware import invalidate_mod_pending_cache

                transaction.on_commit(invalidate_mod_pending_cache)
                applied.append("+flag")
        elif meta.startswith("source:"):
            source = meta[len("source:"):].strip()[:5000]
            if source != post.source:
                post.source = source
                post.save(update_fields=["source"])
                applied.append("source")
        elif meta in ("s", "q", "e") or meta.startswith("rating:"):
            rating = meta if meta in ("s", "q", "e") else meta[len("rating:"):]
            allowed = (
                not post.is_rating_locked
                or post.creator_id == user.id
                or profile.is_mod_or_higher()
            )
            if allowed and rating != post.rating:
                post.rating = rating
                post.save(update_fields=["rating"])
                applied.append(f"rating:{rating}")
        elif meta.startswith("parent:"):
            body = meta[len("parent:"):].strip()
            parent_id = _safe_id(body)
            if parent_id is not None:
                if parent_id == post.id:
                    candidate: int | None = None  # cheat sheet: self-parent clears
                else:
                    candidate = (
                        Post.objects.filter(
                            id=parent_id,
                            status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING),
                        )
                        .values_list("id", flat=True)
                        .first()
                    )
                    if candidate is None:
                        continue  # unknown parent id → discarded, no change
            elif body.lower() in ("", "none"):
                candidate = None
            else:
                continue  # invalid parent → discarded (Moebooru regex no-match)
            if candidate != post.parent_id:
                set_post_parent(post, candidate)
                post.save(update_fields=["parent"])
                applied.append(f"parent:{body}")
        elif meta.startswith("child:"):
            body = meta[len("child:"):].strip()
            child_id = _safe_id(body)
            if child_id is not None and child_id != post.id:
                child = Post.objects.filter(
                    id=child_id,
                    status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING),
                ).first()
                if child is not None and child.parent_id != post.id:
                    child_prev = snapshot_post_history(child)
                    set_post_parent(child, post.id)
                    child.save(update_fields=["parent"])
                    # the child's parent changed — audit it on the child
                    log_post_history(child, user, child_prev)
                    applied.append(f"child:{body}")
        # anything else falls through, like Moebooru's case/when

    if pool_metas:
        applied.extend(apply_pool_metatags(post, user, pool_metas))
    return applied


@transaction.atomic
def create_post_for_ingestion(proc, tags: list[str], rating: str = "q",
                              source: str = "", creator=None,
                              status: str | None = None,
                              is_shown_in_index: bool = True,
                              is_held: bool = False) -> tuple[Post, bool]:
    """Insert a Post for processed media + maintain tag counters.

    Returns ``(post, created)``. Duplicate MD5s (concurrent uploads of the
    same file) resolve via the unique index: the loser retrieves the winner.
    ``status`` defaults to active; the upload view passes the privilege-
    based initial status (Moebooru post#create).
    """
    from django.db import IntegrityError

    # spec §3.2 step 3: an empty tag list becomes "tagme" (before aliasing,
    # like Moebooru — so a tagme alias, if ever made, still applies).
    # Moebooru TagMethods: aliases + implications are applied to the tag
    # set at save time (implied tags are baked into the post).
    final_tags = sorted(set(canonicalize_tags(tags or ["tagme"])))
    try:
        # Nested block = SAVEPOINT: on PostgreSQL a unique-md5 violation
        # aborts the enclosing transaction otherwise, and the fallback
        # lookup below would crash with TransactionManagementError on
        # every duplicate upload.
        with transaction.atomic():
            post = Post.objects.create(
                md5=proc.md5,
                file_ext=proc.ext.lstrip("."),
                file_size=proc.file_size,
                width=proc.width,
                height=proc.height,
                sample_width=proc.sample_width,
                sample_height=proc.sample_height,
                sample_file_size=proc.sample_file_size,
                jpeg_width=getattr(proc, "jpeg_width", None),
                jpeg_height=getattr(proc, "jpeg_height", None),
                jpeg_file_size=getattr(proc, "jpeg_file_size", 0) or 0,
                preview_width=proc.preview_width,
                preview_height=proc.preview_height,
                actual_preview_width=proc.actual_preview_width,
                actual_preview_height=proc.actual_preview_height,
                image_hash=proc.image_hash,
                rating=rating,
                source=source,
                creator=creator,
                status=status or Post.STATUS_ACTIVE,
                is_shown_in_index=is_shown_in_index,
                is_held=bool(is_held),
                cached_tags=" ".join(final_tags),
                tag_array=final_tags,
            )
    except IntegrityError:
        existing = Post.objects.filter(md5=proc.md5).first()
        if existing is not None:
            return existing, False
        raise
    touch_tags(final_tags, +1)
    # Moebooru logs the initial values of every versioned field on create
    # (history_changes rows with NULL previous).
    log_post_history(post, creator, None)
    return post, True


def batch_activate_posts(user, post_ids: list[int]) -> int:
    """Moebooru ``Post.batch_activate``: unhold (``is_held=False``) held posts.

    Janitors/moderators/admins can activate any post (matching ``is_held``
    edit permissions across post update and metatags); regular users can
    activate only their own held posts. Returns the count of posts actually
    activated.
    """
    ids = [int(i) for i in post_ids if isinstance(i, int) and i > 0]
    if not ids:
        return 0
    profile = getattr(user, "profile", None) if user and user.is_authenticated else None
    can_any = bool(profile and profile.is_janitor_or_higher())
    qs = Post.objects.filter(id__in=ids, is_held=True)
    if not can_any:
        if user is None or not user.is_authenticated:
            return 0
        qs = qs.filter(creator=user)
    return qs.update(is_held=False, updated_at=timezone.now())


@transaction.atomic
def revert_post_tags(post: Post, history_id: int, user) -> Post | None:
    """Moebooru ``post#revert_tags``: restore a post's tags from a PostHistory
    snapshot, updating tag counters, canonicalizing rules, and logging a new
    history entry."""
    locked_post = Post.objects.select_for_update().get(pk=post.pk)
    entry = PostHistory.objects.filter(id=history_id, post_id=locked_post.id).first()
    if entry is None:
        return None
    # Non-tag history entries store tags=None; walk back to the effective tag
    # snapshot at or before history_id rather than wiping tags to ["tagme"].
    if entry.tags is None:
        entry = (
            PostHistory.objects.filter(
                post_id=locked_post.id, id__lte=history_id, tags__isnull=False
            )
            .order_by("-id")
            .first()
        )
        if entry is None:
            return None
    before = snapshot_post_history(locked_post)
    raw_tags = (entry.tags or "").split()
    new_tags = sorted(set(canonicalize_tags(raw_tags or ["tagme"])))
    old_tags = list(locked_post.tag_array or [])
    if set(new_tags) != set(old_tags):
        added = [t for t in new_tags if t not in old_tags]
        removed = [t for t in old_tags if t not in new_tags]
        if added:
            touch_tags(added, +1)
        if removed:
            touch_tags(removed, -1)
    locked_post.cached_tags = " ".join(new_tags)
    locked_post.tag_array = new_tags
    locked_post.save(update_fields=["cached_tags", "tag_array", "updated_at"])
    log_post_history(locked_post, user, before)
    post.cached_tags = locked_post.cached_tags
    post.tag_array = locked_post.tag_array
    return locked_post


# ---------------------------------------------------------------------------
# Post history (Moebooru histories/history_changes + undo, flattened)
# ---------------------------------------------------------------------------

#: Field defaults — an initial history row whose value equals the default is
#: suppressed from the display (Moebooru "don't show parent:none for every
#: new post").
POST_HISTORY_DEFAULTS = {
    "tags": "",
    "rating": Post.RATING_QUESTIONABLE,
    "source": "",
    "is_rating_locked": False,
    "is_note_locked": False,
    "is_shown_in_index": True,
    "parent_id": None,
}


def snapshot_post_history(post: Post) -> dict:
    """Current values of the versioned fields (pre-edit snapshot)."""
    return {
        "tags": post.cached_tags,
        "rating": post.rating,
        "source": post.source,
        "is_rating_locked": post.is_rating_locked,
        "is_note_locked": post.is_note_locked,
        "is_shown_in_index": post.is_shown_in_index,
        "parent_id": post.parent_id,
    }


def post_history_row(post: Post, user, previous: dict | None) -> dict | None:
    """Field data for the audit row of this save (no write).

    ``previous=None`` → initial row (post creation): every field recorded
    with a NULL previous. Otherwise only fields that actually changed are
    recorded; a no-op save yields ``None`` (Moebooru parity).
    """
    current = snapshot_post_history(post)
    data: dict = {"post": post, "user": user}
    if previous is not None:
        items = (
            (field, current[field], previous.get(field))
            for field in POST_HISTORY_FIELDS
            if current[field] != previous.get(field)
        )
    else:
        items = (
            (field, current[field], None) for field in POST_HISTORY_FIELDS
        )
    for field, value, prev in items:
        if field == "parent_id" and previous is not None:
            # NULL on a *change* row means "not changed by this save", so an
            # explicit parent-clear (new value None) is stored as the 0
            # sentinel (post ids never start at 0); readers map it back to
            # None. The previous value keeps NULL for "no previous parent"
            # (the field's initial value) — no sentinel there. The initial
            # row (previous is None) records the real value, sentinel-free.
            value = 0 if value is None else value
        data[field] = value
        data[field + "_previous"] = prev
    if previous is not None and len(data) <= 2:
        return None
    return data


def log_post_history(post: Post, user, previous: dict | None) -> PostHistory | None:
    """Write the audit row for this save.

    ``previous=None`` → initial row (post creation): every field recorded
    with a NULL previous. Otherwise only fields that actually changed are
    recorded; a no-op save writes nothing (Moebooru parity).
    """
    data = post_history_row(post, user, previous)
    if data is None:
        return None
    return PostHistory.objects.create(**data)


def can_user_change_post_field(user, post: Post, field: str) -> bool:
    """Moebooru ``User#can_change?``/``Post#can_change_*?`` for undo rights."""
    profile = user.profile
    if profile.level >= LEVEL_MOD:
        return True
    if post.status == Post.STATUS_DELETED:
        return False
    if field == "rating":
        return (
            not post.is_rating_locked
            or post.creator_id == user.id
        )
    if field in ("is_rating_locked", "is_note_locked"):
        return profile.level >= LEVEL_PRIVILEGED
    return True  # tags / source / shown / parent: any member (endpoint is login-gated)


def _set_post_field(post: Post, field: str, value) -> None:
    if field == "tags":
        # history undo/redo re-runs the tag pipeline (Moebooru TagMethods)
        final = canonicalize_tags(value.split())
        post.cached_tags = " ".join(final)
        post.tag_array = final
    elif field == "parent_id":
        post.parent_id = value
    else:
        setattr(post, field, value)


def set_post_parent(post: Post, new_parent_id: int | None) -> None:
    """Change a post's parent and maintain the parent's ``has_children``
    invariant (spec §3.2 step 6). Shared by post#update and history undo.

    Both parent rows are locked in ascending-id order inside ONE
    transaction, and ``post.parent_id`` is persisted there too:

    * concurrent swaps (``A→B`` and ``B→A``) acquire the parent locks in
      the same canonical order, so they queue instead of deadlocking —
      the old code locked ``old_parent_id`` then ``new_parent_id`` in
      separate blocks, the reverse order under a swap;
    * the ``has_children`` updates and the ``parent_id`` write commit
      together, closing the window (when called outside an outer
      transaction) where ``has_children=False`` was committed while
      ``post.parent_id`` still pointed at the old parent — or was rolled
      back by the caller's later save.

    Callers that save ``post`` again afterwards (``update_fields=["parent"]``)
    re-write the same value; the save here is what makes the change
    atomic with the parent flags.
    """
    if post.parent_id == new_parent_id:
        return
    old_parent_id = post.parent_id
    with transaction.atomic():
        parents: dict[int, Post] = {}
        for pid in sorted({p for p in (old_parent_id, new_parent_id) if p}):
            parents[pid] = (
                Post.objects.select_for_update().filter(id=pid).first()
            )
        old_parent = parents.get(old_parent_id)
        new_parent = parents.get(new_parent_id)
        if old_parent is not None and not Post.objects.filter(
            parent_id=old_parent_id,
            status__in=(Post.STATUS_ACTIVE, Post.STATUS_PENDING),
        ).exclude(id=post.id).exists():
            old_parent.has_children = False
            old_parent.save(update_fields=["has_children"])
        if new_parent is not None and not new_parent.has_children:
            new_parent.has_children = True
            new_parent.save(update_fields=["has_children"])
        post.parent_id = new_parent_id
        post.save(update_fields=["parent_id"])


def undo_post_history(row: PostHistory, user, redo: bool = False) -> tuple[list, list]:
    """Undo (or redo) the field changes recorded in ``row``.

    * **undo**  — for each field the save changed, if the post still holds
      the value that save wrote, restore the previous value (a field's
      default for initial rows);
    * **redo**  — if the post holds the previous value, re-apply the save's
      value.

    Fields a later save has modified again are skipped as obsolete. The
    resulting save is itself logged (the audit trail stays complete).
    Returns ``(applied_fields, denied_fields)``.

    Runs in one transaction with the post row locked: the read-apply-save
    sequence used to race concurrent edits (both applied their diffs off
    stale state).
    """
    with transaction.atomic():
        post = Post.objects.select_for_update().get(pk=row.post_id)
        snapshot = snapshot_post_history(post)
        applied: list[str] = []
        denied: list[str] = []
        for field in POST_HISTORY_FIELDS:
            value = getattr(row, field)
            if value is None:
                continue
            # the parent-cleared sentinel: 0 means "value is None"
            if field == "parent_id" and value == 0:
                value = None
            if not can_user_change_post_field(user, post, field):
                denied.append(field)
                continue
            previous = getattr(row, field + "_previous")
            if field == "parent_id" and previous == 0:
                previous = None
            target_previous = (
                POST_HISTORY_DEFAULTS[field] if previous is None else previous
            )
            current = snapshot[field]
            if redo:
                if current == target_previous and current != value:
                    if field != "parent_id":
                        _set_post_field(post, field, value)
                    applied.append(field)
            else:
                if current == value:
                    if field != "parent_id":
                        _set_post_field(post, field, target_previous)
                    applied.append(field)
        if not applied:
            return applied, denied

        update_fields: list[str] = []
        if "parent_id" in applied:
            # sentinel-aware: 0 == "clear the parent"
            new_parent = (
                (None if row.parent_id == 0 else row.parent_id)
                if redo
                else (
                    None if row.parent_id_previous in (None, 0)
                    else row.parent_id_previous
                )
            )
            set_post_parent(post, new_parent)
            update_fields.append("parent")
        if "tags" in applied:
            update_fields += ["cached_tags", "tag_array"]
            # re-sync tag counters with the restored tag set
            new_tags = set(post.tag_list)
            old_tags = set(snapshot["tags"].split())
            touch_tags(list(new_tags - old_tags), +1)
            touch_tags(list(old_tags - new_tags), -1)
        for field in applied:
            if field not in ("parent_id", "tags"):
                update_fields.append(field)
        post.save(update_fields=sorted(set(update_fields)))
        # the undo/redo save is itself part of the audit trail
        log_post_history(post, user, snapshot)
        return applied, denied


@transaction.atomic
def replace_post_tags(post: Post, added: set[str], removed: set[str]) -> bool:
    """Apply add/remove tag edits to a post; returns True when changed.

    The post row is re-fetched under lock: the caller's instance may be
    stale (a concurrent edit's tag_array would otherwise be clobbered
    while both sides still apply their counter deltas). The new tag set is
    written back onto the caller's instance too, so code that reads
    ``post.tag_array`` / ``post.tag_list`` afterwards (e.g. the metatag
    type-prefix pass) sees the fresh tags.
    """
    original = post
    post = Post.objects.select_for_update().get(pk=post.pk)
    current = set(post.tag_list)
    to_add = (added - current) - removed
    to_remove = (current & removed) - to_add
    if not to_add and not to_remove:
        return False

    # Moebooru TagMethods: aliases + implications apply to the full new tag
    # set at save time, so the final set can differ from the raw add/remove
    # result — counters sync off the real diff.
    final = sorted(set(canonicalize_tags((current - to_remove) | to_add)))
    final_set = set(final)
    post.tag_array = final
    post.cached_tags = " ".join(final)
    post.save(update_fields=["tag_array", "cached_tags"])
    touch_tags(list(final_set - current), +1)
    touch_tags(list(current - final_set), -1)
    # keep the caller's (unlocked) instance in step with the saved row
    original.tag_array = final
    original.cached_tags = " ".join(final)
    return True


# ---------------------------------------------------------------------------
# Pools (Moebooru pools/pools_posts + Pool::PostMethods)
# ---------------------------------------------------------------------------


class PoolAccessDeniedError(Exception):
    """Moebooru ``Pool::AccessDeniedError`` (HTTP 403)."""


class PoolPostAlreadyExistsError(Exception):
    """Moebooru ``Pool::PostAlreadyExistsError`` (HTTP 423 on add)."""


def normalize_pool_name(raw: str) -> str:
    """Moebooru ``Pool#normalize_name``: whitespace → underscores."""
    return re.sub(r"\s", "_", raw or "")


def can_user_update_pool(pool: Pool, user) -> bool:
    """Moebooru ``Pool#can_be_updated_by?`` — public pools accept edits from
    any logged-in member; private pools from their creator (or mod+).
    Anonymous users never pass (``User#has_permission?`` is false for it)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if pool.is_public:
        return True
    if pool.creator_id == user.id:
        return True
    profile = getattr(user, "profile", None)
    return profile is not None and profile.is_mod_or_higher()


#: Postgres bigint ceiling — Python ints are unbounded, but a tag string
#: like ``parent:99999999999999999999999999`` would become a DataError
#: (500) at the ORM boundary; out-of-range ids are "unknown" instead.
_BIGINT_MAX = 2 ** 63 - 1


def _safe_id(body: str) -> int | None:
    """``body`` as a bigint-safe int, else ``None`` (Moebooru's regex
    simply wouldn't have matched such values)."""
    if not (body and body.isascii() and body.isdigit()):
        return None
    stripped = body.lstrip("0") or "0"
    if len(stripped) > 19:
        return None
    value = int(stripped)
    return value if value <= _BIGINT_MAX else None


def find_pool_by_name(name: str) -> Pool | None:
    """Moebooru ``Pool.find_by_name`` — numeric → by id, else
    case-insensitive name match (names are unique)."""
    pool_id = _safe_id(name)
    if pool_id is not None:
        return Pool.objects.filter(id=pool_id).first()
    return Pool.objects.filter(name__iexact=name).first()


def pool_next_sequence(pool_id: int) -> int:
    """Moebooru ``Pool#next_sequence``: 1 + the max numeric sequence among
    active members (non-numeric sequences count as 0, like ``to_i``).

    Computed as one SQL aggregate instead of pulling every sequence into
    Python: ``substring(sequence FROM '^[0-9]{1,18}')`` is exactly
    Moebooru's leading-digit ``to_i`` (``"12abc"`` → 12, ``"abc"`` → 0),
    capped at 18 digits so the CAST cannot overflow.
    """
    from django.db import connection

    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT COALESCE(MAX(CAST(substring(sequence FROM '^[0-9]{1,18}')
                                      AS BIGINT)), 0)
            FROM pools_posts
            WHERE pool_id = %s AND active
            """,
            [pool_id],
        )
        mx = cur.fetchone()[0]
    return int(mx or 0) + 1


def update_pool_links(pool_id: int) -> None:
    """Moebooru ``Pool#update_pool_links`` — rewrite the prev/next post chain
    over the active members in natural ``(sequence, post_id)`` order.

    One set-based UPDATE with LEAD/LAG window functions instead of loading
    every member into Python: the engine computes each row's prev/next and
    only the rows that actually change are written.
    """
    with connection.cursor() as cur:
        cur.execute(
            """
            UPDATE pools_posts pp
            SET next_post_id = x.next_post_id,
                prev_post_id = x.prev_post_id
            FROM (
                SELECT id,
                       LEAD(post_id) OVER w AS next_post_id,
                       LAG(post_id) OVER w AS prev_post_id
                FROM pools_posts
                WHERE pool_id = %s AND active
                WINDOW w AS (ORDER BY sequence_sort_key, post_id)
            ) x
            WHERE pp.id = x.id
              AND (pp.next_post_id IS DISTINCT FROM x.next_post_id
                   OR pp.prev_post_id IS DISTINCT FROM x.prev_post_id)
            """,
            [pool_id],
        )


# ---------------------------------------------------------------------------
# Pool history (Moebooru pools/pools_posts versioning, flattened)
# ---------------------------------------------------------------------------

#: Pool fields recorded on pool-level history rows.
POOL_FIELDS = ("name", "description", "is_public", "is_active")


def snapshot_pool(pool: Pool) -> dict:
    return {f: getattr(pool, f) for f in POOL_FIELDS}


def log_pool_history(pool: Pool, user, *, action: str, pool_post=None,
                     previous_pool: dict | None = None,
                     previous_member: dict | None = None) -> PoolHistory | None:
    """Write one :class:`PoolHistory` row (see its docstring for the action
    vocabulary). A no-op pool update (nothing changed) writes nothing.
    Membership events carry ``*_previous`` only for the keys present in
    ``previous_member``."""
    data = {
        "pool_id": pool.id,
        "pool_name": pool.name,
        "user": user,
        "action": action,
    }
    if pool_post is not None:
        data["post_id"] = pool_post.post_id
        data["sequence"] = pool_post.sequence
        data["active"] = pool_post.active
        for f in ("post_id", "sequence", "active"):
            if previous_member and f in previous_member:
                data[f + "_previous"] = previous_member[f]
        return PoolHistory.objects.create(**data)

    if action == PoolHistory.ACTION_POOL_UPDATE:
        for f in POOL_FIELDS:
            value = getattr(pool, f)
            prev = previous_pool.get(f) if previous_pool else None
            if prev != value:
                data[f] = value
                data[f + "_previous"] = prev
        if not any(k.endswith("_previous") for k in data):
            return None
    else:
        # create / delete: record the values as they are now
        for f in POOL_FIELDS:
            data[f] = getattr(pool, f)
    return PoolHistory.objects.create(**data)


@transaction.atomic
def add_pool_post(pool: Pool, post_id: int, *, sequence=None, user=None,
                  ignore_already_exists: bool = False,
                  skip_update_pool_links: bool = False) -> None:
    """Moebooru ``Pool#add_post``.

    * a soft-removed mapping is re-activated at the given (or next) sequence;
    * an active mapping raises :class:`PoolPostAlreadyExistsError` unless
      ``ignore_already_exists`` (the import / ``pool:<n>:<seq>`` path, which
      then just re-sequences it);
    * ``post_count`` is kept live with an ``F()`` increment (Moebooru only
      has a manual ``recalculate_post_count`` — we maintain the counter);
    * the prev/next chain is rewritten unless ``skip_update_pool_links``.
    """
    if user is not None and not can_user_update_pool(pool, user):
        raise PoolAccessDeniedError

    post_id = int(post_id)
    # Serialize per-pool mutations: concurrent adds otherwise compute the
    # same next sequence and race the (pool, post) uniqueness / prev-next
    # chain.
    Pool.objects.select_for_update().get(pk=pool.pk)
    seq = str(sequence) if sequence not in (None, "") else str(pool_next_sequence(pool.id))
    pp = PoolPost.objects.filter(pool_id=pool.id, post_id=post_id).first()
    if pp is None:
        pp = PoolPost.objects.create(
            pool_id=pool.id, post_id=post_id, sequence=seq, active=True
        )
        Pool.objects.filter(id=pool.id).update(post_count=F("post_count") + 1)
        log_pool_history(pool, user, action=PoolHistory.ACTION_MEMBER_ADD, pool_post=pp)
    elif not pp.active:
        prev = {"active": False, "sequence": pp.sequence}
        PoolPost.objects.filter(id=pp.id).update(active=True, sequence=seq)
        Pool.objects.filter(id=pool.id).update(post_count=F("post_count") + 1)
        pp.refresh_from_db()
        log_pool_history(
            pool, user, action=PoolHistory.ACTION_MEMBER_ADD,
            pool_post=pp, previous_member=prev,
        )
    elif not ignore_already_exists:
        raise PoolPostAlreadyExistsError
    else:
        if pp.sequence != seq:
            prev = {"sequence": pp.sequence}
            PoolPost.objects.filter(id=pp.id).update(sequence=seq)
            pp.refresh_from_db()
            log_pool_history(
                pool, user, action=PoolHistory.ACTION_MEMBER_REORDER,
                pool_post=pp, previous_member=prev,
            )

    if not skip_update_pool_links:
        update_pool_links(pool.id)


@transaction.atomic
def remove_pool_post(pool: Pool, post_id: int, *, user=None) -> bool:
    """Moebooru ``Pool#remove_post`` — soft remove (``active = FALSE``).
    Returns True when an active mapping was deactivated."""
    if user is not None and not can_user_update_pool(pool, user):
        raise PoolAccessDeniedError
    post_id = int(post_id)
    # Same per-pool serialization as add_pool_post (the unlocked check-
    # then-decrement allowed two concurrent removes to decrement
    # post_count twice — down to negative).
    Pool.objects.select_for_update().get(pk=pool.pk)
    pp = PoolPost.objects.filter(pool_id=pool.id, post_id=post_id, active=True).first()
    if pp is None:
        return False
    prev = {"active": True, "sequence": pp.sequence}
    deactivated = PoolPost.objects.filter(id=pp.id, active=True).update(
        active=False
    )
    if deactivated:
        Pool.objects.filter(id=pool.id).update(
            post_count=Greatest(F("post_count") - 1, 0)
        )
    pp.refresh_from_db()
    log_pool_history(
        pool, user, action=PoolHistory.ACTION_MEMBER_REMOVE,
        pool_post=pp, previous_member=prev,
    )
    update_pool_links(pool.id)
    return True


@transaction.atomic
def transfer_pool_post_to_parent(pool: Pool, post_id: int, parent_id: int,
                                 *, user=None) -> None:
    """Moebooru ``Pool#transfer_post_to_parent`` (``-pool:<n>:parent``) —
    remove the child and add the parent at the child's sequence. No-op when
    the parent is not set or is already a pool member."""
    if parent_id is None:
        return
    pp = PoolPost.objects.filter(pool_id=pool.id, post_id=post_id, active=True).first()
    if pp is None:
        return
    if PoolPost.objects.filter(pool_id=pool.id, post_id=parent_id, active=True).exists():
        return
    seq = pp.sequence
    remove_pool_post(pool, post_id, user=user)
    add_pool_post(pool, parent_id, sequence=seq, user=user)


def get_pool_sample(pool_id: int):
    """Moebooru ``Pool#get_sample`` — the pool's first active, active-status
    member in natural sequence order, preferring index-shown posts (used for
    the pool index preview thumbnail)."""
    pp = (
        PoolPost.objects.filter(
            pool_id=pool_id,
            active=True,
            post__status=Post.STATUS_ACTIVE,
            post__is_held=False,
        )
        .order_by("-post__is_shown_in_index", *pool_sequence_order())
        .select_related("post")
        .first()
    )
    return pp.post if pp is not None else None


def get_pool_samples(pool_ids: list[int]) -> dict[int, Post]:
    """Bulk :func:`get_pool_sample` for the pool index page using PostgreSQL
    ``DISTINCT ON (pool_id)`` so only <= 1 winning post ID per pool crosses the
    wire instead of thousands of pool-membership rows."""
    pool_ids = list(dict.fromkeys(pool_ids))
    if not pool_ids:
        return {}
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (pp.pool_id) pp.pool_id, pp.post_id
            FROM pools_posts pp
            JOIN post p ON p.id = pp.post_id
            WHERE pp.pool_id = ANY(%s)
              AND pp.active
              AND p.status = %s
              AND NOT p.is_held
            ORDER BY
              pp.pool_id,
              p.is_shown_in_index DESC,
              pp.sequence_sort_key ASC,
              pp.post_id ASC
            """,
            [pool_ids, Post.STATUS_ACTIVE],
        )
        picks = cur.fetchall()
    if not picks:
        return {}
    posts = Post.objects.in_bulk([post_id for _, post_id in picks])
    return {pool_id: posts[post_id] for pool_id, post_id in picks if post_id in posts}


def _natural_sort_key(sequence: str) -> tuple[str, str]:
    """Python mirror of :func:`booru_core.search.pool_sequence_order`:
    (zero-padded leading digit run, remainder)."""
    m = re.match(r"^[0-9]*", sequence or "")
    digits = m.group(0)
    return (digits.zfill(18), (sequence or "")[len(digits):])


def split_pool_metatags(raw: str) -> tuple[str, list[str]]:
    """Split a raw tag string into ``(clean_tags, pool_metatags)``.

    Pool metatags (``pool:<n>[:seq]``, ``-pool:<n>[:cmd]``, spec §3.2) are
    actions, not tags — they are pulled out of the tag list before it is
    normalised, otherwise ``pool:foo`` would be stored as the literal tag
    ``pool_foo``. Tokens are lowercased first (Moebooru lowercases the whole
    tag string before metatag detection, so ``Pool:319`` works too).
    """
    tags: list[str] = []
    metas: list[str] = []
    for tok in (raw or "").replace(",", " ").split():
        tok = tok.lower()
        if re.match(r"^-?pool:", tok):
            metas.append(tok)
        else:
            tags.append(tok)
    return " ".join(tags), metas


def apply_pool_metatags(post: Post, user, metas: list[str]) -> list[str]:
    """Execute ``pool:`` / ``-pool:`` metatags from a post update (spec §3.2).

    * ``pool:<name>[:seq]`` — find the pool (numeric → by id, else
      case-insensitive name); a missing non-numeric pool is created private
      and owned by the updater; the post is added (``ignore_already_exists``
      so ``pool:1:2`` re-sequences an existing member).
    * ``-pool:<name>`` — deactivate the membership.
    * ``-pool:<name>:parent`` — remove the child and substitute its parent
      at the child's sequence (no-op when the post has no parent).

    Errors (missing pool, no permission, already exists) are swallowed,
    matching Moebooru's ``rescue … end``. Returns the list of applied
    operation descriptions (for tests; the view ignores them).
    """
    applied: list[str] = []
    for meta in metas:
        negated = meta.startswith("-")
        body = meta[1:] if negated else meta
        _, _, rest = body.partition("pool:")
        parts = rest.split(":")
        name = parts[0]
        extra = parts[1] if len(parts) > 1 else None

        pool = find_pool_by_name(name)

        if negated:
            if pool is None or not can_user_update_pool(pool, user):
                continue
            if extra == "parent":
                if post.parent_id is not None:
                    transfer_pool_post_to_parent(pool, post.id, post.parent_id,
                                                 user=user)
                    applied.append(f"-pool:{name}:parent")
            else:
                remove_pool_post(pool, post.id, user=user)
                applied.append(f"-pool:{name}")
            continue

        # positive pool:<name>[:seq]
        norm_name = normalize_pool_name(name)
        if not norm_name or len(norm_name) > 255:
            continue
        if extra is not None:
            extra = extra[:255]
        if pool is None and not name.isdigit():
            from django.db import IntegrityError as _IntegrityError

            created = False
            # SAVEPOINT: a create lost to a concurrent unique-name race
            # aborts only the savepoint. Catching the IntegrityError in
            # the outer transaction would leave the whole transaction
            # aborted, so the fallback lookup below would raise
            # TransactionManagementError instead of reusing the winner.
            try:
                with transaction.atomic():
                    pool = Pool.objects.create(
                        name=norm_name,
                        is_public=False,
                        creator=user,
                    )
                created = True
            except _IntegrityError:
                # concurrent auto-create of the same pool name (unique):
                # reuse the winner (they log the create)
                pool = find_pool_by_name(name)
            if created:
                log_pool_history(
                    pool, user, action=PoolHistory.ACTION_POOL_CREATE
                )
        if pool is None or not can_user_update_pool(pool, user):
            continue
        try:
            add_pool_post(
                pool, post.id, sequence=extra, user=user,
                ignore_already_exists=True,
            )
        except PoolPostAlreadyExistsError:
            continue
        applied.append(f"pool:{meta.split('pool:', 1)[1]}")
    return applied


@transaction.atomic
def pool_zip_members(pool_id: int) -> list:
    """Moebooru ``Pool#get_zip_data`` member set: active memberships in pool
    order (nat_sort sequence, post_id) with their posts; deleted posts are
    skipped."""
    pps = (
        PoolPost.objects.filter(pool_id=pool_id, active=True)
        .select_related("post")
        .order_by(*pool_sequence_order())
    )
    return [
        (pp, pp.post)
        for pp in pps
        if pp.post.status != Post.STATUS_DELETED
    ]


@transaction.atomic
def copy_pool(old_pool: Pool, user, name: str | None = None) -> Pool:
    """Moebooru ``PoolController#copy`` — a new pool (contributor+) with the
    old pool's description and all members re-added at the same sequences.

    One transaction, constant round-trips: the old per-member
    ``add_pool_post`` loop cost ~5 queries per post (pool row lock,
    next-sequence probe, membership probe, create, count update) for a
    brand-new pool where none of that contention handling can trigger.
    The audit trail keeps one ``MEMBER_ADD`` row per member.
    """
    # Moebooru: name ||= "#{old.name} (copy)" (raw name, then normalised);
    # is_public keeps the model default (true).
    new_name = name if name is not None else f"{old_pool.name} (copy)"
    new_pool = Pool.objects.create(
        name=normalize_pool_name(new_name),
        description=old_pool.description,
        creator=user,
    )
    log_pool_history(new_pool, user, action=PoolHistory.ACTION_POOL_CREATE)
    # active members only — a soft-removed post is gone from the pool,
    # copying must not resurrect it
    members = list(
        old_pool.pool_posts.filter(active=True)
        .order_by(*pool_sequence_order())
        .values_list("post_id", "sequence")
    )
    if members:
        PoolPost.objects.bulk_create([
            PoolPost(pool_id=new_pool.id, post_id=post_id, sequence=sequence,
                     active=True)
            for post_id, sequence in members
        ])
        Pool.objects.filter(id=new_pool.id).update(
            post_count=F("post_count") + len(members))
        PoolHistory.objects.bulk_create([
            PoolHistory(pool_id=new_pool.id, pool_name=new_pool.name,
                        user=user, action=PoolHistory.ACTION_MEMBER_ADD,
                        post_id=post_id, sequence=sequence, active=True)
            for post_id, sequence in members
        ])
    update_pool_links(new_pool.id)
    new_pool.refresh_from_db()
    return new_pool


# ---------------------------------------------------------------------------
# Wiki (Moebooru ``wiki_pages`` / ``wiki_page_versions``)
# ---------------------------------------------------------------------------

#: Wiki fields that produce a version row when they change (Moebooru
#: ``WikiPageVersion#diff``: body, title, is_locked).
WIKI_VERSIONED_FIELDS = ("title", "body", "is_locked")


def normalize_wiki_title(raw: str | None) -> str:
    """Moebooru ``WikiPage#normalize_title``: spaces → ``_``, lowercase."""
    return (raw or "").strip().replace(" ", "_").lower()


def find_wiki_page(title: str | None) -> WikiPage | None:
    """Moebooru ``WikiPage.find_page(title)`` (current version).

    Lookup is case-insensitive and space/underscore-insensitive because
    titles are stored normalized.
    """
    if not (title or "").strip():
        return None
    return WikiPage.objects.filter(title=normalize_wiki_title(title)).first()


def get_wiki_page_version(page: WikiPage, version: int) -> WikiPageVersion | None:
    return page.versions.filter(version=version).first()


class WikiPageError(Exception):
    """A user-facing wiki failure (views surface it as an error page)."""


def save_wiki_page(page: WikiPage, *, allow_locked: bool = False) -> WikiPageVersion | None:
    """Moebooru ``WikiPage#save`` (acts_as_versioned_rails3).

    * create  → ``version = 1``, a version row is always written;
    * update  → ``version`` increments and a version row is written only
      when a versioned field actually changed (a no-op save writes no
      history, exactly like Moebooru's ``ensure_changed``);

    ``allow_locked=False`` (the member-facing edit/revert/artist-notes
    paths) re-checks the page lock *under the row lock*: the caller's
    ``is_locked`` check ran on a pre-lock read, so a mod locking the
    page between that read and this write must win — Moebooru's
    ``wiki#update`` refuses a locked page for everyone (a mod unlocks,
    edits, re-locks). Mod-only actions that may legitimately touch a
    locked page (rename, the lock/unlock toggles) pass
    ``allow_locked=True``. Raises :class:`WikiPageError` otherwise.

    Returns the version row (or None when nothing versioned changed).
    """
    # Lock the row: a concurrent save bumping the version between our
    # read and write used to collide on the unique (page, version)
    # snapshot after the page was already saved.
    with transaction.atomic():
        if page._state.adding:
            page.version = 1
            changed = True
        else:
            fresh = WikiPage.objects.select_for_update().get(pk=page.pk)
            # Compare the *normalised* title: page.save() normalises it
            # (spaces → _, lowercase), so comparing the raw in-memory
            # title first flagged "My Title" vs stored "my_title" as a
            # change and wrote a spurious no-op version row.
            page.normalize_title()
            if (
                fresh.is_locked and not allow_locked
                and (page.title != fresh.title or page.body != fresh.body)
            ):
                raise WikiPageError("Page is locked")
            changed = any(
                getattr(fresh, f) != getattr(page, f)
                for f in WIKI_VERSIONED_FIELDS
            )
            if changed:
                page.version = fresh.version + 1
        page.save()
        snapshot = None
        if changed:
            snapshot = WikiPageVersion.objects.create(
                wiki_page=page,
                user=page.user,
                title=page.title,
                body=page.body,
                is_locked=page.is_locked,
                version=page.version,
            )
    return snapshot


def revert_wiki_page(
    page: WikiPage, version: int, *, allow_locked: bool = False
) -> WikiPageVersion | None:
    """Moebooru ``WikiPage#revert_to`` — restore a snapshot's title/body;
    the revert itself is saved as the next version (so it appears in
    history). Never restores ``is_locked`` from historical snapshots so a
    regular member cannot re-lock an unlocked page."""
    snapshot = page.versions.filter(version=version).first()
    if snapshot is None:
        return None
    page.title = snapshot.title
    page.body = snapshot.body
    return save_wiki_page(page, allow_locked=allow_locked)


def wiki_page_change(current: WikiPageVersion, previous: WikiPageVersion | None) -> str:
    """Moebooru ``WikiHelper#page_change`` — the history page's Changes cell.

    Compares version ``current`` against the older ``previous`` (or the
    "before version 1" state when None). Returns an HTML-safe string.
    """
    import html as _html

    if previous is None and current.version == 1:
        return "first version"
    if previous is None:
        return "no change"

    parts: list[str] = []
    if current.body != previous.body:
        parts.append("content update")
    if current.title != previous.title:
        parts.append(
            "page rename ({a} ← {b})".format(
                a=_html.escape(current.title.replace("_", " ")),
                b=_html.escape(previous.title.replace("_", " ")),
            )
        )
    if current.is_locked != previous.is_locked:
        parts.append("page lock" if current.is_locked else "page unlock")
    return ", ".join(parts) if parts else "no change"


# ---------------------------------------------------------------------------
# Forum (Moebooru ``forum_posts`` — flat topics/replies table)
# ---------------------------------------------------------------------------

from booru_core.models import ForumPost  # noqa: E402


class ForumError(Exception):
    """A rejected forum mutation (message is user-facing)."""


def create_forum_post(*, creator, title: str = "", body: str = "",
                      parent_id: int | None = None) -> ForumPost:
    """Moebooru ``ForumController#create`` + model validations.

    * topic (``parent_id`` None/0): a non-blank ``title`` and a non-blank
      ``body`` are required (Moebooru ``validate_title``);
    * reply: only ``body`` is required; the topic must exist and be
      unlocked (Moebooru ``validate_lock``: "Thread is locked");
    * a reply bumps the topic's ``updated_at``/``response_count``/
      ``last_updated_by`` (Moebooru ``ParentMethods``).

    Raises :class:`ForumError` with the user-facing message.
    """
    title = (title or "").strip()
    body = (body or "").strip()
    if not body:
        raise ForumError("You need to enter a body")

    with transaction.atomic():
        if parent_id in (None, 0):
            if not title:
                raise ForumError("Title is missing")
            if len(title) > 255:
                raise ForumError("Title is too long (max 255 characters)")
            topic = ForumPost(
                title=title,
                body=body,
                creator=creator,
                last_updated_by=creator,
                response_count=0,
            )
            topic.save()
            from django.core.cache import cache

            transaction.on_commit(lambda: cache.delete("youjo:forum_latest"))
            return topic

        topic = ForumPost.objects.select_for_update().filter(id=parent_id).first()
        if topic is None or topic.parent_id is not None:
            raise ForumError("Topic not found")
        if topic.is_locked:
            raise ForumError("Thread is locked")
        reply = ForumPost(title="", body=body, creator=creator, parent=topic)
        reply.save()
        # Queryset .update() bypasses auto_now, so bump updated_at
        # explicitly (Moebooru's AR update does this implicitly).
        ForumPost.objects.filter(id=topic.id).update(
            response_count=topic.response_count + 1,
            last_updated_by=creator,
            updated_at=timezone.now(),
        )
        from django.core.cache import cache

        transaction.on_commit(lambda: cache.delete("youjo:forum_latest"))
        return reply


def delete_forum_post(post: ForumPost) -> int:
    """Moebooru ``ForumController#destroy`` bookkeeping.

    Deletes the post and, for replies, decrements the topic's
    ``response_count`` (Moebooru ``update_parent_on_destroy``).
    Returns the topic id to redirect to (the index when the post itself
    was a topic).
    """
    if post.is_parent:
        target = 0
        post.delete()
    else:
        target = post.parent_id
        post.delete()
        # Floor the decrement in SQL: a stale Python read of
        # response_count used to let concurrent replies/deletes corrupt
        # the counter.
        ForumPost.objects.filter(id=target).update(
            response_count=Greatest(F("response_count") - 1, 0),
            updated_at=timezone.now(),
        )
    from django.core.cache import cache

    cache.delete("youjo:forum_latest")
    return target


# ---------------------------------------------------------------------------
# User invites (Moebooru user#invites)
# ---------------------------------------------------------------------------


class NoInvitesError(Exception):
    """Moebooru ``User::NoInvites`` — the member has no invites to spend."""


class AccountNotFoundError(Exception):
    """Moebooru ``ActiveRecord::RecordNotFound`` — no such member."""


class HasNegativeRecordError(Exception):
    """Moebooru ``User::HasNegativeRecord`` — a mod+ has filed a negative
    record against the invitee; only an admin may still vouch for them."""


class InvalidInviteLevelError(Exception):
    """A hand-crafted invite level that is not a strict raise: below
    member, equal to (or below) the invitee's current level, or a
    self-invite. (Moebooru's ``level.to_i`` pass-through is a parity
    quirk, not a feature — it allowed demoting mods via a crafted form.)"""


def invite_user(inviter, name: str, level: int) -> None:
    """Moebooru ``User#invite!`` — a janitor+ vouches for an existing member:
    the member's level is raised and the inviter spends one invite.

    Moebooru parity, quirk and all:

    * the level is capped at Contributor — whatever the form sends, an
      invite can never mint a janitor/mod/admin;
    * any level *below* Contributor passes through unchanged, so a
      hand-crafted POST could even demote the invitee (Moebooru
      ``level.to_i`` semantics live in the view);
    * inviting *to* Contributor approves all of the inviter's own pending
      posts (their moderation queue clears);
    * a negative record filed by a mod+ blocks the invite unless the
      inviter is an admin;
    * the invitee's level/invited_by and the inviter's ``invite_count``
      are written in one transaction.

    ``invite_count`` is admin-maintained (Moebooru migrations 011/091); no
    app code grants it.
    """
    inviter_profile = inviter.profile
    if inviter_profile.invite_count <= 0:
        raise NoInvitesError()

    if level >= LEVEL_CONTRIBUTOR:
        level = LEVEL_CONTRIBUTOR

    invitee = (
        User.objects.filter(username__iexact=name)
        .select_related("profile")
        .first()
    )
    if invitee is None:
        raise AccountNotFoundError()

    # An invite *raises* a member; a hand-crafted level used to pass
    # through unchecked and could demote a janitor/mod/admin to 0 (or
    # self-invite to trigger the inviter-post approval). Only strictly
    # higher member levels are admissible.
    if level < LEVEL_MEMBER:
        raise InvalidInviteLevelError()
    if invitee.id == inviter.id:
        raise InvalidInviteLevelError()
    if level <= invitee.profile.level:
        raise InvalidInviteLevelError()

    if (
        not inviter_profile.is_admin_or_higher()
        and UserRecord.objects.filter(
            user=invitee,
            is_positive=False,
            record_by__profile__level__gte=LEVEL_MOD,
        ).exists()
    ):
        raise HasNegativeRecordError()

    with transaction.atomic():
        # Lock the invitee's profile row and re-validate under the lock:
        # the ``level <= invitee.profile.level`` check above is a TOCTOU —
        # a concurrent promotion between that check and the write used to
        # be clobbered back down to Contributor.
        invitee_profile = (
            UserProfile.objects.select_for_update()
            .filter(user=invitee)
            .first()
        )
        if invitee_profile is None or level <= invitee_profile.level:
            raise InvalidInviteLevelError()
        if level == LEVEL_CONTRIBUTOR:
            _approve_inviter_posts(inviter)
        invitee_profile.level = level
        invitee_profile.invited_by = inviter
        invitee_profile.save(update_fields=["level", "invited_by"])
        # Conditional decrement (invite_count > 0 in the WHERE): the
        # pre-check above is outside this transaction, so without the
        # guard two concurrent invites could both spend the last invite.
        spent = UserProfile.objects.filter(
            pk=inviter_profile.pk, invite_count__gt=0
        ).update(invite_count=F("invite_count") - 1)
        if not spent:
            raise NoInvitesError()


def _approve_inviter_posts(inviter) -> None:
    """Moebooru ``post.approve!`` for the inviter's held posts: pending →
    active with the inviter as approver and the flag resolved (youjo's
    status model equates "held" with ``pending``).

    Two batched UPDATEs instead of 3 round-trips per post."""
    ids = list(
        Post.objects.filter(creator=inviter, status=Post.STATUS_PENDING)
        .values_list("id", flat=True)
    )
    if not ids:
        return
    Flag.objects.filter(post_id__in=ids).update(is_resolved=True)
    Post.objects.filter(id__in=ids).update(
        status=Post.STATUS_ACTIVE, approver=inviter
    )
    from booru_ui.middleware import invalidate_mod_pending_cache

    transaction.on_commit(invalidate_mod_pending_cache)


# ---------------------------------------------------------------------------
# Inline images (Moebooru InlineController)
# ---------------------------------------------------------------------------

#: Moebooru CONFIG["inline_sample_width/height"] — the fit-box for inline
#: image samples (posts use the 1280 px long edge instead).
INLINE_SAMPLE_BOX = (800, 600)

#: Source-fetch timeout (Moebooru uses its default Danbooru HTTP timeout).
INLINE_SOURCE_TIMEOUT = 20

#: _gc_inline_media never unlinks a file written within this window — see
#: its docstring (guards the write-file-before-row-create race).
_GC_INLINE_GRACE = 60.0


class InlineError(Exception):
    """A user-facing inline failure (views surface it as a notice/error)."""


class InlineImageError(InlineError):
    """Adding an image failed (bad file/source, duplicate in the group,
    or the per-user image caps)."""


def _inline_env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _inline_max_group_images() -> int:
    """Images per group — bounds the edit page and the forum/wiki
    embeds that render one (INLINE_MAX_GROUP_IMAGES, 100)."""
    return _inline_env_int("INLINE_MAX_GROUP_IMAGES", 100)


def _inline_max_user_images() -> int:
    """Total images across a user's groups (INLINE_MAX_USER_IMAGES, 500)."""
    return _inline_env_int("INLINE_MAX_USER_IMAGES", 500)


def _inline_max_user_bytes() -> int:
    """Total stored bytes across a user's groups (INLINE_MAX_USER_BYTES,
    2 GiB). The per-file size cap alone would let an account accumulate
    unbounded disk (256 MiB per upload, no total)."""
    return _inline_env_int("INLINE_MAX_USER_BYTES", 2 * 1024 ** 3)


def _inline_file_size(md5: str, ext: str) -> int:
    """Bytes of a stored inline original (0 when unreadable — quota
    accounting treats a missing file as contributing nothing)."""
    path = Path(settings.MEDIA_ROOT) / f"inline/image/{md5[:2]}/{md5}.{ext}"
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _inline_quota_totals(user) -> tuple[int, int]:
    """(image count, stored bytes) over all of ``user``'s groups — one
    aggregate query. Shared files are counted once per referencing row
    (a conservative double-count for quota purposes)."""
    from booru_core.models import InlineImage

    agg = (InlineImage.objects
           .filter(inline__user=user)
           .aggregate(n=Count("id"), b=Coalesce(Sum("file_size"), Value(0))))
    return int(agg["n"] or 0), int(agg["b"] or 0)


def can_manage_inline(user, inline) -> bool:
    """Moebooru ``User#has_permission?(inline)``: mods and higher, or the
    owner (anonymous is never permitted)."""
    profile = getattr(user, "profile", None)
    if profile is None:
        return False
    if profile.is_mod_or_higher():
        return True
    return bool(user) and inline.user_id == user.id


def create_inline(user) -> "Inline":
    """Moebooru ``inline#create``: reuse the user's existing empty group
    (the one the "Create" button keeps landing on), else make a new one."""
    from django.db.models import Count

    from booru_core.models import Inline

    empty = (
        Inline.objects.filter(user=user)
        .annotate(n=Count("inline_images"))
        .filter(n=0)
        .first()
    )
    if empty is not None:
        return empty
    return Inline.objects.create(user=user)


def _materialize_upload(uploaded_file) -> tuple[str, str | None]:
    """Return (path_on_disk, tmp_name_or_None) for a Django upload.

    Streams to a temp file capped at ``MAX_IMAGE_SIZE`` — the app must
    not trust the reverse proxy's upload limit (see
    :func:`booru_media.ingest._materialize`); the partial file is
    removed when the cap trips."""
    from booru_media.download import MAX_IMAGE_SIZE

    f = uploaded_file.file
    name = getattr(f, "name", None)
    if name and os.path.exists(name):
        try:
            disk_size = os.path.getsize(name)
        except OSError:
            disk_size = None
        declared_size = getattr(uploaded_file, "size", None)
        size = max(s for s in (disk_size, declared_size, 0) if s is not None)
        if size > MAX_IMAGE_SIZE:
            raise InlineImageError(
                f"file is too large ({size} bytes, max {MAX_IMAGE_SIZE})"
            )
        return name, None
    fd, tmp_name = tempfile.mkstemp(prefix="youjo_inline_", suffix=".bin")
    try:
        with os.fdopen(fd, "wb") as out:
            written = 0
            for chunk in uploaded_file.chunks():
                written += out.write(chunk)
                if written > MAX_IMAGE_SIZE:
                    raise InlineImageError(
                        f"file is too large ({written} bytes, "
                        f"max {MAX_IMAGE_SIZE})"
                    )
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return tmp_name, tmp_name


def _download_source(source: str, dest_path: str) -> None:
    """Moebooru ``InlineImage#download_source``: fetch the URL. Moebooru's
    guard only admits ``http://`` (its regex) — that check stays in
    :func:`add_inline_image` for parity; youjo additionally routes the
    fetch through :mod:`booru_media.httpfetch` so non-global target
    addresses (loopback, RFC 1918, link-local metadata endpoints, ...)
    are rejected on the request and every redirect hop. Moebooru's own
    ``Danbooru.http_get_streaming`` has no such guard."""
    from booru_media import httpfetch
    from booru_media.download import MAX_IMAGE_SIZE

    httpfetch.fetch_url_to_file(
        source, dest_path, timeout=INLINE_SOURCE_TIMEOUT,
        user_agent="youjo (inline image fetch)", max_size=MAX_IMAGE_SIZE)


def add_inline_image(inline, user, *, file=None, source: str | None = None):
    """Moebooru ``inline#add_image``: add an image by upload or http://
    source URL.

    The image is deduplicated *per group* by md5 before any decoding work
    (Moebooru checks on create, after the move; the stored file is
    byte-identical either way) and processed with the inline sample box.
    Raises :class:`InlineImageError` for bad input (views render it as a
    form error, Moebooru ``respond_to_error`` parity).

    youjo adds per-user caps Moebooru lacks (open registration + no caps
    = unbounded disk/rows per account): per-group image count, per-user
    image count, per-user stored bytes — env-tunable (see
    ``_inline_max_group_images`` and friends).
    """
    from booru_core.models import InlineImage
    from booru_media.processor import (
        RASTER_EXTS,
        UnsupportedImageError,
        md5_file,
        process_source,
        sniff_extension,
    )

    src_path: str | None = None
    tmp_name: str | None = None
    try:
        if file is not None and getattr(file, "size", 0) > 0:
            src_path, tmp_name = _materialize_upload(file)
        elif source:
            source = source.strip()
            # Moebooru's guard admits only http://; youjo accepts https://
            # as well (plaintext http exposes the fetch to MitM and most
            # real sources are https — the SSRF guard in httpfetch is the
            # real safety boundary).
            if not source.startswith(("http://", "https://")):
                raise InlineImageError("source must be an http(s):// URL")
            fd, tmp_name = tempfile.mkstemp(prefix="youjo_inline_src_", suffix=".bin")
            os.close(fd)
            src_path = tmp_name
            import http.client

            try:
                _download_source(source, src_path)
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                socket.timeout,
                TimeoutError,
                OSError,
                ValueError,
            ) as exc:
                raise InlineImageError(f"source couldn't be opened: {exc}")
        else:
            raise InlineImageError("no file received")

        with open(src_path, "rb") as fh:
            ext = sniff_extension(fh.read(32))
        # Moebooru accepts jpg/png/gif for inlines; youjo modernizes the
        # allow-list to the post raster set (webp/tiff/avif/bmp included),
        # but video containers have no place in a forum body.
        if ext is None or ext not in RASTER_EXTS:
            raise InlineImageError(
                "file is an invalid content type: " + (ext or "unknown")
            )
        md5 = md5_file(src_path)

        sibling = InlineImage.objects.filter(inline=inline, md5=md5).first()
        if sibling is not None:
            raise InlineImageError(f"#{sibling.sequence} already exists.")

        # Cheap pre-check before decoding/writing media so over-quota accounts
        # cannot burn CPU/disk (authoritative check still runs under lock below).
        pre_group_count = InlineImage.objects.filter(inline=inline).count()
        if pre_group_count >= _inline_max_group_images():
            raise InlineImageError(
                f"group is full ({pre_group_count} images, max "
                f"{_inline_max_group_images()})"
            )
        pre_owner = User.objects.filter(pk=inline.user_id).first()
        if pre_owner is not None:
            pre_images, pre_bytes = _inline_quota_totals(pre_owner)
            if pre_images + 1 > _inline_max_user_images():
                raise InlineImageError(
                    f"image limit reached ({_inline_max_user_images()} "
                    f"images per user)"
                )
            if pre_bytes >= _inline_max_user_bytes():
                raise InlineImageError(
                    f"storage limit reached "
                    f"({_inline_max_user_bytes()} bytes per user)"
                )

        proc = process_source(
            src_path, settings.MEDIA_ROOT, md5=md5, ext=ext,
            sample_box=INLINE_SAMPLE_BOX, subdir="inline/",
        )
    except UnsupportedImageError as exc:
        raise InlineImageError(str(exc))
    except Exception as exc:
        import pyvips

        if isinstance(exc, pyvips.Error):
            raise InlineImageError(f"image could not be decoded: {exc}") from exc
        raise
    finally:
        if tmp_name is not None and os.path.exists(tmp_name):
            os.unlink(tmp_name)

    # Quota checks and the sequence allocation run in one transaction:
    # the owner's user row is locked so concurrent adds can't slip past
    # the per-user count/byte caps, and the inline row is locked so the
    # sequence max is read under lock — Moebooru's unlocked max+1 let
    # two concurrent adds mint the same sequence, which breaks the edit
    # UI's (sequence, id) ordering and renumber's dense 1..N invariant.
    # Lock order is user → inline everywhere (copy_inline takes only the
    # user lock) so the pair can't deadlock.
    from booru_core.models import Inline

    try:
        with transaction.atomic():
            try:
                owner = User.objects.select_for_update().get(
                    pk=inline.user_id)
                locked_inline = Inline.objects.select_for_update().get(
                    pk=inline.pk)
            except (User.DoesNotExist, Inline.DoesNotExist):
                raise InlineImageError("image group no longer exists")
            group_count = (
                InlineImage.objects.filter(inline=locked_inline).count()
            )
            if group_count >= _inline_max_group_images():
                raise InlineImageError(
                    f"group is full ({group_count} images, max "
                    f"{_inline_max_group_images()})")
            total_images, total_bytes = _inline_quota_totals(owner)
            file_size = _inline_file_size(proc.md5, proc.ext.lstrip("."))
            if total_images + 1 > _inline_max_user_images():
                raise InlineImageError(
                    f"image limit reached ({_inline_max_user_images()} "
                    f"images per user)")
            if total_bytes + file_size > _inline_max_user_bytes():
                raise InlineImageError(
                    f"storage limit reached "
                    f"({_inline_max_user_bytes()} bytes per user)")
            max_seq = (
                InlineImage.objects.filter(inline=locked_inline)
                .aggregate(m=Max("sequence"))["m"]
                or 0
            )
            # dedup (same file already in this group) is the sibling
            # check above — Moebooru parity: an application-level
            # guard, no DB constraint (a hard (inline, md5) unique would
            # break crop's md5 overwrite).
            return InlineImage.objects.create(
                inline=locked_inline,
                sequence=max_seq + 1,
                md5=proc.md5,
                file_ext=proc.ext.lstrip("."),
                width=proc.width,
                height=proc.height,
                sample_width=proc.sample_width,
                sample_height=proc.sample_height,
                file_size=file_size,
            )
    except Exception:
        # Only unlink files when no other InlineImage row references this md5
        # (another user's inline group may legitimately share the same file).
        if not InlineImage.objects.filter(md5=proc.md5).exists():
            from booru_media.processor import cleanup_stored_media

            cleanup_stored_media(settings.MEDIA_ROOT, proc.md5, proc.ext,
                                 subdir="inline/")
        raise


def _gc_inline_files(md5: str, file_ext: str) -> None:
    """Grace-aware unlink of one md5's stored files. No reference
    check — the caller establishes the md5 is unreferenced."""
    root = Path(settings.MEDIA_ROOT)
    now = time.time()
    for rel in (
        f"inline/image/{md5[:2]}/{md5}.{file_ext}",
        f"inline/sample/{md5[:2]}/{md5}.webp",
        f"inline/preview/{md5[:2]}/{md5}.webp",
    ):
        path = root / rel
        try:
            if now - path.stat().st_mtime < _GC_INLINE_GRACE:
                continue
            path.unlink()
        except FileNotFoundError:
            pass


def _gc_inline_media(md5: str, file_ext: str) -> None:
    """Moebooru ``InlineImage#delete_file``: images share files by md5
    (copies/crops), so the on-disk files go only when the last
    ``InlineImage`` referencing the md5 disappears.

    Inline media lives under its own ``inline/`` prefix (see
    ``InlineImage.file_path``), so this can never touch a Post's files
    even when a post and an inline hold the same md5 (Moebooru's shared
    namespace let an inline delete unlink a live post's image).

    The ``exists()`` check and the unlink are not atomic: a concurrent
    ``add_inline_image``/crop can write a file with this md5 *before* its
    row lands, so a GC racing that window would unlink the file the
    in-flight request is about to reference. Files written within the
    last ``_GC_INLINE_GRACE`` seconds are skipped — the next GC pass
    reclaims them (Moebooru's unguarded GC orphans on the same race;
    youjo bounds the orphan window instead of widening it).
    """
    from booru_core.models import InlineImage

    if InlineImage.objects.filter(md5=md5).exists():
        return
    _gc_inline_files(md5, file_ext)


def _gc_orphan_crops(crops: list[tuple[str, str]]) -> None:
    """Crop-failure cleanup: a rolled-back crop restores the old md5s,
    so the re-encodes already written are orphaned — unlink them.
    Skip an md5 a row now references (a concurrent add/copy committed a
    row with the same md5 between our write and this cleanup; unlinking
    it would orphan that live row)."""
    from booru_core.models import InlineImage
    from booru_media.processor import cleanup_stored_media

    for md5, ext in crops:
        if InlineImage.objects.filter(md5=md5).exists():
            continue
        cleanup_stored_media(settings.MEDIA_ROOT, md5, ext,
                             subdir="inline/")


def delete_inline_image(image) -> None:
    """Moebooru ``inline#delete_image`` + the file GC."""
    md5, ext = image.md5, image.file_ext
    image.delete()
    _gc_inline_media(md5, ext)


def delete_inline(inline) -> None:
    """Moebooru ``inline#delete``: the group and its image rows go
    together — one CASCADE statement (the port paid one DELETE per
    image), then the media files of md5s no remaining row references
    are GC'd (one combined reference query, not one exists() per
    image; the grace window still applies per file)."""
    from booru_core.models import InlineImage

    md5s = list(inline.inline_images.values_list("md5", "file_ext"))
    inline.delete()  # CASCADE removes the image rows
    if md5s:
        still_referenced = set(
            InlineImage.objects
            .filter(md5__in=[m for m, _ in md5s])
            .values_list("md5", flat=True)
        )
        for md5, ext in md5s:
            if md5 not in still_referenced:
                _gc_inline_files(md5, ext)


def renumber_inline_sequences(inline) -> None:
    """Moebooru ``Inline#renumber_sequences``: dense 1..N in the current
    (sequence, id) order — the edit UI's move up/down only swaps two
    sequences, so gaps/duplicates can exist until a save.

    The rows are re-queried (Moebooru ``inline.reload`` first): the
    caller's prefetched association still holds the pre-update order.
    One bulk UPDATE (Moebooru loops one UPDATE per image).
    """
    from booru_core.models import InlineImage

    changed = []
    for number, image in enumerate(
            InlineImage.objects.filter(inline_id=inline.id)
            .order_by("sequence", "id"),
            start=1):
        if image.sequence != number:
            image.sequence = number
            changed.append(image)
    if changed:
        InlineImage.objects.bulk_update(changed, fields=["sequence"])


def update_inline(inline, description: str,
                  image_updates: dict[int, dict]) -> None:
    """Moebooru ``inline#update``: the group description plus per-image
    description/sequence, then renumber. ``image_updates`` maps image id
    to the posted fields.

    Per-image values are collected and written with one ``bulk_update``
    (the port used one UPDATE per image); no-op saves are skipped — the
    old per-image ``save(update_fields=[...])`` never touched
    ``updated_at`` (auto_now is skipped unless listed), so the DB state
    is identical.
    """
    from booru_core.models import InlineImage

    inline.description = description
    inline.save(update_fields=["description"])
    changed = []
    for image in inline.inline_images.all():
        posted = image_updates.get(image.id)
        if not posted:
            continue
        changed_any = False
        if "description" in posted and posted["description"] != image.description:
            image.description = posted["description"]
            changed_any = True
        if "sequence" in posted:
            # out-of-bounds values are ignored (a 30-digit "sequence"
            # would be a DataError on the PositiveIntegerField); the
            # renumber pass below makes sane bounds safe
            try:
                sequence = int(str(posted["sequence"]).strip() or 0)
            except ValueError:
                sequence = None
            if sequence is not None and not 1 <= sequence <= 10_000:
                sequence = None
            if sequence is not None and sequence != image.sequence:
                image.sequence = sequence
                changed_any = True
        if changed_any:
            changed.append(image)
    if changed:
        InlineImage.objects.bulk_update(changed, fields=["description", "sequence"])
    renumber_inline_sequences(inline)


def copy_inline(source_inline, user):
    """Moebooru ``inline#copy``: a new group owned by the user with copies
    of every image — the media files are shared via md5, so this is
    metadata-only (Moebooru copies the rows in a transaction).

    The copy counts against the target user's per-user caps just like an
    add would (Moebooru has no caps — copying would otherwise be a
    bypass of them), so an over-quota copy fails before writing rows.
    The user row lock makes the check-and-copy atomic, like add.
    """
    from booru_core.models import Inline, InlineImage

    with transaction.atomic():
        try:
            locked_user = User.objects.select_for_update().get(pk=user.pk)
        except User.DoesNotExist:
            raise InlineImageError("user no longer exists")
        source_images = list(
            InlineImage.objects.filter(inline=source_inline))
        if len(source_images) > _inline_max_group_images():
            raise InlineImageError(
                f"can't copy a group with {len(source_images)} images "
                f"(max {_inline_max_group_images()})")
        total_images, total_bytes = _inline_quota_totals(locked_user)
        if total_images + len(source_images) > _inline_max_user_images():
            raise InlineImageError(
                f"image limit reached ({_inline_max_user_images()} "
                f"images per user)")
        added_bytes = sum(image.file_size for image in source_images)
        if total_bytes + added_bytes > _inline_max_user_bytes():
            raise InlineImageError(
                f"storage limit reached "
                f"({_inline_max_user_bytes()} bytes per user)")
        new_inline = Inline.objects.create(
            user=user, description=source_inline.description
        )
        # one INSERT for the whole group (N creates paid N round trips)
        InlineImage.objects.bulk_create([
            InlineImage(
                inline=new_inline,
                sequence=image.sequence,
                md5=image.md5,
                file_ext=image.file_ext,
                width=image.width,
                height=image.height,
                sample_width=image.sample_width,
                sample_height=image.sample_height,
                description=image.description,
                file_size=image.file_size,
            )
            for image in source_images
        ])
    return new_inline


def crop_inline(inline, *, top: float, bottom: float,
                left: float, right: float) -> None:
    """Moebooru ``Inline#crop``: crop every image in the group to the same
    normalised region. Each image gets a new md5 (the cropped re-encode),
    the pre-crop files are GC'd, and description/sequence are preserved.

    Validation is all-or-nothing (Moebooru checks before touching any
    image): each coordinate in [0, 1] and top < bottom, left < right.
    """
    if not (0 <= top <= 1 and 0 <= bottom <= 1
            and 0 <= left <= 1 and 0 <= right <= 1):
        raise InlineError("error")
    if top >= bottom or left >= right:
        raise InlineError("error")

    from booru_media.processor import crop_to_region

    media_root = Path(settings.MEDIA_ROOT)
    images = list(inline.inline_images.all())

    # Phase 1: generate every crop before touching any row. A failed
    # image orphans only its own crops (cleaned up below), and no row
    # lock is held while decoding/re-encoding — the old single-phase
    # loop held image N's row lock across image N+1's crop_to_region.
    crops: list[tuple] = []
    try:
        for image in images:
            src = media_root / image.file_path
            if not src.is_file():
                raise InlineError("crop: source file not found")
            crops.append((image, crop_to_region(
                src, media_root,
                left=left, top=top, right=right, bottom=bottom,
                subdir="inline/",
            )))
    except Exception:
        _gc_orphan_crops([(proc.md5, proc.ext) for _, proc in crops])
        raise

    # Phase 2: one short transaction swaps every md5.
    try:
        with transaction.atomic():
            stale: list[tuple[str, str]] = []
            for image, proc in crops:
                old_md5, old_ext = image.md5, image.file_ext
                image.md5 = proc.md5
                image.file_ext = proc.ext.lstrip(".")
                image.width = proc.width
                image.height = proc.height
                image.sample_width = proc.sample_width
                image.sample_height = proc.sample_height
                # keep the byte quota accurate (the cropped re-encode is
                # bounded by the original's pixel count, and the
                # pre-crop file is GC'd — no quota recheck here)
                image.file_size = _inline_file_size(
                    proc.md5, proc.ext.lstrip("."))
                image.save(update_fields=[
                    "md5", "file_ext", "width", "height",
                    "sample_width", "sample_height", "file_size",
                ])
                stale.append((old_md5, old_ext))
            # The pre-crop files go only after the row updates commit: a
            # rollback would restore the old md5s and a pre-commit unlink
            # would orphan the restored rows.
            if stale:
                transaction.on_commit(
                    lambda: [_gc_inline_media(m, e) for m, e in stale])
    except Exception:
        # the rollback restored the old md5s — the re-encodes are now
        # unreferenced
        _gc_orphan_crops([(proc.md5, proc.ext) for _, proc in crops])
        raise
