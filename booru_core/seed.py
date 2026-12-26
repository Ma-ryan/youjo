"""
Deterministic dummy data for benchmarking, seeding and the test suite.

Shared by:
* ``manage.py seed_dummy_posts`` (management command),
* the ``seed_posts`` pytest fixture.
"""
from __future__ import annotations

import hashlib
import random
import tempfile
from collections import Counter
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from booru_core.models import Post, Tag

GENERAL_TAGS = [
    "1girl", "2girls", "solo", "female", "male", "long_hair", "blue_hair",
    "red_eyes", "smile", "looking_at_viewer", "dress", "outdoors", "city",
    "night", "rain", "snow", "flowers", "tree", "water", "clouds", "sky",
    "cat", "dog", "coffee", "book", "glasses", "twin_braids", "ponytail",
    "short_hair", "blush", "open_mouth", "tears", "laughing", "sitting",
    "standing", "lying", "holding", "hugging", "booth", "festival",
]
CHARACTER_TAGS = [
    "hatsune_miku", "rem", "ram", "asuna", "yui", "rin", "megurine_luka",
    "re_zero", "steins_gate", "mario", "link", "zero_two",
]
ARTIST_TAGS = [
    "artist_alpha", "artist_beta", "artist_gamma", "artist_delta", "artist_epsilon",
]
COPYRIGHT_TAGS = [
    "vocaloid", "re_zero", "steins_gate", "pokemon", "mario_kart", "original",
]
CIRCLE_TAGS = ["circle_a", "circle_b", "circle_c"]
FAULT_TAGS = ["lowres", "blurry", "watermark", "cropped", "bad_anatomy", "jpeg_artifacts"]

DIMENSION_PRESETS = [
    (640, 480), (800, 600), (1024, 768), (1280, 720), (1366, 768),
    (1600, 900), (1920, 1080), (2048, 1152), (2560, 1440), (2560, 1920),
]

EXTS = (
    ("jpg", 80), ("png", 12), ("webp", 8),
)


def build_dummy_posts(count: int = 1000, seed: int = 42):
    """Return ``(posts, tag_counter, tag_types)`` — pure data, no DB access."""
    rng = random.Random(seed)
    counter: Counter[str] = Counter()
    now = timezone.now()
    posts = []
    ext_values = [e for e, _ in EXTS]
    ext_weights = [w for _, w in EXTS]

    for i in range(count):
        tags: set[str] = set()
        tags.update(rng.sample(GENERAL_TAGS, k=rng.randint(5, 12)))
        if rng.random() < 0.8:
            tags.update(rng.sample(CHARACTER_TAGS, k=rng.randint(1, 3)))
        if rng.random() < 0.7:
            tags.update(rng.sample(COPYRIGHT_TAGS, k=rng.randint(1, 2)))
        if rng.random() < 0.5:
            tags.add(rng.choice(ARTIST_TAGS))
        if rng.random() < 0.2:
            tags.add(rng.choice(CIRCLE_TAGS))
        if rng.random() < 0.15:
            tags.add(rng.choice(FAULT_TAGS))
        tags = sorted(tags)
        for t in tags:
            counter[t] += 1

        w, h = rng.choice(DIMENSION_PRESETS)
        if rng.random() < 0.3:
            w, h = h, w

        r = rng.random()
        rating = "s" if r < 0.5 else ("q" if r < 0.8 else "e")

        md5 = hashlib.md5(f"youjo-dummy-{seed}-{i}".encode()).hexdigest()
        created = now - timedelta(seconds=rng.randint(0, 30 * 86400))
        score = rng.choice([0, 0, 0, 1, 2, 3, 5, 10])
        source = f"https://example.com/art/{i}" if rng.random() < 0.3 else ""
        ext = rng.choices(ext_values, weights=ext_weights, k=1)[0]
        file_size = rng.randint(150_000, 8_000_000)

        # derivative dimensions consistent with the pyvips pipeline rules
        if max(w, h) > 1280:
            scale = 1280 / max(w, h)
            sw, sh = round(w * scale), round(h * scale)
        else:
            sw = sh = None
        if w >= h:
            pw, ph = 150, max(1, round(h * 150 / w))
        else:
            pw, ph = max(1, round(w * 150 / h)), 150

        posts.append({
            "md5": md5,
            "file_ext": ext,
            "file_size": file_size,
            "width": w,
            "height": h,
            "sample_width": sw,
            "sample_height": sh,
            "sample_file_size": int(file_size * 0.15) if sw else 0,
            "preview_width": pw,
            "preview_height": ph,
            "actual_preview_width": pw,
            "actual_preview_height": ph,
            "rating": rating,
            "score": score,
            "created_at": created,
            "source": source,
            "cached_tags": " ".join(tags),
            "tag_array": tags,
        })

    tag_types: dict[str, int] = {}
    for name in GENERAL_TAGS:
        tag_types[name] = Tag.TYPE_GENERAL
    for name in CHARACTER_TAGS:
        tag_types[name] = Tag.TYPE_CHARACTER
    for name in ARTIST_TAGS:
        tag_types[name] = Tag.TYPE_ARTIST
    for name in COPYRIGHT_TAGS:
        tag_types[name] = Tag.TYPE_COPYRIGHT
    for name in CIRCLE_TAGS:
        tag_types[name] = Tag.TYPE_CIRCLE
    for name in FAULT_TAGS:
        tag_types[name] = Tag.TYPE_FAULTS

    return posts, counter, tag_types


def persist_posts(posts_data, counter, tag_types, *, media: bool = False, stdout=None):
    """Insert dummy posts (+tag rows) into the database.

    With ``media=True`` each post is run through the real pyvips pipeline so
    actual JPEG/WebP files exist under MEDIA_ROOT (demo / scraper testing).
    """
    with transaction.atomic():
        tag_objs = [
            Tag(name=n, tag_type=tt, post_count=counter.get(n, 0))
            for n, tt in tag_types.items()
            if counter.get(n, 0)
        ]
        Tag.objects.bulk_create(tag_objs, ignore_conflicts=True)

        if not media:
            objs = [Post(**p) for p in posts_data]
            for i in range(0, len(objs), 200):
                Post.objects.bulk_create(objs[i:i + 200])
            return objs

        # -- real media via the pyvips pipeline -----------------------------
        from booru_media.generator import make_gradient_jpeg
        from booru_media.processor import process_source

        media_root = Path(settings.MEDIA_ROOT)
        objs = []
        with tempfile.TemporaryDirectory(prefix="youjo_seed_") as tmpdir:
            for idx, p in enumerate(posts_data):
                src = Path(tmpdir) / f"src_{p['md5']}.jpg"
                make_gradient_jpeg(src, p["width"], p["height"], seed=idx)
                proc = process_source(src, media_root)
                objs.append(Post(
                    md5=proc.md5,
                    file_ext=proc.ext.lstrip("."),
                    file_size=proc.file_size,
                    width=proc.width,
                    height=proc.height,
                    sample_width=proc.sample_width,
                    sample_height=proc.sample_height,
                    sample_file_size=proc.sample_file_size,
                    preview_width=proc.preview_width,
                    preview_height=proc.preview_height,
                    actual_preview_width=proc.actual_preview_width,
                    actual_preview_height=proc.actual_preview_height,
                    rating=p["rating"],
                    score=p["score"],
                    created_at=p["created_at"],
                    source=p["source"],
                    status=Post.STATUS_ACTIVE,
                    cached_tags=p["cached_tags"],
                    tag_array=p["tag_array"],
                ))
                if stdout and (idx + 1) % 100 == 0:
                    stdout.write(f"  generated {idx + 1}/{len(posts_data)} media sets\n")
        for i in range(0, len(objs), 100):
            Post.objects.bulk_create(objs[i:i + 100])
        return objs
