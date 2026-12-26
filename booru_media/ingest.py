"""
Upload ingestion: materialize → MD5 → **duplicate check before processing**
→ pyvips pipeline → Post row + atomic tag counter updates.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from django.conf import settings

from booru_core.models import Post
from booru_core.services import create_post_for_ingestion
from booru_media.processor import (
    RASTER_EXTS,
    VIDEO_EXTS,
    ProcessedImage,
    UnsupportedImageError,
    md5_file,
    process_source,
    sniff_extension,
)


def _materialize(uploaded_file) -> tuple[str, str | None]:
    """Return (path_on_disk, tmp_name_or_None) for a Django upload.

    The body streams to a temp file (no full-body RAM buffer) hard-capped
    at ``MAX_IMAGE_SIZE``: Moebooru leaves this to nginx (``client_max_body_size``),
    but the app must not assume the reverse proxy is present or configured —
    an uncapped chunk loop would fill the disk under a direct connection.
    The partial temp file is removed when the cap trips."""
    from booru_media.download import MAX_IMAGE_SIZE

    # Large web uploads arrive already materialized: Django wraps them in
    # a TemporaryUploadedFile over an unlinked-but-alive temp file.
    # Consume that file directly — the old code os.path.exists()'d the
    # name (always False for these files) and re-copied the whole body,
    # doubling the I/O on every upload over the in-memory threshold.
    # fstat, not exists(): the temp file is unlinked at creation.
    f = uploaded_file.file
    name = getattr(f, "name", None)
    if name and os.path.exists(name):
        # A real on-disk path (_UrlFile or Django's TemporaryUploadedFile) —
        # always enforce MAX_IMAGE_SIZE before consuming it in place.
        try:
            disk_size = os.path.getsize(name)
        except OSError:
            disk_size = None
        declared_size = getattr(uploaded_file, "size", None)
        size = max(s for s in (disk_size, declared_size, 0) if s is not None)
        if size > MAX_IMAGE_SIZE:
            raise UnsupportedImageError(
                f"file is too large ({size} bytes, max {MAX_IMAGE_SIZE})"
            )
        return name, None
    fd, tmp_name = tempfile.mkstemp(prefix="youjo_upload_", suffix=".bin")
    try:
        with os.fdopen(fd, "wb") as out:
            written = 0
            for chunk in uploaded_file.chunks():
                written += out.write(chunk)
                if written > MAX_IMAGE_SIZE:
                    raise UnsupportedImageError(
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


def ingest_upload(uploaded_file, tags: list[str], rating: str = "q",
                  source: str = "", creator=None, media_root=None,
                  status: str | None = None,
                  is_shown_in_index: bool = True,
                  is_held: bool = False
                  ) -> tuple[Post, bool, ProcessedImage | None]:
    """Process an uploaded image and persist it.

    Returns ``(post, created, proc)``. ``created`` is False when the file's
    MD5 already exists (duplicate) — in that case ``proc`` is None because
    the expensive decode/derivation work is skipped entirely.
    """
    media_root = Path(media_root) if media_root else Path(settings.MEDIA_ROOT)
    src_path, tmp_name = _materialize(uploaded_file)
    try:
        with open(src_path, "rb") as fh:
            head = fh.read(32)
        ext = sniff_extension(head)
        if ext is None or ext not in (RASTER_EXTS | VIDEO_EXTS):
            raise UnsupportedImageError(
                f"unrecognised media format (magic: {head[:8]!r})"
            )
        md5 = md5_file(src_path)

        # Duplicate detection *before* any decoding work.
        existing = Post.objects.filter(md5=md5).first()
        if existing is not None:
            return existing, False, None

        proc = process_source(src_path, media_root, md5=md5, ext=ext)
        try:
            post, created = create_post_for_ingestion(
                proc, tags=tags, rating=rating, source=source,
                creator=creator, status=status,
                is_shown_in_index=is_shown_in_index,
                is_held=is_held,
            )
        except Exception:
            # all three files are already in the tree; a failed insert
            # must not leave them orphaned — but only when no row
            # references the md5: a concurrent upload of the same file
            # may have committed its row first (we lost the unique-md5
            # race), in which case the file is live and unlinking it
            # would orphan the winner's post
            from booru_media.processor import cleanup_stored_media

            if not Post.objects.filter(md5=proc.md5).exists():
                cleanup_stored_media(media_root, proc.md5, proc.ext, "")
            raise
        return post, created, proc
    finally:
        if tmp_name is not None and os.path.exists(tmp_name):
            os.unlink(tmp_name)
