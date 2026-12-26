"""
Image search tests (Moebooru post#similar port): the /post/similar/
view (post/file/url/saved-search sources, threshold + initial flows),
the dHash ranking (booru_core.similar), the saved-search file cache
(booru_media.search_cache), and the UI links.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error

import pyvips as vips
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from booru_core import similar as similar_mod
from booru_core.models import Post
from booru_media import search_cache
from booru_media.ingest import ingest_upload


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def media_root(tmp_path, settings):
    root = tmp_path / "media"
    root.mkdir()
    settings.MEDIA_ROOT = str(root)
    return root


def _square_jpeg(x0, size=120, y0=20, w=60, h=60, quality=90) -> bytes:
    """White square on black — deterministic; the square's position is
    what dHash sees (shifted square → clearly different hash)."""
    img = vips.Image.black(size, size).draw_rect(255, x0, y0, w, h)
    return img.write_to_buffer(".jpg", Q=quality)


def _upload(data: bytes, name: str) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, data, content_type="image/jpeg")


def _ingest(data: bytes, name: str, media_root, **kw) -> Post:
    post, created, _ = ingest_upload(_upload(data, name),
                                     tags=["test"], media_root=media_root,
                                     **kw)
    assert created, name
    return post


def _search_board(media_root):
    """a: the query post; b: a perfect duplicate (same hash, different
    file); c: a shifted square (~73% raw); d: a deleted shifted square."""
    a = _ingest(_square_jpeg(10), "a.jpg", media_root)
    b = _ingest(_square_jpeg(20, size=240, y0=40, w=120, h=120),
                "b.jpg", media_root)
    b.image_hash = a.image_hash  # exact duplicate
    b.save(update_fields=["image_hash"])
    c = _ingest(_square_jpeg(70), "c.jpg", media_root)
    d = _ingest(_square_jpeg(71), "d.jpg", media_root,
                status=Post.STATUS_DELETED)
    return a, b, c, d


# ---------------------------------------------------------------------------
# the /post/similar/ page
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_form_renders_without_source(client, db):
    resp = client.get("/post/similar/")

    assert resp.status_code == 200
    body = resp.content.decode()
    assert 'id="similar-form"' in body
    assert 'name="url"' in body
    assert 'name="file"' in body
    assert "No similar posts found" not in body
    assert "similar-results" not in body


@pytest.mark.django_db
def test_search_by_post_id(client, media_root):
    a, b, c, d = _search_board(media_root)
    body = client.get(f"/post/similar/?id={a.id}").content.decode()

    # source cell: rendered once, labelled "Image"
    assert body.count(f'id="p{a.id}"') == 1
    assert f'id="p{a.id}" class="deleted ' not in body
    assert "similar-original" in body
    assert ">Image<" in body
    # perfect duplicate: 100% (calibrated), duplicate tier
    assert f'id="p{b.id}"' in body
    assert "100%" in body
    assert "similar-duplicate" in body
    # the shifted square still matches at the default 0.5 raw floor
    # (raw ~73.4% -> 53.9% after Danbooru's power curve — displayed as
    # 54%; above the 40 "high" tier, so it carries the match highlight)
    assert f'id="p{c.id}"' in body
    assert "54%" in body
    assert "73%" not in body
    assert "similar-match" in body
    # deleted posts never match
    assert f'id="p{d.id}"' not in body
    # default floor in play → the "Show more" (threshold=0) link
    assert "threshold=0" in body


@pytest.mark.django_db
def test_threshold_filters_matches(client, media_root):
    a, b, c, _ = _search_board(media_root)
    body = client.get(
        f"/post/similar/?id={a.id}&threshold=0.9"
    ).content.decode()

    assert f'id="p{b.id}"' in body   # 100% ≥ 90%
    assert f'id="p{c.id}"' not in body  # ~73% < 90%
    # Moebooru: "Show more" only appears while no threshold is in play;
    # a set threshold rides along as a hidden form field
    assert "Show more" not in body
    assert 'name="threshold" value="0.9"' in body


@pytest.mark.django_db
def test_path_form_searches(client, media_root):
    a, b, _, _ = _search_board(media_root)
    body = client.get(f"/post/similar/{a.id}/").content.decode()

    assert f'id="p{b.id}"' in body


@pytest.mark.django_db
def test_deleted_source_is_an_error(client, media_root):
    _, _, _, d = _search_board(media_root)
    resp = client.get(f"/post/similar/?id={d.id}")

    assert resp.status_code == 200
    assert "Post deleted" in resp.content.decode()


@pytest.mark.django_db
def test_unknown_post_404s(client, db):
    assert client.get("/post/similar/?id=99999999").status_code == 404


@pytest.mark.django_db
def test_initial_redirects_back_when_no_matches(client, media_root):
    _, _, c, _ = _search_board(media_root)
    resp = client.get(
        f"/post/similar/?id={c.id}&initial=1&threshold=0.999"
    )

    assert resp.status_code == 302
    assert resp.url == f"/post/{c.id}/"


# ---------------------------------------------------------------------------
# file / url / saved-search sources
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_file_upload_search(client, media_root):
    a, b, _, _ = _search_board(media_root)
    resp = client.post(
        "/post/similar/",
        {"file": _upload(_square_jpeg(10), "query.jpg")},
    )
    body = resp.content.decode()

    assert resp.status_code == 200
    # the query matches both exact duplicates
    assert f'id="p{a.id}"' in body and "100%" in body
    assert f'id="p{b.id}"' in body
    # the upload was stored as a shareable saved search
    m = re.search(r'name="search_id" value="([0-9a-f]{32}\.webp)"', body)
    assert m
    search_id = m.group(1)
    assert (media_root / f"search/{search_id[:2]}/{search_id}").is_file()
    # re-running via search_id reproduces the search
    body2 = client.get(
        f"/post/similar/?search_id={search_id}"
    ).content.decode()
    assert f'id="p{a.id}"' in body2


@pytest.mark.django_db
def test_file_upload_invalid_image(client, media_root):
    resp = client.post(
        "/post/similar/",
        {"file": _upload(b"not an image", "bad.jpg")},
    )

    assert resp.status_code == 200
    assert "unrecognized image format" in resp.content.decode()


@pytest.mark.django_db
def test_url_search(client, media_root, monkeypatch):
    a, _, _, _ = _search_board(media_root)
    monkeypatch.setattr(
        "booru_media.similar_search.download_image_url",
        lambda url, timeout=30.0, max_size=None: _square_jpeg(10),
    )

    body = client.get(
        "/post/similar/?url=http://example.com/img.jpg"
    ).content.decode()

    assert f'id="p{a.id}"' in body and "100%" in body


@pytest.mark.django_db
def test_url_download_failure(client, media_root, monkeypatch):
    def boom(url, timeout=30.0, max_size=None):
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(
        "booru_media.similar_search.download_image_url", boom
    )

    body = client.get(
        "/post/similar/?url=http://example.com/img.jpg"
    ).content.decode()

    assert "Download failed" in body


@pytest.mark.django_db
def test_url_search_caps_buffer_at_similar_limit(client, media_root,
                                                 monkeypatch):
    """Regression: url= searches buffer the whole body in RAM before
    hashing. The ingest cap (256 MiB) used to apply — 10 concurrent
    searches could OOM a worker. The similarity cap (50 MiB) must be
    passed to the fetch."""
    from booru_media.similar_search import SIMILAR_MAX_IMAGE_SIZE

    seen = {}

    def _fake(url, timeout=30.0, max_size=None):
        seen["max_size"] = max_size
        return _square_jpeg(10)

    monkeypatch.setattr(
        "booru_media.similar_search.download_image_url", _fake
    )
    client.get("/post/similar/?url=http://example.com/img.jpg")

    assert seen["max_size"] == SIMILAR_MAX_IMAGE_SIZE


def test_saved_search_rejects_oversized_declared_dimensions(tmp_path):
    """Regression: save_search_image decoded through libvips without the
    ingest pipeline's dimension/pixel guards — an anonymous
    /post/similar/?url= request could point at a header declaring a
    multi-gigapixel frame (decompression-bomb OOM)."""
    import struct
    import zlib

    from booru_media.processor import UnsupportedImageError

    def giant_png(width: int, height: int) -> bytes:
        def chunk(ctype: bytes, data: bytes) -> bytes:
            return (struct.pack(">I", len(data)) + ctype + data
                    + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF))
        ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                + chunk(b"IDAT", zlib.compress(b"\x00" * 64))
                + chunk(b"IEND", b""))

    # a side beyond the per-side bound
    with pytest.raises(UnsupportedImageError, match="px limit"):
        search_cache.save_search_image(giant_png(70000, 1), tmp_path)
    # within the per-side bound, beyond the total-pixel bound
    with pytest.raises(UnsupportedImageError, match="total-pixel limit"):
        search_cache.save_search_image(giant_png(20000, 10000), tmp_path)
    # nothing was stored
    assert not (tmp_path / "search").exists()


@pytest.mark.django_db
def test_invalid_search_id_is_ignored(client, media_root):
    resp = client.get("/post/similar/?search_id=garbage")
    body = resp.content.decode()

    assert resp.status_code == 200
    assert "Search expired" not in body
    assert "similar-results" not in body


@pytest.mark.django_db
def test_expired_search_id(client, media_root):
    resp = client.get(
        "/post/similar/?search_id=" + "a" * 32 + ".webp"
    )

    assert "Search expired" in resp.content.decode()


# ---------------------------------------------------------------------------
# lazy hash backfill (rows predating the column)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_lazy_hash_backfill(client, media_root):
    a, b, _, _ = _search_board(media_root)
    # simulate a row from before the image_hash column existed
    a.image_hash = None
    a.save(update_fields=["image_hash"])

    resp = client.get(f"/post/similar/?id={a.id}&threshold=0.9")
    a.refresh_from_db()

    assert resp.status_code == 200
    assert f'id="p{b.id}"' in resp.content.decode()
    # the hash was recomputed from the stored preview and persisted
    assert a.image_hash is not None
    assert a.image_hash == b.image_hash


# ---------------------------------------------------------------------------
# saved-search file cache (Moebooru save/find/cull)
# ---------------------------------------------------------------------------

def test_save_find_and_cull_search(tmp_path):
    saved = search_cache.save_search_image(_square_jpeg(10), tmp_path)
    assert re.fullmatch(r"[0-9a-f]{32}\.webp", saved["search_id"])
    assert saved["original_width"] == 120
    assert (tmp_path / saved["file_path"]).is_file()

    path = search_cache.find_saved_search(saved["search_id"], tmp_path)
    assert path is not None

    assert search_cache.find_saved_search("garbage", tmp_path) is None
    assert search_cache.find_saved_search("a" * 32 + ".webp", tmp_path) \
        is None  # valid shape, missing file

    # cull: age the file past the 24 h TTL, like a day-old search
    old = path.stat().st_mtime - search_cache.SEARCH_TTL_SECONDS - 60
    os.utime(path, (old, old))
    assert search_cache.cull_old_searches(tmp_path) == 1
    assert search_cache.find_saved_search(saved["search_id"], tmp_path) \
        is None


# ---------------------------------------------------------------------------
# dHash ranking (booru_core.similar.find_similar)
# ---------------------------------------------------------------------------

def test_calibrated_percent():
    # Danbooru IqdbClient#process_results power curve: raw dHash runs high
    # for weak matches; raw 70% must read as 50%, exact dups stay 100%.
    assert similar_mod.calibrated_percent(100.0) == 100.0
    assert similar_mod.calibrated_percent(70.0) == 49.0
    assert similar_mod.calibrated_percent(73.4) == 53.9   # the ~73% fixture
    assert similar_mod.calibrated_percent(96.9) == 93.9   # a re-encode
    assert similar_mod.calibrated_percent(50.0) == 25.0
    # the raw duplicate floor maps onto the calibrated duplicate tier
    assert similar_mod.calibrated_percent(
        similar_mod.DUPLICATE_RAW_THRESHOLD) >= similar_mod.DUPLICATE_THRESHOLD


@pytest.mark.django_db
def test_find_similar_ranking(post_factory, db):
    q = 0
    p1 = post_factory(image_hash=1)                      # dist 1 → 98.4%
    p2 = post_factory(image_hash=3)                      # dist 2 → 96.9%
    p3 = post_factory(image_hash=(1 << 32) - 1)          # dist 32 → 50.0%
    p4 = post_factory(image_hash=(1 << 64) - 1)          # dist 64 → 0%
    p5 = post_factory(image_hash=None)                   # not hashed
    p6 = post_factory(image_hash=1, status=Post.STATUS_DELETED)

    assert [pid for pid, _ in similar_mod.find_similar(q)] == \
        [p1.id, p2.id, p3.id]
    assert [sim for _, sim in similar_mod.find_similar(q)] == \
        [98.4, 96.9, 50.0]
    # p4 (bit-exact opposite) is excluded even at threshold 0
    assert [pid for pid, _ in similar_mod.find_similar(q, threshold=0)] == \
        [p1.id, p2.id, p3.id]
    assert [pid for pid, _ in
            similar_mod.find_similar(q, threshold=0.9)] == [p1.id, p2.id]
    assert [pid for pid, _ in
            similar_mod.find_similar(q, threshold=0.5,
                                     exclude_ids={p2.id})] == [p1.id, p3.id]
    assert [pid for pid, _ in
            similar_mod.find_similar(q, threshold=0.5, limit=1)] == [p1.id]
    assert p4.id not in [pid for pid, _ in
                         similar_mod.find_similar(q, threshold=0)]
    assert p5.id not in [pid for pid, _ in
                         similar_mod.find_similar(q, threshold=0)]
    assert p6.id not in [pid for pid, _ in
                         similar_mod.find_similar(q, threshold=0)]


@pytest.mark.django_db
def test_find_similar_signed_stored_hashes(post_factory, db):
    """image_hash is a PostgreSQL BIGINT (signed). The query XORs those
    as unsigned 64-bit values — the SQL bit_count and the Python recheck
    must both mask, or negative stored values rank ~half the distance
    off (the old unmasked ``.bit_count()`` counted the magnitude of a
    negative XOR: 0 vs -7 read as dist 3 instead of 62)."""
    q = 0
    p_far = post_factory(image_hash=-7)   # ≡ 0xFFFFFFFFFFFFFFF9 (62 bits set)
    p_near = post_factory(image_hash=5)   # dist 2

    results = similar_mod.find_similar(q, threshold=0)
    assert [pid for pid, _ in results] == [p_near.id, p_far.id]
    assert dict(results) == {p_near.id: 96.9, p_far.id: 3.1}


# ---------------------------------------------------------------------------
# links (nav, post detail, site map) + legacy redirect
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_legacy_similar_redirects(client, db):
    resp = client.get("/similar/")
    assert resp.status_code == 302
    assert resp.url == "/post/similar/"


@pytest.mark.django_db
def test_links_point_at_post_similar(client, media_root):
    a, _, _, _ = _search_board(media_root)

    assert 'href="/post/similar/"' in client.get("/").content.decode()
    assert 'href="/post/similar/"' in client.get(
        "/static/more/").content.decode()
    detail = client.get(f"/post/{a.id}/").content.decode()
    assert (f'href="/post/similar/?id={a.id}&amp;threshold=0.9"'
            in detail)
    assert f'href="/post/similar/?id={a.id}"' in detail


# ---------------------------------------------------------------------------
# the /post/similar.json API (Moebooru post#similar JSON)
# ---------------------------------------------------------------------------

from booru_core.tests.test_api import EXPECTED_POST_KEYS  # noqa: E402


def _json_body(resp) -> dict:
    assert resp["Content-Type"] == "application/json"
    return json.loads(resp.content)


@pytest.mark.django_db
def test_json_no_source_503(client, db):
    resp = client.get("/post/similar.json")
    assert resp.status_code == 503
    assert _json_body(resp) == {"success": False, "reason": "no search supplied"}


@pytest.mark.django_db
def test_json_unknown_post_404(client, db):
    resp = client.get("/post/similar.json?id=999999")
    assert resp.status_code == 404
    assert _json_body(resp) == {"success": False, "reason": "Post not found"}


@pytest.mark.django_db
def test_json_deleted_post_503(client, media_root):
    _, _, _, d = _search_board(media_root)
    resp = client.get(f"/post/similar.json?id={d.id}")
    assert resp.status_code == 503
    assert _json_body(resp) == {"success": False, "reason": "Post deleted"}


@pytest.mark.django_db
def test_json_post_id_source_shape(client, media_root):
    a, b, c, d = _search_board(media_root)
    data = _json_body(client.get(f"/post/similar.json?id={a.id}"))

    assert data["success"] is True
    assert set(data.keys()) == {"posts", "source", "search_id", "success"}
    assert data["search_id"] is None  # id search: no saved search

    # the source post is a full post dict with similarity "Original"
    src = data["source"]
    assert src["id"] == a.id
    assert src["similarity"] == "Original"
    assert set(src.keys()) == EXPECTED_POST_KEYS | {"similarity"}

    # matches: b (exact dup) first, c (shifted) second; d deleted → gone
    assert [p["id"] for p in data["posts"]] == [b.id, c.id]
    sims = [p["similarity"] for p in data["posts"]]
    assert sims[0] == 100.0
    # c: raw ~73.4% -> 53.9 after Danbooru's power curve (calibrated
    # scores)
    assert sims[1] == 53.9
    for p in data["posts"]:
        assert set(p.keys()) == EXPECTED_POST_KEYS | {"similarity"}
        assert isinstance(p["similarity"], float)


@pytest.mark.django_db
def test_json_threshold_filters_matches(client, media_root):
    a, b, c, _ = _search_board(media_root)
    data = _json_body(client.get(
        f"/post/similar.json?id={a.id}&threshold=1"))
    assert [p["id"] for p in data["posts"]] == [b.id]  # only the exact dup
    assert data["posts"][0]["similarity"] == 100.0

    # "show more": threshold 0 keeps the shifted square
    data = _json_body(client.get(
        f"/post/similar.json?id={a.id}&threshold=0"))
    assert [p["id"] for p in data["posts"]] == [b.id, c.id]


@pytest.mark.django_db
def test_json_invalid_threshold_falls_back_to_default(client, media_root):
    a, b, c, _ = _search_board(media_root)
    # "bogus" is not a float → falls back to DEFAULT_THRESHOLD (0.5), so
    # the same matches as the unparameterised id search: b + c
    data = _json_body(client.get(
        f"/post/similar.json?id={a.id}&threshold=bogus"))
    assert [p["id"] for p in data["posts"]] == [b.id, c.id]


@pytest.mark.django_db
def test_json_file_upload_source(client, media_root):
    a, b, c, _ = _search_board(media_root)
    resp = client.post(
        "/post/similar.json", {"file": _upload(_square_jpeg(10), "q.jpg")})
    assert resp.status_code == 200
    data = _json_body(resp)

    assert data["success"] is True
    assert re.fullmatch(r"[0-9a-f]{32}\.webp", data["search_id"])
    assert data["search_id"] is not None

    # ExternalPost shape: id "source", similarity "Original", nils kept
    src = data["source"]
    assert src["id"] == "source"
    assert src["similarity"] == "Original"
    assert src["preview_url"] == f"http://testserver/data/search/{data['search_id'][:2]}/{data['search_id']}"
    assert src["url"] == src["preview_url"]  # no original url for an upload
    assert src["width"] == 120 and src["height"] == 120
    assert src["service"] == ""
    assert src["md5"] is None and src["sample_url"] is None
    assert src["tags"] is None and src["rating"] is None

    # the uploaded square matches a and its duplicate b exactly, and the
    # shifted square c clears the 0.5 default raw floor (raw ~73.4% ->
    # 53.9 calibrated; 25 = the calibrated value of the 50 raw floor)
    assert [p["id"] for p in data["posts"]] == [a.id, b.id, c.id]
    assert [p["similarity"] for p in data["posts"][:2]] == [100.0, 100.0]
    assert 25.0 <= data["posts"][2]["similarity"] < 100.0
    for p in data["posts"]:
        assert set(p.keys()) == EXPECTED_POST_KEYS | {"similarity"}


@pytest.mark.django_db
def test_json_search_id_source(client, media_root):
    a, _, _, _ = _search_board(media_root)
    first = _json_body(client.post(
        "/post/similar.json", {"file": _upload(_square_jpeg(10), "q.jpg")}))
    search_id = first["search_id"]

    data = _json_body(client.get(f"/post/similar.json?search_id={search_id}"))
    assert data["success"] is True
    assert data["search_id"] == search_id
    assert data["source"]["id"] == "source"
    assert data["source"]["similarity"] == "Original"
    assert a.id in [p["id"] for p in data["posts"]]


@pytest.mark.django_db
def test_json_url_source(client, media_root, monkeypatch):
    a, _, _, _ = _search_board(media_root)
    monkeypatch.setattr(
        "booru_media.similar_search.download_image_url",
        lambda url, timeout=30.0, max_size=None: _square_jpeg(10),
    )
    data = _json_body(client.get(
        "/post/similar.json?url=http://example.com/remote.jpg"))

    assert data["success"] is True
    assert data["search_id"] is not None
    # url searches keep the remote url; the preview is the saved copy
    assert data["source"]["url"] == "http://example.com/remote.jpg"
    assert data["source"]["preview_url"].startswith("http://testserver/data/search/")
    assert a.id in [p["id"] for p in data["posts"]]


@pytest.mark.django_db
def test_json_download_failure(client, media_root, monkeypatch):
    def boom(url, timeout=30.0, max_size=None):
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(
        "booru_media.similar_search.download_image_url", boom)
    resp = client.get("/post/similar.json?url=http://example.com/x.jpg")
    assert resp.status_code == 503
    body = _json_body(resp)
    assert body["success"] is False
    assert body["reason"].startswith("Download failed")


@pytest.mark.django_db
def test_json_invalid_search_id_is_no_source(client, media_root):
    _search_board(media_root)
    resp = client.get("/post/similar.json?search_id=garbage")
    assert resp.status_code == 503
    assert _json_body(resp) == {
        "success": False, "reason": "no search supplied"}


@pytest.mark.django_db
def test_json_expired_search_id(client, media_root):
    _search_board(media_root)
    resp = client.get("/post/similar.json?search_id=" + "a" * 32 + ".webp")
    assert resp.status_code == 503
    assert _json_body(resp) == {
        "success": False, "reason": "Search expired"}


# ---------------------------------------------------------------------------
# upload dupe check (Moebooru CONFIG["dupe_check_on_upload"])
# ---------------------------------------------------------------------------

import shutil  # noqa: E402

from django.contrib.auth import get_user_model  # noqa: E402

from booru_core.models import LEVEL_MEMBER, UserProfile  # noqa: E402

_FFMPEG = shutil.which("ffmpeg")
_FFMPEG_REQUIRED = pytest.mark.skipif(
    _FFMPEG is None, reason="ffmpeg not installed (video fixture)")


@pytest.fixture
def uploader(client):
    """A logged-in member (uploads start pending; quota far away)."""
    user = get_user_model().objects.create_user(
        username="uploader", password="testpass123")
    profile = UserProfile.objects.get(user=user)
    profile.level = LEVEL_MEMBER
    profile.save(update_fields=["level"])
    assert client.login(username="uploader", password="testpass123")
    return user


def _post_upload(client, data: bytes, name: str, **form) -> "object":
    body = {"tags": "test", "rating": "s", "source": ""}
    body.update(form)
    content_type = "video/mp4" if name.endswith(".mp4") else "image/jpeg"
    return client.post(
        "/upload/",
        {"file": SimpleUploadedFile(name, data, content_type=content_type),
         **body},
    )


@pytest.mark.django_db
def test_upload_goes_to_post_page_by_default(client, media_root, uploader):
    # Moebooru ships dupe_check_on_upload off (init_config.rb), and youjo
    # matches that default: a fresh upload lands on the post page.
    resp = _post_upload(client, _square_jpeg(10), "a.jpg")
    assert resp.status_code == 302
    post = Post.objects.first()
    assert resp.url == f"/post/{post.id}/"


@pytest.mark.django_db
def test_upload_md5_dup_stays_duplicate_redirect(client, media_root, uploader):
    first = _post_upload(client, _square_jpeg(10), "a.jpg")
    assert first.status_code == 302
    post = Post.objects.first()
    assert first.url == f"/post/{post.id}/"
    # identical bytes: MD5 dedup wins over the dupe check
    second = _post_upload(client, _square_jpeg(10), "a-copy.jpg")
    assert second.status_code == 302
    assert second.url == f"/post/{post.id}/?duplicate=1"


@pytest.mark.django_db
def test_upload_with_parent_goes_to_post_page(client, media_root, uploader):
    parent = _ingest(_square_jpeg(10), "parent.jpg", media_root)
    resp = _post_upload(client, _square_jpeg(11), "child.jpg",
                        parent=str(parent.id))
    assert resp.status_code == 302
    post = Post.objects.order_by("id").last()
    assert post.parent_id == parent.id
    assert resp.url == f"/post/{post.id}/"


@_FFMPEG_REQUIRED
@pytest.mark.django_db
def test_upload_video_goes_to_post_page(client, media_root, uploader):
    import subprocess

    mp4 = media_root / "clip.mp4"
    subprocess.run(
        [_FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=10",
         "-pix_fmt", "yuv420p", "-c:v", "libx264", "-movflags", "+faststart",
         str(mp4)],
        check=True, capture_output=True, timeout=60)
    resp = _post_upload(client, mp4.read_bytes(), "clip.mp4")
    assert resp.status_code == 302
    post = Post.objects.first()
    assert post.file_ext == "mp4"
    assert resp.url == f"/post/{post.id}/"


@pytest.mark.django_db
def test_upload_initial_bounces_back_when_no_match(client, media_root,
                                                   settings, uploader):
    settings.DUPE_CHECK_ON_UPLOAD = True
    resp = _post_upload(client, _square_jpeg(10), "a.jpg")
    assert resp.status_code == 302 and resp.url.endswith("/?initial=1")
    # following it: the board holds only this post → no matches → the
    # similar page redirects back to the post page
    follow = client.get(resp.url)
    post = Post.objects.first()
    assert follow.status_code == 302
    assert follow.url == f"/post/{post.id}/"


@pytest.mark.django_db
def test_upload_initial_shows_matches(client, media_root, settings, uploader):
    settings.DUPE_CHECK_ON_UPLOAD = True
    a = _ingest(_square_jpeg(10), "a.jpg", media_root)
    # same composition re-encoded (not an MD5 dup), dHash-near-identical
    # (raw ~98.4% >= the 92.2 duplicate floor) — the upload lands on the
    # similar page showing a, in the duplicate tier
    resp = _post_upload(client, _square_jpeg(10, quality=70), "b.jpg")
    assert resp.status_code == 302 and "similar" in resp.url
    follow = client.get(resp.url)
    assert follow.status_code == 200  # not bounced back
    body = follow.content.decode()
    assert f'id="p{a.id}"' in body        # the original shows as a match
    assert "similar-original" in body     # the upload itself as the source
    assert "similar-duplicate" in body    # >= 85 calibrated: likely dupe


@pytest.mark.django_db
def test_upload_initial_bounces_on_weak_match(client, media_root, settings,
                                              uploader):
    # A perceptual weak match (raw ~73%, well below the duplicate floor)
    # must not stick the uploader on the similar page — the page bounces
    # back to the post page, like a clean upload.
    settings.DUPE_CHECK_ON_UPLOAD = True
    _ingest(_square_jpeg(10), "a.jpg", media_root)
    resp = _post_upload(client, _square_jpeg(70), "b.jpg")
    assert resp.status_code == 302 and resp.url.endswith("/?initial=1")
    follow = client.get(resp.url)
    post = Post.objects.order_by("id").last()
    assert follow.status_code == 302
    assert follow.url == f"/post/{post.id}/"


@pytest.mark.django_db
def test_dupe_check_disabled(client, media_root, settings, uploader):
    settings.DUPE_CHECK_ON_UPLOAD = False
    resp = _post_upload(client, _square_jpeg(10), "a.jpg")
    assert resp.status_code == 302
    post = Post.objects.first()
    assert resp.url == f"/post/{post.id}/"


@pytest.mark.django_db
def test_nan_threshold_does_not_500(client, media_root):
    """threshold=nan must not reach the similarity SQL (int(nan) would
    raise ValueError → 500): non-finite values fall back to the default
    threshold, like the JSON API."""
    a, _, _, _ = _search_board(media_root)
    resp = client.get(f"/post/similar/?id={a.id}&threshold=nan")
    assert resp.status_code == 200
    assert f'id="p{a.id}"' in resp.content.decode()


# ---------------------------------------------------------------------------
# find_similar ranking index (pgvector HNSW post_image_hash_bits_hnsw_idx)
# ---------------------------------------------------------------------------

def _plan_nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from _plan_nodes(child)


@pytest.mark.django_db
def test_find_similar_ranking_uses_pgvector_hnsw_index(post_factory, db):
    """The Hamming ranking must use the partial pgvector HNSW index
    ``post_image_hash_bits_hnsw_idx`` over the stored ``image_hash_bits``
    column instead of scanning the entire post table.

    Seq and bitmap scans are disabled (SET LOCAL — scoped to this test's
    transaction) so the plan is deterministic at any test data volume.
    """
    from django.db import connection

    post_factory(image_hash=5)

    with connection.cursor() as cur:
        cur.execute(
            "SELECT indexdef FROM pg_indexes "
            "WHERE tablename = 'post' AND indexname = %s",
            ["post_image_hash_bits_hnsw_idx"],
        )
        row = cur.fetchone()
    assert row, "post_image_hash_bits_hnsw_idx is missing"
    indexdef = row[0]
    assert "USING hnsw" in indexdef
    assert "bit_hamming_ops" in indexdef
    assert "deleted" in indexdef

    stored = similar_mod.to_stored(5)
    sql = (
        "SELECT id, (image_hash_bits <~> (%s::bigint)::bit(64))::int AS dist "
        "FROM post "
        "WHERE status <> 'deleted' AND image_hash_bits IS NOT NULL "
        "ORDER BY image_hash_bits <~> (%s::bigint)::bit(64), id "
        "LIMIT 100"
    )
    with connection.cursor() as cur:
        cur.execute("SET LOCAL enable_seqscan = off")
        cur.execute("SET LOCAL enable_bitmapscan = off")
        cur.execute("EXPLAIN (FORMAT JSON) " + sql, [stored, stored])
        plan = cur.fetchone()[0]
        if isinstance(plan, str):      # driver-dependent: parsed or raw
            plan = json.loads(plan)

    root = plan[0]["Plan"]  # EXPLAIN JSON wraps the root node in {"Plan": …}
    scans = [n for n in _plan_nodes(root)
             if "Node Type" in n and n["Node Type"].startswith("Index")]
    assert any(
        n["Index Name"] == "post_image_hash_bits_hnsw_idx"
        for n in scans
    ), f"find_similar query is not using pgvector HNSW index: {scans}"
