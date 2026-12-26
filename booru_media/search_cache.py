"""
Saved image searches — Moebooru ``SimilarImages.save_search`` /
``find_saved_search`` / ``cull_old_searches``.

An uploaded search image is validated, resized to 150 px (like
Moebooru) and stored under MEDIA_ROOT/search/ named by its MD5, so a
search is shareable by URL (``/post/similar/?search_id=<md5>.webp`` —
Moebooru's ``/data/search/<id>``). Files expire after 24 h and are
culled lazily on the next file search — no cron job, like Moebooru.
"""
from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path

import pyvips as vips

from booru_media.processor import (
    MAX_IMAGE_DIMENSION,
    MAX_IMAGE_PIXELS,
    PREVIEW_MAX_PX,
    RASTER_EXTS,
    UnsupportedImageError,
    perceptual_hash,
    sniff_extension,
)

#: Moebooru ``valid_saved_search``: 32-char MD5 + lowercase extension
SEARCH_ID_RE = re.compile(r"\A[a-zA-Z0-9]{32}\.[a-z]+\Z")

#: Moebooru culls searches older than a day
SEARCH_TTL_SECONDS = 60 * 60 * 24

#: search images keep the ingest pipeline's preview quality
_QUALITY = 80


def save_search_image(data: bytes, media_root: str | Path) -> dict:
    """Validate + store a search image (Moebooru ``save_search``).

    Returns ``{"file_path", "search_id", "original_width",
    "original_height", "image_hash"}``. Raises :class:`UnsupportedImageError`
    for non-images.
    """
    ext = sniff_extension(data[:32])
    if ext not in RASTER_EXTS:
        raise UnsupportedImageError("unrecognized image format")
    try:
        img = vips.Image.new_from_buffer(data, "", access="sequential")
    except Exception as exc:
        raise UnsupportedImageError("unrecognized image format") from exc
    width, height = img.width, img.height
    # decompression-bomb guard (the ingest pipeline checks the same
    # bounds before any pixel work): an anonymous /post/similar/?url=
    # request must not be able to steer libvips into decoding a frame
    # that costs gigabytes of RAM.
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        raise UnsupportedImageError(
            f"image exceeds the {MAX_IMAGE_DIMENSION} px limit "
            f"({width} x {height})"
        )
    if width * height > MAX_IMAGE_PIXELS:
        raise UnsupportedImageError(
            f"image exceeds the {MAX_IMAGE_PIXELS} total-pixel limit "
            f"({width} x {height})"
        )
    # Use shrink-on-load thumbnail_buffer when downscaling so large JPEGs/WebPs
    # never allocate a full-resolution decoded frame just to build a 150px preview.
    if max(width, height) > PREVIEW_MAX_PX:
        small = vips.Image.thumbnail_buffer(
            data, PREVIEW_MAX_PX, height=PREVIEW_MAX_PX, size="down", no_rotate=True
        )
    else:
        small = img
    small = small.copy_memory()
    encoded = small.write_to_buffer(".webp", Q=_QUALITY)
    image_hash = perceptual_hash(small)

    md5 = hashlib.md5(encoded).hexdigest()
    rel = f"search/{md5[:2]}/{md5}.webp"
    dest = Path(media_root) / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(encoded)
    return {
        "file_path": rel,
        "search_id": f"{md5}.webp",
        "original_width": width,
        "original_height": height,
        "image_hash": image_hash,
    }


def find_saved_search(search_id: str, media_root: str | Path) -> Path | None:
    """Locate a saved search image, touching it to delay expiry
    (Moebooru parity). ``None`` when the id is invalid or the file
    was already purged."""
    if not search_id or not SEARCH_ID_RE.match(search_id):
        return None
    md5, _, ext = search_id.partition(".")
    path = Path(media_root) / f"search/{md5[:2]}/{md5}.{ext}"
    if not path.is_file():
        return None
    path.touch()
    return path


def cull_old_searches(media_root: str | Path) -> int:
    """Delete search images older than the TTL (Moebooru runs this
    lazily on file searches). Returns the number of files removed."""
    root = Path(media_root) / "search"
    if not root.is_dir():
        return 0
    now = time.time()
    removed = 0
    for path in root.rglob("*"):
        if not SEARCH_ID_RE.match(path.name):
            continue
        try:
            st = path.stat()
            if not path.is_file():
                continue
            if now - st.st_mtime > SEARCH_TTL_SECONDS:
                path.unlink()
                removed += 1
        except FileNotFoundError:
            continue
    return removed
