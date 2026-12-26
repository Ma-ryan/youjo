"""
Core models: Tag, Post and Note.

Tag storage is deliberately **not** a ManyToManyField. Moebooru-scale tag
search (millions of posts, millions of post↔tag rows) degrades badly on
join-based designs, so each Post denormalises its tags into:

* ``cached_tags`` — the canonical space-delimited string served to users and
  scrapers, and
* ``tag_array``   — a native PostgreSQL ``text[]`` column indexed by a
  composite GIN index (``btree_gin``) so containment probes
  (``tag_array @> ARRAY[...]``) are index-only.

Tag row counts are maintained as an atomic counter cache (``F()`` updates),
never recomputed with ``COUNT(*)``.
"""
from __future__ import annotations

import html
import re
import secrets
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.db import IntegrityError, connection, models, transaction
from django.db.models import CharField, Count, F
from django.db.models.expressions import RawSQL
from django.db.models.lookups import BuiltinLookup
from django.utils import timezone

# Moebooru ``users.last_deleted_post_seen_at`` default (1960-01-01 UTC):
# a fresh account has never acknowledged a deletion, so the badge counts
# every one of its deleted posts.
_DELETED_SEEN_EPOCH = datetime(1960, 1, 1, tzinfo=dt_timezone.utc)

# Moebooru Tag.find_or_create_by_name: preserve Danbooru/Moebooru punctuation
# (parentheses, colons, slashes, apostrophes, hyphens, emoticons, etc.); only
# lowercase, turn whitespace runs into underscores, strip control characters
# and backticks (reserved delimiter in /tag/summary.json), and strip leading
# search-operator prefixes (- / ~).
_TAG_FORBIDDEN_RE = re.compile(r"[\x00-\x1f\x7f`]+")
_TAG_SPACE_RE = re.compile(r"\s+")


def clean_tag_segment(raw: str) -> str:
    """Lowercase, collapse whitespace to underscores, and strip control
    characters and backticks while preserving Moebooru tag punctuation."""
    s = _TAG_FORBIDDEN_RE.sub("", (raw or "").strip().lower())
    return _TAG_SPACE_RE.sub("_", s)


def normalize_tag(raw: str) -> str:
    """Normalize a tag the way Moebooru does (``Tag.find_or_create_by_name``):
    lowercase, spaces to underscores, strip leading ``-``/``~`` operators and
    backticks/control chars, cap at 128 characters."""
    return clean_tag_segment(raw).lstrip("-~")[:128]


class _ILikeLookup(BuiltinLookup):
    """``name__ilike='hatsune_%'`` — case-insensitive LIKE, pattern as-is.

    Unlike ``icontains`` (which auto-wraps the value in ``%…%`` and
    escapes it), the pattern is bound verbatim. Needed for wildcard
    tag resolution (``*`` → ``%``); still served by the trigram GIN
    index, exactly like ``icontains``.
    """

    lookup_name = "ilike"

    def as_sql(self, compiler, connection):
        lhs, params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        return f"{lhs} ILIKE {rhs}", [*params, *rhs_params]

    as_postgresql = as_sql


CharField.register_lookup(_ILikeLookup)
models.TextField.register_lookup(_ILikeLookup)


class ImageHashField(models.BigIntegerField):
    """A 64-bit perceptual hash in a signed BIGINT (two's complement).

    dHash values span the full unsigned 64-bit range, which overflows
    Postgres' signed BIGINT at the top bit; stored two's-complement the
    round-trip is lossless and XOR Hamming distances are identical under
    the conversion, so ranking can use the stored value directly.
    """

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        if value is None:
            return None
        return value - (1 << 64) if value >= (1 << 63) else value

    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        return value + (1 << 64) if value < 0 else value


class Tag(models.Model):
    TYPE_GENERAL = 0
    TYPE_ARTIST = 1
    TYPE_COPYRIGHT = 3
    TYPE_CHARACTER = 4
    TYPE_CIRCLE = 5
    TYPE_FAULTS = 6

    TYPE_CHOICES = (
        (TYPE_GENERAL, "General"),
        (TYPE_ARTIST, "Artist"),
        (TYPE_COPYRIGHT, "Copyright"),
        (TYPE_CHARACTER, "Character"),
        (TYPE_CIRCLE, "Circle"),
        (TYPE_FAULTS, "Faults"),
    )

    TYPE_CSS_CLASS = {
        TYPE_GENERAL: "tag-type-general",
        TYPE_ARTIST: "tag-type-artist",
        TYPE_COPYRIGHT: "tag-type-copyright",
        TYPE_CHARACTER: "tag-type-character",
        TYPE_CIRCLE: "tag-type-circle",
        TYPE_FAULTS: "tag-type-faults",
    }

    TYPE_LABEL = {
        TYPE_GENERAL: "general",
        TYPE_ARTIST: "artists",
        TYPE_COPYRIGHT: "copyrights",
        TYPE_CHARACTER: "characters",
        TYPE_CIRCLE: "circles",
        TYPE_FAULTS: "faults",
    }

    # Singular CSS name (Moebooru ``Tag.type_name`` → ``tag-type-<name>``)
    TYPE_NAME = {
        TYPE_GENERAL: "general",
        TYPE_ARTIST: "artist",
        TYPE_COPYRIGHT: "copyright",
        TYPE_CHARACTER: "character",
        TYPE_CIRCLE: "circle",
        TYPE_FAULTS: "faults",
    }

    name = models.CharField(max_length=128, unique=True)
    tag_type = models.SmallIntegerField(choices=TYPE_CHOICES, default=TYPE_GENERAL)
    # Counter cache — updated atomically with F() expressions, never
    # recomputed via COUNT(*) over the post table.
    post_count = models.IntegerField(default=0)
    ambiguous = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    # Moebooru ``Tag#related`` counter cache: a flattened
    # ``name,count,name,count`` string, valid until
    # ``cached_related_expires_on`` (refreshed lazily on read).
    cached_related = models.TextField(default="", blank=True)
    cached_related_expires_on = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "tag"
        ordering = []
        indexes = [
            # pg_trgm GIN index → fast `name ILIKE '%frag%'` / autocomplete.
            GinIndex(
                fields=["name"],
                name="tag_name_trgm_gin",
                opclasses=["gin_trgm_ops"],
            ),
            models.Index(fields=["-created_at", "name"], name="tag_created_name_idx"),
            models.Index(fields=["-post_count", "name"], name="tag_post_count_name_idx"),
            models.Index(fields=["tag_type", "-created_at"], name="tag_type_created_idx"),
        ]

    def __str__(self) -> str:
        return self.name

    @classmethod
    def css_class(cls, tag_type: int) -> str:
        return cls.TYPE_CSS_CLASS.get(tag_type, "tag-type-general")

    @classmethod
    def label_for(cls, tag_type: int) -> str:
        return cls.TYPE_LABEL.get(tag_type, "general")

    @classmethod
    def type_name(cls, tag_type: int) -> str:
        return cls.TYPE_NAME.get(tag_type, "general")

    # ------------------------------------------------------------------
    # Related tags — Moebooru ``tag/related_tag_methods.rb``
    # ------------------------------------------------------------------

    #: Cap co-occurrence unnest scans to the newest N matching posts so popular
    #: tags (100k–1M+ posts) compute in milliseconds instead of unnesting tens
    #: of millions of rows. At <= 2000 posts results are exact.
    RELATED_SAMPLE_LIMIT = 2000

    @classmethod
    def calculate_related(cls, tags, limit: int | None = 25) -> list[list]:
        """Moebooru ``Tag.calculate_related`` — over up to the newest
        ``RELATED_SAMPLE_LIMIT`` available posts carrying *all* of ``tags``,
        count co-occurring tags. Returns ``[[name, count]]`` sorted by count
        desc (name tiebreaker); ``limit=None`` returns every co-occurring tag."""
        if isinstance(tags, str):
            tags = [tags]
        tags = list(tags)
        if not tags:
            return []
        sql = (
            "SELECT u.tag, COUNT(*)::int "
            "FROM ("
            "  SELECT tag_array FROM post "
            "  WHERE status <> %s AND NOT is_held AND tag_array @> %s::varchar[] "
            "  ORDER BY id DESC LIMIT %s"
            ") p "
            "CROSS JOIN LATERAL unnest(p.tag_array) AS u(tag) "
            "GROUP BY u.tag "
            "ORDER BY 2 DESC, u.tag ASC"
        )
        params: list = [
            Post.STATUS_DELETED,
            tags,
            cls.RELATED_SAMPLE_LIMIT,
        ]
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        with connection.cursor() as cur:
            cur.execute(sql, params)
            return [[name, count] for name, count in cur.fetchall()]

    @classmethod
    def calculate_related_by_type(cls, tag: str, tag_type: int, limit: int = 25) -> list[dict]:
        """Moebooru ``Tag.calculate_related_by_type`` — sampled + Redis-cached."""
        from django.core.cache import cache

        cache_key = f"youjo:tag_rel_type:{tag_type}:{limit}:{tag}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT t.name, COUNT(*)::int
                FROM (
                    SELECT tag_array FROM post
                    WHERE status <> %s
                      AND NOT is_held
                      AND tag_array @> ARRAY[%s]::varchar[]
                    ORDER BY id DESC
                    LIMIT %s
                ) p
                CROSS JOIN LATERAL unnest(p.tag_array) AS u
                JOIN tag t ON t.name = u
                WHERE t.tag_type = %s
                GROUP BY t.name
                ORDER BY 2 DESC, t.name
                LIMIT %s
                """,
                [
                    Post.STATUS_DELETED,
                    tag,
                    cls.RELATED_SAMPLE_LIMIT,
                    tag_type,
                    limit,
                ],
            )
            rows = cur.fetchall()
        out = [{"name": name, "post_count": count} for name, count in rows]
        cache.set(cache_key, out, 300)
        return out

    @classmethod
    def find_related(cls, tags) -> list[list]:
        """Moebooru ``Tag.find_related`` — one tag name resolves to the
        cached :meth:`related` list; multiple tags check Redis cache before
        running sampled ``calculate_related``."""
        if isinstance(tags, (list, tuple)):
            if len(tags) == 1:
                tags = tags[0]
            else:
                from django.core.cache import cache

                key_tags = sorted(dict.fromkeys(str(t) for t in tags if t))
                if not key_tags:
                    return []
                cache_key = "youjo:tag_rel_multi:" + ",".join(key_tags)
                cached = cache.get(cache_key)
                if cached is not None:
                    return cached
                res = cls.calculate_related(key_tags)
                cache.set(cache_key, res, 300)
                return res
        if tags:
            tag = cls.objects.filter(name=tags).first()
            if tag is not None:
                return tag.related()
        return []

    def related(self) -> list[list]:
        """Moebooru ``Tag#related`` — cached ``[name, count]`` pairs.
        Updates the DB row and returns ``pairs`` directly without a redundant
        ``refresh_from_db()`` SELECT."""
        if (
            self.cached_related_expires_on is None
            or timezone.now() > self.cached_related_expires_on
        ):
            length = self.post_count // 3
            length = max(12, min(8760, length))
            pairs = self.calculate_related(self.name)
            encoded = ",".join(f"{pair[0]},{pair[1]}" for pair in pairs)
            expires = timezone.now() + timedelta(hours=length)
            Tag.objects.filter(id=self.id).update(
                cached_related=encoded,
                cached_related_expires_on=expires,
            )
            self.cached_related = encoded
            self.cached_related_expires_on = expires
            return pairs
        parts = self.cached_related.split(",")
        if not parts or parts == [""]:
            return []
        return [[parts[i], int(parts[i + 1])] for i in range(0, len(parts), 2)]


class TagDataVersion(models.Model):
    """Single-row version counter for the client-side tag-completion blob.

    Moebooru's ``Moebooru::CacheHelper.get_version("tag")``: bumped on
    every tag/alias change so browsers holding the cached
    ``/tag/summary.json`` blob in localStorage can re-validate cheaply
    (``?version=N`` → ``{"unchanged": true}``) instead of refetching.
    """

    version = models.IntegerField(default=0)

    class Meta:
        db_table = "tag_data_version"

    CACHE_KEY = "youjo:tag_data_version"
    CACHE_TTL = 60

    @classmethod
    def current_version(cls) -> int:
        from django.core.cache import cache

        cached = cache.get(cls.CACHE_KEY)
        if cached is not None:
            return int(cached)
        row = cls.objects.filter(pk=1).first()
        ver = row.version if row is not None else 0
        cache.set(cls.CACHE_KEY, ver, cls.CACHE_TTL)
        return ver

    @classmethod
    def bump(cls) -> None:
        """Atomically increment the version — one statement, no exception
        path. Cache updates are deferred via ``transaction.on_commit`` so
        readers never cache a pre-commit MVCC snapshot under the new version."""
        from django.core.cache import cache
        from django.db import transaction

        with connection.cursor() as cur:
            cur.execute(
                "INSERT INTO tag_data_version (id, version) VALUES (1, 1) "
                "ON CONFLICT (id) "
                "DO UPDATE SET version = tag_data_version.version + 1 "
                "RETURNING version"
            )
            row = cur.fetchone()
        new_ver = int(row[0]) if row is not None else None

        def _sync_cache():
            if new_ver is not None:
                cache.set(cls.CACHE_KEY, new_ver, cls.CACHE_TTL)
            else:
                cache.delete(cls.CACHE_KEY)
            cache.delete("youjo:approved_aliases")

        transaction.on_commit(_sync_cache)


class TagAlias(models.Model):
    """Tag alias (Moebooru ``tag_aliases``) — maps a source tag name to its
    preferred destination name.

    youjo modernizations over the Moebooru original:

    * source/destination are stored as normalized tag *names* rather than
      an FK into the denormalised counter-cache ``tag`` table (youjo is
      name-centric: ``tag_array``/``cached_tags`` are the source of truth,
      so no FK-maintenance / find_or_create dance is needed);
    * validation (no chains: source/destination name sets stay disjoint)
      lives in ``booru_core.tag_rules``.

    Aliases resolve one step — the invariant that a destination is never
    itself a source makes ``apply_tag_aliases`` a single map lookup.
    """

    name = models.CharField(max_length=128, unique=True)
    dest = models.CharField(max_length=128, db_index=True)
    reason = models.TextField(blank=True, default="")
    is_pending = models.BooleanField(default=True, db_index=True)
    creator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tag_aliases",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tag_alias"
        ordering = ["-is_pending", "name"]
        indexes = [
            models.Index(fields=["-is_pending", "name"], name="tag_alias_pending_name_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.name} → {self.dest}"


class TagImplication(models.Model):
    """Tag implication (Moebooru ``tag_implications``) — posts tagged with
    ``predicate`` also get tagged ``consequent`` (transitively).

    Same name-based modernization as :class:`TagAlias`. Implications are
    expanded at tag-save time (baked into the post's tag set, as in
    Moebooru), never at search time.
    """

    predicate = models.CharField(max_length=128, db_index=True)
    consequent = models.CharField(max_length=128, db_index=True)
    reason = models.TextField(blank=True, default="")
    is_pending = models.BooleanField(default=True, db_index=True)
    creator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tag_implications",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tag_implication"
        ordering = ["-is_pending", "predicate", "consequent"]
        constraints = [
            models.UniqueConstraint(
                fields=["predicate", "consequent"],
                name="uniq_tag_implication_pair",
            ),
        ]
        indexes = [
            models.Index(
                fields=["-is_pending", "predicate", "consequent"],
                name="tag_implication_pending_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.predicate} ⇒ {self.consequent}"


class TagSubscription(models.Model):
    """A user's named, saved tag query (Moebooru ``tag_subscriptions``).

    Zero-storage result caching: the subscription stores only the raw
    ``tag_query`` text and is compiled on the fly at search time by
    :class:`booru_core.search.SearchQuery` (the ``sub:<user>:<name>``
    metatag), straight onto the GIN-indexed ``post.tag_array``.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tag_subscriptions",
    )
    name = models.CharField(max_length=64, db_index=True)
    tag_query = models.CharField(max_length=512)
    is_visible_on_profile = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "tag_subscription"
        unique_together = (("user", "name"),)
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.user.username}:{self.name}"


class FavoriteTag(models.Model):
    """A tag a user has favourited (Moebooru ``favorite_tags``).

    yande.re's profile "Favorite Tags" row: users pin individual tags and
    they are listed on the profile (linked to a search for the tag).
    Only existing tags may be favourited — favouriting is a way to
    bookmark tags, not to create them.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="favorite_tags",
    )
    tag = models.ForeignKey(Tag, on_delete=models.CASCADE, related_name="favorited_by")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "favorite_tag"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "tag"], name="uniq_favorite_tag_user_tag"
            )
        ]
        ordering = ["id"]

    def __str__(self) -> str:
        return f"{self.user.username}:{self.tag.name}"


class Artist(models.Model):
    """Artist registry entry (Moebooru ``artists``).

    The artist name doubles as an artist-type tag: an artist's posts are
    the posts tagged with ``name`` (the index's P link and the wiki
    page's post list both use the tag), and the artist's notes are the
    wiki page titled ``name`` (Moebooru ``Artist::NoteMethods``).

    youjo modernizations (documented):

    * URLs are one newline-separated ``TextField`` instead of a separate
      ``artist_urls`` table — the URL lookup is an ILIKE over the field,
      served by the trigram GIN index;
    * ``alias``/``group`` are real self-FKs with ``SET_NULL`` — deleting
      a canonical artist unlinks its aliases/members instead of leaving
      dangling integer ids (Moebooru rescues the ``RecordNotFound``);
    * renaming an artist renames its wiki page in the same transaction
      (in Moebooru the notes are stranded on the old title);
    * the name index filter is a normalized prefix match (Moebooru does
      a case-sensitive ``LIKE`` on the raw term, which never matches the
      normalized storage form for mixed-case input).
    """

    name = models.CharField(max_length=128, unique=True)
    urls = models.TextField(blank=True, default="")
    #: this artist is an alias of the linked (canonical) artist
    alias = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="aliases",
    )
    #: this artist is a member of the linked (group) artist
    group = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="members",
    )
    updater = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="artist_updates",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        db_table = "artist"
        ordering = ["name"]
        indexes = [
            models.Index(fields=["-updated_at"], name="artist_updated_desc_idx"),
            GinIndex(
                fields=["name"],
                name="artist_name_trgm_gin",
                opclasses=["gin_trgm_ops"],
            ),
            GinIndex(
                fields=["urls"],
                name="artist_urls_trgm_gin",
                opclasses=["gin_trgm_ops"],
            ),
        ]

    def __str__(self) -> str:
        return self.name


class Post(models.Model):
    STATUS_ACTIVE = "active"
    STATUS_PENDING = "pending"
    STATUS_DELETED = "deleted"
    STATUS_FLAGGED = "flagged"
    STATUS_CHOICES = (
        (STATUS_ACTIVE, "Active"),
        (STATUS_PENDING, "Pending (held)"),
        (STATUS_DELETED, "Deleted"),
        (STATUS_FLAGGED, "Flagged"),
    )

    RATING_SAFE = "s"
    RATING_QUESTIONABLE = "q"
    RATING_EXPLICIT = "e"

    # Core image metadata
    created_at = models.DateTimeField(default=timezone.now)
    file_size = models.BigIntegerField()
    width = models.IntegerField()
    height = models.IntegerField()
    md5 = models.CharField(max_length=32, unique=True)
    file_ext = models.CharField(max_length=8)

    # Derivative metadata
    sample_width = models.IntegerField(null=True, blank=True)
    sample_height = models.IntegerField(null=True, blank=True)
    sample_file_size = models.BigIntegerField(default=0)
    jpeg_width = models.IntegerField(null=True, blank=True)
    jpeg_height = models.IntegerField(null=True, blank=True)
    jpeg_file_size = models.BigIntegerField(default=0)
    preview_width = models.IntegerField(default=150)
    preview_height = models.IntegerField(default=150)
    actual_preview_width = models.IntegerField(default=150)
    actual_preview_height = models.IntegerField(default=150)

    # Image search (Moebooru post#similar): 64-bit dHash of the preview,
    # computed at ingest and Hamming-ranked at query time (see
    # booru_core.similar / booru_media.processor.perceptual_hash). Stored
    # two's-complement in the signed BIGINT (values with the top bit set
    # would overflow); XOR distances are identical under the conversion.
    # NULL for rows predating the column — backfilled lazily per post on
    # first search and in bulk by `manage.py backfill_image_hashes`.
    image_hash = ImageHashField(null=True, blank=True)

    # Classification & moderation
    rating = models.CharField(max_length=1, default="q")
    score = models.IntegerField(default=0)
    status = models.CharField(
        max_length=16,
        default=STATUS_ACTIVE,
        choices=STATUS_CHOICES,
    )
    creator = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="posts"
    )
    # Moderation workflow (moebouru JSON parity)
    approver = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="approved_posts",
    )
    is_rating_locked = models.BooleanField(default=False)
    is_note_locked = models.BooleanField(default=False)
    is_shown_in_index = models.BooleanField(default=True)
    is_held = models.BooleanField(default=False)
    # Monotonic incremental change counter (Moebooru posts.change_seq /
    # post_change_seq sequence) bumped automatically by a PostgreSQL trigger
    # on insert and tracked-field updates; powers change:<range> & order:change.
    change_seq = models.BigIntegerField(default=0)
    # Moebooru Post::FrameMethods — semicolon-separated "LxT,WxH" specs.
    # ``frames`` lists generated active frames; ``frames_pending`` lists the
    # latest requested frame layout.
    frames = models.TextField(blank=True, default="")
    frames_pending = models.TextField(blank=True, default="")
    last_noted_at = models.DateTimeField(null=True, blank=True)
    last_commented_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    source = models.TextField(blank=True, default="")
    parent = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="children"
    )
    has_children = models.BooleanField(default=False)

    # Denormalised tag strings & native array (see module docstring).
    cached_tags = models.TextField(blank=True, default="")
    tag_array = ArrayField(models.CharField(max_length=128), default=list)

    class Meta:
        db_table = "post"
        ordering = []
        indexes = [
            # Pure array_ops GIN index on tag_array (smaller & faster writes
            # than a composite btree_gin (tag_array, id) index).
            GinIndex(
                fields=["tag_array"],
                name="post_tag_array_gin",
                opclasses=["array_ops"],
            ),
            models.Index(fields=["-score", "-id"], name="post_score_desc_idx"),
            models.Index(fields=["-created_at"], name="post_created_at_desc_idx"),
            models.Index(
                fields=["-last_commented_at", "-id"],
                condition=models.Q(last_commented_at__isnull=False),
                name="post_last_commented_idx",
            ),
            models.Index(
                fields=["-last_noted_at", "-id"],
                condition=models.Q(last_noted_at__isnull=False),
                name="post_last_noted_idx",
            ),
            models.Index(fields=["creator", "-id"], name="post_creator_id_desc_idx"),
            models.Index(
                fields=["parent", "-id"],
                condition=models.Q(parent__isnull=False),
                name="post_parent_id_desc_idx",
            ),
            GinIndex(
                fields=["source"],
                name="post_source_trgm_gin",
                opclasses=["gin_trgm_ops"],
            ),
            # Moebooru ``post_status_idx``: partial index over non-active
            # statuses (moderation lists and ``status:`` searches).
            models.Index(
                fields=["status"],
                condition=models.Q(status__in=["pending", "deleted", "flagged"]),
                name="post_status_idx",
            ),
            # shown:only — the rare side (index-hidden posts)
            models.Index(
                fields=["-id"],
                condition=models.Q(is_shown_in_index=False),
                name="post_not_shown_idx",
            ),
            # rating:-filtered index scans (rare ratings on a big board)
            models.Index(fields=["rating", "-id"], name="post_rating_id_idx"),
            # holds:only / uploader hold queue (partial index on held posts)
            models.Index(
                fields=["-id"],
                condition=models.Q(is_held=True),
                name="post_is_held_idx",
            ),
            # incremental sync: change:<range> and order:change
            models.Index(fields=["change_seq"], name="post_change_seq_idx"),
        ]

    def __str__(self) -> str:
        return f"Post<{self.id} {self.md5}>"

    # -- derived URL helpers (public paths under MEDIA_URL) ----------------

    @property
    def file_path(self) -> str:
        return f"image/{self.md5[:2]}/{self.md5}.{self.file_ext}"

    @property
    def file_url(self) -> str:
        return f"{settings.MEDIA_URL}{self.file_path}"

    @property
    def sample_path(self) -> str | None:
        return f"sample/{self.md5[:2]}/{self.md5}.webp" if self.sample_width else None

    @property
    def sample_url(self) -> str | None:
        return f"{settings.MEDIA_URL}{self.sample_path}" if self.sample_path else None

    @property
    def has_jpeg(self) -> bool:
        return bool(self.jpeg_width)

    @property
    def jpeg_path(self) -> str | None:
        return f"jpeg/{self.md5[:2]}/{self.md5}.jpg" if self.jpeg_width else None

    @property
    def jpeg_url(self) -> str | None:
        return f"{settings.MEDIA_URL}{self.jpeg_path}" if self.jpeg_path else None

    @property
    def preview_path(self) -> str:
        return f"preview/{self.md5[:2]}/{self.md5}.webp"

    @property
    def preview_url(self) -> str:
        return f"{settings.MEDIA_URL}{self.preview_path}"

    @property
    def tag_list(self) -> list[str]:
        return list(self.tag_array) if self.tag_array else self.cached_tags.split()


class PostFrame(models.Model):
    """A cropped sub-frame of a Post (Moebooru ``post_frames``).

    Coordinates are in full-resolution original-image pixels:
    ``source_left`` x ``source_top``, ``source_width`` x ``source_height``.
    Generated crops live under ``MEDIA_ROOT/frame/`` and
    ``MEDIA_ROOT/frame-preview/``.
    """

    post = models.ForeignKey(
        Post, on_delete=models.CASCADE, related_name="post_frames"
    )
    is_target = models.BooleanField(default=False)
    is_active = models.BooleanField(default=False)
    is_created = models.BooleanField(default=False)
    source_top = models.IntegerField()
    source_left = models.IntegerField()
    source_width = models.IntegerField()
    source_height = models.IntegerField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "post_frame"
        indexes = [
            models.Index(fields=["post", "is_active"], name="post_frame_post_active_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "post",
                    "source_left",
                    "source_top",
                    "source_width",
                    "source_height",
                ],
                name="post_frame_unique_coords",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"PostFrame<{self.post_id} "
            f"{self.source_left}x{self.source_top},{self.source_width}x{self.source_height}>"
        )

    @property
    def filename(self) -> str:
        return (
            f"{self.post_id}-"
            f"{self.source_left}x{self.source_top}-"
            f"{self.source_width}x{self.source_height}.jpg"
        )

    @property
    def file_path(self) -> str:
        return f"frame/{self.filename}"

    @property
    def file_url(self) -> str:
        return f"{settings.MEDIA_URL}{self.file_path}"

    @property
    def preview_path(self) -> str:
        return f"frame-preview/{self.filename}"

    @property
    def preview_url(self) -> str:
        return f"{settings.MEDIA_URL}{self.preview_path}"


class Note(models.Model):
    """A rectangular text note overlaid on the post image (Moebooru ``notes``).

    ``x``/``y``/``width``/``height`` are stored in full-size image pixels
    (Moebooru's convention); the client scales them to the rendered image.
    ``body`` is free text where ``<tn>...</tn>`` marks a translated line.
    Notes are collaborative: any logged-in user may create/edit/deactivate
    (``is_active = False`` is Moebooru's soft "remove").
    """

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="notes")
    author = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="notes"
    )
    x = models.IntegerField(default=0)
    y = models.IntegerField(default=0)
    width = models.IntegerField(default=0)
    height = models.IntegerField(default=0)
    body = models.TextField(default="")
    is_active = models.BooleanField(default=True, db_index=True)
    # Moebooru ``version`` (acts_as_versioned): starts at 1, bumped on every
    # save that changes a versioned field; each save snapshots into
    # ``note_versions`` (see NoteVersion).
    version = models.IntegerField(default=1)
    # Full-text search over body (BEFORE trigger, GIN index — see migration).
    search_index = SearchVectorField(null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "note"
        ordering = ["id"]
        indexes = [
            # ``idx_notes__post`` (bare post) duplicated the automatic FK
            # index; this composite serves sync_last_noted_at's
            # (post, is_active) filter + (-updated_at, -id) order instead.
            models.Index(
                fields=["post", "is_active", "-updated_at"],
                name="idx_notes__post_active_updated",
            ),
        ]

    # -- Moebooru parity helpers -------------------------------------------

    def blank_body(self) -> None:
        """Moebooru ``before_save :blank_body``: empty body becomes (empty)."""
        if not self.body.strip():
            self.body = "(empty)"

    @property
    def formatted_body(self) -> str:
        """Moebooru ``Note#formatted_body``, XSS-safe.

        The body is HTML-escaped first, then ``<tn>``/``</tn>`` markers are
        turned into ``<br><p class="tn">`` / ``</p>`` and newlines become
        ``<br>`` (Moebooru post-processes with Loofah; escaping the whole
        body up front is the equivalent guarantee).
        """
        s = html.escape(self.body, quote=True)
        s = s.replace("&lt;tn&gt;", '<br><p class="tn">').replace(
            "&lt;/tn&gt;", "</p>"
        )
        return s.replace("\n", "<br>")

    @property
    def api_attributes(self) -> dict:
        """Moebooru ``Note#api_attributes`` (note index JSON contract)."""
        return {
            "id": self.id,
            "created_at": _iso8601(self.created_at),
            "updated_at": _iso8601(self.updated_at),
            "creator_id": self.author_id,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "is_active": self.is_active,
            "post_id": self.post_id,
            "body": self.body,
            "version": self.version,
        }


class NoteVersion(models.Model):
    """Immutable snapshot of a note at a given version (Moebooru ``note_versions``).

    One row per save that changes a versioned field (``x``, ``y``, ``width``,
    ``height``, ``body``, ``is_active``); powers the note history page and
    the revert action. ``post_id``/``author`` are denormalized for the
    history filters.
    """

    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name="versions")
    post = models.ForeignKey(
        Post, on_delete=models.CASCADE, related_name="note_versions"
    )
    author = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="note_versions"
    )
    version = models.IntegerField(default=1)
    x = models.IntegerField(default=0)
    y = models.IntegerField(default=0)
    width = models.IntegerField(default=0)
    height = models.IntegerField(default=0)
    body = models.TextField(default="")
    is_active = models.BooleanField(default=True)
    search_index = SearchVectorField(null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "note_versions"
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["post", "-id"], name="note_ver_post_id_desc_idx"),
            models.Index(fields=["author", "-id"], name="note_ver_author_id_desc_idx"),
        ]


class PostHistory(models.Model):
    """Audit row for a post save that touched a versioned field
    (Moebooru ``histories``/``history_changes``, flattened).

    Where Moebooru splits one save into a ``histories`` row plus one
    ``history_changes`` row per column (chained via ``previous_id``), youjo
    keeps **one row per save** with ``value``/``value_previous`` pairs for
    every versioned field. A ``NULL`` value means the field was not touched
    by that save; a ``NULL`` previous means it is the field's initial value
    (the row written at post creation). Display, diffing and undo all work
    off a single self-contained row.

    ``parent_id`` is the one versioned field whose legitimate value is
    ``None`` (no parent), so "parent cleared" is stored as the sentinel
    ``0`` — a post id is never 0 — and the readers
    (:meth:`changed_fields` / history undo) map it back to ``None``.
    """

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="history")
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="post_histories",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    # tags -> Post.cached_tags (space-delimited tag string)
    tags = models.TextField(null=True, blank=True)
    tags_previous = models.TextField(null=True, blank=True)
    rating = models.CharField(max_length=1, null=True, blank=True)
    rating_previous = models.CharField(max_length=1, null=True, blank=True)
    source = models.TextField(null=True, blank=True)
    source_previous = models.TextField(null=True, blank=True)
    parent_id = models.BigIntegerField(null=True, blank=True)
    parent_id_previous = models.BigIntegerField(null=True, blank=True)
    is_rating_locked = models.BooleanField(null=True, blank=True)
    is_rating_locked_previous = models.BooleanField(null=True, blank=True)
    is_note_locked = models.BooleanField(null=True, blank=True)
    is_note_locked_previous = models.BooleanField(null=True, blank=True)
    is_shown_in_index = models.BooleanField(null=True, blank=True)
    is_shown_in_index_previous = models.BooleanField(null=True, blank=True)

    class Meta:
        db_table = "post_history"
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["post", "-id"], name="idx_post_history__post"),
            models.Index(fields=["user", "-id"], name="post_history_user_id_desc_idx"),
        ]

    def changed_fields(self) -> dict:
        """Map ``field -> (value, previous)`` for fields this save changed.

        The ``parent_id`` ``0`` sentinel (parent cleared) is mapped back to
        ``None``; ``NULL`` still means "not touched by this save".
        """
        out = {}
        for field in POST_HISTORY_FIELDS:
            value = getattr(self, field)
            if value is None:
                continue
            previous = getattr(self, field + "_previous")
            if field == "parent_id":
                value = None if value == 0 else value
                previous = None if previous == 0 else previous
            out[field] = (value, previous)
        return out


#: Versioned fields tracked by PostHistory, in Moebooru's ``versioned`` order
#: (cached_tags, rating, source, is_rating_locked, is_note_locked,
#: is_shown_in_index, parent_id). ``tags`` maps to Post.cached_tags.
POST_HISTORY_FIELDS = (
    "tags",
    "rating",
    "source",
    "is_rating_locked",
    "is_note_locked",
    "is_shown_in_index",
    "parent_id",
)


class Pool(models.Model):
    """A named, ordered collection of posts (Moebooru ``pools``).

    ``name`` is unique and normalised: whitespace collapses to underscores
    (Moebooru ``normalize_name``); ``pretty_name`` renders spaces for
    display. Public pools can be edited by any member; private pools only
    by their creator (or mod+). ``post_count`` is a maintained counter
    (never ``COUNT(*)``), refreshed on add/remove.
    """

    name = models.CharField(max_length=255, unique=True)
    description = models.TextField(blank=True, default="")
    is_public = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True, db_index=True)
    post_count = models.IntegerField(default=0, db_index=True)
    creator = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="pools"
    )
    # Full-text search over name+description (BEFORE trigger, GIN index).
    search_index = SearchVectorField(null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pools"
        ordering = ["name"]
        indexes = [
            models.Index(fields=["-created_at"], name="idx_pools__created_at"),
            models.Index(fields=["-updated_at"], name="idx_pools__updated_at"),
            GinIndex(
                fields=["name"],
                name="pool_name_trgm_gin",
                opclasses=["gin_trgm_ops"],
            ),
        ]

    def __str__(self) -> str:
        return f"Pool<{self.id} {self.name}>"

    @property
    def pretty_name(self) -> str:
        return self.name.replace("_", " ")

    def get_zip_filename(self) -> str:
        """Moebooru ``Pool#get_zip_filename``: ``<pretty_name>.zip``."""
        return f"{self.pretty_name.replace('?', '')}.zip"

    def api_attributes(self) -> dict:
        """Moebooru ``Pool#api_attributes`` (spec §1.2.5 pools contract)."""
        return {
            "id": self.id,
            "name": self.name,
            "created_at": _iso8601(self.created_at),
            "updated_at": _iso8601(self.updated_at),
            "user_id": self.creator_id,
            "is_public": self.is_public,
            "post_count": self.post_count,
            "description": self.description,
        }


class PoolPost(models.Model):
    """Pool ↔ post membership (Moebooru ``pools_posts``).

    ``sequence`` is free text ordered naturally (numeric sequences sort
    numerically); ``active`` is a soft remove. ``next_post_id``/
    ``prev_post_id`` maintain the pool's prev/next navigation.
    """

    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="pool_posts")
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="pool_posts")
    sequence = models.CharField(max_length=255, default="0")
    active = models.BooleanField(default=True, db_index=True)
    next_post_id = models.BigIntegerField(null=True, blank=True)
    prev_post_id = models.BigIntegerField(null=True, blank=True)

    class Meta:
        db_table = "pools_posts"
        unique_together = [("pool", "post")]
        indexes = [
            models.Index(fields=["post", "pool"], name="idx_pools_posts__post"),
            # active membership is the common filter; the bare boolean
            # index on ``active`` is rarely selective
            models.Index(
                fields=["pool", "post"],
                condition=models.Q(active=True),
                name="idx_pools_posts__active",
            ),
            models.Index(
                fields=["post"],
                condition=models.Q(active=True),
                name="idx_pools_posts__post_active",
            ),
        ]


class PoolHistory(models.Model):
    """Pool activity audit trail (Moebooru's pools/pools_posts versioning,
    flattened the same way :class:`PostHistory` flattens post saves).

    One row per pool-related save. ``action``:

    * ``pool_create`` / ``pool_update`` / ``pool_delete`` — pool-level fields
      (``name``, ``description``, ``is_public``, ``is_active``); updates carry
      ``*_previous`` for the changed fields only, creates/deletes carry plain
      values;
    * ``member_add`` / ``member_remove`` / ``member_reorder`` — one
      membership event; ``post_id``/``sequence``/``active`` are the values
      after the event, with ``*_previous`` set where the event changed them.

    ``pool_id`` is denormalized (like Moebooru ``histories.group_by_id``) so
    rows survive the pool's hard delete; there is deliberately no FK.
    """

    ACTION_POOL_CREATE = "pool_create"
    ACTION_POOL_UPDATE = "pool_update"
    ACTION_POOL_DELETE = "pool_delete"
    ACTION_MEMBER_ADD = "member_add"
    ACTION_MEMBER_REMOVE = "member_remove"
    ACTION_MEMBER_REORDER = "member_reorder"

    pool_id = models.BigIntegerField(null=True, blank=True)
    # The pool's name at the time of the event (self-contained rows, and
    # keyword search over membership rows of since-deleted pools).
    pool_name = models.CharField(max_length=255, null=True, blank=True)
    user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="pool_histories"
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    action = models.CharField(max_length=32, db_index=True)

    # pool-level fields (NULL = untouched by this save)
    name = models.CharField(max_length=255, null=True, blank=True)
    name_previous = models.CharField(max_length=255, null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    description_previous = models.TextField(null=True, blank=True)
    is_public = models.BooleanField(null=True, blank=True)
    is_public_previous = models.BooleanField(null=True, blank=True)
    is_active = models.BooleanField(null=True, blank=True)
    is_active_previous = models.BooleanField(null=True, blank=True)

    # membership fields (NULL = untouched by this event)
    post_id = models.BigIntegerField(null=True, blank=True)
    post_id_previous = models.BigIntegerField(null=True, blank=True)
    sequence = models.CharField(max_length=255, null=True, blank=True)
    sequence_previous = models.CharField(max_length=255, null=True, blank=True)
    active = models.BooleanField(null=True, blank=True)
    active_previous = models.BooleanField(null=True, blank=True)

    class Meta:
        db_table = "pool_history"
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["pool_id", "-id"], name="idx_pool_history__pool"),
            models.Index(fields=["user", "-id"], name="idx_pool_history__user"),
        ]

    def __str__(self) -> str:
        return f"PoolHistory<{self.id} {self.action} pool={self.pool_id}>"


class WikiPage(models.Model):
    """A wiki page (Moebooru ``wiki_pages``).

    ``title`` is normalized to lowercase with underscores for spaces
    (``Moebooru WikiPage#normalize_title``) and unique case-insensitively.
    ``version`` starts at 1 and increments on every save that changes a
    versioned field (``title``, ``body``, ``is_locked``); each such save
    snapshots into :class:`WikiPageVersion` — the same modernized
    versioning pattern used for notes (one snapshot row per changed save,
    no-op saves write nothing).

    youjo deviation from Moebooru: Moebooru's ``lock!``/``unlock!`` raw-SQL
    update both the page AND every version row (its own FIXME admits the
    hack), which erases lock events from history. Here a lock/unlock is a
    normal versioned save, so the history's Changes column shows
    ``page lock``/``page unlock`` and ``?version=N`` displays the lock
    state as it was at that version.
    """

    title = models.CharField(max_length=255, unique=True)
    body = models.TextField(default="")
    user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="wiki_pages"
    )
    is_locked = models.BooleanField(default=False, db_index=True)
    version = models.IntegerField(default=1)
    ip_addr = models.GenericIPAddressField(null=True, blank=True)
    # Full-text search over title + body (tsvector maintained by the
    # wiki_page_search_index trigger; GIN-indexed).
    search_index = SearchVectorField(null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wiki_pages"
        ordering = ["title"]
        indexes = [
            models.Index(fields=["-updated_at"], name="idx_wiki_pages__updated_at"),
        ]

    # -- Moebooru parity helpers -------------------------------------------

    def save(self, *args, **kwargs):
        """Moebooru ``before_save :normalize_title`` runs on every save."""
        self.normalize_title()
        super().save(*args, **kwargs)

    def normalize_title(self) -> None:
        """Moebooru ``before_save :normalize_title``: spaces → ``_``, lowercase."""
        self.title = (self.title or "").replace(" ", "_").lower()

    @property
    def pretty_title(self) -> str:
        """Moebooru ``WikiPage#pretty_title``."""
        return self.title.replace("_", " ")

    @property
    def is_last_version(self) -> bool:
        """Moebooru ``WikiPage#last_version?`` (compares against the latest
        stored snapshot's version)."""
        return (
            self.versions.order_by("-version").values_list("version", flat=True).first()
            or 0
        ) == self.version

    @property
    def is_first_version(self) -> bool:
        return self.version == 1


class WikiPageVersion(models.Model):
    """Immutable snapshot of a wiki page at a given version (Moebooru
    ``wiki_page_versions``, ``acts_as_versioned_rails3``).

    One row per save that changed a versioned field (``title``, ``body``,
    ``is_locked``); powers the per-page history, the diff view and the
    revert action. ``user`` is the editor of that version.
    """

    wiki_page = models.ForeignKey(
        WikiPage, on_delete=models.CASCADE, related_name="versions"
    )
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="wiki_page_versions",
    )
    title = models.CharField(max_length=255)
    body = models.TextField(default="")
    is_locked = models.BooleanField(default=False)
    version = models.IntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wiki_page_versions"
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(
                fields=["wiki_page", "version"], name="uniq_wiki_page_versions__version"
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "-id"], name="idx_wiki_page_versions__user"
            ),
        ]

    @property
    def pretty_title(self) -> str:
        return self.title.replace("_", " ")


class ForumPost(models.Model):
    """A forum topic or reply (Moebooru ``forum_posts``).

    Moebooru's flat design, kept: **one table** — topics have
    ``parent_id = NULL``, replies point at their topic. ``title`` is
    meaningful for topics only (replies store an empty title).

    * ``response_count`` counts a topic's replies and is maintained
      transactionally on reply create/destroy (Moebooru's
      ``ParentMethods``);
    * ``is_sticky``/``is_locked`` apply to topics only (mod actions);
    * ``last_updated_by`` is the newest reply's creator on topics
      (Moebooru's ``updated_by`` column);
    * ``search_index`` is a tsvector over title + body (trigger-maintained,
      GIN-indexed) for the forum search page.
    """

    title = models.CharField(max_length=255, default="", blank=True)
    body = models.TextField()
    creator = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="forum_posts"
    )
    last_updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="forum_posts_updated",
    )
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True, related_name="children"
    )
    response_count = models.IntegerField(default=0)
    is_sticky = models.BooleanField(default=False)
    is_locked = models.BooleanField(default=False)
    search_index = SearchVectorField(null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "forum_post"
        ordering = ["id"]
        indexes = [
            models.Index(fields=["parent", "id"], name="idx_forum_post__parent"),
            models.Index(
                fields=["-updated_at"], name="idx_forum_post__updated_at"
            ),
            models.Index(
                fields=["-updated_at", "-id"],
                condition=models.Q(parent__isnull=True),
                name="forum_topics_updated_idx",
            ),
            models.Index(
                fields=["-is_sticky", "-updated_at", "-id"],
                condition=models.Q(parent__isnull=True),
                name="forum_topics_sticky_idx",
            ),
        ]

    # -- Moebooru parity helpers -------------------------------------------

    @property
    def is_parent(self) -> bool:
        """Moebooru ``ForumPost#is_parent?``."""
        return self.parent_id is None

    @property
    def root_id(self) -> int:
        """Moebooru ``ForumPost#root_id`` (one level only: replies point at
        the topic directly)."""
        return self.id if self.is_parent else self.parent_id

    @property
    def pages(self) -> int:
        """Moebooru ``ForumPost#pages``: reply pages, 30/page, min 1."""
        if self.response_count == 0:
            return 1
        return -(-self.response_count // FORUM_REPLIES_PER_PAGE)


def _iso8601(dt) -> int | str:
    """Rails-style ``Time#as_json`` (ISO 8601 UTC with milliseconds)."""
    if dt is None:
        return 0
    from datetime import datetime, timezone as dt_timezone

    return dt.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{dt.microsecond // 1000:03d}Z"
    )


class Comment(models.Model):
    """A post comment (Moebooru ``comment`` table, trimmed)."""

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="comments"
    )
    body = models.TextField()
    deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    # Moebooru ``is_spam``: set by the comment "Flag for deletion" action,
    # cleared by janitors on the comment moderation page.
    is_spam = models.BooleanField(default=False, db_index=True)
    # Full-text search index (tsvector, maintained by the comment_search
    # trigger; GIN-indexed). Mirrors Moebooru's text_search_index.
    search_index = SearchVectorField(null=True, editable=False)

    class Meta:
        db_table = "comment"
        ordering = ["id"]
        indexes = [
            # refresh_last_commented_at: (post, deleted) filter + newest first
            models.Index(
                fields=["post", "deleted", "-created_at"],
                name="comment_post_created_idx",
            ),
            models.Index(
                fields=["post", "-id"],
                condition=models.Q(deleted=False),
                name="comment_post_active_id_idx",
            ),
        ]

    @property
    def author_name(self) -> str:
        return self.author.username if self.author_id else "Anonymous"


class PostVote(models.Model):
    """A user's vote on a post (Moebooru ``post_votes``).

    Moebooru unifies "votes" and "favourites" in one table: a vote carries a
    score of 1 (good), 2 (great) or 3 (favourite), and *removing* a vote
    deletes the row (there is no score-0 row). ``Post.score`` is a counter
    cache of the sum of the post's votes, maintained with ``F()`` updates.

    youjo modernizations (documented):

    * non-mods may only vote 1–3 (Moebooru's mod-only ``-1`` dislike is not
      exposed, so "disliked" has no youjo counterpart);
    * the score counter is updated atomically with the vote row in one
      transaction (Moebooru recomputes it from the table with a raw SQL
      ``UPDATE ... SELECT SUM``).
    """

    post = models.ForeignKey(
        Post, on_delete=models.CASCADE, related_name="votes"
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="post_votes"
    )
    score = models.SmallIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "post_vote"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "post"], name="uniq_post_vote_user_post"
            )
        ]
        indexes = [
            # the post's score recomputation + "who voted this post"
            models.Index(fields=["post", "user"], name="post_vote_post_user_idx"),
            # the user's favourites list, most recently voted first
            models.Index(
                fields=["user", "-updated_at"], name="post_vote_user_updated_idx"
            ),
            # fav:<user> order:fav — (user, score=3) ordered by -id
            models.Index(
                fields=["user", "-id"],
                condition=models.Q(score=3),
                name="post_vote_fav_idx",
            ),
            models.Index(
                fields=["-updated_at"],
                name="post_vote_updated_desc_idx",
            ),
            models.Index(
                fields=["user", "score"],
                name="post_vote_user_score_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user_id} → {self.post_id} ({self.score})"


# ---------------------------------------------------------------------------
# Accounts & privileges
#
# Moebooru's ``users`` table carries a numeric privilege ladder
# (``CONFIG["user_levels"]`` in config/init_config.rb). We keep Django's
# built-in auth User as the credential store (PBKDF2 hashing, unique
# username) and layer the board-specific fields on a 1:1 ``UserProfile`` —
# that keeps the existing Post.creator / Comment.author FKs intact and the
# account schema trivially evolvable.
# ---------------------------------------------------------------------------

# config/init_config.rb CONFIG["user_levels"] — the numeric ladder is part of
# the data contract (levels are serialized to the JSON API), so it is kept
# verbatim rather than renumbered.
LEVEL_UNACTIVATED = 0
LEVEL_BLOCKED = 10
LEVEL_MEMBER = 20
LEVEL_PRIVILEGED = 30
LEVEL_CONTRIBUTOR = 33
LEVEL_JANITOR = 35
LEVEL_MOD = 40
LEVEL_ADMIN = 50

#: Moebooru forum: 30 replies per topic page (``ForumPost#pages``).
FORUM_REPLIES_PER_PAGE = 30

#: New registrations start here (CONFIG["starting_level"] = 20).
STARTING_LEVEL = LEVEL_MEMBER

#: Daily upload quota for members at or below this level
#: (CONFIG["member_post_limit"]).
MEMBER_POST_LIMIT = 16

#: Hourly comment quota for members at or below LEVEL_MEMBER
#: (CONFIG["member_comment_limit"]).
MEMBER_COMMENT_LIMIT = 2

#: After a post receives this many comments, new comments no longer bump
#: its last_commented_at (CONFIG["comment_threshold"]).
COMMENT_THRESHOLD = 40

LEVEL_NAMES: dict[int, str] = {
    LEVEL_UNACTIVATED: "Unactivated",
    LEVEL_BLOCKED: "Blocked",
    LEVEL_MEMBER: "Member",
    LEVEL_PRIVILEGED: "Privileged",
    LEVEL_CONTRIBUTOR: "Contributor",
    LEVEL_JANITOR: "Janitor",
    LEVEL_MOD: "Mod",
    LEVEL_ADMIN: "Admin",
}


class UserProfile(models.Model):
    """Board-level account data for a Django auth user."""

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="profile"
    )
    level = models.SmallIntegerField(default=STARTING_LEVEL)
    last_logged_in = models.DateTimeField(null=True, blank=True)
    # Moebooru ``users.last_deleted_post_seen_at`` (NOT NULL, default
    # 1960-01-01): the upload-page badge counts this user's posts deleted
    # by someone else after this timestamp.
    last_deleted_post_seen_at = models.DateTimeField(
        default=_DELETED_SEEN_EPOCH
    )

    # Moebooru "Tag Blacklist": one query per line; a post matching *all*
    # tags on a line is hidden from this user's index views.
    blacklisted_tags = models.TextField(blank=True, default="")

    # Moebooru "Edit Tags" (``users.my_tags``): space-separated favourite
    # editing tags surfaced in RelatedTags "My Tags" on post edit & upload.
    my_tags = models.TextField(blank=True, default="")

    # Moebooru ``users.api_key`` (``/settings/api``): per-user API key
    # generated on demand and resettable from account settings.
    api_key = models.CharField(max_length=64, blank=True, default="")

    # Upload quota bookkeeping (spec §3.1: posts created within the last
    # 24h count against member_post_limit; reset timestamp is bumped when
    # the quota expires).
    post_limit = models.IntegerField(null=True, blank=True)
    post_limit_reset = models.DateTimeField(null=True, blank=True)

    # Preference checkboxes from user#edit (user_params_for_update).
    # Moebooru users.* defaults: always_resize_images=false, receive_dmails=false,
    # show_samples=true, use_browser=false, show_advanced_editing=false.
    always_resize_images = models.BooleanField(default=False)
    receive_dmails = models.BooleanField(default=False)
    show_samples = models.BooleanField(default=True)
    # Moebooru users.use_browser defaults to false (opt-in via /user/settings/).
    use_browser = models.BooleanField(default=False)
    show_advanced_editing = models.BooleanField(default=False)

    # Moebooru ``users.last_forum_topic_read_at``: the newest forum topic
    # edit the viewer has seen; powers the unread-topic styling and the
    # Forums tab badge. NULL = never read (everything is unread).
    last_forum_topic_read_at = models.DateTimeField(null=True, blank=True)

    # Moebooru ``users.has_mail``: unread dmails exist for this account
    # (drives the "New Mail" nav badge).
    has_mail = models.BooleanField(default=False)

    # Moebooru ``users.invite_count``: vouches the member may spend on
    # user#invites (raising another member's level, at most Contributor).
    # Admin-maintained in Moebooru (no app code grants invites; the
    # member can neither read nor write it outside the invite action).
    invite_count = models.IntegerField(default=0)

    # Moebooru ``users.invited_by``: who vouched for this member.
    invited_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invited_profiles",
    )

    # Moebooru ``users.avatar_post_id``: the post the member's avatar is
    # taken from. youjo renders the post's sample (or preview) image
    # directly — the Moebooru pre-cropped data/avatars/<id>.jpg files are
    # not ported; the crop region below is applied with CSS instead.
    avatar_post = models.ForeignKey(
        Post,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="avatar_users",
    )

    # Moebooru ``users.avatar_left/right/top/bottom``: the avatar crop
    # region as fractions (0..1) of the source image, validated in
    # ``User#set_avatar``. All zeros = no crop saved (legacy row) → the
    # whole image centre-cropped (the pre-crop-port behaviour).
    avatar_left = models.FloatField(default=0.0)
    avatar_right = models.FloatField(default=0.0)
    avatar_top = models.FloatField(default=0.0)
    avatar_bottom = models.FloatField(default=0.0)

    class Meta:
        db_table = "user_profile"

    def __str__(self) -> str:
        return self.user.username

    # -- avatar (User avatar methods, ported) ------------------------------

    def has_avatar(self) -> bool:
        """Moebooru ``User#has_avatar?`` (plus: the source post must still
        be visible — its image is what the avatar renders)."""
        post = self.avatar_post
        return post is not None and post.status != Post.STATUS_DELETED

    def avatar_url(self) -> str | None:
        """The image behind the avatar: the post's sample when one exists,
        otherwise its 300px preview (always present)."""
        post = self.avatar_post
        if post is None:
            return None
        return post.sample_url or post.preview_url

    #: Moebooru ``CONFIG["avatar_max_width" / "avatar_max_height"]`` — the
    #: avatar's longest side, in pixels.
    AVATAR_MAX_SIZE = 125

    def has_avatar_crop(self) -> bool:
        """Moebooru ``User#set_avatar`` validation: each of left/right/
        top/bottom is in [0..1] with top < bottom and left < right.
        All zeros (no crop saved) is *not* a valid region."""
        l, r = self.avatar_left, self.avatar_right
        t, b = self.avatar_top, self.avatar_bottom
        return (
            0 <= t <= 1
            and 0 <= b <= 1
            and 0 <= l <= 1
            and 0 <= r <= 1
            and t < b
            and l < r
        )

    def avatar_render(self) -> dict | None:
        """CSS geometry for rendering the avatar without a pre-cropped
        file (the Moebooru ``set_avatar`` crop math, applied client-side):
        the crop region — fractions of the source image — scaled so its
        longest side is :data:`AVATAR_MAX_SIZE`, aspect preserved.

        Returns ``None`` without a visible avatar, else a dict with the
        avatar box size (``box_width``/``box_height``), the source image's
        rendered size (``img_width``/``img_height``) and its negative
        offsets (``img_left``/``img_top``) that reveal the crop region,
        plus the image ``url`` and the post ``id``.
        """
        post = self.avatar_post
        if post is None or post.status == Post.STATUS_DELETED:
            return None
        img_w = float(post.sample_width or post.preview_width or 0)
        img_h = float(post.sample_height or post.preview_height or 0)
        if img_w <= 0 or img_h <= 0:
            return None
        if self.has_avatar_crop():
            l, r, t, b = (
                self.avatar_left,
                self.avatar_right,
                self.avatar_top,
                self.avatar_bottom,
            )
        else:
            # No crop saved (avatar set before cropping was ported): the
            # centre square — the old object-fit:cover behaviour.
            side = min(img_w, img_h)
            l = (img_w - side) / (2 * img_w)
            r = l + side / img_w
            t = (img_h - side) / (2 * img_h)
            b = t + side / img_h
        crop_w = (r - l) * img_w
        crop_h = (b - t) * img_h
        scale = self.AVATAR_MAX_SIZE / max(crop_w, crop_h)
        return {
            "url": post.sample_url or post.preview_url,
            "post_id": post.id,
            "box_width": round(crop_w * scale, 2),
            "box_height": round(crop_h * scale, 2),
            "img_width": round(img_w * scale, 2),
            "img_height": round(img_h * scale, 2),
            "img_left": round(-l * img_w * scale, 2),
            "img_top": round(-t * img_h * scale, 2),
        }

    # -- privilege ladder (UserLevelMethods, ported) ----------------------

    def is_member_or_higher(self) -> bool:
        return self.level >= LEVEL_MEMBER

    def is_privileged_or_higher(self) -> bool:
        return self.level >= LEVEL_PRIVILEGED

    def is_contributor_or_higher(self) -> bool:
        return self.level >= LEVEL_CONTRIBUTOR

    def is_janitor_or_higher(self) -> bool:
        return self.level >= LEVEL_JANITOR

    def is_mod_or_higher(self) -> bool:
        return self.level >= LEVEL_MOD

    def is_admin_or_higher(self) -> bool:
        return self.level >= LEVEL_ADMIN

    @property
    def pretty_level(self) -> str:
        return LEVEL_NAMES.get(self.level, str(self.level))

    def regenerate_api_key(self) -> str:
        """Generate and persist a fresh URL-safe API key."""
        self.api_key = secrets.token_urlsafe(32)
        self.save(update_fields=["api_key"])
        return self.api_key

    def ensure_api_key(self) -> str:
        """Return the existing API key or lazily mint one."""
        if not self.api_key:
            return self.regenerate_api_key()
        return self.api_key

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        self.__dict__.pop("_active_ban_cached", None)
        return super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)

    @property
    def active_ban(self) -> "Ban | None":
        """The currently effective ban, if any (Moebooru ``User#ban``).

        Memoized on the ``UserProfile`` instance so decorators, views,
        context processors, and middleware share a single DB lookup per
        request. Cleared automatically by ``refresh_from_db()``.
        """
        if "_active_ban_cached" in self.__dict__:
            return self.__dict__["_active_ban_cached"]
        from django.db.models import Q
        from django.utils import timezone as _tz

        ban = (
            self.user.bans.filter(
                Q(expires_at__isnull=True) | Q(expires_at__gt=_tz.now())
            )
            .order_by("-created_at")
            .first()
        )
        self.__dict__["_active_ban_cached"] = ban
        return ban


class UserRecord(models.Model):
    """A member's reputation entry for another member (Moebooru
    ``user_records``): a positive or negative mark with an optional comment.

    The profile's "Record" row shows the net count (positives minus
    negatives, or "None" when there are no records). Moebooru's dmail
    notification on save is not ported (youjo has no dmail).
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="user_records",
    )
    record_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="records_created",
    )
    is_positive = models.BooleanField()
    comment = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        db_table = "user_record"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "created_at"], name="user_record_user_idx"),
        ]

    def __str__(self) -> str:
        mark = "+" if self.is_positive else "-"
        return f"{self.record_by.username}: {mark}{self.user.username}"


class Dmail(models.Model):
    """A direct message between two users (Moebooru ``dmails``).

    Ported semantics:

    * ``to``/``sender`` map to Moebooru's ``to_id``/``from_id`` columns;
    * replies share a thread: every reply stores the *first* message's id
      in ``parent`` (Moebooru's ``parent_id``), so a conversation is the
      root plus everything pointing at it;
    * ``display_title`` shows ``Re: `` for replies (Moebooru overrides
      the title getter);
    * creating a dmail sets the recipient's ``has_mail`` flag (the "New
      Mail" nav badge); reading the last unread one clears it
      (``mark_as_read`` / Moebooru ``mark_as_read!``);
    * Moebooru's email delivery on send is not ported (youjo sends no
      email — the ``receive_dmails`` preference is therefore inert).
    """

    to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="dmails_received",
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        db_column="from_id",
        related_name="dmails_sent",
    )
    title = models.CharField(max_length=100)
    body = models.TextField()
    has_seen = models.BooleanField(default=False)
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True,
        related_name="replies",
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        db_table = "dmail"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["to", "-created_at", "-id"], name="dmail_to_desc_idx"
            ),
            models.Index(
                fields=["sender", "-created_at", "-id"], name="dmail_from_desc_idx"
            ),
            # the unread-badge check (mark_as_read / has_mail)
            models.Index(
                fields=["to"],
                condition=models.Q(has_seen=False),
                name="dmail_unread_to_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.sender_id} -> {self.to_id}: {self.title}"

    @property
    def display_title(self) -> str:
        """Moebooru ``Dmail#title``: replies render with a ``Re: `` prefix."""
        return f"Re: {self.title}" if self.parent_id else self.title

    def mark_as_read(self, viewer) -> None:
        """Moebooru ``Dmail#mark_as_read!``: mark seen, and clear the
        recipient's ``has_mail`` badge when no unread dmails remain.

        The badge clear runs under a row lock (matching the dmail-create
        path, which also locks the profile): without it, a mail arriving
        between the unread check and the save would have its
        ``has_mail=True`` written over back to False.
        """
        if self.has_seen:
            return
        self.has_seen = True
        self.save(update_fields=["has_seen"])
        profile = getattr(viewer, "profile", None)
        if profile is not None and profile.has_mail:
            from django.db import transaction as _tx

            with _tx.atomic():
                locked = UserProfile.objects.select_for_update().get(
                    pk=profile.pk
                )
                if locked.has_mail and not Dmail.objects.filter(
                        to=viewer, has_seen=False).exists():
                    locked.has_mail = False
                    locked.save(update_fields=["has_mail"])


class Inline(models.Model):
    """A user-owned group of inline images (Moebooru ``inlines``).

    Inlines are referenced from DText bodies as ``image #<id>``
    (forum/wiki/comment rendering turns the mention into an expandable
    image block — see ``booru_core.inlines.format_inlines``).
    """

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="inlines"
    )
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "inline"
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"Inline<{self.id} {self.description[:20]!r}>"


class InlineImage(models.Model):
    """One image in an inline group (Moebooru ``inline_images``).

    * ``sequence`` is 1-based and dense (the edit UI renumbers on save —
      Moebooru ``Inline#renumber_sequences``);
    * media files are shared by md5 across inlines (copies reference the
      same files); the on-disk files are garbage-collected only when the
      last ``InlineImage`` using an md5 disappears (Moebooru
      ``InlineImage#delete_file``);
    * sample/preview derive with the inline sample box (800x600, Moebooru
      ``inline_sample_width/height``), not the post's 1280 px long edge.
    """

    inline = models.ForeignKey(
        Inline, on_delete=models.CASCADE, related_name="inline_images"
    )
    sequence = models.PositiveIntegerField(default=1)
    # Original file's on-disk bytes (per-user inline storage quota —
    # see services.add_inline_image). Shared files are counted per
    # referencing row (conservative); rows predating the column count
    # as 0.
    file_size = models.PositiveBigIntegerField(default=0)
    md5 = models.CharField(max_length=32, db_index=True)
    file_ext = models.CharField(max_length=8)
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    sample_width = models.PositiveIntegerField(null=True, blank=True)
    sample_height = models.PositiveIntegerField(null=True, blank=True)
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "inline_image"
        ordering = ["sequence", "id"]
        # No DB-level (inline, md5) uniqueness: Moebooru dedups in the
        # controller (add_inline_image does the same), and a hard
        # constraint would break the crop action, which legitimately
        # overwrites an image's md5 with the re-encode's md5.
        indexes = [
            models.Index(
                fields=["inline", "sequence"], name="inline_image_seq_idx"
            ),
        ]

    def __str__(self) -> str:
        return f"InlineImage<{self.id} #{self.sequence} {self.md5}>"

    # -- derived URL helpers (dedicated ``inline/`` prefix, see below) --------
    #
    # Deliberately NOT the Post sharded layout: posts and inlines share
    # md5-keyed file names, so storing inline media under the same
    # image/sample/preview prefixes would let an inline upload overwrite a
    # post's derivatives and an inline delete GC a live post's files
    # (Moebooru shares the namespace; youjo isolates it).

    @property
    def file_path(self) -> str:
        return f"inline/image/{self.md5[:2]}/{self.md5}.{self.file_ext}"

    @property
    def file_url(self) -> str:
        return f"{settings.MEDIA_URL}{self.file_path}"

    @property
    def sample_path(self) -> str | None:
        return (
            f"inline/sample/{self.md5[:2]}/{self.md5}.webp"
            if self.sample_width
            else None
        )

    @property
    def sample_url(self) -> str | None:
        return f"{settings.MEDIA_URL}{self.sample_path}" if self.sample_path else None

    @property
    def preview_path(self) -> str:
        return f"inline/preview/{self.md5[:2]}/{self.md5}.webp"

    @property
    def preview_url(self) -> str:
        return f"{settings.MEDIA_URL}{self.preview_path}"

    @property
    def preview_dimensions(self) -> tuple[int, int]:
        """Moebooru ``InlineImage#preview_dimensions``: the 150 px fit-box
        applied to the original (computed, not stored — same as
        Moebooru)."""
        scale = min(150 / self.width, 150 / self.height, 1.0)
        return (round(self.width * scale), round(self.height * scale))


class Ban(models.Model):
    """A user ban (Moebooru ``bans`` table, trimmed to the essentials).

    ``expires_at`` of NULL means the ban is permanent. Banned users cannot
    log in while a ban is active; the profile page shows the reason.
    """

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="bans"
    )
    reason = models.TextField(blank=True, default="")
    banned_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "ban"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"], name="ban_user_created_desc_idx"),
        ]

    def __str__(self) -> str:
        return f"ban on {self.user.username}"

    def is_active(self) -> bool:
        return self.expires_at is None or self.expires_at > timezone.now()


class IpBan(models.Model):
    """Moebooru ``ip_bans`` — a ban on an IP address or CIDR range.

    ``ip_addr`` is a single address (``203.0.113.5``) or a mask
    (``203.0.113.0/24``), stored in the form it was validated to; the
    check is containment (Moebooru's Postgres ``ban_ip <<= remote_ip``),
    so one row can cover a whole subnet. ``expires_at`` of NULL is
    permanent. The ``IpBanMiddleware`` (booru_ui.middleware) enforces
    these on every request — Moebooru's ``check_ip_ban`` before_action —
    redirecting to ``/banned/`` and auto-deleting expired bans covering
    the client.
    """

    ip_addr = models.CharField(max_length=45, db_index=True)
    reason = models.TextField(blank=True, default="")
    banned_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "ip_bans"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["expires_at"],
                condition=models.Q(expires_at__isnull=False),
                name="ip_ban_expires_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"ip ban {self.id} ({self.ip_addr})"

    def is_active(self) -> bool:
        return self.expires_at is None or self.expires_at > timezone.now()

    def contains_ip(self, ip: str) -> bool:
        """Is ``ip`` inside this ban's address/range (Moebooru ``<<=``)?"""
        import ipaddress

        try:
            network = ipaddress.ip_network(self.ip_addr, strict=False)
            address = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return address.version == network.version and address in network

    @staticmethod
    def normalize(raw: str) -> str:
        """Validate ``raw`` (address or CIDR) and return its stored form.

        Raises ``ValueError`` when it is not a valid IP address or mask.
        """
        import ipaddress

        raw = (raw or "").strip()
        if "/" in raw:
            return str(ipaddress.ip_network(raw, strict=False))
        return str(ipaddress.ip_address(raw))


class LoginAttempt(models.Model):
    """Rolling event counter for the credential endpoints (login,
    check, signup, password reset) — brute-force / enumeration /
    account-spam protection (Moebooru has none of this).

    ``key`` is the composite ``<endpoint>:<client-ip>:<account>``;
    ``failures`` counts events inside the endpoint's sliding window
    (booru_core.ratelimit resets it in the same atomic upsert when the
    last event fell out of the window). The DB — not a process-local
    cache — holds the counters: Granian runs one process per core, and a
    per-process counter would multiply every limit by the worker count.
    """

    key = models.CharField(max_length=255, primary_key=True)
    failures = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "login_attempts"

    def __str__(self) -> str:
        return f"login attempts {self.key} ({self.failures})"


class Flag(models.Model):
    """Flag/deletion record for a post (Moebooru ``flag_details``, 1:1).

    Present for posts whose status is flagged / pending / deleted.
    ``user`` is NULL for system actions (e.g. automated pending→deleted
    expiry). Serialized as ``flag_detail`` in the JSON API (spec §1.2.3).
    """

    post = models.OneToOneField(
        Post, on_delete=models.CASCADE, related_name="flag_detail"
    )
    user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="flags",
    )
    reason = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    is_resolved = models.BooleanField(default=False)

    class Meta:
        db_table = "flag"
        ordering = ["-created_at"]
        indexes = [
            # Flag.new_deleted_posts: created_at > last-seen scan
            models.Index(fields=["-created_at"], name="flag_created_at_idx"),
        ]

    def __str__(self) -> str:
        return f"flag on post {self.post_id}"

    @property
    def flagged_by(self) -> str:
        return self.user.username if self.user_id else "system"

    @classmethod
    def new_deleted_posts(cls, user) -> int:
        """Moebooru ``FlaggedPostDetail.new_deleted_posts`` — how many of
        this user's posts were deleted by someone else since
        ``last_deleted_post_seen_at`` (the upload-page badge).

        Moebooru's SQL is ``p.user_id = ? AND fpd.user_id <> ?``: a ``<>``
        comparison against NULL is never true, so *system* deletions
        (``user IS NULL``) are not counted either. Django's
        ``exclude(user=…)`` is null-safe (it keeps NULLs), so the system
        rows must be dropped with ``user__isnull=False`` explicitly.

        youjo modernization: Moebooru's 1-minute ``Rails.cache`` around
        the count is dropped (no cache backend; the query is a cheap
        index scan over one user's flag rows).
        """
        if user is None or not user.is_authenticated:
            return 0
        seen_at = user.profile.last_deleted_post_seen_at
        if seen_at is None:
            return 0
        return (
            cls.objects
            .filter(
                post__status=Post.STATUS_DELETED,
                post__creator=user,
                created_at__gt=seen_at,
                user__isnull=False,
            )
            .exclude(user=user)
            .count()
        )


# ---------------------------------------------------------------------------
# Background jobs (Moebooru ``job_tasks``) + the batch upload queue
# (Moebooru ``batch_uploads``)
# ---------------------------------------------------------------------------


class JobTask(models.Model):
    """A background job queue entry (Moebooru ``JobTask``).

    Moebooru runs a dedicated worker process (``JobTask.execute_all``) that
    claims pending rows one by one. youjo runs the equivalent loop as a
    daemon thread in each server process (see :mod:`booru_core.jobs`); rows
    are claimed with an atomic ``pending -> processing`` transition, so the
    Granian worker processes never double-run a job.

    * ``repeat_count = 0``  — one-shot: the job finishes after one run
    * ``repeat_count < 0``  — permanent: the job stays pending and re-runs
      forever (Moebooru's recurring maintenance jobs, e.g.
      ``periodic_maintenance`` seeded with ``repeat_count = -1``)

    youjo only runs the job types that have real work here (Moebooru's list
    is larger — it also mirrors posts, post frames and tag subscription
    counts, none of which exist in youjo):

    * ``periodic_maintenance`` — recalculates the ``Tag.post_count`` /
      ``Pool.post_count`` counter caches, then sleeps until
      ``data["next_run"]`` (6 h, Moebooru parity)
    * ``approve_tag_alias`` / ``approve_tag_implication`` — one-shot retag
      sweeps (the same code the inline approval path uses)
    * ``upload_batch_posts`` — permanent: claims the oldest pending
      :class:`BatchUpload` and ingests it as a held post (Moebooru
      ``BatchUpload#run``)
    """

    TASK_TYPES = (
        "periodic_maintenance",
        "approve_tag_alias",
        "approve_tag_implication",
        "mass_tag_edit",
        "upload_batch_posts",
    )
    STATUSES = ("pending", "processing", "finished", "error")
    STATUS_PENDING = "pending"
    STATUS_PROCESSING = "processing"
    STATUS_FINISHED = "finished"
    STATUS_ERROR = "error"

    task_type = models.CharField(max_length=64)
    data = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=16, default=STATUS_PENDING)
    status_message = models.TextField(blank=True, default="")
    repeat_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "job_tasks"
        indexes = [
            models.Index(
                fields=["status", "-id"], name="job_tasks_status_id_idx"
            ),
            models.Index(
                fields=["updated_at"],
                condition=models.Q(status="processing"),
                name="job_task_processing_upd_idx",
            ),
            models.Index(
                fields=["task_type"],
                name="job_task_type_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"job task {self.id} ({self.task_type}, {self.status})"


class BatchUpload(models.Model):
    """Moebooru ``batch_uploads`` — one queued batch-upload entry.

    A contributor points the batch queue at a web page full of image links
    (``/batch/create/``), selects the files to fetch, and each selected URL
    becomes one row here. The permanent ``upload_batch_posts`` job (see
    :mod:`booru_core.jobs`) claims the oldest ``pending`` row and ingests
    the image as a held post (the queued tags always carry the ``hold``
    metatag, Moebooru ``BatchUpload#run``).

    * ``active`` — this row is being processed right now (Moebooru's guard
      so two workers never run one URL at once; the index shows "Uploading"
      while it is set);
    * ``status`` — ``pending`` / ``paused`` / ``error`` / ``finished``;
    * ``data`` — the run outcome: ``{"success": true, "post_id"}`` or
      ``{"success": false, "error", "post_id"}`` (``post_id`` present only
      for an MD5 duplicate).

    Unique per (user, url): re-queueing a URL just updates its tags.
    """

    STATUS_PENDING = "pending"
    STATUS_PAUSED = "paused"
    STATUS_ERROR = "error"
    STATUS_FINISHED = "finished"
    STATUS_CHOICES = (
        (STATUS_PENDING, "Pending"),
        (STATUS_PAUSED, "Paused"),
        (STATUS_ERROR, "Error"),
        (STATUS_FINISHED, "Finished"),
    )

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="batch_uploads"
    )
    ip = models.GenericIPAddressField(null=True, blank=True)
    url = models.TextField()
    tags = models.TextField(default="", blank=True)
    active = models.BooleanField(default=False)
    status = models.CharField(
        max_length=16, default=STATUS_PENDING, choices=STATUS_CHOICES
    )
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    #: staleness clock — refreshed when a worker claims the row (active=True)
    #: and by the executor heartbeat; a dead worker leaves it old, which is
    #: how the stuck "Uploading" reset finds orphaned rows.
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        db_table = "batch_uploads"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "url"], name="batch_uploads_user_url_uniq"
            ),
        ]
        indexes = [
            # the worker poll: pending + not active, oldest first
            models.Index(
                fields=["id"],
                condition=models.Q(
                    status="pending", active=False
                ),
                name="batch_uploads_pending_idx",
            ),
            # the stuck-"Uploading" reset only ever looks at active rows
            # (at most one per worker process — a handful), so a partial
            # index keeps that poll off the full table.
            models.Index(
                fields=["updated_at"],
                condition=models.Q(active=True),
                name="batch_uploads_active_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"batch upload {self.id} ({self.url})"


class SiteSetting(models.Model):
    """Runtime key-value store for admin-configurable board settings
    (e.g. auto-tagger enable toggle, minimum user level, rate limit).

    Infrastructure URLs and secrets (such as ``TAGGER_URL`` / ``TAGGER_TOKEN``)
    remain strictly in server environment variables so an admin web session
    cannot retarget internal proxy requests.
    """

    key = models.CharField(max_length=64, primary_key=True)
    value = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "site_setting"

    def __str__(self) -> str:
        return f"{self.key}={self.value}"
