"""
Tag aliases and implications — Moebooru ``TagAlias`` / ``TagImplication``.

Moebooru semantics (parity):

* **Aliases** resolve a source tag to its preferred name. They apply at
  two points:

  - tag save time (``TagMethods``): a post saved with an aliased tag is
    stored under the destination tag;
  - search time (``Tag.parse_query``): search terms are alias-resolved
    before they become array filters.

* **Implications** expand a tag to all tags it implies (transitively, at
  most 10 rounds in Moebooru). They apply at tag save time only — the
  implied tags are baked into the post's tag set, so searching the
  predicate tag finds posts that carry the implied tags directly.

* New aliases/implications submitted by members are ``is_pending`` and
  take no effect until a moderator approves them. Approval re-tags all
  matching active/pending posts (Moebooru ``TagAlias#approve`` /
  ``TagImplication#approve``).

youjo modernizations (documented):

* source/destination stored as normalized tag names, not FKs into the
  counter-cache ``tag`` table (name-centric architecture);
* aliasing a tag to itself is rejected (Moebooru's checks happen to
  allow the no-op);
* implication cycles of *any* length are rejected (Moebooru only checks
  direct A→B / B→A pairs and relies on its 10-round cap).
"""
from __future__ import annotations

from collections import Counter
from typing import Iterable, Iterator, Sequence

from django.db import connection, transaction

from booru_core.models import (
    Post,
    PostHistory,
    Tag,
    TagAlias,
    TagDataVersion,
    TagImplication,
    normalize_tag,
)

__all__ = [
    "TagRuleError",
    "apply_tag_aliases",
    "apply_tag_implications",
    "canonicalize_tags",
    "create_tag_alias",
    "create_tag_implication",
    "approve_tag_aliases",
    "approve_tag_implications",
    "mass_tag_edit",
]

#: Moebooru ``TagImplication.iterate_implied_tag_names`` round cap.
_MAX_IMPLICATION_ROUNDS = 10

#: Posts re-tagged on approval (Moebooru ``Post.available`` = active+pending).
_RETAG_STATUSES = (Post.STATUS_ACTIVE, Post.STATUS_PENDING)


class TagRuleError(ValueError):
    """Validation failure for alias/implication creation."""


# ---------------------------------------------------------------------------
# application
# ---------------------------------------------------------------------------

ALIAS_CACHE_KEY = "youjo:approved_aliases"
ALIAS_CACHE_TTL = 300


def invalidate_alias_cache() -> None:
    from django.core.cache import cache

    cache.delete(ALIAS_CACHE_KEY)


def apply_tag_aliases(tags: Sequence[str]) -> list[str]:
    """Moebooru ``TagAlias.to_aliased`` — one-step resolution of
    non-pending aliases (source/destination sets are disjoint, so no
    iteration is needed). Uses Redis cache when configured, falling back to
    a targeted ``name__in`` lookup under DummyCache (tests)."""
    if not tags:
        return list(tags)
    from django.core.cache import cache

    cached_map = cache.get(ALIAS_CACHE_KEY)
    if cached_map is not None:
        return [cached_map.get(t, t) for t in tags]

    names = set(tags)
    # When a real cache backend is active, populate the full approved map once
    # so subsequent searches hit zero DB queries; DummyCache discards set().
    from django.core.cache.backends.dummy import DummyCache

    if isinstance(cache, DummyCache):
        mapping = dict(
            TagAlias.objects.filter(is_pending=False, name__in=names).values_list(
                "name", "dest"
            )
        )
        return [mapping.get(t, t) for t in tags]

    full_map = dict(
        TagAlias.objects.filter(is_pending=False).values_list("name", "dest")
    )
    cache.set(ALIAS_CACHE_KEY, full_map, ALIAS_CACHE_TTL)
    return [full_map.get(t, t) for t in tags]


def _find_implied(names: set[str]) -> list[str]:
    return list(
        TagImplication.objects.filter(is_pending=False, predicate__in=names)
        .order_by("consequent")
        .values_list("consequent", flat=True)
    )


def apply_tag_implications(tags: Sequence[str]) -> list[str]:
    """Moebooru ``TagImplication.with_implied`` — expand the tag set
    through the non-pending implication graph to a fixpoint (≤10 rounds).

    The whole frontier is expanded with ONE query per round (Moebooru —
    and the old port — looped per tag, issuing a fresh query per tag per
    round: a 40-tag post cost 40–80 queries, and inside a 500-post
    approval chunk that exploded to 20,000+ SQL statements). Set
    expansion is the union of its members' expansions, so the batched
    fixpoint is identical.
    """
    out: list[str] = list(dict.fromkeys(tags))
    seen = set(out)
    frontier = set(out)
    for _ in range(_MAX_IMPLICATION_ROUNDS):
        implied = _find_implied(frontier)
        new = [c for c in dict.fromkeys(implied) if c not in seen]
        if not new:
            break
        seen.update(new)
        out.extend(new)
        frontier = set(new)
    return out


def canonicalize_tags(tags: Iterable[str]) -> list[str]:
    """The tag-save pipeline (Moebooru ``TagMethods`` order): aliases
    first, then implications, deduplicated order-preserving."""
    return list(dict.fromkeys(apply_tag_implications(apply_tag_aliases(tags))))


class _RuleContext:
    """The non-pending alias/implication tables loaded ONCE into memory
    for a retag sweep.

    The sweep canonicalizes hundreds of posts; hitting the DB per post
    (``apply_tag_aliases`` = 1 query, ``apply_tag_implications`` = up to
    10) is the 20,000+-query-per-chunk explosion. The rules tables are
    small (mod-approved rows) and change only via the approval endpoint,
    so a per-sweep snapshot is both correct-enough and fast."""

    __slots__ = ("aliases", "implications")

    def __init__(self, aliases: dict[str, str],
                 implications: dict[str, tuple[str, ...]]):
        self.aliases = aliases
        self.implications = implications

    @classmethod
    def load(cls) -> "_RuleContext":
        implications: dict[str, list[str]] = {}
        # order_by keeps the per-round expansion deterministic, like the
        # DB query's (the old ``_find_implied`` ordered by consequent)
        for predicate, consequent in (
            TagImplication.objects.filter(is_pending=False)
            .order_by("consequent")
            .values_list("predicate", "consequent")
        ):
            implications.setdefault(predicate, []).append(consequent)
        return cls(
            aliases=dict(
                TagAlias.objects.filter(is_pending=False)
                .values_list("name", "dest")
            ),
            implications={p: tuple(c) for p, c in implications.items()},
        )


def _canonicalize_with(tags: Sequence[str], ctx: _RuleContext) -> list[str]:
    """In-memory :func:`canonicalize_tags` (sweep path): one-step alias
    resolution (source/destination sets are disjoint) then the
    implication fixpoint (≤ :data:`_MAX_IMPLICATION_ROUNDS` rounds),
    deduplicated order-preserving — same result as the DB-backed
    pipeline for a consistent rule snapshot."""
    out = [ctx.aliases.get(t, t) for t in dict.fromkeys(tags)]
    seen = set(out)
    frontier = set(out)
    for _ in range(_MAX_IMPLICATION_ROUNDS):
        implied: list[str] = []
        for p in frontier:
            implied.extend(ctx.implications.get(p, ()))
        new = [c for c in dict.fromkeys(sorted(implied)) if c not in seen]
        if not new:
            break
        seen.update(new)
        out.extend(new)
        frontier = set(new)
    return out


# ---------------------------------------------------------------------------
# creation (member-submitted, pending until a mod approves)
# ---------------------------------------------------------------------------

#: Advisory-lock keys that serialize concurrent alias/implication
#: creation. The uniqueness/chain/cycle checks are check-then-insert:
#: without a lock, two concurrent submissions can both pass their checks
#: and commit a duplicate (IntegrityError 500), a forbidden alias chain,
#: or an implication cycle. Released at transaction end (xact lock).
_ALIAS_CREATE_LOCK = 481101
_IMPLICATION_CREATE_LOCK = 481102


def _advisory_lock(key: int) -> Iterator[None]:
    """Hold a transaction-scoped PostgreSQL advisory lock (serializes the
    check-then-insert creation paths)."""
    from contextlib import contextmanager

    @contextmanager
    def _lock():
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (key,))
            yield

    return _lock()


def create_tag_alias(creator, name: str, dest: str, reason: str = "") -> TagAlias:
    """Moebooru ``TagAliasController#create`` + ``validate_uniqueness``.

    Raises :class:`TagRuleError` with Moebooru's messages.
    """
    name = normalize_tag(name)
    dest = normalize_tag(dest)
    if not name:
        raise TagRuleError("Tag name cannot be blank")
    if not dest:
        raise TagRuleError("Alias cannot be blank")
    if name == dest:
        raise TagRuleError(f"{name} is already aliased to itself")
    with _advisory_lock(_ALIAS_CREATE_LOCK):
        # the checks and the insert run under one advisory lock so a
        # concurrent submission cannot slip between them (duplicate 500 /
        # forbidden chain)
        if TagAlias.objects.filter(name=name).exists():
            raise TagRuleError(f"{name} is already aliased to something")
        # the new source must not be an existing destination (no chains)
        if TagAlias.objects.filter(dest=name).exists():
            raise TagRuleError(f"{name} is already aliased to something")
        # the new destination must not be an existing source
        if TagAlias.objects.filter(name=dest).exists():
            raise TagRuleError(f"{dest} is already aliased to something")
        return TagAlias.objects.create(
            name=name, dest=dest, reason=(reason or "").strip(),
            is_pending=True, creator=creator,
        )


def _implication_cycle_exists(predicate: str, consequent: str) -> bool:
    """True if adding ``predicate → consequent`` closes a cycle of any
    length in the existing (non-pending or pending) implication graph."""
    frontier = {consequent}
    seen: set[str] = set()
    while frontier:
        implied = set(
            TagImplication.objects.filter(predicate__in=frontier)
            .values_list("consequent", flat=True)
        )
        implied -= seen
        if not implied:
            return False
        if predicate in implied:
            return True
        seen |= implied
        frontier = implied
    return False


def create_tag_implication(
    creator, predicate: str, consequent: str, reason: str = ""
) -> TagImplication:
    """Moebooru ``TagImplicationController#create`` + ``validate_uniqueness``
    (plus cycle rejection of any length)."""
    predicate = normalize_tag(predicate)
    consequent = normalize_tag(consequent)
    if not predicate:
        raise TagRuleError("Predicate tag cannot be blank")
    if not consequent:
        raise TagRuleError("Consequent tag cannot be blank")
    if predicate == consequent:
        raise TagRuleError(f"{predicate} cannot imply itself")
    with _advisory_lock(_IMPLICATION_CREATE_LOCK):
        # one advisory lock across the pair + cycle checks and the insert:
        # a concurrent submitter could otherwise close a cycle (or commit a
        # duplicate) between our checks and our create
        if TagImplication.objects.filter(
            predicate=predicate, consequent=consequent
        ).exists() or TagImplication.objects.filter(
            predicate=consequent, consequent=predicate
        ).exists():
            raise TagRuleError("Tag implication already exists")
        if _implication_cycle_exists(predicate, consequent):
            raise TagRuleError(
                f"{predicate} ⇒ {consequent} would create a tag implication cycle"
            )
        return TagImplication.objects.create(
            predicate=predicate, consequent=consequent,
            reason=(reason or "").strip(),
            is_pending=True, creator=creator,
        )


# ---------------------------------------------------------------------------
# approval (mod) — re-tag matching posts, Moebooru ``#approve``
# ---------------------------------------------------------------------------

#: Posts re-tagged per transaction when a rule is approved. Moebooru ran
#: this as a job task; youjo chunks the sweep inline instead — each chunk
#: is an independent short transaction, so a broad rule on a large archive
#: never pins one giant transaction (lock window stays bounded, WAL spikes
#: stay small, and the HTTP request cannot time out inside a rollback).
#: If an alias sweep is interrupted the rule stays approved — search-time
#: source→destination resolution applies to query terms, and a re-run of
#: the sweep is safe (the id cursor + idempotent transform). If an
#: *implication* sweep is interrupted the rule reverts to pending:
#: implications have no search-time resolution, so a silent "approved"
#: flag over an incomplete sweep would leave un-retagged posts missing the
#: consequent with no indicator — pending is visible and re-approvable.
RETAG_CHUNK_SIZE = 500


def _touch_tags_bulk(deltas: "Counter[str]") -> None:
    """One-shot tag-counter sync for a whole retag chunk.

    The per-post ``touch_tags`` pair (two calls × ~4 round-trips each:
    count snapshot + row creation + counter UPDATE + occasional version
    bump) collapsed to: one count snapshot, one row-creation, one
    CASE counter UPDATE, and at most one completion-blob version bump —
    independent of how many posts the chunk holds.

    Semantics match ``touch_tags`` exactly: ``GREATEST(…, 0)`` keeps
    counters from going negative, and the version bumps iff some tag's
    ``post_count > 0`` membership changes between the snapshot and the
    net result — precisely what the /tag/summary.json blob contains
    (net-zero churn within the chunk never crosses, so no bump).
    """
    names = [n for n in dict.fromkeys(deltas) if n]
    if not names:
        return
    counts = dict(
        Tag.objects.filter(name__in=names).values_list("name", "post_count")
    )
    missing = [n for n in names if n not in counts]
    if missing:
        Tag.objects.bulk_create(
            [Tag(name=n) for n in missing], ignore_conflicts=True
        )
    touched = [n for n in names if deltas[n] != 0]
    if touched:
        # Lock target tag rows in ascending id order (matching services.touch_tags)
        # so concurrent tag edits and alias/implication retags cannot deadlock.
        case = "CASE name " + " ".join(
            "WHEN %s THEN %s" for _ in touched
        ) + " ELSE 0 END"
        params: list = []
        for n in touched:
            params.extend([n, deltas[n]])
        with connection.cursor() as cur:
            cur.execute(
                f"SELECT id FROM tag WHERE name IN ({', '.join('%s' for _ in touched)}) "
                "ORDER BY id FOR UPDATE",
                touched,
            )
            cur.execute(
                f"""
                UPDATE tag
                SET post_count = GREATEST(post_count + ({case}), 0)
                WHERE name IN ({", ".join("%s" for _ in touched)})
                """,
                [*params, *touched],
            )
    crossing = any(
        (counts.get(n, 0) > 0) != (counts.get(n, 0) + deltas[n] > 0)
        for n in names
    )
    if crossing:
        TagDataVersion.bump()


def _apply_retag_chunk(posts: list[Post], transform) -> list[Post]:
    """Apply ``transform(post) → new tag list`` to a locked chunk with
    set-based writes: one bulk post UPDATE plus one aggregated
    tag-counter sync (:func:`_touch_tags_bulk`) instead of the old
    ~7–8 round-trips per post. Returns the changed posts (their
    ``tag_array``/``cached_tags`` already reflect the new tag set)."""
    changed: list[Post] = []
    deltas: Counter[str] = Counter()
    for post in posts:
        old = set(post.tag_list)
        new = set(transform(post))
        if old == new:
            continue
        post.tag_array = sorted(new)
        post.cached_tags = " ".join(sorted(new))
        changed.append(post)
        deltas.update(new - old)
        deltas.subtract(old - new)
    if changed:
        Post.objects.bulk_update(changed, ["tag_array", "cached_tags"])
    _touch_tags_bulk(deltas)
    return changed


def _retag_posts_for_tag(tag: str, transform) -> int:
    """Re-tag every active/pending post carrying ``tag`` in chunks of
    :data:`RETAG_CHUNK_SIZE` independent transactions.

    Matching post IDs are collected once in a single GIN scan (O(N)) rather
    than re-running ``tag_array @> ARRAY[tag] AND id > last_id`` on every
    chunk (O(N²/500)). Each chunk then locks its rows by primary key
    (``id__in=batch``) in ascending ID order inside its own transaction so
    concurrent edits cannot interleave or deadlock.
    """
    post_ids = list(
        Post.objects.filter(
            status__in=_RETAG_STATUSES,
            tag_array__contains=[tag],
        )
        .order_by("id")
        .values_list("id", flat=True)
    )
    changed = 0
    for i in range(0, len(post_ids), RETAG_CHUNK_SIZE):
        batch = post_ids[i:i + RETAG_CHUNK_SIZE]
        with transaction.atomic():
            chunk = list(
                Post.objects.select_for_update()
                .filter(id__in=batch, status__in=_RETAG_STATUSES)
                .order_by("id")
            )
            if not chunk:
                continue
            changed += len(_apply_retag_chunk(chunk, transform))
    return changed


def approve_tag_aliases(alias_ids: Sequence[int], user) -> int:
    """Approve aliases and re-tag all active/pending posts carrying the
    source tag through the full tag pipeline. Returns the number of
    aliases approved (Moebooru runs this as a job task; youjo does it
    inline, chunked per :data:`RETAG_CHUNK_SIZE`)."""
    approved = 0
    # One in-memory rule snapshot for the whole sweep: the per-post
    # canonicalize used to pay 11 DB queries each (alias lookup + up to
    # 10 implication rounds) — 500-post chunks meant 5,000+ round-trips.
    # The snapshot only holds is_pending=False rows, so each approved
    # rule is merged into it BEFORE its sweep runs (it was still pending
    # when the snapshot loaded — without the merge the sweep's
    # canonicalize would not apply the very rule being approved and
    # nothing would be re-tagged).
    ctx = _RuleContext.load()
    for alias in TagAlias.objects.filter(id__in=list(alias_ids)):
        # Approval commits immediately: search-time alias resolution
        # applies the rule at once, the sweep below is a catch-up of the
        # stored tag sets (chunked transactions, see above).
        alias.is_pending = False
        alias.save(update_fields=["is_pending", "updated_at"])
        approved += 1
        ctx.aliases[alias.name] = alias.dest
        _retag_posts_for_tag(
            alias.name,
            lambda post, _c=ctx: _canonicalize_with(post.tag_list, _c),
        )
    return approved


def approve_tag_implication_ids(implication_ids: Sequence[int], user) -> int:
    """Approve implications and re-tag all active/pending posts carrying
    the predicate tag with their full implied tag set (chunked).

    An interrupted sweep reverts the rule to ``is_pending`` and re-raises:
    implications are *not* resolved at search time (unlike aliases), so an
    "approved" rule over a half-finished sweep would permanently leave
    un-retagged posts missing the consequent with nothing to flag it. A
    pending rule is visible on the approval queue and a re-approval re-runs
    the idempotent sweep from the start."""
    approved = 0
    ctx = _RuleContext.load()
    for implication in TagImplication.objects.filter(
        id__in=list(implication_ids)
    ):
        implication.is_pending = False
        implication.save(update_fields=["is_pending", "updated_at"])
        approved += 1
        # merge the rule into the snapshot (it was still pending when the
        # snapshot loaded — see approve_tag_aliases)
        merged = list(ctx.implications.get(implication.predicate, ()))
        if implication.consequent not in merged:
            merged.append(implication.consequent)
        ctx.implications[implication.predicate] = tuple(merged)
        try:
            _retag_posts_for_tag(
                implication.predicate,
                lambda post, _c=ctx: _canonicalize_with(post.tag_list, _c),
            )
        except Exception:
            implication.is_pending = True
            implication.save(update_fields=["is_pending", "updated_at"])
            raise
    return approved


def mass_tag_edit(start_query: str, result_query: str, updater) -> int:
    """Moebooru ``Tag.mass_edit`` — apply one edit to every post matching
    ``start_query``: remove the (alias-expanded) start tags and add the
    (alias-expanded) result tags, then run the usual tag-save pipeline
    (aliases → implications → dedupe). The updater is recorded on a post
    history row for every changed post (Moebooru stores updater id + IP;
    youjo's history rows are user-only).

    ``start_query`` is a full search query (metatags included — they only
    affect matching, never the tag edit); ``result_query``'s metatags are
    ignored the same way Moebooru's ``Tag.scan_tags`` drops them.

    Runs in cursor-ordered chunks of :data:`RETAG_CHUNK_SIZE` independent
    transactions — the id cursor guarantees forward progress even when
    the edit re-creates a matching tag set (e.g. result re-adds a start
    tag). Returns the number of changed posts."""
    from booru_core.search import SearchQuery
    from booru_core.services import (
        parse_tag_string,
        post_history_row,
        snapshot_post_history,
    )

    sq = SearchQuery.parse(start_query)
    qs = Post.objects.all()
    # index-search defaults (Moebooru find_by_tags parity): active/shown
    # unless the query speaks for itself
    if not (sq.id_specified or sq.include_deleted):
        qs = qs.exclude(status=Post.STATUS_DELETED)
        if not sq.shown_specified:
            qs = qs.filter(is_shown_in_index=True)
    # the query's ordering is irrelevant for the sweep; the id cursor is
    qs = sq.apply(qs).order_by().order_by("id")

    # The start tags are the query's *required* tags (already alias-
    # resolved by sq.apply above). The old code re-parsed the search
    # query with the UPLOAD tag parser, which normalized search operators
    # into literal tag names — `~optional`/`-excluded` lost their operator
    # (normalize_tag strips the leading symbol) and the bare word was then
    # stripped from every matched post, corrupting the tag set.
    start_set = set(sq.required)
    # One in-memory rule snapshot for the whole sweep (the per-post
    # canonicalize used to pay 11 DB queries each).
    ctx = _RuleContext.load()
    result_tags = [
        ctx.aliases.get(t, t)
        for t in parse_tag_string(result_query).tags
    ]

    # Collect matching post IDs once (O(N)) rather than re-running the search
    # query on every 500-row chunk (O(N²/500)), deduplicating while preserving
    # ascending ID order.
    post_ids = list(dict.fromkeys(qs.values_list("id", flat=True)))
    changed = 0
    for i in range(0, len(post_ids), RETAG_CHUNK_SIZE):
        batch = post_ids[i:i + RETAG_CHUNK_SIZE]
        with transaction.atomic():
            # Lock the chunk rows by primary key and write them in the SAME
            # transaction so concurrent tag edits cannot interleave or drift
            # tag counters.
            chunk = list(
                Post.objects.select_for_update()
                .filter(id__in=batch)
                .order_by("id")
            )
            if not chunk:
                continue
            # in-memory pre-apply snapshots (rows are locked)
            previous = {post.id: snapshot_post_history(post) for post in chunk}
            changed_posts = _apply_retag_chunk(
                chunk,
                lambda post: _canonicalize_with(
                    [t for t in post.tag_list if t not in start_set]
                    + result_tags,
                    ctx,
                ),
            )
            if changed_posts:
                # one bulk INSERT for the chunk's audit rows instead of
                # one per post
                PostHistory.objects.bulk_create([
                    PostHistory(**row)
                    for row in (
                        post_history_row(p, updater, previous[p.id])
                        for p in changed_posts
                    )
                    if row is not None
                ])
            changed += len(changed_posts)
    return changed
