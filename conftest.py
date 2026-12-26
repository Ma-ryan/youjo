"""Shared pytest fixtures."""
from __future__ import annotations

import itertools

import pytest
from django.db import connection

from booru_core.models import Post
from booru_core.seed import build_dummy_posts, persist_posts

_post_seq = itertools.count(1)


@pytest.fixture
def post_factory(db):
    """Factory: create a minimal active post directly via the ORM."""

    def _make(**kw):
        n = next(_post_seq)
        defaults = dict(
            file_size=1024,
            width=1400,
            height=1000,
            md5=f"{n:032x}",
            file_ext="jpg",
            status=Post.STATUS_ACTIVE,
        )
        defaults.update(kw)
        return Post.objects.create(**defaults)

    return _make


@pytest.fixture
def seed_posts(db) -> int:
    """Populate the test database with 10,000 deterministic dummy posts.

    10k rows is small enough for fast test runs yet large enough that the
    PostgreSQL planner demonstrably prefers the GIN/B-tree indexes over a
    sequential scan (verified with EXPLAIN ANALYZE). Runs ANALYZE afterwards
    so plans are based on real statistics — matching production behaviour.
    """
    count = 10_000
    posts_data, counter, tag_types = build_dummy_posts(count, seed=42)
    persist_posts(posts_data, counter, tag_types, media=False)
    with connection.cursor() as cur:
        cur.execute("ANALYZE post")
        cur.execute("ANALYZE tag")
    return count


def make_jpeg_bytes(width: int, height: int, quality: int = 85, seed: int = 42) -> bytes:
    """Synthesize a deterministic JPEG with pyvips (tests need no Pillow)."""
    import pyvips as vips

    noise = vips.Image.gaussnoise(width, height, sigma=30, seed=seed)
    img = noise.linear([230, 190, 150], [30, 60, 90])
    return img.write_to_buffer(".jpg", Q=quality)


def make_jxl_bytes(width: int, height: int, quality: int = 85, seed: int = 42) -> bytes:
    """Synthesize a deterministic JPEG XL (container form, ftyp major
    brand ``JXL ``) with pyvips."""
    import pyvips as vips

    noise = vips.Image.gaussnoise(width, height, sigma=30, seed=seed)
    img = noise.linear([230, 190, 150], [30, 60, 90])
    return img.write_to_buffer(".jxl", Q=quality)


@pytest.fixture(autouse=True)
def _clear_process_caches():
    """booru_ui keeps two small per-process TTL caches (the popular
    sidebar-tags scan and the parsed IP-ban set); clear them around every
    test so each test's database starts with empty caches."""
    from booru_ui import middleware, views

    views.clear_popular_tags_cache()
    middleware.clear_ip_ban_cache()
    yield
    views.clear_popular_tags_cache()
    middleware.clear_ip_ban_cache()
