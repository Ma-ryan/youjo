"""
Shared image-search core — Moebooru ``post#similar`` source resolution,
hashing and ranking, used by both the HTML page (``booru_ui.views.similar``)
and the JSON API (``api.views.post_similar_json``).

The Moebooru action's ``search(params)`` logic, minus the service fan-out:
youjo ranks against the board's own ``post.image_hash`` column
(:mod:`booru_core.similar`) instead of calling image services.
"""
from __future__ import annotations

import urllib.error
from pathlib import Path

import pyvips as vips

from booru_core.models import Post
from booru_core.similar import (
    DEFAULT_THRESHOLD,
    calibrated_percent,
    find_similar,
)
from booru_media import search_cache
from booru_media.download import MAX_IMAGE_SIZE
from booru_media.processor import UnsupportedImageError, perceptual_hash

#: Moebooru's download timeout for url= searches
DOWNLOAD_TIMEOUT = 30.0

#: Upload cap for similarity searches only. The shared board cap
#: (MAX_IMAGE_SIZE, 256 MiB) sizes full ingests; a similarity query is
#: hashed, not ingested — capping the *buffered* upload at 50 MiB keeps
#: the per-request peak (chunks + joined copy) off the OOM line for a
#: handful of concurrent searches (256 MiB × 10 concurrent ≈ worker OOM).
SIMILAR_MAX_IMAGE_SIZE = 50 * 1024 * 1024


class UnknownPostError(LookupError):
    """``id=`` referenced a post that does not exist (Moebooru
    ``Post.find`` → RecordNotFound → 404)."""


def download_image_url(url: str, timeout: float = DOWNLOAD_TIMEOUT,
                       max_size: int | None = MAX_IMAGE_SIZE) -> bytes:
    """Fetch a remote image (Moebooru's ``url=`` source).

    Moebooru downloads the image itself (30 s timeout) so re-running the
    search with different options never re-downloads; http(s) only.

    youjo hardening: the fetch goes through :mod:`booru_media.httpfetch`,
    which rejects non-global target addresses (loopback, RFC 1918,
    link-local metadata endpoints, ...) on the direct request and on
    every redirect hop — Moebooru's own Faraday download has no such
    guard. The body is capped at Moebooru's ``max_image_size`` by default
    so a malicious URL can't OOM the process.
    """
    from booru_media import httpfetch

    return httpfetch.fetch_url(url, timeout=timeout,
                               user_agent="youjo image search",
                               max_size=max_size)


def run_similar_search(*, id_raw: str = "", url_raw: str = "",
                       search_id_raw: str = "",
                       upload_data: bytes | None = None,
                       threshold: float = DEFAULT_THRESHOLD,
                       media_root: str | Path) -> dict:
    """Run one image search (Moebooru ``post#similar#search``).

    Sources, in Moebooru's priority order: a post ``id``, then a saved
    ``search_id``, then a fresh upload/url (stored as a new saved search).
    ``threshold`` is the similarity floor (0..1).

    Returns a dict:

    * ``status`` — ``"ok"`` (searched), ``"no_search"`` (no source given),
      ``"not_found"`` (unknown post id), ``"deleted"`` (deleted source
      post), or ``"error"`` (download/save/parse failure; see ``error``)
    * ``error`` — message for ``"error"``/``"deleted"`` statuses
    * ``source_post`` — the source :class:`Post` (id searches) or None
    * ``source_thumb`` / ``source_url`` — preview + full URL for
      file/url/saved-search sources (the JSON API's ``external_source``)
    * ``source_width`` / ``source_height`` — original dimensions of an
      uploaded/url source (Moebooru passes them through for display)
    * ``search_id`` — the saved-search id backing this search ("" when
      none, e.g. id searches)
    * ``ranked`` — ``[(post_id, calibrated_percent), ...]`` best first —
      display scores, power-curved per Danbooru ``IqdbClient`` (raw dHash
      runs high for weak matches); the ``threshold`` floor still applies
      to the raw score
    """
    media_root = Path(media_root)
    result: dict = {
        "status": "no_search",
        "error": "",
        "source_post": None,
        "source_thumb": "",
        "source_url": "",
        "source_width": 0,
        "source_height": 0,
        "search_id": "",
        "ranked": [],
    }
    query_hash: int | None = None
    exclude: set[int] = set()

    if id_raw:
        # -- source: a post --------------------------------------------------
        s = str(id_raw).strip()
        if not (s and s.isascii() and s.isdigit()) or len(s) > 19:
            raise UnknownPostError(id_raw)
        post_id = int(s)
        if post_id <= 0 or post_id > (1 << 63) - 1:
            raise UnknownPostError(id_raw)
        post = (
            Post.objects.select_related("creator", "flag_detail", "flag_detail__user")
            .filter(id=post_id)
            .first()
        )
        if post is None:
            raise UnknownPostError(id_raw)
        if post.status == Post.STATUS_DELETED:
            result["status"] = "deleted"
            result["error"] = "Post deleted"
            return result
        if post.image_hash is None:
            # Lazy backfill for rows predating the column: hash the stored
            # preview (the ingest pipeline hashes the same file).
            preview = media_root / post.preview_path
            if not preview.is_file():
                result["status"] = "error"
                result["error"] = "This post has no preview to search"
                return result
            try:
                post.image_hash = perceptual_hash(
                    vips.Image.new_from_file(str(preview), access="sequential"))
                post.save(update_fields=["image_hash"])
            except Exception:
                result["status"] = "error"
                result["error"] = "This post has no preview to search"
                return result
        query_hash = post.image_hash
        result["source_post"] = post
        exclude = {post.id}
    elif upload_data is not None or url_raw or search_id_raw:
        # -- source: saved search / fresh upload / url ------------------------
        # Expired saved searches are culled by periodic_maintenance instead of
        # walking the entire search/ tree synchronously on every request.
        # Moebooru: an invalid search_id is dropped from the params; a
        # valid but purged one reports "Search expired"
        search_id = search_id_raw if (
            search_id_raw and search_cache.SEARCH_ID_RE.match(search_id_raw)
        ) else ""
        error = ""
        file_path: Path | None = None
        if search_id:
            file_path = search_cache.find_saved_search(search_id, media_root)
            if file_path is None:
                search_id = ""
                error = "Search expired"  # purged file
        if file_path is None and not error and (upload_data is not None or url_raw):
            raw = upload_data
            if raw is None:
                # url= searches buffer the whole body in RAM before
                # hashing — cap at the similarity limit (not the 256 MiB
                # ingest cap) so a handful of concurrent searches can't
                # OOM a worker
                import http.client

                try:
                    raw = download_image_url(
                        url_raw, max_size=SIMILAR_MAX_IMAGE_SIZE)
                except (urllib.error.URLError, urllib.error.HTTPError,
                        http.client.HTTPException,
                        ValueError, TimeoutError, OSError) as exc:
                    error = f"Download failed: {exc}"
            if not raw:
                error = error or "No file received"
            if not error:
                try:
                    saved = search_cache.save_search_image(raw, media_root)
                except UnsupportedImageError as exc:
                    error = str(exc)
                else:
                    search_id = saved["search_id"]
                    result["source_width"] = saved["original_width"]
                    result["source_height"] = saved["original_height"]
                    file_path = media_root / saved["file_path"]
                    query_hash = saved.get("image_hash")
        if error:
            result["status"] = "error"
            result["error"] = error
            return result
        if file_path is not None:
            result["search_id"] = search_id
            result["source_thumb"] = (
                f"/data/search/{search_id[:2]}/{search_id}" if search_id else "")
            result["source_url"] = url_raw or result["source_thumb"]
            if query_hash is None:
                try:
                    query_hash = perceptual_hash(
                        vips.Image.new_from_file(str(file_path), access="sequential"))
                except (UnsupportedImageError, vips.Error, OSError) as exc:
                    result["status"] = "error"
                    result["error"] = f"Image could not be decoded: {exc}"
                    return result

    if query_hash is not None:
        result["status"] = "ok"
        raw = find_similar(query_hash, threshold=threshold, exclude_ids=exclude)
        # Danbooru IqdbClient#process_results: display scores are
        # power-curved (raw dHash runs high for weak matches)
        result["ranked"] = [(pid, calibrated_percent(sim)) for pid, sim in raw]
    return result
