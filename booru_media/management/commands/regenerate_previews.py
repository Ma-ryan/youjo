"""
Re-derive ``Post`` previews at the current ``PREVIEW_MAX_PX`` from the stored
originals.

Moebooru's preview file is a 300 px fit-box (``generate_preview`` →
``Resizer.reduce_to(width: 300, height: 300)``), and the browse hover overlay
(``ThumbnailView.expand_post``) shows that preview — so the preview must be
300 px, not the old 150 px index-thumbnail box. New ingests already use the
current size; this command re-derives existing previews in place (the original
is re-read, the sample is left untouched) and updates the stored dimensions:
``preview_width/height`` (the 150x150 grid box, Moebooru preview_dimensions)
and ``actual_preview_width/height`` (the raw file dims).

Posts whose original is missing (media pruned) are skipped.

Examples:
    python manage.py regenerate_previews                 # everything
    python manage.py regenerate_previews --limit 20      # just to test
    python manage.py regenerate_previews --dry-run       # count only
"""
from __future__ import annotations

import time
from pathlib import Path

import pyvips as vips
from django.conf import settings
from django.core.management.base import BaseCommand

from booru_core.models import Post
from booru_media.processor import (
    PREVIEW_MAX_PX,
    PREVIEW_QUALITY,
    _reduce_to_box_dims,
    _to_long_edge,
    _write_webp,
)

#: Post.file_ext stores the extension without a leading dot.
_VIDEO_EXTS = {"mp4", "webm"}


class Command(BaseCommand):
    help = (
        "Re-derive Post previews at the current PREVIEW_MAX_PX from the "
        "stored originals (sample is left untouched)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="report the count without writing")
        parser.add_argument("--limit", type=int, default=0,
                            help="only process the first N posts (testing)")

    def handle(self, *args, **opts):
        media_root = Path(settings.MEDIA_ROOT)
        # No previews to re-derive for video posts (their preview is a
        # generated frame) or deleted posts (media may already be pruned).
        qs = (
            Post.objects
            .exclude(status=Post.STATUS_DELETED)
            .exclude(file_ext__in=_VIDEO_EXTS)
            .order_by("id")
        )
        if opts["limit"]:
            qs = qs[: opts["limit"]]
        total = qs.count()
        self.stdout.write(
            f"{total} post(s) to re-derive previews at {PREVIEW_MAX_PX}px."
        )
        if opts["dry_run"]:
            return

        t0 = time.perf_counter()
        done = skipped = 0
        for post in qs.iterator(chunk_size=200):
            original = media_root / post.file_path
            if not original.is_file():
                skipped += 1
                continue
            try:
                # access="sequential" without copy_memory(): vips decodes
                # lazily as the resize consumes it, so memory stays at one
                # tile strip instead of the whole uncompressed original
                # (a 48-megapixel PNG materialises at ~500 MiB–1 GiB).
                img = vips.Image.new_from_file(
                    str(original), access="sequential")
                img = _to_long_edge(img, PREVIEW_MAX_PX)
                width, height = img.width, img.height
                _write_webp(img, media_root / post.preview_path, PREVIEW_QUALITY)
            except Exception as exc:  # noqa: BLE001 - report and keep going
                self.stderr.write(f"  post {post.id}: {exc}")
                skipped += 1
                continue
            post.preview_width, post.preview_height = _reduce_to_box_dims(
                width, height)
            post.actual_preview_width = width
            post.actual_preview_height = height
            post.save(update_fields=[
                "preview_width", "preview_height",
                "actual_preview_width", "actual_preview_height",
            ])
            done += 1
            if done % 100 == 0:
                self.stdout.write(f"  {done}/{total} ...")

        self.stdout.write(self.style.SUCCESS(
            f"Done in {time.perf_counter() - t0:.1f}s: "
            f"{done} re-derived, {skipped} skipped."
        ))
