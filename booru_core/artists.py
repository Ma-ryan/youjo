"""
Artist registry operations — Moebooru ``Artist`` model modules.

Moebooru semantics (parity):

* **notes** — an artist's notes are its wiki page (``WikiPage.find_page
  name``). Saving notes creates the page when missing and refuses locked
  pages (``Artist::NoteMethods``).
* **aliases / groups** — the create/update forms list the *children* of
  the artist as comma-separated names; saving clears the current
  children and re-points (or creates) each named artist at this one
  (``Artist::AliasMethods`` / ``GroupMethods``).
* **name** — normalized to lowercase/underscored form and unique
  (``Artist#normalize``); identical to the wiki title normalization, so
  the notes page title is always ``artist.name``.

youjo modernizations (documented):

* URL lookup is an ILIKE over the newline-joined ``urls`` field instead
  of walking ``artist_urls`` directory prefixes;
* renaming an artist renames its wiki page in the same transaction;
* aliases/groups are self-FKs with ``SET_NULL``.
"""
from __future__ import annotations

from django.db import IntegrityError, transaction
from django.utils import timezone

from booru_core.models import Artist, Post, WikiPage
from booru_core.services import find_wiki_page, save_wiki_page, WikiPageError

__all__ = [
    "ArtistError",
    "normalize_artist_name",
    "create_artist",
    "update_artist",
    "artist_url_pattern",
]


class ArtistError(ValueError):
    """Artist create/update validation failure."""


def normalize_artist_name(raw: str) -> str:
    """Moebooru ``Artist#normalize`` — lowercase, trim, spaces → ``_``
    (identical to the wiki title normalization)."""
    return (raw or "").strip().lower().replace(" ", "_")


def _split_names(raw: str) -> list[str]:
    """Comma-separated artist names (Moebooru ``alias_names=``)."""
    return [normalize_artist_name(part) for part in (raw or "").split(",") if part.strip()]


def artist_url_pattern(url: str) -> str:
    """ILIKE pattern for the URL search (Moebooru ``artist#index``
    ``url`` param; metacharacters escaped — contains match over the
    joined field)."""
    needle = (url or "").strip()
    if not needle:
        return ""
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _commit_relations(
    artist: Artist,
    alias_names: list[str],
    member_names: list[str],
    updater,
) -> None:
    """Moebooru ``commit_aliases``/``commit_members`` — clear the
    current children, then create-or-re-point each named artist at this
    one (``find_or_create_by`` semantics).

    Batched (Moebooru loops ``find_or_create_by`` per name): existing
    children are fetched in one query, missing names bulk-created, and
    the re-point is a single UPDATE — constant round-trips per relation
    kind instead of O(N)."""
    now = timezone.now()
    # bulk UPDATE skips auto_now, so stamp updated_at explicitly (on the
    # unlink updates too — clearing a child's alias/group is an edit)
    Artist.objects.filter(alias=artist).update(
        alias=None, updater=updater, updated_at=now)
    Artist.objects.filter(group=artist).update(
        group=None, updater=updater, updated_at=now)
    for field, names in (("alias", alias_names), ("group", member_names)):
        if not names:
            continue
        children = {a.name: a for a in Artist.objects.filter(name__in=names)}
        missing = [n for n in dict.fromkeys(names) if n not in children]
        if missing:
            # ignore_conflicts: the unique name constraint arbitrates a
            # concurrent create, keeping this idempotent
            Artist.objects.bulk_create(
                [Artist(name=n, updater=updater) for n in missing],
                ignore_conflicts=True,
            )
            children = {a.name: a for a in Artist.objects.filter(name__in=names)}
        ids = [
            a.id for a in children.values() if getattr(a, f"{field}_id") != artist.id
        ]
        if ids:
            # bulk UPDATE skips auto_now, so stamp updated_at explicitly
            Artist.objects.filter(id__in=ids).update(
                **{field: artist, "updater": updater, "updated_at": now}
            )


def _commit_notes(artist: Artist, notes: str, user) -> None:
    """Moebooru ``commit_notes`` — write the (non-blank) notes to the
    artist's wiki page; a locked page raises (Moebooru adds a
    ``notes are locked`` error)."""
    page = find_wiki_page(artist.name)
    if page is not None:
        if page.is_locked:
            raise ArtistError("Notes are locked")
        page.body = notes
    else:
        page = WikiPage(title=artist.name, body=notes)
    page.user = user
    try:
        save_wiki_page(page)
    except WikiPageError:
        # a mod locked the page between the check above and the save's
        # row lock — same user-facing error as the pre-lock check
        raise ArtistError("Notes are locked")


def _validate_child_lists(name: str, alias_names: list[str], member_names: list[str]) -> None:
    overlap = set(alias_names) & set(member_names)
    if overlap:
        raise ArtistError(
            "An artist cannot be both an alias and a member of the same artist"
        )
    if name in alias_names or name in member_names:
        raise ArtistError("An artist cannot be an alias or member of itself")


def _validate_artist_urls(urls: str) -> str:
    """Ensure every non-empty artist URL line uses an http:// or https://
    scheme so non-HTTP schemes (e.g. javascript:) cannot be stored or
    rendered as links on artist wiki pages."""
    cleaned: list[str] = []
    for raw in (urls or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if not (low.startswith("http://") or low.startswith("https://")):
            raise ArtistError(f"Invalid URL (must start with http:// or https://): {line}")
        if any(ch.isspace() for ch in line):
            raise ArtistError(f"Invalid URL (contains whitespace): {line}")
        cleaned.append(line)
    return "\n".join(cleaned)


def create_artist(
    creator,
    name: str,
    urls: str,
    alias_names: str,
    member_names: str,
    notes: str,
    alias_of_id: int | None = None,
) -> Artist:
    """Moebooru ``artist#create`` (member). Returns the created artist;
    raises :class:`ArtistError` on validation failure.

    ``alias_of_id`` is the wiki subnavbar's "Alias Artist" flow
    (Moebooru ``create?alias_id=``): the new artist is an alias *of* the
    linked reference artist."""
    name = normalize_artist_name(name)
    if not name:
        raise ArtistError("Name can't be blank")
    if len(name) > 128:
        raise ArtistError("Name is too long (max 128 characters)")
    clean_urls = _validate_artist_urls(urls)
    if Artist.objects.filter(name=name).exists():
        raise ArtistError("Artist already exists")
    alias_list = _split_names(alias_names)
    member_list = _split_names(member_names)
    _validate_child_lists(name, alias_list, member_list)
    with transaction.atomic():
        # SAVEPOINT: a concurrent create of the same name raises
        # IntegrityError (unique name) and must surface as a validation
        # error, not a 500 — the savepoint keeps the outer transaction
        # clean for the rollback.
        with transaction.atomic():
            try:
                artist = Artist.objects.create(
                    name=name, urls=clean_urls, updater=creator
                )
            except IntegrityError:
                raise ArtistError("Artist already exists") from None
        if alias_of_id is not None:
            parent = Artist.objects.filter(id=alias_of_id).first()
            if parent is not None and parent.id != artist.id:
                artist.alias = parent
                artist.save(update_fields=["alias", "updated_at"])
        _commit_relations(artist, alias_list, member_list, creator)
        if (notes or "").strip():
            _commit_notes(artist, notes, creator)
    return artist


def update_artist(
    artist: Artist,
    updater,
    name: str,
    urls: str,
    alias_names: str,
    member_names: str,
    notes: str,
) -> Artist:
    """Moebooru ``artist#update`` (member). The name may change; when it
    does, the wiki notes page follows the new title in the same
    transaction (unless a page with the new title already exists)."""
    new_name = normalize_artist_name(name)
    if not new_name:
        raise ArtistError("Name can't be blank")
    if len(new_name) > 128:
        raise ArtistError("Name is too long (max 128 characters)")
    clean_urls = _validate_artist_urls(urls)
    if new_name != artist.name and Artist.objects.filter(
        name=new_name
    ).exclude(id=artist.id).exists():
        raise ArtistError("Artist already exists")
    alias_list = _split_names(alias_names)
    member_list = _split_names(member_names)
    _validate_child_lists(new_name, alias_list, member_list)
    with transaction.atomic():
        old_name = artist.name
        artist.name = new_name
        artist.urls = clean_urls
        artist.updater = updater
        # SAVEPOINT: a concurrent rename/create to the same name raises
        # IntegrityError (unique name) and must surface as a validation
        # error, not a 500.
        with transaction.atomic():
            try:
                artist.save(update_fields=["name", "urls", "updater", "updated_at"])
            except IntegrityError:
                raise ArtistError("Artist already exists") from None
        if new_name != old_name:
            # one lookup, not two (find_wiki_page was called for the
            # existence check and again to fetch the page)
            page = find_wiki_page(old_name)
            if page is not None and not WikiPage.objects.filter(title=new_name).exists():
                # a locked page rejects title changes just like body edits
                # (the wiki views 403/422 on is_locked, and _commit_notes
                # below aborts the whole update when the page is locked)
                if page.is_locked:
                    raise ArtistError("Notes are locked")
                page.title = new_name
                page.user = updater
                save_wiki_page(page)
        _commit_relations(artist, alias_list, member_list, updater)
        if (notes or "").strip():
            _commit_notes(artist, notes, updater)
    return artist


def artist_url_prefill(name: str) -> str:
    """Moebooru ``artist#create`` GET prefill: the first available post
    tagged with the name whose source is a URL becomes the starting
    ``urls`` value."""
    tag = normalize_artist_name(name)
    if not tag:
        return ""
    post = (
        Post.objects.filter(tag_array__contains=[tag])
        .exclude(status=Post.STATUS_DELETED)
        .filter(source__startswith="http")
        .order_by("-id")
        .first()
    )
    return post.source if post is not None else ""
