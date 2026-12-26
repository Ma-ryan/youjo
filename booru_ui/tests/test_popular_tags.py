"""TTL cache for the popular-tags sidebar scan (Moebooru caches the same
data for an hour as $poptags; youjo uses a short in-process TTL,
POPULAR_TAGS_TTL seconds, 0 disables — pinned to 0 in
config/settings_test.py so the rest of the suite sees fresh data)."""
from __future__ import annotations

import time
import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from booru_core.models import Post, Tag
from booru_ui import views


def _artist_post(name: str) -> Post:
    Tag.objects.get_or_create(name=name, defaults={"tag_type": Tag.TYPE_ARTIST})
    return Post.objects.create(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=1024,
        width=100,
        height=100,
        status=Post.STATUS_ACTIVE,
        created_at=timezone.now(),
        tag_array=[name],
    )


@pytest.fixture(autouse=True)
def _ttl_600(monkeypatch):
    """This module exercises the cache itself: override the suite-wide
    POPULAR_TAGS_TTL=0."""
    monkeypatch.setenv("POPULAR_TAGS_TTL", "600")
    views.clear_popular_tags_cache()
    yield
    views.clear_popular_tags_cache()


def _scanned(ctx) -> bool:
    """True when a captured query hit the post table (quoted identifier)."""
    return any('"post"' in q["sql"] for q in ctx.captured_queries)


def test_sidebar_rows_are_cached_within_ttl(db):
    _artist_post("artist_one")
    first = views._popular_sidebar_tags()
    assert [r["name"] for r in first] == ["artist_one"]
    with CaptureQueriesContext(connection) as ctx:
        second = views._popular_sidebar_tags()
    assert second == first
    # the cache hit issued no post-table scan
    assert not _scanned(ctx)
    # a new post inside the TTL does not change the cached result
    _artist_post("artist_two")
    assert [r["name"] for r in views._popular_sidebar_tags()] == ["artist_one"]


def test_sidebar_rescans_after_the_ttl(db):
    _artist_post("artist_one")
    views._popular_sidebar_tags()
    _artist_post("artist_two")
    # stamp the cache entry in the past → expired → the scan runs again
    views._popular_tags_cache["rows"] = (
        time.monotonic() - 3600, views._popular_tags_cache["rows"][1]
    )
    second = views._popular_sidebar_tags()
    assert {r["name"] for r in second} == {"artist_one", "artist_two"}


def test_sidebar_ttl_zero_disables_the_cache(db, monkeypatch):
    monkeypatch.setenv("POPULAR_TAGS_TTL", "0")
    _artist_post("artist_one")
    with CaptureQueriesContext(connection) as ctx:
        views._popular_sidebar_tags()
    assert _scanned(ctx)
    _artist_post("artist_two")
    with CaptureQueriesContext(connection) as ctx:
        second = views._popular_sidebar_tags()
    # uncached: the scan runs again and sees the new post
    assert _scanned(ctx)
    assert {r["name"] for r in second} == {"artist_one", "artist_two"}
