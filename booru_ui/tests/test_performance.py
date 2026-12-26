"""
Performance regression tests covering Phases A–C optimizations:
  * O(1) query-count ceilings on hot pages (no N+1 regressions)
  * Zero DB session writes on anonymous tag searches (cookie scratch search)
  * UserCookieMiddleware bypass on /data/ and JSON endpoints
  * Linear-time DText parsing on pathological inputs
  * pgvector HNSW image_hash_bits auto-population & ranking
  * Stored pools_posts.sequence_sort_key natural ordering
  * LocMem/Redis caching for TagDataVersion, aliases, summary ETag, mod_pending
  * Async tag rule approval JobTask enqueueing
  * Single-pass ZIP streaming (1 file open per entry) + X-Accel-Buffering: no
  * Compact posts-hover-data payload & empty-blacklist LCP preload guard
"""
from __future__ import annotations

import builtins
import io
import json
import re
import time
import uuid
import zipfile
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext

from booru_core import jobs as jobs_module
from booru_core import pool_zip as pz
from booru_core.dtext import dtext_parse
from booru_core.models import (
    LEVEL_MEMBER,
    LEVEL_MOD,
    Comment,
    Flag,
    ForumPost,
    JobTask,
    Note,
    NoteVersion,
    Pool,
    PoolHistory,
    PoolPost,
    Post,
    PostHistory,
    PostVote,
    Tag,
    TagDataVersion,
    TagSubscription,
    UserProfile,
)
from booru_core.services import add_pool_post, get_pool_samples
from booru_core.similar import find_similar
from booru_core.tag_rules import (
    apply_tag_aliases,
    create_tag_alias,
    create_tag_implication,
)
from booru_ui.middleware import invalidate_mod_pending_cache

User = get_user_model()
pytestmark = pytest.mark.django_db

PASSWORD = "testpass123"


def _make_user(username: str, level: int = LEVEL_MEMBER, client: Client | None = None):
    user = User.objects.create_user(username=username, password=PASSWORD)
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    if client is not None:
        assert client.login(username=username, password=PASSWORD)
    return user


def _make_post(creator=None, tags: list[str] | None = None, **kw) -> Post:
    tags = sorted(tags or ["1girl", "solo"])
    defaults = dict(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=4096,
        width=1600,
        height=1200,
        sample_width=1200,
        sample_height=900,
        preview_width=150,
        preview_height=112,
        status=Post.STATUS_ACTIVE,
        rating="s",
        cached_tags=" ".join(tags),
        tag_array=tags,
        creator=creator,
    )
    defaults.update(kw)
    return Post.objects.create(**defaults)


# ---------------------------------------------------------------------------
# 1. Hot-path O(1) query count ceilings
# ---------------------------------------------------------------------------


def test_hot_page_query_ceilings():
    c = Client()
    users = [_make_user(f"perf_u{i}") for i in range(10)]
    Tag.objects.bulk_create(
        [
            Tag(name="1girl", tag_type=Tag.TYPE_GENERAL, post_count=12),
            Tag(name="solo", tag_type=Tag.TYPE_GENERAL, post_count=12),
            Tag(name="artist_a", tag_type=Tag.TYPE_ARTIST, post_count=12),
        ],
        ignore_conflicts=True,
    )
    posts = []
    for i in range(12):
        p = _make_post(
            creator=users[i % len(users)],
            tags=["1girl", "solo", "artist_a"],
            image_hash=0x1111_2222_3333_4444 ^ (i << 1),
        )
        posts.append(p)
        PostHistory.objects.create(post=p, user=users[i % len(users)], tags="1girl solo artist_a")
        PostVote.objects.create(post=p, user=users[i % len(users)], score=(i % 3) + 1)
        if i % 2 == 0:
            Flag.objects.create(post=p, user=users[0], reason="check")
        for j in range(7):
            Comment.objects.create(
                post=p, author=users[(i + j) % len(users)], body=f"comment {i}-{j}"
            )
        p.last_commented_at = p.created_at
        p.save(update_fields=["last_commented_at"])

    pool = Pool.objects.create(name="perf_pool", creator=users[0], is_public=True)
    for idx, p in enumerate(posts[:6], start=1):
        add_pool_post(pool, p.id, sequence=str(idx), user=users[0])

    TagSubscription.objects.create(user=users[0], name="favs", tag_query="1girl")

    # Index page: O(1) queries regardless of post count
    with CaptureQueriesContext(connection) as ctx:
        r = c.get("/")
    assert r.status_code == 200
    assert len(ctx) <= 12, f"/ ran {len(ctx)} queries"

    # Post detail page
    with CaptureQueriesContext(connection) as ctx:
        r = c.get(f"/post/{posts[0].id}/")
    assert r.status_code == 200
    assert len(ctx) <= 16, f"/post/<id>/ ran {len(ctx)} queries"

    # Comment index (10 posts x 7 comments each -> single window-function pass)
    with CaptureQueriesContext(connection) as ctx:
        r = c.get("/comment/")
    assert r.status_code == 200
    assert len(ctx) <= 10, f"/comment/ ran {len(ctx)} queries"

    # Similar search (11 matching posts with creators & flags -> no N+1)
    with CaptureQueriesContext(connection) as ctx:
        r = c.get(f"/post/similar/?id={posts[0].id}")
    assert r.status_code == 200
    assert len(ctx) <= 12, f"/post/similar/ ran {len(ctx)} queries"

    # User index (no multi-table Cartesian join)
    with CaptureQueriesContext(connection) as ctx:
        r = c.get("/user/")
    assert r.status_code == 200
    assert len(ctx) <= 10, f"/user/ ran {len(ctx)} queries"

    # User profile
    with CaptureQueriesContext(connection) as ctx:
        r = c.get(f"/user/{users[0].username}/")
    assert r.status_code == 200
    assert len(ctx) <= 25, f"/user/<name>/ ran {len(ctx)} queries"

    # History index (12 post + 6 pool histories)
    with CaptureQueriesContext(connection) as ctx:
        r = c.get("/history/")
    assert r.status_code == 200
    assert len(ctx) <= 14, f"/history/ ran {len(ctx)} queries"

    # Votes report (10 voters -> single conditional aggregate, no 30-query loop)
    with CaptureQueriesContext(connection) as ctx:
        r = c.get("/report/votes/")
    assert r.status_code == 200
    assert len(ctx) <= 6, f"/report/votes/ ran {len(ctx)} queries"


# ---------------------------------------------------------------------------
# 2. Zero DB session writes on anonymous search & middleware static/JSON skip
# ---------------------------------------------------------------------------


def test_anonymous_search_writes_no_db_session():
    Session.objects.all().delete()
    _make_post(tags=["1girl"])
    c = Client()
    r = c.get("/?tags=1girl")
    assert r.status_code == 200
    assert Session.objects.count() == 0
    assert "sessionid" not in r.cookies
    assert r.cookies["scratch_search"].value == "1girl"


def test_user_cookie_middleware_skips_json_and_media(tmp_path):
    c = Client()
    r_json = c.get("/tag/summary.json")
    assert r_json.status_code == 200
    assert "user_id" not in r_json.cookies
    assert "user_info" not in r_json.cookies

    # Media path should also skip cookie mutation
    sample_file = tmp_path / "preview" / "aa" / ("a" * 32 + ".webp")
    sample_file.parent.mkdir(parents=True, exist_ok=True)
    sample_file.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    with override_settings(MEDIA_ROOT=tmp_path):
        r_media = c.get(f"/data/preview/aa/{'a' * 32}.webp")
    assert r_media.status_code == 200
    assert "user_id" not in r_media.cookies


# ---------------------------------------------------------------------------
# 3. Linear-time DText parsing (no O(N^2) backtracking)
# ---------------------------------------------------------------------------


def test_dtext_pathological_inputs_are_linear():
    for payload in ("[spoiler=" * 10000, "<<http://a " * 10000 + ">>", '"label":' * 10000):
        t0 = time.perf_counter()
        dtext_parse(payload)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 500, f"DText took {elapsed_ms:.1f} ms on pathological payload"


# ---------------------------------------------------------------------------
# 4. pgvector image_hash_bits & stored sequence_sort_key
# ---------------------------------------------------------------------------


def test_pgvector_image_hash_bits_and_find_similar():
    base_hash = 0xF0F0_F0F0_F0F0_F0F0
    p_exact = _make_post(image_hash=base_hash)
    p_near = _make_post(image_hash=base_hash ^ 0x3)  # distance 2
    p_far = _make_post(image_hash=base_hash ^ 0xFFFF_FFFF)  # distance 32 (50%)
    p_del = _make_post(image_hash=base_hash, status=Post.STATUS_DELETED)

    with connection.cursor() as cur:
        cur.execute("SELECT image_hash_bits::text FROM post WHERE id = %s", [p_exact.id])
        bits = cur.fetchone()[0]
    assert len(bits) == 64
    assert bits == "11110000" * 8

    res = find_similar(base_hash, threshold=0.9, exclude_ids={p_exact.id})
    ids = [pid for pid, _ in res]
    assert p_near.id in ids
    assert p_exact.id not in ids
    assert p_del.id not in ids
    assert p_far.id not in ids


def test_pool_sequence_sort_key_and_distinct_on_samples():
    u = _make_user("pool_seq_user")
    pool = Pool.objects.create(name="seq_order_pool", creator=u, is_public=True)
    p10 = _make_post(creator=u)
    p2 = _make_post(creator=u)
    pa = _make_post(creator=u)
    add_pool_post(pool, p10.id, sequence="10", user=u)
    add_pool_post(pool, p2.id, sequence="2", user=u)
    add_pool_post(pool, pa.id, sequence="a1", user=u)

    samples = get_pool_samples([pool.id])
    assert samples[pool.id].id == p2.id


# ---------------------------------------------------------------------------
# 5. Cache integration (TagDataVersion, aliases, summary ETag, mod_pending)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "perf-cache-test",
        }
    }
)
def test_cache_invalidation_and_summary_etag():
    cache.clear()
    u = _make_user("cache_mod", level=LEVEL_MOD)

    # TagDataVersion cached + bump updates cache and clears alias cache
    v0 = TagDataVersion.current_version()
    with CaptureQueriesContext(connection) as ctx:
        assert TagDataVersion.current_version() == v0
    assert len(ctx) == 0

    alias = create_tag_alias(u, "old_cached_tag", "new_cached_tag")
    alias.is_pending = False
    alias.save(update_fields=["is_pending"])
    v_before_bump = TagDataVersion.current_version()
    TagDataVersion.bump()
    assert TagDataVersion.current_version() == v_before_bump + 1
    assert apply_tag_aliases(["old_cached_tag"]) == ["new_cached_tag"]
    # Second alias lookup served from cache (0 queries)
    with CaptureQueriesContext(connection) as ctx:
        assert apply_tag_aliases(["old_cached_tag"]) == ["new_cached_tag"]
    assert len(ctx) == 0

    # /tag/summary.json ETag + 304 Not Modified
    c = Client()
    r1 = c.get("/tag/summary.json")
    assert r1.status_code == 200
    assert "ETag" in r1
    r2 = c.get("/tag/summary.json", HTTP_IF_NONE_MATCH=r1["ETag"])
    assert r2.status_code == 304

    # mod_pending cache invalidation
    cache.set("youjo:mod_pending", 99, 60)
    invalidate_mod_pending_cache()
    assert cache.get("youjo:mod_pending") is None


# ---------------------------------------------------------------------------
# 6. Async tag rule approval JobTask enqueueing
# ---------------------------------------------------------------------------


@override_settings(ASYNC_TAG_RULE_APPROVAL=True)
def test_async_tag_rule_approval_enqueues_job_tasks():
    c = Client()
    mod = _make_user("async_mod", level=LEVEL_MOD, client=c)
    p = _make_post(creator=mod, tags=["src_alias", "pred_impl"])
    alias = create_tag_alias(mod, "src_alias", "dst_alias")
    impl = create_tag_implication(mod, "pred_impl", "cons_impl")

    r1 = c.post("/tag/alias/approve/", {"ids": [str(alias.id)]})
    assert r1.status_code == 302
    assert JobTask.objects.filter(
        task_type="approve_tag_alias", status=JobTask.STATUS_PENDING
    ).exists()

    r2 = c.post("/tag/implication/approve/", {"ids": [str(impl.id)]})
    assert r2.status_code == 302
    assert JobTask.objects.filter(
        task_type="approve_tag_implication", status=JobTask.STATUS_PENDING
    ).exists()

    # Worker executes both queued approvals and retags the post
    JobTask.objects.filter(task_type="periodic_maintenance").update(
        data={"next_run": int(time.time()) + 3600}
    )
    assert jobs_module.run_worker_once() is True
    p.refresh_from_db()
    assert "dst_alias" in p.tag_list
    assert "src_alias" not in p.tag_list
    assert "cons_impl" in p.tag_list


# ---------------------------------------------------------------------------
# 7. Single-pass ZIP streaming & X-Accel-Buffering header
# ---------------------------------------------------------------------------


def test_zip_stream_reads_each_file_once_and_disables_nginx_buffering(
    tmp_path, monkeypatch
):
    f1 = tmp_path / "img1.png"
    f1.write_bytes(b"PNG-payload-1234567890" * 100)

    real_open = builtins.open
    opens = 0

    def counting_open(path, *args, **kwargs):
        nonlocal opens
        if Path(path) == f1:
            opens += 1
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    raw = b"".join(pz.zip_stream([("001.png", f1)]))
    assert opens == 1, f"expected single-pass file read, got {opens} opens"

    zf = zipfile.ZipFile(io.BytesIO(raw))
    assert zf.testzip() is None
    assert zf.read("001.png") == f1.read_bytes()

    # Endpoint sets X-Accel-Buffering: no
    c = Client()
    u = _make_user("zip_hdr_user", client=c)
    pool = Pool.objects.create(name="hdr_pool", creator=u, is_public=True)
    p = _make_post(creator=u, md5="1" * 32, file_ext="png")
    dest = tmp_path / p.file_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"hello-pool")
    add_pool_post(pool, p.id, sequence="1", user=u)
    with override_settings(MEDIA_ROOT=tmp_path):
        resp = c.get(f"/pool/{pool.id}/zip/")
    assert resp.status_code == 200
    assert resp["X-Accel-Buffering"] == "no"


# ---------------------------------------------------------------------------
# 8. Compact posts-hover-data & empty-blacklist LCP preload guard
# ---------------------------------------------------------------------------


def test_compact_posts_hover_data_and_lcp_blacklist_guard():
    Tag.objects.create(name="general_only_tag", tag_type=Tag.TYPE_GENERAL, post_count=1)
    Tag.objects.create(name="featured_artist", tag_type=Tag.TYPE_ARTIST, post_count=1)
    p = _make_post(tags=["general_only_tag", "featured_artist"])

    c = Client()
    html = c.get("/").content.decode()

    # Empty blacklist -> script does NOT eagerly activate .javascript-hide
    head = html.split("</head>", 1)[0]
    assert "if (false)" in head

    # Compact posts-hover-data shape: top-level non-general tag_types only
    m = re.search(
        r'<script id="posts-hover-data" type="application/json">(.*?)</script>',
        html,
        re.S,
    )
    assert m
    payload = json.loads(m.group(1))
    assert "tag_types" in payload and "posts" in payload
    assert payload["tag_types"].get("featured_artist") == "artist"
    assert "general_only_tag" not in payload["tag_types"]
    assert "tag_types" not in payload["posts"][str(p.id)]

    # Logged-in user WITH blacklist -> script eagerly activates .javascript-hide
    u = _make_user("bl_lcp_user", client=c)
    u.profile.blacklisted_tags = "featured_artist\n"
    u.profile.save(update_fields=["blacklisted_tags"])
    html_bl = c.get("/").content.decode()
    assert "if (true)" in html_bl.split("</head>", 1)[0]
