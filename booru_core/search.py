"""
Moebooru-compatible query compiler (per moebooru_specification.md).

Translates the space-separated query language used by moebooru
(yande.re / Konachan) into Django ORM lookups that compile to PostgreSQL
array operators on ``post.tag_array``:

    tag1 tag2    →  tag_array @>  ARRAY['tag1', 'tag2']      (all of)
    -tag         →  NOT (tag_array && ARRAY['tag'])          (none of)
    ~tag1 ~tag2  →  tag_array &&  ARRAY['tag1', 'tag2']      (any of)

Lexing (spec §2.1): the raw query is lowercased, whitespace-tokenised and
deduplicated. Each token is analysed in a single-pass cascade (spec §2.2):
bare ``s``/``q``/``e`` → rating shortcut, ``key:value`` → metatag,
``-tag`` → exclusion, ``~tag`` → union, ``*`` → wildcard, else tag.

Numeric metatags use the moebooru range parser (spec §2.3):

    id:1000..2000  →  BETWEEN        score:50..   →  >= 50
    score:..50     →  <= 50          id:10,20,30  →  IN (10, 20, 30)
    width:>=1000   →  >=             width:1000   →  = 1000

Metatags (spec §2.4): rating:, -rating:, user:/creator:, sub:<user>[:<name>]
(tag subscriptions — compiled at search time, recursion depth ≤ 3),
parent: (includes the parent post itself; parent:none → no parent), md5:
(comma list), source: (substring), status:, date: (created_at::date), ext:
(comma list), mpixels:/pixels: (float megapixels), ratio: (16:9 →
round(w/h, 3)), deleted: (true|all), unlocked:rating,
shown:true|only|all|false (is_shown_in_index; only/false → hidden posts,
all → no filter), holds:*, pending:*, vote:<range>:<user> / -vote:<user>
(post_votes joins; an unknown user matches nothing / errors), fav:<user>
(score-3 votes), order: (see below), limit: (≤1000).

Ordering (spec §2.6): id (ASC), id_desc, score, score_asc, height, width,
file_size, mpixels (megapixels, DESC), mpixels_asc, portrait/landscape
(ratio ASC/DESC), created, change* (unsupported — no change_seq column),
random, vote (v.updated_at DESC, only with a vote: search),
fav (f.id DESC, only with a fav: search). Default for the API: id DESC.

Wildcards (spec §2.5): a token containing ``*`` is resolved against the
trigram-indexed ``tag`` table (``name ILIKE`` with ``_``/``%`` escaped,
``ORDER BY post_count DESC LIMIT 25``). All positive wildcard matches are
pooled into the ``~`` union group (q[:include]) — one overlap filter. If a
wildcard resolves to nothing, the ``~no_matches~`` sentinel joins the union
group: when it is the sole member the query matches zero posts, otherwise it
is just a non-matching member (``~miku ~*zzz*`` still returns miku posts).
``-*tag`` pools into the exclusion group. A user-typed ``_`` next to ``*``
is literal (``*_hair`` → ``%\\_hair``).

Limits (spec §2.5): at most 6 required tags and 6 excluded tags.

Tag tokens are normalised with :func:`booru_core.models.normalize_tag`
(same routine used at ingest time), so searching ``fate/stay_night``
matches posts stored under ``fate_stay_night``.

Safety: every user-supplied value is bound as a query parameter — the
parser never interpolates input into SQL, so injection is structurally
impossible. Malformed tokens raise :class:`SearchError`.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone as dt_timezone

from django.db.models import Exists, F, FloatField, OrderBy, OuterRef, Q, Subquery
from django.db.models.expressions import RawSQL
from django.db.models.functions import Cast, Greatest, Random, Round

from booru_core.models import PoolPost, Post, Tag, TagSubscription, User, normalize_tag

#: Strict allowlist for the identifiers that ``natural_sort_key`` interpolates
#: into RawSQL (defence in depth on top of ``quote_name``). Every call site
#: passes hardcoded constants (``pools_posts`` / ``sequence``).
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

__all__ = ["SearchError", "SearchQuery", "parse_page_param"]


class SearchError(ValueError):
    """Raised for malformed query tokens."""


# ---------------------------------------------------------------------------
# Parameter vocabularies
# ---------------------------------------------------------------------------
RATINGS = {
    "s": "s", "safe": "s",
    "q": "q", "questionable": "q",
    "e": "e", "explicit": "e",
}

# spec §2.6 — order keywords (API default stays id DESC)
ORDERING = {
    "id": ["id"],                      # spec: order:id → ASC
    "id_desc": ["-id"],
    "score": ["-score", "-id"],
    "score_asc": ["score", "-id"],
    "height": ["-height", "-id"],
    "width": ["-width", "-id"],
    "file_size": ["-file_size", "-id"],
    "created": ["-created_at", "-id"],
    # Moebooru Post::SqlMethods: order:change is ASC (for change:>N incremental sync).
    "change": ["change_seq", "id"],
    "change_desc": ["-change_seq", "-id"],
    "change_asc": ["change_seq", "id"],
}
# order:random compiles to ORDER BY RANDOM() (line ~517) — Moebooru
# parity (it does exactly `order("RANDOM()")`). Decision (audit):
# keep as-is. The cost is a full sort of the *filtered* result set per
# request — bounded by the same scan any broad search already pays, no
# unbounded memory (Postgres spills sorts to disk), and no alternative
# preserves the uniform-over-the-result-set semantics without a
# dedicated random index (Moebooru/Danbooru don't have one either).
# Offset pagination over random is inherently re-sorted per page
# (duplicates/gaps) — same quirk as Moebooru; deep pages are capped
# elsewhere (MAX_PAGE_NUMBER / _page_param).
ORDER_RANDOM = ["__random"]
ORDER_PORTRAIT = ["__ratio"]
ORDER_LANDSCAPE = ["-__ratio"]
ORDER_PORTRAIT_POOL = ["__ratio_pool"]  # spec §2.6: ratio + pool sequence (pool: only)


def natural_sort_key(table: str, column: str = "sequence") -> RawSQL:
    """A single ORDER BY expression approximating PG ``nat_sort(column)``.

    The ``nat_sort`` extension is not installed here, so this approximates it
    in plain SQL: purely-numeric values compare by numeric value (zero-padded
    to a fixed width, so lexicographic order == numeric order) and sort before
    any text values, which then compare lexicographically. Pool sequences are
    small integers in practice (``Pool#next_sequence``), so this matches
    Moebooru for the common case and stays deterministic otherwise.

    ``table``/``column`` are identifiers (SQL aliases), not values — they
    must be plain ``[A-Za-z_][A-Za-z0-9_]*`` identifiers (a strict allowlist
    on top of ``quote_name``; every call site passes hardcoded constants)
    and are quoted rather than interpolated bare.
    """
    from django.db import connection

    for ident in (table, column):
        if not _IDENTIFIER_RE.fullmatch(ident):
            raise ValueError(f"unsafe SQL identifier: {ident!r}")
    t = connection.ops.quote_name(table)
    c = connection.ops.quote_name(column)
    return RawSQL(
        f"(CASE WHEN {t}.{c} ~ '^[0-9]{{1,18}}$' "
        f"THEN ('0' || lpad({t}.{c}, 18, '0')) "
        f"ELSE ('1' || {t}.{c}) END)",
        [],
    )


def pool_sequence_order(table: str = "pools_posts") -> list:
    """ORDER BY args for pool members: ``sequence_sort_key, post_id``.

    Uses the stored generated ``pools_posts.sequence_sort_key`` column backed
    by the partial index ``pools_posts_seq_sort_idx`` so pool ordering avoids
    per-row regex evaluation and runtime sorts. Column references stay RawSQL
    so the ordering works on both ``PoolPost`` and ``Post`` querysets.
    """
    from django.db import connection

    if not _IDENTIFIER_RE.fullmatch(table):
        raise ValueError(f"unsafe SQL identifier: {table!r}")
    t = connection.ops.quote_name(table)
    return [RawSQL(f"{t}.sequence_sort_key", []), RawSQL(f"{t}.post_id", [])]


#: spec §2.4 / §2.6 — default ordering when a ``pool:`` is searched without
#: an explicit ``order:`` (pool membership order across the page).
POOL_ORDERING: list = [RawSQL("pools_posts.pool_id", []), *pool_sequence_order()]

# numeric filter key → model column (mpixels/pixels use a virtual column)
_NUM_FIELDS = {
    "width": "width",
    "height": "height",
    "file_size": "file_size",
    "score": "score",
    "id": "id",
    "change": "change_seq",
    "pixels": "_mpixels",
    "mpixels": "_mpixels",
}

_OP_LOOKUP = {">": "gt", ">=": "gte", "<": "lt", "<=": "lte", "=": "exact"}

_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STATUSES = ("active", "pending", "flagged", "deleted")

# spec §2.5 — wildcard expansion cap and tag-query limits
WILDCARD_MAX_RESOLVE = 25
MAX_REQUIRED_TAGS = 6
MAX_EXCLUDED_TAGS = 6
# un-capped token classes used to allow unbounded work per request: each
# *token costs a trigram scan, each -pool: a join, each ~tag a union member
MAX_WILDCARD_TAGS = 10
MAX_OPTIONAL_TAGS = 10
MAX_EXCLUDED_POOLS = 10
# offset pagination bound (page * limit rows to skip); keyset pages
# (b<id>) are unaffected
MAX_PAGE_NUMBER = 10000

# spec §2.4 sub: — nested subscription expansion depth (recursion guard)
MAX_SUB_RECURSION_DEPTH = 3
# sub:<user> compiles EVERY profile-visible subscription of the user, so
# the per-query wildcard cap above can be multiplied by the subscription
# count (20 subs × 10 wildcards = 200 trigram scans in one request). Cap
# the cumulative wildcard tokens across all subs of one sub: query.
MAX_SUB_WILDCARD_TOTAL = 50

# spec §2.4: ratio = ROUND(width / GREATEST(1, height), 3) — the GREATEST
# guard keeps order:portrait / ratio: from dividing by zero on corrupt rows
RATIO_EXPR = Round(
    Cast(F("width"), output_field=FloatField()) / Greatest(F("height"), 1), 3
)


def _cast_checked(value: str, cast: type):
    """cast() with overflow/finiteness guards.

    * floats: ``float("nan")`` / ``"inf"`` would otherwise reach the SQL
      comparison (mpixels:nan, ratio:inf) — PostgreSQL has no NaN for the
      numeric type, so it would 500;
    * ints: Python ints are unbounded but the target columns are
      PostgreSQL BIGINT/INTEGER — a 30-digit ``id:``/``width:``/``score:``
      metatag would raise ``DataError: bigint out of range`` (HTTP 500)
      on every matching query, so reject values outside the 64-bit range
      (INTEGER columns clamp to a harmless no-match instead of erroring).
    """
    v = cast(value)
    if isinstance(v, float):
        if not math.isfinite(v):
            raise ValueError(value)
    elif v < -(1 << 63) or v > (1 << 63) - 1:
        raise ValueError(value)
    return v


def parse_range(value: str, *, cast: type = int) -> tuple[str, "int | float | list | tuple"]:
    """Parse moebooru range syntax (spec §2.3) into (op, value) tuples.

        10..20  → ("between", (10, 20))      10..    → ("gte", 10)
        ..20    → ("lte", 20)                >=10    → ("gte", 10)
        1,2,3   → ("in", [1, 2, 3])          10      → ("exact", 10)
    """
    value = value.strip()
    if not value:
        raise SearchError("empty numeric value")

    if "," in value:
        parts = [p.strip() for p in value.split(",") if p.strip()]
        if not parts:
            raise SearchError(f"invalid discrete set: {value!r}")
        try:
            return ("in", [_cast_checked(p, cast) for p in parts])
        except ValueError:
            raise SearchError(f"invalid discrete set: {value!r}") from None

    if ".." in value:
        left, _, right = (s.strip() for s in value.partition(".."))
        if left and right:
            try:
                return ("between", (_cast_checked(left, cast), _cast_checked(right, cast)))
            except ValueError:
                raise SearchError(f"invalid range interval: {value!r}") from None
        if left:
            try:
                return ("gte", _cast_checked(left, cast))
            except ValueError:
                raise SearchError(f"invalid range interval: {value!r}") from None
        if right:
            try:
                return ("lte", _cast_checked(right, cast))
            except ValueError:
                raise SearchError(f"invalid range interval: {value!r}") from None
        raise SearchError(f"invalid range interval: {value!r}")

    for op in (">=", "<=", ">", "<", "="):
        if value.startswith(op):
            num = value[len(op):].strip()
            try:
                return (_OP_LOOKUP[op], _cast_checked(num, cast))
            except ValueError:
                raise SearchError(f"invalid operator expression: {value!r}") from None

    try:
        return ("exact", _cast_checked(value, cast))
    except ValueError:
        raise SearchError(f"invalid numeric value: {value!r}") from None


# ---------------------------------------------------------------------------
# Query object
# ---------------------------------------------------------------------------
@dataclass
class SearchQuery:
    raw: str = ""
    required: list[str] = field(default_factory=list)   # AND tags (@>)
    excluded: list[str] = field(default_factory=list)   # -tags (NOT &&)
    optional: list[str] = field(default_factory=list)   # ~tags (&&)
    wildcard_include: list[str] = field(default_factory=list)  # *patterns → union pool
    wildcard_exclude: list[str] = field(default_factory=list)  # -*patterns → NOT pool
    wildcard_optional: list[str] = field(default_factory=list)  # ~*patterns → union pool
    filters: list[Q] = field(default_factory=list)      # rating/width/...
    ordering: list[str] = field(default_factory=lambda: ["-id"])
    uses_mpixels: bool = False
    uses_ratio: bool = False
    id_specified: bool = False     # any `id:` form → API includes deleted posts
    include_deleted: bool = False  # `deleted:true|all`
    holds_specified: bool = False  # explicit `holds:` overrides index default
    pending_specified: bool = False
    limit_value: int | None = None  # `limit:` metatag (≤1000)
    # spec §2.4 pool: — a single value (int id, "*" or a name pattern);
    # repeated pool: tokens: last one wins (Moebooru q[:pool] assignment).
    pool: int | str | None = None
    exclude_pools: list[int | str] = field(default_factory=list)  # -pool:
    order_specified: bool = False  # an explicit order: token was given
    # spec §2.4 vote:/fav: — set by their handlers so order:vote / order:fav
    # can tell whether the join is present (Moebooru `q.key?(:vote)` guard).
    vote_filter: bool = False
    fav_filter: bool = False
    # order:vote / order:fav may appear BEFORE the vote:/fav: token (parse
    # is left-to-right); the intent survives to apply(), which resolves it
    # once every token has been seen (a later order: token clears it).
    order_intent_vote: bool = False
    order_intent_fav: bool = False
    shown_specified: bool = False  # shown: was parsed → index skips its default
    _depth: int = field(default=0, compare=False)  # sub: recursion depth
    _budget: dict = field(default_factory=lambda: {"subs": 0, "wildcards": 0}, compare=False)
    _aliases_resolved: bool = field(default=False, compare=False)
    # Kept for backwards compatibility; multi-sub queries now deduplicate
    # via an id__in=Subquery(...) so DISTINCT never clashes with ORDER BY.
    needs_distinct: bool = field(default=False, compare=False)

    @classmethod
    def parse(
        cls,
        raw: str | None,
        _depth: int = 0,
        _budget: dict | None = None,
    ) -> "SearchQuery":
        """Parse a moebouru query string; raise SearchError on bad tokens."""
        if _depth > MAX_SUB_RECURSION_DEPTH:
            raise SearchError("tag subscription recursion limit exceeded")
        budget = _budget if _budget is not None else {"subs": 0, "wildcards": 0}
        raw = (raw or "").strip()
        text = raw.lower()  # spec §2.1: lowercase before tokenising
        sq = cls(raw=raw, _depth=_depth, _budget=budget)
        seen: set[str] = set()
        for token in text.split():
            if token in seen:
                continue  # spec §2.1: deduplicate, first occurrence wins
            seen.add(token)

            # 1. Rating shortcut: bare s / q / e (spec §2.2)
            if token in ("s", "q", "e"):
                sq.filters.append(Q(rating=token))
                continue

            # 2. Metatags (key may itself start with '-', e.g. -rating:e)
            if ":" in token:
                key, _, value = token.partition(":")
                handler = _HANDLERS.get(key)
                if handler is None:
                    raise SearchError(f"unknown query parameter: {key!r}")
                handler(sq, key, value.strip())
                continue

            # 3. Exclusions
            if token.startswith("-") and len(token) > 1:
                body = token[1:]
                if "*" in body:
                    pattern = _normalize_pattern(body)
                    if pattern not in sq.wildcard_exclude:
                        sq.wildcard_exclude.append(pattern)
                    continue
                tag = normalize_tag(body)
                if not tag:
                    raise SearchError("empty excluded tag")
                if tag not in sq.excluded:
                    sq.excluded.append(tag)
                continue

            # 4. Optionals
            if token.startswith("~") and len(token) > 1:
                body = token[1:]
                if "*" in body:
                    pattern = _normalize_pattern(body)
                    if pattern not in sq.wildcard_optional:
                        sq.wildcard_optional.append(pattern)
                    continue
                tag = normalize_tag(body)
                if not tag:
                    raise SearchError("empty optional tag")
                if tag not in sq.optional:
                    sq.optional.append(tag)
                continue

            # 5. Explicit inclusion prefix (kept as an extension)
            if token.startswith("+") and len(token) > 1:
                body = token[1:]
                if "*" in body:
                    pattern = _normalize_pattern(body)
                    if pattern not in sq.wildcard_include:
                        sq.wildcard_include.append(pattern)
                    continue
                tag = normalize_tag(body)
                if tag and tag not in sq.required:
                    sq.required.append(tag)
                continue

            # 6. Wildcards / plain tags
            if "*" in token:
                pattern = _normalize_pattern(token)
                if pattern not in sq.wildcard_include:
                    sq.wildcard_include.append(pattern)
                continue
            tag = normalize_tag(token)
            if not tag:
                raise SearchError(f"invalid tag: {token!r}")
            if tag not in sq.required:
                sq.required.append(tag)

        # spec §2.5: tag-query limits
        if len(sq.required) > MAX_REQUIRED_TAGS:
            raise SearchError(f"too many required tags (max {MAX_REQUIRED_TAGS})")
        if len(sq.excluded) > MAX_EXCLUDED_TAGS:
            raise SearchError(f"too many excluded tags (max {MAX_EXCLUDED_TAGS})")
        wildcard_total = (
            len(sq.wildcard_include) + len(sq.wildcard_exclude)
            + len(sq.wildcard_optional)
        )
        if wildcard_total > MAX_WILDCARD_TAGS:
            raise SearchError(
                f"too many wildcard tags (max {MAX_WILDCARD_TAGS})"
            )
        if len(sq.optional) > MAX_OPTIONAL_TAGS:
            raise SearchError(f"too many optional tags (max {MAX_OPTIONAL_TAGS})")
        if len(sq.exclude_pools) > MAX_EXCLUDED_POOLS:
            raise SearchError(f"too many -pool: terms (max {MAX_EXCLUDED_POOLS})")
        return sq

    # -- application --------------------------------------------------------
    def _resolve_aliases(self) -> None:
        """Tag aliases (Moebooru ``Tag.parse_query`` → ``TagAlias.to_aliased``
        for include/exclude/related): rewrite all three tag groups in a single
        batched/cached lookup."""
        if self._aliases_resolved:
            return
        self._aliases_resolved = True
        combined = self.required + self.excluded + self.optional
        if not combined:
            return
        from booru_core.tag_rules import apply_tag_aliases

        resolved = apply_tag_aliases(combined)
        n_req = len(self.required)
        n_exc = len(self.excluded)
        self.required = list(dict.fromkeys(resolved[:n_req]))
        self.excluded = list(dict.fromkeys(resolved[n_req:n_req + n_exc]))
        self.optional = list(dict.fromkeys(resolved[n_req + n_exc:]))

    def apply(self, qs):
        """Return ``qs`` filtered/annotated/ordered per this query."""
        self._resolve_aliases()
        if self.uses_mpixels:
            # spec §2.4: mpixels is width * height / 1000000.0 (float)
            qs = qs.annotate(_mpixels=F("width") * F("height") / 1000000.0)
        if self.uses_ratio:
            qs = qs.annotate(_ratio=RATIO_EXPR)

        # spec §2.4 pool: — join the pool membership; an explicit id is
        # duplication-free (unique pool+post), '*' / name patterns may
        # repeat a post once per matching pool (Moebooru parity).
        if self.pool is not None:
            if isinstance(self.pool, int):
                qs = qs.filter(pool_posts__active=True, pool_posts__pool_id=self.pool)
            elif self.pool == "*":
                qs = qs.filter(pool_posts__active=True)
            else:
                qs = qs.filter(
                    pool_posts__active=True,
                    pool_posts__pool__name__ilike=_pool_name_pattern(self.pool),
                )
        for spec in self.exclude_pools:
            # Single correlated NOT EXISTS anti-join (avoids Django's
            # multi-valued reverse-FK split into 2 separate EXISTS subqueries).
            if isinstance(spec, int):
                sub = PoolPost.objects.filter(
                    post_id=OuterRef("pk"), active=True, pool_id=spec
                )
            else:
                sub = PoolPost.objects.filter(
                    post_id=OuterRef("pk"),
                    active=True,
                    pool__name__ilike=_pool_name_pattern(spec),
                )
            qs = qs.filter(~Exists(sub))

        if self.required:
            qs = qs.filter(tag_array__contains=self.required)   # @>

        # Union group (spec §2.5): ~tags plus ALL positive wildcard matches
        # share one overlap filter (q[:include]).
        union = list(self.optional)
        wildcard_patterns = self.wildcard_include + self.wildcard_optional
        if wildcard_patterns:
            resolved = resolve_wildcards(wildcard_patterns)
            if not resolved:
                if not union:
                    # ~no_matches~ sentinel is the SOLE member of the union
                    # group → zero results. When plain ~tags are present the
                    # sentinel is just a non-matching OR member, so those
                    # tags still match (moebooru parity).
                    qs = qs.none()
            else:
                union = sorted(set(union) | set(resolved))
        if union:
            qs = qs.filter(tag_array__overlap=union)            # &&

        # Exclusion group: -tags plus -*wildcard matches.
        excl = list(self.excluded)
        if self.wildcard_exclude:
            excl = sorted(set(excl) | set(resolve_wildcards(self.wildcard_exclude)))
        if excl:
            qs = qs.exclude(tag_array__overlap=excl)            # NOT (&&)

        for f in self.filters:
            qs = qs.filter(f)

        if self.needs_distinct:
            # OR'd per-subscription Q()s join the same relations with
            # different aliases — without DISTINCT a post matching two
            # subscriptions (e.g. both pool memberships) is returned
            # once per matching join row.
            qs = qs.distinct()

        # Deferred order:vote / order:fav resolution — the vote:/fav:
        # token may have parsed after the order: token, in which case the
        # parse-time check silently fell back to the default -id order.
        if self.order_intent_vote and self.vote_filter:
            self.ordering = ["-votes__updated_at", "-id"]
        elif self.order_intent_fav and self.fav_filter:
            self.ordering = ["-votes__id", "-id"]

        if self.ordering == ORDER_RANDOM:
            qs = qs.order_by(Random())
        elif self.ordering in (ORDER_PORTRAIT, ORDER_LANDSCAPE):
            desc = self.ordering == ORDER_LANDSCAPE
            qs = qs.order_by(OrderBy(RATIO_EXPR, descending=desc))
        elif self.ordering == ORDER_PORTRAIT_POOL:
            # spec §2.6 portrait_pool: ratio + natural sequence, only when a
            # pool: is searched (Moebooru adds no clause otherwise → default).
            if self.pool is not None:
                qs = qs.order_by(OrderBy(RATIO_EXPR), *pool_sequence_order())
            else:
                qs = qs.order_by(*["-id"])
        elif self.pool is not None and not self.order_specified:
            # spec §2.4 / §2.6: pool: present without an explicit order:
            # sorts by pool membership (pool_id, natural sequence, post_id).
            qs = qs.order_by(*POOL_ORDERING)
        else:
            qs = qs.order_by(*self.ordering)
        return qs

    @property
    def is_broad(self) -> bool:
        """True when catalog/counter-cache estimates are safe to use."""
        return (
            not (
                self.excluded
                or self.optional
                or self.wildcard_include
                or self.wildcard_exclude
                or self.wildcard_optional
                or self.filters
                or self.pool is not None
                or self.exclude_pools
            )
            and len(self.required) <= 1
        )


def _clean_pattern_segment(raw: str, *, drop_head: bool, drop_tail: bool) -> str:
    """Clean one wildcard segment (the part between two ``*`` seams).

    Special-character runs collapse to ``_`` exactly like stored tags, but
    a collapsed underscore **adjacent to a wildcard seam** is dropped when
    it was *derived* from special characters — in a stored tag the separator
    can be shared with the wildcard (``fate/*/x`` → ``fate_*x``, so
    ``fate/x`` stored as ``fate_x`` still matches). Underscores the user
    typed literally are always kept (``*_hair`` stays ``*_hair``).
    """
    s = raw.strip().lower()
    out: list[str] = []
    run_start: int | None = None  # start of the current special-char run
    for i, ch in enumerate(s):
        if ch.isalnum() or ch == "_":
            if run_start is not None:
                # a run starting at the segment head collapses into a
                # droppable seam; a run ending at the tail is handled after
                # the loop (a mid-loop run always ends before len(s))
                if not (run_start == 0 and drop_head):
                    out.append("_")
                run_start = None
            out.append(ch)
        elif run_start is None:
            run_start = i
    if run_start is not None and not drop_tail:
        out.append("_")  # trailing special run, not on a dropped seam
    return "".join(out)


def _normalize_pattern(raw: str) -> str:
    """Normalize a wildcard pattern, keeping ``*``.

    Each segment split on ``*`` is cleaned per :func:`_clean_pattern_segment`
    with seam-adjacent derived underscores dropped, so ``*_hair`` stays
    ``*_hair`` (LIKE ``%\\_hair``, strict suffix) while ``fate/*/x`` becomes
    ``fate_*x`` (still matching stored ``fate_x``).
    """
    parts = raw.split("*")
    pattern = "*".join(
        _clean_pattern_segment(
            p,
            drop_head=(i > 0),
            drop_tail=(i < len(parts) - 1),
        )
        for i, p in enumerate(parts)
    )
    return pattern if pattern else "*"


def resolve_wildcards(patterns: list[str]) -> list[str]:
    """Resolve wildcard patterns to concrete tag names.

    Each pattern is looked up per spec §2.5::

        SELECT name FROM tags WHERE name LIKE ? ESCAPE '\\'
        ORDER BY post_count DESC LIMIT 25

    — ``*`` → ``%`` and literal ``_``/``%`` escaped (in LIKE, ``_`` is a
    single-char wildcard, so ``*_hair`` must stay strict). Served by the
    ``tag_name_trgm_gin`` index for anchored patterns.
    """
    names: set[str] = set()
    for pattern in patterns:
        # Escape user-typed LIKE metacharacters FIRST, then turn `*` into
        # `%` — escaping after the conversion would neutralise the wildcard.
        like = pattern.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")
        like = like.replace("*", "%")
        names.update(
            Tag.objects.filter(name__ilike=like)
            .order_by("-post_count", "name")
            .values_list("name", flat=True)
            [:WILDCARD_MAX_RESOLVE]
        )
    return sorted(names)


# ---------------------------------------------------------------------------
# Parameter handlers
# ---------------------------------------------------------------------------
def _rating_char(value: str) -> str:
    # spec §2.4: rating: inspects the first character
    v = value.strip().lower()
    if v[:1] in ("s", "q", "e"):
        return v[:1]
    raise SearchError(f"invalid rating: {value!r}")


def _h_rating(sq: SearchQuery, key: str, value: str) -> None:
    sq.filters.append(Q(rating=_rating_char(value)))


def _h_rating_negated(sq: SearchQuery, key: str, value: str) -> None:
    sq.filters.append(~Q(rating=_rating_char(value)))


def _h_order(sq: SearchQuery, key: str, value: str) -> None:
    v = value.strip().lower()
    sq.order_specified = True
    # a later order: token supersedes an earlier vote/fav intent
    sq.order_intent_vote = False
    sq.order_intent_fav = False
    if v in ("mpixels", "pixels"):
        sq.uses_mpixels = True
        sq.ordering = ["-_mpixels", "-id"]
    elif v in ("mpixels_asc", "pixels_asc"):
        sq.uses_mpixels = True
        sq.ordering = ["_mpixels", "-id"]
    elif v == "portrait":
        sq.ordering = list(ORDER_PORTRAIT)
    elif v == "landscape":
        sq.ordering = list(ORDER_LANDSCAPE)
    elif v == "random":
        sq.ordering = list(ORDER_RANDOM)
    elif v == "vote":
        # spec §2.6: ORDER BY v.updated_at DESC — only when a vote: search
        # is active (Moebooru appends no clause otherwise → default order).
        # The vote: token may not have parsed yet — apply() resolves the
        # intent (and the clause) once the whole query is in.
        sq.order_intent_vote = True
        if sq.vote_filter:
            sq.ordering = ["-votes__updated_at", "-id"]
    elif v == "fav":
        # spec §2.6: ORDER BY f.id DESC (f = favourites join; in youjo the
        # score-3 vote rows), only when a fav: search is active.
        sq.order_intent_fav = True
        if sq.fav_filter:
            sq.ordering = ["-votes__id", "-id"]
    elif v in ORDERING:
        sq.ordering = list(ORDERING[v])
    elif v == "portrait_pool":
        sq.ordering = list(ORDER_PORTRAIT_POOL)
    else:
        raise SearchError(f"invalid order: {value!r}")


def _h_numeric(sq: SearchQuery, key: str, value: str) -> None:
    column = _NUM_FIELDS.get(key)
    if column is None:
        raise SearchError(f"unsupported numeric parameter: {key!r}")
    is_float = column == "_mpixels"  # mpixels: float megapixels
    if is_float:
        sq.uses_mpixels = True
    op, val = parse_range(value, cast=float if is_float else int)
    if key == "id":
        sq.id_specified = True  # any id: form bypasses the deleted filter
    if op == "between":
        sq.filters.append(Q(**{f"{column}__range": val}))
    elif op == "in":
        sq.filters.append(Q(**{f"{column}__in": val}))
    else:
        # parse_range already returns the Django lookup name (gt/gte/lt/lte/exact)
        sq.filters.append(Q(**{f"{column}__{op}": val}))


def _h_md5(sq: SearchQuery, key: str, value: str) -> None:
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not parts:
        raise SearchError("md5 requires a value")
    for p in parts:
        if not _MD5_RE.match(p):
            raise SearchError(f"invalid md5: {p!r}")
    sq.filters.append(Q(md5__in=[p.lower() for p in parts]))


def _h_source(sq: SearchQuery, key: str, value: str) -> None:
    if not value:
        raise SearchError("source requires a value")
    # ILIKE with wildcards escaped activates pg_trgm GIN index on post.source.
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    sq.filters.append(Q(source__ilike=f"%{escaped}%"))


def _h_status(sq: SearchQuery, key: str, value: str) -> None:
    v = value.strip().lower()
    if v not in _STATUSES:
        raise SearchError(f"invalid status: {value!r}")
    if v == "deleted":
        # an explicit status:deleted query must not be cancelled by the
        # implicit `status <> 'deleted'` default filter
        sq.include_deleted = True
    sq.filters.append(Q(status=v))


def _pool_name_pattern(name: str) -> str:
    """``%pattern%`` with LIKE metacharacters escaped (spec §2.4:
    ``pools.name ILIKE ? ESCAPE E'\\'``)."""
    escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _h_pool(sq: SearchQuery, key: str, value: str) -> None:
    # spec §2.4: pool:<int> (id) / pool:* (any active pool) / pool:<pattern>
    # (pools.name ILIKE %pattern%). Repeated tokens: last wins.
    v = value.strip()
    if not v:
        raise SearchError("pool requires a value")
    if v == "*":
        sq.pool = "*"
    elif v.isdigit():
        try:
            sq.pool = _cast_checked(v, int)
        except ValueError:
            raise SearchError(f"invalid pool id: {value!r}") from None
    else:
        sq.pool = v


def _h_pool_negated(sq: SearchQuery, key: str, value: str) -> None:
    v = value.strip()
    if not v:
        raise SearchError("pool requires a value")
    if v.isdigit():
        try:
            spec: int | str = _cast_checked(v, int)
        except ValueError:
            raise SearchError(f"invalid pool id: {value!r}") from None
    else:
        spec = v
    if spec not in sq.exclude_pools:
        sq.exclude_pools.append(spec)


def _h_creator(sq: SearchQuery, key: str, value: str) -> None:
    if not value:
        raise SearchError("creator requires a value")
    sq.filters.append(Q(creator__username__iexact=value))


def _resolve_user_id(value: str) -> int | None:
    """Moebooru ``User.find_by_name`` — case-insensitive exact username."""
    return (
        User.objects.filter(username__iexact=value)
        .values_list("id", flat=True)
        .first()
    )


def _h_vote(sq: SearchQuery, key: str, value: str) -> None:
    # spec §2.4: vote:<score_range>:<username> → JOIN post_votes v ON
    # p.id = v.post_id, v.user_id = ? AND v.score [op] ?. An unresolved
    # user (missing colon or unknown name) mirrors Moebooru's
    # ``v.user_id = NULL``: the query simply matches nothing.
    score_part, sep, user_part = value.partition(":")
    if not score_part:
        raise SearchError("vote requires a value")
    op, val = parse_range(score_part, cast=int)
    sq.vote_filter = True
    uid = _resolve_user_id(user_part) if sep else None
    if uid is None:
        sq.filters.append(Q(pk__in=[]))  # IN (∅) ≡ WHERE FALSE
        return
    if op == "between":
        sq.filters.append(Q(votes__user_id=uid, votes__score__range=val))
    elif op == "in":
        sq.filters.append(Q(votes__user_id=uid, votes__score__in=val))
    else:
        sq.filters.append(
            Q(votes__user_id=uid, **{f"votes__score__{op}": val})
        )


def _h_vote_negated(sq: SearchQuery, key: str, value: str) -> None:
    # spec §2.4: -vote:<username> → LEFT JOIN post_votes v ON
    # p.id = v.post_id AND v.user_id = ? → v.score IS NULL (posts the user
    # has NOT voted on). A missing user is an error (Moebooru q[:error]).
    if not value:
        raise SearchError("-vote requires a value")
    uid = _resolve_user_id(value)
    if uid is None:
        raise SearchError(f"no user named {value!r}")
    sq.filters.append(~Q(votes__user_id=uid))


def _h_fav(sq: SearchQuery, key: str, value: str) -> None:
    # spec §2.4: fav:<username> → posts the user has favourited. Moebooru
    # joins the (legacy) favorites table; youjo unifies favourites into
    # post_votes as score-3 rows (see PostVote), so: votes__score = 3.
    # An unknown user matches nothing (Moebooru: no error for fav:).
    if not value:
        raise SearchError("fav requires a value")
    sq.fav_filter = True
    uid = _resolve_user_id(value)
    if uid is None:
        sq.filters.append(Q(pk__in=[]))
    else:
        sq.filters.append(Q(votes__user_id=uid, votes__score=3))


def _h_parent(sq: SearchQuery, key: str, value: str) -> None:
    v = value.strip().lower()
    if v in ("none", "null", "no"):
        sq.filters.append(Q(parent__isnull=True))
    elif v.isdigit():
        try:
            pid = _cast_checked(v, int)
        except ValueError:
            raise SearchError(f"invalid parent: {value!r}") from None
        # spec §2.4: parent query always includes the parent post itself
        sq.filters.append(Q(parent_id=pid) | Q(id=pid))
    else:
        raise SearchError(f"invalid parent: {value!r}")


def _parse_date(value: str) -> date:
    v = value.strip()
    if not _DATE_RE.match(v):
        raise SearchError(f"invalid date: {value!r}")
    try:
        return date.fromisoformat(v)
    except ValueError:
        raise SearchError(f"invalid date: {value!r}") from None


def _day_start_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=dt_timezone.utc)


def _h_date(sq: SearchQuery, key: str, value: str) -> None:
    # Sargable UTC half-open [start, next_day) bounds on created_at so
    # PostgreSQL directly uses post_created_at_desc_idx instead of wrapping
    # created_at in (created_at AT TIME ZONE 'UTC')::date.
    def _next_day_utc(d: date) -> datetime | None:
        if d >= date.max:
            return None
        return _day_start_utc(d) + timedelta(days=1)

    def _day_q(d: date) -> Q:
        start = _day_start_utc(d)
        nxt = _next_day_utc(d)
        if nxt is None:
            return Q(created_at__gte=start)
        return Q(created_at__gte=start, created_at__lt=nxt)

    value = value.strip()
    if "," in value:
        parts = [p.strip() for p in value.split(",") if p.strip()]
        if not parts:
            raise SearchError("date requires a value")
        q = Q()
        for p in parts:
            q |= _day_q(_parse_date(p))
        sq.filters.append(q)
        return
    if ".." in value:
        left, _, right = (s.strip() for s in value.partition(".."))
        if left and right:
            d_lo = _parse_date(left)
            d_hi = _parse_date(right)
            nxt = _next_day_utc(d_hi)
            if nxt is None:
                sq.filters.append(Q(created_at__gte=_day_start_utc(d_lo)))
            else:
                sq.filters.append(
                    Q(created_at__gte=_day_start_utc(d_lo), created_at__lt=nxt)
                )
        elif left:
            sq.filters.append(Q(created_at__gte=_day_start_utc(_parse_date(left))))
        elif right:
            nxt = _next_day_utc(_parse_date(right))
            if nxt is not None:
                sq.filters.append(Q(created_at__lt=nxt))
        else:
            raise SearchError(f"invalid date range: {value!r}")
        return
    for op in (">=", "<=", ">", "<", "="):
        if value.startswith(op):
            d = _parse_date(value[len(op):])
            start = _day_start_utc(d)
            if op == ">=":
                sq.filters.append(Q(created_at__gte=start))
            elif op == ">":
                nxt = _next_day_utc(d)
                if nxt is None:
                    sq.filters.append(Q(pk__in=[]))
                else:
                    sq.filters.append(Q(created_at__gte=nxt))
            elif op == "<=":
                nxt = _next_day_utc(d)
                if nxt is not None:
                    sq.filters.append(Q(created_at__lt=nxt))
            elif op == "<":
                sq.filters.append(Q(created_at__lt=start))
            else:  # "="
                sq.filters.append(_day_q(d))
            return
    sq.filters.append(_day_q(_parse_date(value)))


def _h_ext(sq: SearchQuery, key: str, value: str) -> None:
    parts = [p.strip().lower() for p in value.split(",") if p.strip()]
    if not parts:
        raise SearchError("ext requires a value")
    sq.filters.append(Q(file_ext__in=parts))


def _h_deleted(sq: SearchQuery, key: str, value: str) -> None:
    v = value.strip().lower()
    if v == "true":
        sq.include_deleted = True
        sq.filters.append(Q(status=Post.STATUS_DELETED))
    elif v == "all":
        sq.include_deleted = True
    else:
        raise SearchError(f"invalid deleted: {value!r}")


def _h_unlocked(sq: SearchQuery, key: str, value: str) -> None:
    v = value.strip().lower()
    if v == "rating":
        sq.filters.append(Q(is_rating_locked=False))
    else:
        raise SearchError(f"invalid unlocked: {value!r}")


def _h_shown(sq: SearchQuery, key: str, value: str) -> None:
    # spec §2.4: shown: filters on p.is_shown_in_index (NOT status —
    # hidden posts keep their status). Cheat-sheet semantics:
    #   shown:true → only shown posts   shown:only → only hidden posts
    #   shown:all  → all posts (no filter)
    # (Moebooru maps any non-"true" value to "hidden only"; youjo follows
    # the documented shown:all = all posts.) Setting shown_specified makes
    # the index view skip its default is_shown_in_index=True filter.
    v = value.strip().lower()
    sq.shown_specified = True
    if v == "true":
        sq.filters.append(Q(is_shown_in_index=True))
    elif v in ("only", "false"):
        sq.filters.append(Q(is_shown_in_index=False))
    elif v == "all":
        return
    else:
        raise SearchError(f"invalid shown: {value!r}")


def _h_holds(sq: SearchQuery, key: str, value: str) -> None:
    v = value.strip().lower()
    sq.holds_specified = True
    if v in ("only", "true"):
        sq.filters.append(Q(is_held=True))
    elif v == "all":
        return
    elif v == "false":
        sq.filters.append(Q(is_held=False))
    else:
        raise SearchError(f"invalid holds: {value!r}")


def _h_pending(sq: SearchQuery, key: str, value: str) -> None:
    v = value.strip().lower()
    sq.pending_specified = True
    if v in ("only", "true"):
        sq.filters.append(Q(status=Post.STATUS_PENDING))
    elif v == "all":
        return
    elif v == "false":
        sq.filters.append(~Q(status=Post.STATUS_PENDING))
    else:
        raise SearchError(f"invalid pending: {value!r}")


def _h_limit(sq: SearchQuery, key: str, value: str) -> None:
    v = value.strip()
    if not (v and v.isascii() and v.isdigit()):
        raise SearchError(f"invalid limit: {value!r}")
    stripped = v.lstrip("0") or "0"
    sq.limit_value = 1000 if len(stripped) > 4 else max(1, min(int(stripped), 1000))


def _h_ratio(sq: SearchQuery, key: str, value: str) -> None:
    # spec §2.4: :rational cast — "16:9" → round(16/9, 3) = 1.778,
    # compared against ROUND(width/height, 3); range syntax also accepted.
    value = value.strip()
    if not value:
        raise SearchError("ratio requires a value")
    if ":" in value:
        num, _, den = value.partition(":")
        try:
            r = round(float(num) / float(den), 3)
        except (ValueError, ZeroDivisionError, OverflowError):
            raise SearchError(f"invalid ratio: {value!r}") from None
        # ratio:nan:1 / ratio:inf:1 / ratio:1e308:1e-308 — a non-finite
        # result would reach the SQL comparison and 500
        if not math.isfinite(r):
            raise SearchError(f"invalid ratio: {value!r}")
        sq.uses_ratio = True
        sq.filters.append(Q(_ratio=r))
        return
    op, val = parse_range(value, cast=float)
    sq.uses_ratio = True
    if op == "between":
        sq.filters.append(Q(_ratio__range=val))
    elif op == "in":
        sq.filters.append(Q(_ratio__in=val))
    else:
        sq.filters.append(Q(**{f"_ratio__{op}": val}))


def _h_sub(sq: SearchQuery, key: str, value: str) -> None:
    """spec §2.4 ``sub:<username>:<name>`` (one subscription) /
    ``sub:<username>`` (all of a user's profile-visible subscriptions).

    Zero-storage: the subscription row stores only raw ``tag_query`` text;
    here it is compiled on the fly into the current query (single sub) or a
    disjunction of compiled sub-queries (multiple subs), then executed
    against the GIN-indexed ``tag_array``. Recursion is bounded by
    :data:`MAX_SUB_RECURSION_DEPTH`.
    """
    value = value.strip()
    if not value:
        raise SearchError("sub: requires a username or username:name")

    if ":" in value:
        username, _, sub_name = value.partition(":")
        subs = list(
            TagSubscription.objects.filter(
                user__username__iexact=username, name__iexact=sub_name
            )
        )
    else:
        username = value
        subs = list(
            TagSubscription.objects.filter(
                user__username__iexact=username, is_visible_on_profile=True
            )
        )

    if not subs:
        # User or subscription does not exist -> return empty result set safely
        sq.filters.append(Q(pk__in=[]))
        return

    budget = getattr(sq, "_budget", None)
    if budget is None:
        budget = {"subs": 0, "wildcards": 0}
        sq._budget = budget
    budget["subs"] += len(subs)
    if budget["subs"] > 30:
        raise SearchError("too many tag subscription expansions (max 30)")

    # If single subscription: merge its tokens directly into the current query
    if len(subs) == 1:
        sub_sq = SearchQuery.parse(
            subs[0].tag_query,
            _depth=getattr(sq, "_depth", 0) + 1,
            _budget=budget,
        )
        sq.required = list(dict.fromkeys(sq.required + sub_sq.required))
        sq.excluded = list(dict.fromkeys(sq.excluded + sub_sq.excluded))
        sq.optional = list(dict.fromkeys(sq.optional + sub_sq.optional))
        sq.wildcard_include = list(dict.fromkeys(sq.wildcard_include + sub_sq.wildcard_include))
        sq.wildcard_exclude = list(dict.fromkeys(sq.wildcard_exclude + sub_sq.wildcard_exclude))
        sq.wildcard_optional = list(dict.fromkeys(sq.wildcard_optional + sub_sq.wildcard_optional))
        if sub_sq.pool is not None:
            if sq.pool is None:
                sq.pool = sub_sq.pool
            else:
                if isinstance(sub_sq.pool, int):
                    sq.filters.append(
                        Q(pool_posts__active=True, pool_posts__pool_id=sub_sq.pool)
                    )
                elif sub_sq.pool == "*":
                    sq.filters.append(Q(pool_posts__active=True))
                else:
                    sq.filters.append(
                        Q(
                            pool_posts__active=True,
                            pool_posts__pool__name__ilike=_pool_name_pattern(sub_sq.pool),
                        )
                    )
        for spec in sub_sq.exclude_pools:
            if spec not in sq.exclude_pools:
                sq.exclude_pools.append(spec)
        sq.filters.extend(sub_sq.filters)
        sq.uses_mpixels = sq.uses_mpixels or sub_sq.uses_mpixels
        sq.uses_ratio = sq.uses_ratio or sub_sq.uses_ratio
        if sub_sq.id_specified:
            sq.id_specified = True
        if sub_sq.include_deleted:
            sq.include_deleted = True
        if sub_sq.holds_specified:
            sq.holds_specified = True
        if sub_sq.shown_specified:
            sq.shown_specified = True
        if sub_sq.pending_specified:
            sq.pending_specified = True
        return

    # If multiple subscriptions (sub:<username>): compile each subscription
    # and combine them with OR semantics: (Sub1) | (Sub2) | ...
    #
    # Every token class the single-sub path merges must carry into the
    # per-sub Q() here — wildcards (resolved against the tag table),
    # pool:/-pool: membership, and the mpixels:/ratio: annotation flags —
    # or subscriptions using them silently drop or 500 (unannotated
    # _mpixels/_ratio columns).
    sub_sqs = [
        SearchQuery.parse(
            sub.tag_query,
            _depth=getattr(sq, "_depth", 0) + 1,
            _budget=budget,
        )
        for sub in subs
    ]
    # Aliased tags: the single-sub path inherits alias resolution from
    # the outer _resolve_aliases() (the tokens are merged into this
    # query), but the per-sub Q()s below are applied as pre-built
    # filters — resolve every sub's tag groups in ONE batched query
    # (Moebooru TagAlias.to_aliased, applied per subscription).
    _all_tags: list[str] = []
    for sub_sq in sub_sqs:
        _all_tags.extend(sub_sq.required)
        _all_tags.extend(sub_sq.excluded)
        _all_tags.extend(sub_sq.optional)
    if _all_tags:
        from booru_core.tag_rules import apply_tag_aliases

        _alias_map = dict(zip(_all_tags, apply_tag_aliases(_all_tags)))
        for sub_sq in sub_sqs:
            sub_sq.required = list(dict.fromkeys(
                _alias_map.get(t, t) for t in sub_sq.required))
            sub_sq.excluded = list(dict.fromkeys(
                _alias_map.get(t, t) for t in sub_sq.excluded))
            sub_sq.optional = list(dict.fromkeys(
                _alias_map.get(t, t) for t in sub_sq.optional))
            sub_sq._aliases_resolved = True

    combined_q = Q()
    sub_uses_mpixels = False
    sub_uses_ratio = False
    for sub_sq in sub_sqs:
        sub_q = Q()
        if sub_sq.required:
            sub_q &= Q(tag_array__contains=sub_sq.required)
        union = list(sub_sq.optional)
        wildcard_patterns = sub_sq.wildcard_include + sub_sq.wildcard_optional
        budget["wildcards"] += len(wildcard_patterns) + len(sub_sq.wildcard_exclude)
        if budget["wildcards"] > MAX_SUB_WILDCARD_TOTAL:
            raise SearchError(
                f"too many wildcard tags across subscriptions "
                f"(max {MAX_SUB_WILDCARD_TOTAL})"
            )
        if wildcard_patterns:
            resolved = resolve_wildcards(wildcard_patterns)
            if resolved:
                union = sorted(set(union) | set(resolved))
            elif not union:
                sub_q &= Q(pk__in=[])  # wildcard-only sub, no matches
        if union:
            sub_q &= Q(tag_array__overlap=union)
        excl = list(sub_sq.excluded)
        if sub_sq.wildcard_exclude:
            excl = sorted(set(excl) | set(resolve_wildcards(sub_sq.wildcard_exclude)))
        if excl:
            sub_q &= ~Q(tag_array__overlap=excl)
        if sub_sq.pool is not None:
            if isinstance(sub_sq.pool, int):
                sub_q &= Q(pool_posts__active=True, pool_posts__pool_id=sub_sq.pool)
            elif sub_sq.pool == "*":
                sub_q &= Q(pool_posts__active=True)
            else:
                sub_q &= Q(
                    pool_posts__active=True,
                    pool_posts__pool__name__ilike=_pool_name_pattern(sub_sq.pool),
                )
        for spec in sub_sq.exclude_pools:
            if isinstance(spec, int):
                sub_q &= ~Exists(
                    PoolPost.objects.filter(
                        post_id=OuterRef("pk"), active=True, pool_id=spec
                    )
                )
            else:
                sub_q &= ~Exists(
                    PoolPost.objects.filter(
                        post_id=OuterRef("pk"),
                        active=True,
                        pool__name__ilike=_pool_name_pattern(spec),
                    )
                )
        for f in sub_sq.filters:
            sub_q &= f
        sub_uses_mpixels = sub_uses_mpixels or sub_sq.uses_mpixels
        sub_uses_ratio = sub_uses_ratio or sub_sq.uses_ratio
        if sub_sq.id_specified:
            sq.id_specified = True
        if sub_sq.include_deleted:
            sq.include_deleted = True
        if sub_sq.holds_specified:
            sq.holds_specified = True
        if sub_sq.shown_specified:
            sq.shown_specified = True
        if sub_sq.pending_specified:
            sq.pending_specified = True
        combined_q |= sub_q

    # Deduplicate multi-subscription matches via an id__in Subquery rather
    # than SELECT DISTINCT on the outer queryset: PostgreSQL forbids
    # SELECT DISTINCT combined with non-projected ORDER BY expressions such
    # as order:random, order:portrait, or pool sequence ordering.
    inner_qs = Post.objects.all()
    if sub_uses_mpixels:
        inner_qs = inner_qs.annotate(_mpixels=F("width") * F("height") / 1000000.0)
    if sub_uses_ratio:
        inner_qs = inner_qs.annotate(_ratio=RATIO_EXPR)
    sq.filters.append(Q(id__in=Subquery(inner_qs.filter(combined_q).values("id"))))


_HANDLERS = {
    "rating": _h_rating,
    "-rating": _h_rating_negated,
    "order": _h_order,
    "width": _h_numeric,
    "height": _h_numeric,
    "file_size": _h_numeric,
    "score": _h_numeric,
    "id": _h_numeric,
    "change": _h_numeric,
    "pixels": _h_numeric,
    "mpixels": _h_numeric,
    "md5": _h_md5,
    "source": _h_source,
    "status": _h_status,
    "creator": _h_creator,
    "user": _h_creator,  # moebouru alias
    "vote": _h_vote,
    "-vote": _h_vote_negated,
    "fav": _h_fav,
    "sub": _h_sub,  # spec §2.4 tag subscriptions (compiled at search time)
    "parent": _h_parent,
    "date": _h_date,
    "ext": _h_ext,
    "deleted": _h_deleted,
    "unlocked": _h_unlocked,
    "shown": _h_shown,
    "holds": _h_holds,
    "pending": _h_pending,
    "limit": _h_limit,
    "ratio": _h_ratio,
    "pool": _h_pool,
    "-pool": _h_pool_negated,
}


# ---------------------------------------------------------------------------
# Pagination parameter parsing
# ---------------------------------------------------------------------------
def parse_page_param(value: str | None) -> tuple[int | None, int]:
    """Parse moebouru's ``page`` parameter.

    ``page=3``      → (None, 3)     classic 1-based offset page
    ``page=b12345`` → (12345, 1)    keyset: posts with id < 12345
    """
    value = (value or "1").strip()
    if value[:1] in ("b", "B"):
        rest = value[1:]
        if not (rest and rest.isascii() and rest.isdigit()):
            raise SearchError(f"invalid page parameter: {value!r}")
        stripped = rest.lstrip("0") or "0"
        if len(stripped) > 19:
            return (1 << 63) - 1, 1
        return min(int(stripped), (1 << 63) - 1), 1
    if not (value and value.isascii() and value.isdigit()):
        raise SearchError(f"invalid page parameter: {value!r}")
    stripped = value.lstrip("0") or "0"
    if len(stripped) > 10:
        return None, MAX_PAGE_NUMBER
    return None, min(max(1, int(stripped)), MAX_PAGE_NUMBER)
