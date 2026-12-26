"""
Tests for safe read/write Moebooru client & scraper compatibility:
  * Stateless API-key auth (HTTP Basic, username+api_key, login+password_hash)
  * Security invariants: token-only CSRF exemption, cookie sessions still
    enforce CSRF, bad tokens fail closed (no session fallback), banned users
    blocked, rate limiting (429), zero extra queries for browser traffic,
    strict /user.json field allowlist
  * Absolute media URLs (including HTTPS behind TRUSTED_PROXY_CIDRS)
  * Read JSON & XML endpoints (posts, tags, popular, pools, notes, comments,
    users, favorites, artists) with safe XML control-char escaping
  * Write JSON endpoints without trailing slashes (zero POST 301s)
  * Moebooru HTML URL redirects (/post, /post/show/<id>, /pool/show/<id>,
    /user/show/<id>)
"""
from __future__ import annotations

import base64
import uuid
import xml.etree.ElementTree as ET
from datetime import timedelta

import pyvips as vips
import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from booru_core.models import (
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    Artist,
    Ban,
    Comment,
    Note,
    Pool,
    Post,
    PostVote,
    Tag,
    UserProfile,
)
from booru_core.services import add_pool_post

User = get_user_model()
pytestmark = pytest.mark.django_db

PASSWORD = "testpass123"


def _make_user(username: str, level: int = LEVEL_MEMBER) -> User:
    u = User.objects.create_user(
        username=username, password=PASSWORD, email=f"{username}@secret.invalid"
    )
    UserProfile.objects.filter(user=u).update(level=level)
    u.profile.refresh_from_db()
    u.profile.ensure_api_key()
    return u


def _basic_header(username: str, api_key: str) -> str:
    tok = base64.b64encode(f"{username}:{api_key}".encode("utf-8")).decode("ascii")
    return f"Basic {tok}"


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
        score=5,
        source="https://example.com/art/1",
        cached_tags=" ".join(tags),
        tag_array=tags,
        creator=creator,
    )
    defaults.update(kw)
    return Post.objects.create(**defaults)


def _tiny_jpeg(x0: int = 10) -> bytes:
    img = vips.Image.black(64, 64).draw_rect(255, x0, 10, 20, 20)
    return img.write_to_buffer(".jpg", Q=90)


# ---------------------------------------------------------------------------
# 1. Security invariants & API key authentication
# ---------------------------------------------------------------------------


def test_browser_requests_incur_zero_api_auth_queries():
    _make_post()
    c = Client()
    with CaptureQueriesContext(connection) as ctx:
        r = c.get("/post.json")
    assert r.status_code == 200
    assert not any("login_attempts" in q["sql"] for q in ctx)
    assert not any("user_profile" in q["sql"] for q in ctx)


def test_cookie_session_post_still_requires_csrf_while_api_token_does_not():
    u = _make_user("csrf_tester")
    p = _make_post(creator=u)

    # Cookie-authenticated browser client WITHOUT CSRF token -> rejected 403!
    csrf_client = Client(enforce_csrf_checks=True)
    assert csrf_client.login(username="csrf_tester", password=PASSWORD)
    for path, data in (
        ("/post/vote.json", {"id": str(p.id), "score": "3"}),
        ("/post/update.json", {"id": str(p.id), "post[tags]": "hijacked"}),
        ("/comment/create.json", {"comment[post_id]": str(p.id), "comment[body]": "hi"}),
    ):
        r = csrf_client.post(path, data)
        assert r.status_code == 403, f"expected CSRF 403 on cookie POST to {path}"

    # Token-authenticated client (HTTP Basic) WITHOUT CSRF token -> succeeds 200!
    api_client = Client(enforce_csrf_checks=True)
    r = api_client.post(
        "/post/vote.json",
        {"id": str(p.id), "score": "3"},
        HTTP_AUTHORIZATION=_basic_header(u.username, u.profile.api_key),
    )
    assert r.status_code == 200
    assert r.json()["success"] is True
    assert r.json()["votes"][str(p.id)] == 3
    # API-token responses must never emit browser cookies
    assert "user_id" not in r.cookies
    assert "has_mail" not in r.cookies


def test_bad_api_token_fails_closed_even_with_valid_session_cookie():
    u = _make_user("failclosed_user")
    p = _make_post(creator=u)

    c = Client()
    assert c.login(username=u.username, password=PASSWORD)

    # Wrong Basic token -> 403 JSON (must NOT fall back to session cookie!)
    r = c.post(
        "/post/vote.json",
        {"id": str(p.id), "score": "3"},
        HTTP_AUTHORIZATION=_basic_header(u.username, "wrong-key-value"),
    )
    assert r.status_code == 403
    assert r.json()["success"] is False
    assert PostVote.objects.filter(post=p, user=u).count() == 0

    # Wrong query api_key -> 403 JSON
    r2 = c.get(f"/post.json?username={u.username}&api_key=bad")
    assert r2.status_code == 403


def test_banned_user_api_key_is_rejected():
    u = _make_user("banned_api_user")
    Ban.objects.create(user=u, reason="spam")
    c = Client()
    r = c.get(
        "/post.json",
        HTTP_AUTHORIZATION=_basic_header(u.username, u.profile.api_key),
    )
    assert r.status_code == 403
    assert "blocked" in r.json()["reason"].lower()


def test_api_auth_rate_limit_triggers_429():
    u = _make_user("rl_api_user")
    c = Client()
    for _ in range(10):
        r = c.get(
            "/post.json",
            HTTP_AUTHORIZATION=_basic_header(u.username, "wrong-key"),
        )
        assert r.status_code == 403
    r_limited = c.get(
        "/post.json",
        HTTP_AUTHORIZATION=_basic_header(u.username, u.profile.api_key),
    )
    assert r_limited.status_code == 429
    assert r_limited.json()["success"] is False


def test_api_auth_methods_basic_query_and_password_hash_alias():
    u = _make_user("auth_modes_user")
    p = _make_post(creator=u)
    PostVote.objects.create(post=p, user=u, score=3)
    c = Client(enforce_csrf_checks=True)

    # 1. HTTP Basic Auth
    r1 = c.get(
        "/post.json?api_version=2&include_votes=1",
        HTTP_AUTHORIZATION=_basic_header(u.username, u.profile.api_key),
    )
    assert r1.status_code == 200
    assert r1.json()["votes"][str(p.id)] == 3

    # 2. Modern Moebooru params (username + api_key)
    r2 = c.get(
        f"/post.json?api_version=2&username={u.username}&api_key={u.profile.api_key}"
    )
    assert r2.status_code == 200
    assert r2.json()["votes"][str(p.id)] == 3

    # 3. Legacy client alias (login + password_hash carrying api_key)
    r3 = c.post(
        "/post/vote.json",
        {
            "login": u.username,
            "password_hash": u.profile.api_key,
            "id": str(p.id),
            "score": "2",
        },
    )
    assert r3.status_code == 200
    assert r3.json()["votes"][str(p.id)] == 2


# ---------------------------------------------------------------------------
# 2. Absolute URLs & HTTPS behind reverse proxy
# ---------------------------------------------------------------------------


@override_settings(
    ALLOWED_HOSTS=["testserver", "booru.example"],
    SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
)
def test_absolute_media_urls_respect_https_proxy_header():
    p = _make_post()
    c = Client()
    r = c.get(
        "/post.json",
        HTTP_HOST="booru.example",
        HTTP_X_FORWARDED_PROTO="https",
    )
    assert r.status_code == 200
    item = r.json()[0]
    assert item["file_url"].startswith("https://booru.example/data/image/")
    assert item["sample_url"].startswith("https://booru.example/data/sample/")
    assert item["preview_url"].startswith("https://booru.example/data/preview/")
    assert item["jpeg_url"] == item["file_url"]


# ---------------------------------------------------------------------------
# 3. Read JSON & XML endpoints
# ---------------------------------------------------------------------------


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "compat-pop-cache",
        }
    }
)
def test_read_json_and_xml_endpoints():
    cache.clear()
    u = _make_user("reader_u")
    Tag.objects.create(name="1girl", tag_type=Tag.TYPE_GENERAL, post_count=2)
    p1 = _make_post(creator=u, score=10, tags=["1girl"], source="http://x.test/\x07bad")
    p2 = _make_post(creator=u, score=2, tags=["1girl"])
    PostVote.objects.create(post=p1, user=u, score=3)
    pool = Pool.objects.create(name="art_book", description="vol\x011", creator=u, is_public=True)
    add_pool_post(pool, p2.id, sequence="10", user=u)
    add_pool_post(pool, p1.id, sequence="2", user=u)
    Note.objects.create(post=p1, author=u, x=10, y=20, width=50, height=30, body="hello")
    cm = Comment.objects.create(post=p1, author=u, body="nice art")
    Artist.objects.create(name="some_artist", urls="https://pixiv.net/users/1")

    c = Client()

    # /post.xml (valid XML, illegal control char stripped, bounded count)
    r_px = c.get("/post.xml")
    assert r_px.status_code == 200
    assert r_px["Content-Type"].startswith("application/xml")
    root = ET.fromstring(r_px.content)
    assert root.tag == "posts"
    assert root.attrib["count"] == "2"
    assert len(root.findall("post")) == 2
    assert root.findall("post")[0].attrib["file_url"].startswith("http://testserver/data/")

    # /tag.xml
    r_tx = c.get("/tag.xml")
    assert r_tx.status_code == 200
    troot = ET.fromstring(r_tx.content)
    assert troot.tag == "tags"
    assert any(el.attrib["name"] == "1girl" for el in troot.findall("tag"))

    # /post/popular_*.json & .xml (+ warm cache hits 0 queries)
    for ep in (
        "/post/popular_recent.json",
        "/post/popular_recent.xml",
        "/post/popular_by_day.json",
        "/post/popular_by_week.json",
        "/post/popular_by_month.json",
    ):
        r = c.get(ep)
        assert r.status_code == 200, ep
        if ep.endswith(".json"):
            data = r.json()
            assert data[0]["id"] == p1.id
            assert data[0]["preview_url"].startswith("http://testserver/data/")
        else:
            ET.fromstring(r.content)
    with CaptureQueriesContext(connection) as ctx:
        r_warm = c.get("/post/popular_recent.json")
    assert r_warm.status_code == 200
    assert not any('"post"' in q["sql"] for q in ctx)

    # /pool.json, /pool.xml, /pool/show.json (natural sequence order: p1 before p2)
    assert c.get("/pool.json").json()[0]["name"] == "art_book"
    ET.fromstring(c.get("/pool.xml").content)
    pshow = c.get(f"/pool/show.json?id={pool.id}").json()
    assert pshow["id"] == pool.id
    assert [p["id"] for p in pshow["posts"]] == [p1.id, p2.id]
    assert pshow["posts"][0]["file_url"].startswith("http://testserver/data/")
    assert c.get(f"/pool/show/{pool.id}.json").status_code == 200
    ET.fromstring(c.get(f"/pool/show/{pool.id}.xml").content)

    # /note.json & /note.xml
    notes = c.get(f"/note.json?post_id={p1.id}").json()
    assert len(notes) == 1 and notes[0]["body"] == "hello"
    ET.fromstring(c.get(f"/note.xml?post_id={p1.id}").content)

    # /comment.json, /comment.xml, /comment/show.json
    comments = c.get(f"/comment.json?post_id={p1.id}").json()
    assert len(comments) == 1 and comments[0]["body"] == "nice art"
    ET.fromstring(c.get(f"/comment.xml?post_id={p1.id}").content)
    assert c.get(f"/comment/show.json?id={cm.id}").json()["id"] == cm.id
    assert c.get(f"/comment/show/{cm.id}.json").json()["id"] == cm.id

    # /user.json strict allowlist (NO email/api_key/password!)
    users = c.get(f"/user.json?name={u.username}").json()
    assert len(users) == 1
    assert set(users[0].keys()) == {"id", "name", "level"}
    assert users[0]["name"] == u.username
    assert "secret.invalid" not in str(users)
    assert u.profile.api_key not in str(users)

    # /favorite/list_users.json
    favs = c.get(f"/favorite/list_users.json?id={p1.id}").json()
    assert favs == {"favorited_users": u.username}

    # /artist/index.json & /artist.xml
    assert c.get("/artist/index.json").json()[0]["name"] == "some_artist"
    ET.fromstring(c.get("/artist.xml").content)


# ---------------------------------------------------------------------------
# 4. Write JSON endpoints (no trailing slashes, token-authenticated)
# ---------------------------------------------------------------------------


def test_write_json_endpoints_via_api_key(tmp_path):
    u = _make_user("writer_u", level=LEVEL_PRIVILEGED)
    mod = _make_user("writer_mod", level=LEVEL_MOD)
    hdr = _basic_header(u.username, u.profile.api_key)
    mod_hdr = _basic_header(mod.username, mod.profile.api_key)
    c = Client(enforce_csrf_checks=True)

    # POST /post/create.json (multipart upload)
    with override_settings(MEDIA_ROOT=tmp_path):
        up = SimpleUploadedFile("test.jpg", _tiny_jpeg(15), content_type="image/jpeg")
        r_create = c.post(
            "/post/create.json",
            {
                "post[file]": up,
                "post[tags]": "1girl blue_sky",
                "post[rating]": "s",
                "post[source]": "https://example.com/orig",
            },
            HTTP_AUTHORIZATION=hdr,
        )
        assert r_create.status_code == 200
        created = r_create.json()
        assert created["success"] is True
        pid = created["post_id"]
        assert created["location"] == f"http://testserver/post/{pid}/"

        # Duplicate upload -> 409 JSON
        up2 = SimpleUploadedFile("dup.jpg", _tiny_jpeg(15), content_type="image/jpeg")
        r_dup = c.post(
            "/post/create.json",
            {"post[file]": up2, "post[tags]": "1girl"},
            HTTP_AUTHORIZATION=hdr,
        )
        assert r_dup.status_code == 409
        assert r_dup.json()["post_id"] == pid

    # POST /post/update.json — partial update must NOT clobber omitted source/rating!
    r_upd = c.post(
        "/post/update.json",
        {"id": str(pid), "post[tags]": "1girl solo"},
        HTTP_AUTHORIZATION=hdr,
    )
    assert r_upd.status_code == 200
    post_obj = Post.objects.get(id=pid)
    assert set(post_obj.tag_list) == {"1girl", "solo"}
    assert post_obj.source == "https://example.com/orig"
    assert post_obj.rating == "s"

    # POST /post/vote.json (set, query, clear)
    r_v1 = c.post("/post/vote.json", {"id": str(pid), "score": "3"}, HTTP_AUTHORIZATION=hdr)
    assert r_v1.status_code == 200 and r_v1.json()["votes"][str(pid)] == 3
    r_vq = c.post("/post/vote.json", {"id": str(pid)}, HTTP_AUTHORIZATION=hdr)
    assert r_vq.status_code == 200 and r_vq.json()["vote"] == 3
    r_v0 = c.post(f"/post/vote/{pid}.json", {"score": "0"}, HTTP_AUTHORIZATION=hdr)
    assert r_v0.status_code == 200 and r_v0.json()["votes"][str(pid)] == 0

    # POST /comment/create.json
    r_cm = c.post(
        "/comment/create.json",
        {"comment[post_id]": str(pid), "comment[body]": "API comment"},
        HTTP_AUTHORIZATION=hdr,
    )
    assert r_cm.status_code == 200
    assert r_cm.json()["comment"]["body"] == "API comment"

    # POST /pool/add_post.json & /pool/remove_post.json
    pool = Pool.objects.create(name="api_pool", creator=u, is_public=True)
    r_pa = c.post(
        "/pool/add_post.json",
        {"pool_id": str(pool.id), "post_id": str(pid), "sequence": "5"},
        HTTP_AUTHORIZATION=hdr,
    )
    assert r_pa.status_code == 200 and r_pa.json()["success"] is True
    r_pr = c.post(
        "/pool/remove_post.json",
        {"pool_id": str(pool.id), "post_id": str(pid)},
        HTTP_AUTHORIZATION=hdr,
    )
    assert r_pr.status_code == 200 and r_pr.json()["success"] is True

    # POST /note/update.json
    r_nu = c.post(
        "/note/update.json",
        {
            "id": "-1",
            "note[post_id]": str(pid),
            "note[x]": "1",
            "note[y]": "2",
            "note[width]": "20",
            "note[height]": "20",
            "note[body]": "translated",
        },
        HTTP_AUTHORIZATION=hdr,
    )
    assert r_nu.status_code == 200
    assert Note.objects.filter(post_id=pid, body="translated").exists()

    # POST /post/flag.json & /post/destroy.json
    r_fl = c.post(
        "/post/flag.json",
        {"id": str(pid), "reason": "low quality"},
        HTTP_AUTHORIZATION=hdr,
    )
    assert r_fl.status_code == 200 and r_fl.json()["status"] == "flagged"
    r_del = c.post(
        "/post/destroy.json",
        {"id": str(pid), "reason": "confirmed"},
        HTTP_AUTHORIZATION=mod_hdr,
    )
    assert r_del.status_code == 200 and r_del.json()["status"] == "deleted"


# ---------------------------------------------------------------------------
# 5. Moebooru HTML URL redirects
# ---------------------------------------------------------------------------


def test_moebooru_html_route_redirects():
    u = _make_user("redir_alice")
    p = _make_post(creator=u)
    pool = Pool.objects.create(name="redir_pool", creator=u, is_public=True)
    c = Client()

    r1 = c.get("/post?tags=1girl&page=2")
    assert r1.status_code == 302 and r1["Location"] == "/?tags=1girl&page=2"
    r2 = c.get("/post/index?tags=solo")
    assert r2.status_code == 302 and r2["Location"] == "/?tags=solo"
    r3 = c.get(f"/post/show/{p.id}")
    assert r3.status_code == 301 and r3["Location"] == f"/post/{p.id}/"
    r4 = c.get(f"/post/show/{p.id}/1girl-solo")
    assert r4.status_code == 301 and r4["Location"] == f"/post/{p.id}/"
    r5 = c.get(f"/pool/show/{pool.id}")
    assert r5.status_code == 301 and r5["Location"] == f"/pool/{pool.id}/"
    r6 = c.get(f"/user/show/{u.id}")
    assert r6.status_code == 301 and r6["Location"] == f"/user/{u.username}/"
    r7 = c.get(f"/user/show/?name={u.username}")
    assert r7.status_code == 301 and r7["Location"] == f"/user/{u.username}/"
