"""
Backfill ``Post.image_hash`` for rows predating the image-search column.

Reads each post's stored preview (the same 300 px WebP the ingest
pipeline hashes) and stores its 64-bit dHash so /post/similar/ works
without re-uploading. Posts whose preview file is missing (e.g. media
was pruned) are left NULL and skipped.

``--all`` re-hashes EVERY post (not just NULL rows) — required after a
perceptual_hash algorithm change, since values stored under the old
(broken) grid would otherwise rank differently from freshly hashed
queries.

Examples:
    python manage.py backfill_image_hashes            # everything missing
    python manage.py backfill_image_hashes --all      # re-hash everything
    python manage.py backfill_image_hashes --dry-run  # count only
"""
from __future__ import annotations

from pathlib import Path

import pyvips as vips
from django.conf import settings
from django.core.management.base import BaseCommand

from booru_core.models import Post
from booru_media.processor import perceptual_hash


class Command(BaseCommand):
    help = "Compute Post.image_hash (dHash of the preview) for posts missing it."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="report counts without writing")
        parser.add_argument("--all", action="store_true", dest="all_rows",
                            help="re-hash every post, not just NULL rows "
                                 "(run after a hash-algorithm change)")

    def handle(self, *args, **opts):
        media_root = Path(settings.MEDIA_ROOT)
        if opts["all_rows"]:
            qs = Post.objects.all()
            self.stdout.write("Re-hashing every post (--all).")
        else:
            qs = Post.objects.filter(image_hash__isnull=True)
            self.stdout.write(f"{qs.count()} post(s) without an image hash.")
        total = qs.count()
        if total == 0:
            return

        done = 0
        skipped = 0
        for post in qs.order_by("id").iterator(chunk_size=500):
            preview = media_root / post.preview_path
            if not preview.is_file():
                skipped += 1
                continue
            try:
                img = vips.Image.new_from_file(str(preview), access="sequential")
                h = perceptual_hash(img)
            except Exception as exc:
                self.stderr.write(f"  post {post.id}: {exc}")
                skipped += 1
                continue
            if not opts["dry_run"]:
                post.image_hash = h
                post.save(update_fields=["image_hash"])
            done += 1
            if done % 500 == 0:
                self.stdout.write(f"  {done}/{total} ...")

        verb = "would hash" if opts["dry_run"] else "hashed"
        self.stdout.write(
            self.style.SUCCESS(f"Done: {verb} {done}, skipped {skipped}.")
        )
