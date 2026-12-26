"""
Seed the database with dummy posts for benchmarking and demos.

Examples:
    python manage.py seed_dummy_posts                 # 1000 metadata-only posts
    python manage.py seed_dummy_posts 5000            # 5000 posts
    python manage.py seed_dummy_posts --with-media    # real JPEG/WebP files
    python manage.py seed_dummy_posts --flush --with-media
"""
from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand

from booru_core.models import Note, Post, Tag
from booru_core.seed import build_dummy_posts, persist_posts


class Command(BaseCommand):
    help = "Populate the database with deterministic dummy posts (+ optional real media)."

    def add_arguments(self, parser):
        parser.add_argument("count", nargs="?", type=int, default=1000)
        parser.add_argument("--seed", type=int, default=42)
        parser.add_argument("--flush", action="store_true",
                            help="delete all posts, notes and tags first")
        parser.add_argument("--with-media", action="store_true",
                            help="generate real JPEG + WebP files via pyvips "
                                 "(slow, fills MEDIA_ROOT)")

    def handle(self, *args, **opts):
        if opts["flush"]:
            self.stdout.write("Flushing existing data ...")
            Note.objects.all().delete()
            Post.objects.all().delete()
            Tag.objects.all().delete()

        count = max(1, opts["count"])
        self.stdout.write(f"Building {count} dummy posts (seed={opts['seed']}) ...")
        posts_data, counter, tag_types = build_dummy_posts(count, seed=opts["seed"])
        self.stdout.write(f"  {len(counter)} distinct tags")

        self.stdout.write("Inserting ...")
        persist_posts(
            posts_data, counter, tag_types,
            media=opts["with_media"],
            stdout=self.stdout,
        )
        self.stdout.write(self.style.SUCCESS(
            f"Seeded {Post.objects.count()} posts, {Tag.objects.count()} tags "
            f"(MEDIA_ROOT={settings.MEDIA_ROOT})"
        ))
