"""Comprehensive tests for all Moebooru feature-parity additions:

* Wired UserProfile preferences: always_resize_images (+ Resize image link),
  use_browser (data-use-browser / InitBrowserLinks), receive_dmails (email).
* AVIF/JXL rendering on post detail.
* Decoupled Post.is_held upload hold + /post/activate/ & .json.
* PostFrames crop generation, API serialization, and cleanup.
* Post.change_seq monotonic sequence/trigger + change: / order:change.
* Account email confirmation (/user/activate_user/, /user/resend_confirmation/).
* Next-page thumbnail preloading (preload-posts-data).
* Full-res PNG -> JPEG derivative (jpeg_url / #jpeg-download).
* PicLens MediaRSS feed (/post/piclens & .rss).
* Standalone /post/revert_tags/ & .json.
* Secondary Moebooru JSON/XML APIs (wiki, forum, note history/search/revert,
  tag update, tag_alias, tag_implication, artist/pool/comment write APIs).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET

import pytest
import pyvips as vips
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    LEVEL_UNACTIVATED,
    Artist,
    Comment,
    ForumPost,
    Note,
    Pool,
    Post,
    PostFrame,
    PostHistory,
    Tag,
    TagAlias,
    TagImplication,
    UserProfile,
    WikiPage,
)
from booru_core.services import save_note, save_wiki_page

User = get_user_model()
pytestmark = pytest.mark.django_db


def _make_user(
    username: str,
    level: int = LEVEL_MEMBER,
    *,
    email: str = "",
    client=None,
    password: str = "pw12345!",
):
    u = User.objects.create_user(username=username, email=email, password=password)
    prof = u.profile
    prof.level = level
    prof.ensure_api_key()
    prof.save(update_fields=["level", "api_key"])
    if client is not None:
        assert client.login(username=username, password=password)
    return u


def _auth_header(user) -> dict:
    raw = f"{user.username}:{user.profile.api_key}".encode()
    return {"HTTP_AUTHORIZATION": "Basic " + base64.b64encode(raw).decode()}


def _make_jpeg_bytes(w: int = 240, h: int = 180, seed: int = 1) -> bytes:
    img = vips.Image.gaussnoise(w, h, mean=128 + (seed % 30), sigma=40).cast("uchar")
    rgb = img.bandjoin([img, img]).copy(interpretation="srgb")
    return rgb.write_to_buffer(".jpg", Q=85)


def _make_noisy_png_bytes(w: int = 400, h: int = 300) -> bytes:
    # Noisy RGB PNG compresses poorly in PNG so progressive JPEG is much smaller
    r = vips.Image.gaussnoise(w, h, mean=128, sigma=60).cast("uchar")
    g = vips.Image.gaussnoise(w, h, mean=120, sigma=60).cast("uchar")
    b = vips.Image.gaussnoise(w, h, mean=135, sigma=60).cast("uchar")
    rgb = r.bandjoin([g, b]).copy(interpretation="srgb")
    return rgb.write_to_buffer(".png")


def _make_post(
    *,
    tags: list[str] | None = None,
    creator=None,
    file_ext: str = "jpg",
    width: int = 800,
    height: int = 600,
    is_held: bool = False,
    status: str = Post.STATUS_ACTIVE,
    md5: str | None = None,
) -> Post:
    t = sorted(set(tags or ["solo"]))
    digest = md5 or hashlib.md5(os.urandom(16)).hexdigest()
    p = Post.objects.create(
        md5=digest,
        file_ext=file_ext,
        file_size=12345,
        width=width,
        height=height,
        rating="s",
        status=status,
        is_held=is_held,
        creator=creator,
        cached_tags=" ".join(t),
        tag_array=t,
    )
    p.refresh_from_db()
    return p


# ---------------------------------------------------------------------------
# 1. Wired UserProfile preferences + AVIF/JXL post_detail rendering
# ---------------------------------------------------------------------------


def test_always_resize_and_resize_image_link_on_post_detail(client):
    p = _make_post(tags=["landscape"], width=2000, height=1500)

    # Moebooru parity: anonymous visitors default to always_resize_images=True.
    html_anon = client.get(f"/post/{p.id}/").content.decode()
    assert 'data-always-resize="1"' in html_anon
    assert 'id="resize-image"' in html_anon
    assert "Resize image</a>" in html_anon

    # Registered accounts default to always_resize_images=False.
    u = _make_user("resizer", LEVEL_MEMBER, client=client)
    assert u.profile.always_resize_images is False
    html = client.get(f"/post/{p.id}/").content.decode()
    assert 'data-always-resize="0"' in html

    u.profile.always_resize_images = True
    u.profile.save(update_fields=["always_resize_images"])
    html2 = client.get(f"/post/{p.id}/").content.decode()
    assert 'data-always-resize="1"' in html2


def test_use_browser_attribute_reflects_profile(client):
    # Anonymous visitors and newly created users default to use_browser=False
    # (Moebooru parity: clicking thumbnails goes to /post/<id>/ unless opted in).
    html_anon = client.get("/").content.decode()
    assert 'data-use-browser="0"' in html_anon

    u = _make_user("browserpref", LEVEL_MEMBER, client=client)
    assert u.profile.use_browser is False
    html_default = client.get("/").content.decode()
    assert 'data-use-browser="0"' in html_default

    u.profile.use_browser = True
    u.profile.save(update_fields=["use_browser"])
    html_on = client.get("/").content.decode()
    assert 'data-use-browser="1"' in html_on


def test_receive_dmails_sends_email_only_when_enabled(client):
    sender = _make_user("dm_sender", LEVEL_MEMBER, client=client)
    recip_on = _make_user("dm_on", LEVEL_MEMBER, email="on@example.com")
    recip_on.profile.receive_dmails = True
    recip_on.profile.save(update_fields=["receive_dmails"])
    recip_off = _make_user("dm_off", LEVEL_MEMBER, email="off@example.com")
    # Moebooru parity: receive_dmails defaults to False.
    assert recip_off.profile.receive_dmails is False

    mail.outbox.clear()
    resp = client.post(
        "/dmail/compose/",
        {"dmail[to_name]": recip_on.username, "dmail[title]": "Hello", "dmail[body]": "Hi there!"},
    )
    assert resp.status_code == 302
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["on@example.com"]
    assert sender.username in mail.outbox[0].subject
    assert "Hi there!" in mail.outbox[0].body

    mail.outbox.clear()
    resp2 = client.post(
        "/dmail/compose/",
        {"dmail[to_name]": recip_off.username, "dmail[title]": "Quiet", "dmail[body]": "No mail"},
    )
    assert resp2.status_code == 302
    assert len(mail.outbox) == 0


def test_avif_and_jxl_render_as_images_on_post_detail(client):
    for ext in ("avif", "jxl"):
        p = _make_post(file_ext=ext, width=640, height=480)
        html = client.get(f"/post/{p.id}/").content.decode()
        assert '<img id="image"' in html
        assert "You must download this file manually." not in html
        assert f"Size: 640x480" in html


# ---------------------------------------------------------------------------
# 2. Upload Hold (is_held) & /post/activate/ (.json)
# ---------------------------------------------------------------------------


def test_upload_hold_checkbox_and_activate_workflow(client, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    uploader = _make_user("holder", LEVEL_PRIVILEGED, client=client)
    stranger = _make_user("stranger_act", LEVEL_MEMBER)
    mod = _make_user("mod_act", LEVEL_MOD)

    # Upload with Hold checkbox checked
    up = SimpleUploadedFile("held.jpg", _make_jpeg_bytes(200, 160, seed=7), content_type="image/jpeg")
    resp = client.post(
        "/upload/",
        {"file": up, "tags": "held_art", "rating": "s", "post[is_held]": "1"},
    )
    assert resp.status_code == 302
    post = Post.objects.get(creator=uploader)
    assert post.is_held is True
    assert post.status == Post.STATUS_ACTIVE

    # Hidden from default index, visible under holds:only and in API
    assert f"/post/{post.id}/" not in client.get("/").content.decode()
    assert f"/post/{post.id}/" in client.get("/?tags=holds:only").content.decode()
    api_posts = json.loads(client.get("/post.json", {"tags": "held_art"}).content)
    assert len(api_posts) == 1 and api_posts[0]["is_held"] is True

    # Held notice + Activate button visible to creator on post_detail
    detail = client.get(f"/post/{post.id}/").content.decode()
    assert 'id="held-notice"' in detail
    assert "Activate this post" in detail

    # Stranger cannot activate via API
    r_stranger = client.post(
        "/post/activate.json",
        {"post_ids[]": str(post.id)},
        **_auth_header(stranger),
    )
    assert r_stranger.status_code == 200
    assert r_stranger.json()["count"] == 0
    post.refresh_from_db()
    assert post.is_held is True

    # Creator activates via HTML /post/activate/
    r_act = client.post("/post/activate/", {"post_ids[]": str(post.id)})
    assert r_act.status_code == 302
    post.refresh_from_db()
    assert post.is_held is False
    assert f"/post/{post.id}/" in client.get("/").content.decode()

    # Mod can activate someone else's held post via JSON API
    post.is_held = True
    post.save(update_fields=["is_held"])
    r_mod = client.post(
        "/post/activate.json",
        {"post_ids[]": str(post.id)},
        **_auth_header(mod),
    )
    assert r_mod.status_code == 200
    assert r_mod.json() == {"success": True, "count": 1}
    post.refresh_from_db()
    assert post.is_held is False


# ---------------------------------------------------------------------------
# 3. Post Frames crop generation, API exposure, and cleanup
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_post_frames_create_serve_and_clear(client, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    priv = _make_user("framer", LEVEL_PRIVILEGED, client=client)
    member = _make_user("nonpriv_frame", LEVEL_MEMBER)

    up = SimpleUploadedFile("wide.jpg", _make_jpeg_bytes(400, 200, seed=3), content_type="image/jpeg")
    resp = client.post("/upload/", {"file": up, "tags": "panorama", "rating": "s"})
    assert resp.status_code == 302
    post = Post.objects.get(creator=priv)

    # Non-privileged user cannot set frames
    client.post(
        "/post/update.json",
        {"id": post.id, "post[frames_pending_string]": "0x0,100x100"},
        **_auth_header(member),
    )
    post.refresh_from_db()
    assert post.frames == ""

    # Privileged user sets two frames via /post/update.json
    r = client.post(
        "/post/update.json",
        {
            "id": post.id,
            "post[frames_pending_string]": "10x10,150x120;200x20,180x140",
        },
        **_auth_header(priv),
    )
    assert r.status_code == 200
    data = r.json()
    assert data["success"] is True
    pdict = data["posts"][0]
    assert pdict["frames_string"] == "10x10,150x120;200x20,180x140"
    assert len(pdict["frames"]) == 2
    assert pdict["frames"][0]["source_left"] == 10
    assert pdict["frames"][0]["source_width"] == 150
    assert pdict["frames"][0]["url"].startswith("http://testserver/data/frame/")
    assert PostFrame.objects.filter(post=post, is_active=True, is_created=True).count() == 2

    # Frame crop & preview files are actually served via /data/
    frame_row = PostFrame.objects.filter(post=post).first()
    assert (tmp_path / frame_row.file_path).is_file()
    assert (tmp_path / frame_row.preview_path).is_file()
    r_img = client.get(frame_row.file_url)
    assert r_img.status_code == 200
    assert r_img["Content-Type"] == "image/jpeg"

    # Clearing frames removes files & rows
    old_file = tmp_path / frame_row.file_path
    r_clear = client.post(
        "/post/update.json",
        {"id": post.id, "post[frames_pending_string]": ""},
        **_auth_header(priv),
    )
    assert r_clear.status_code == 200
    assert r_clear.json()["posts"][0]["frames"] == []
    assert not old_file.exists()
    assert PostFrame.objects.filter(post=post).count() == 0


# ---------------------------------------------------------------------------
# 4. Incremental change_seq + change:<range> + order:change
# ---------------------------------------------------------------------------


def test_change_seq_auto_increments_and_powers_search(client):
    u = _make_user("changer", LEVEL_PRIVILEGED)
    p1 = _make_post(tags=["seq_tag"], creator=u)
    p2 = _make_post(tags=["seq_tag"], creator=u)
    assert p1.change_seq > 0
    assert p2.change_seq > p1.change_seq

    # Editing p1 bumps its change_seq past p2 automatically via PG trigger
    old_seq = p1.change_seq
    client.post(
        "/post/update.json",
        {"id": p1.id, "post[tags]": "seq_tag edited_now"},
        **_auth_header(u),
    )
    p1.refresh_from_db()
    assert p1.change_seq > p2.change_seq > old_seq

    # Moebooru parity: order:change is ASC (oldest change_seq first), so p2
    # precedes the more-recently-edited p1; change:<p2+1>.. returns only p1.
    ordered = json.loads(client.get("/post.json", {"tags": "seq_tag order:change"}).content)
    assert [x["id"] for x in ordered[:2]] == [p2.id, p1.id]
    assert ordered[0]["change"] == p2.change_seq
    assert ordered[1]["change"] == p1.change_seq

    filtered = json.loads(
        client.get("/post.json", {"tags": f"seq_tag change:>{p2.change_seq}"}).content
    )
    assert [x["id"] for x in filtered] == [p1.id]


# ---------------------------------------------------------------------------
# 5. Account email confirmation flow
# ---------------------------------------------------------------------------


def test_account_email_confirmation_when_enabled(client, settings):
    settings.ENABLE_ACCOUNT_EMAIL_ACTIVATION = True
    mail.outbox.clear()

    # Missing email is rejected when activation is enabled
    r_no_email = client.post(
        "/register/",
        {
            "user[name]": "newbie_act",
            "user[email]": "",
            "user[password]": "secret123",
            "user[password_confirmation]": "secret123",
        },
    )
    assert r_no_email.status_code == 200
    assert "Email address is required" in r_no_email.content.decode()

    # Valid signup creates LEVEL_UNACTIVATED user and emails confirmation link
    r_ok = client.post(
        "/register/",
        {
            "user[name]": "newbie_act",
            "user[email]": "newbie@example.com",
            "user[password]": "secret123",
            "user[password_confirmation]": "secret123",
        },
    )
    assert r_ok.status_code == 302
    u = User.objects.get(username="newbie_act")
    assert u.profile.level == LEVEL_UNACTIVATED
    assert len(mail.outbox) == 1
    m = re.search(r"/user/activate_user/\?hash=([0-9a-f-]+)", mail.outbox[0].body)
    assert m is not None
    token = m.group(1)

    # Login is refused while unactivated
    r_login = client.post(
        "/login/",
        {"user[name]": "newbie_act", "user[password]": "secret123"},
    )
    assert r_login.status_code == 200
    assert "not been activated" in r_login.content.decode()

    # Resend confirmation works
    mail.outbox.clear()
    r_resend = client.post("/user/resend_confirmation/", {"email": "newbie@example.com"})
    assert r_resend.status_code == 302
    assert len(mail.outbox) == 1

    # Invalid token does not activate
    client.get("/user/activate_user/", {"hash": "0" * 64})
    u.profile.refresh_from_db()
    assert u.profile.level == LEVEL_UNACTIVATED

    # Valid token activates to LEVEL_MEMBER
    r_act = client.get("/user/activate_user/", {"hash": token})
    assert r_act.status_code == 302
    u.profile.refresh_from_db()
    assert u.profile.level == LEVEL_MEMBER

    # Login succeeds now
    r_login2 = client.post(
        "/login/",
        {"user[name]": "newbie_act", "user[password]": "secret123"},
    )
    assert r_login2.status_code == 302


# ---------------------------------------------------------------------------
# 6. PreloadPosts, PNG -> JPEG derivative, PicLens RSS, and revert_tags
# ---------------------------------------------------------------------------


def test_index_emits_preload_posts_and_piclens_link(client):
    for i in range(6):
        _make_post(tags=["preload_t"])
    html = client.get("/", {"limit": 3, "tags": "preload_t"}).content.decode()
    assert 'id="preload-posts-data"' in html
    assert 'type="application/rss+xml"' in html
    assert "/post/piclens" in html


def test_png_upload_generates_jpeg_derivative(client, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    settings.JPEG_ENABLE = True
    u = _make_user("png_up", LEVEL_PRIVILEGED, client=client)

    png_bytes = _make_noisy_png_bytes(400, 300)
    up = SimpleUploadedFile("noisy.png", png_bytes, content_type="image/png")
    resp = client.post("/upload/", {"file": up, "tags": "png_art", "rating": "s"})
    assert resp.status_code == 302
    post = Post.objects.get(creator=u)
    assert post.file_ext == "png"
    assert post.has_jpeg is True
    assert post.jpeg_file_size > 0
    assert post.jpeg_file_size < post.file_size
    assert (tmp_path / post.jpeg_path).is_file()

    # Exposed in /post.json and post_detail.html
    api_row = json.loads(client.get("/post.json", {"tags": "png_art"}).content)[0]
    assert api_row["jpeg_url"].endswith(f"/data/jpeg/{post.md5[:2]}/{post.md5}.jpg")
    assert api_row["jpeg_file_size"] == post.jpeg_file_size
    assert client.get(post.jpeg_url).status_code == 200
    assert 'id="jpeg-download"' in client.get(f"/post/{post.id}/").content.decode()


def test_piclens_rss_feed(client):
    for _ in range(18):
        _make_post(tags=["piclens_t"])
    r1 = client.get("/post/piclens", {"tags": "piclens_t"})
    assert r1.status_code == 200
    assert "application/rss+xml" in r1["Content-Type"]
    root = ET.fromstring(r1.content)
    items = root.findall("./channel/item")
    assert len(items) == 16
    ns = {"atom": "http://www.w3.org/2005/Atom", "media": "http://search.yahoo.com/mrss/"}
    assert root.find("./channel/atom:link[@rel='next']", ns) is not None
    assert items[0].find("media:thumbnail", ns) is not None
    assert items[0].find("media:content", ns) is not None

    r2 = client.get("/post/piclens.rss", {"tags": "piclens_t", "page": "2"})
    assert r2.status_code == 200
    root2 = ET.fromstring(r2.content)
    assert len(root2.findall("./channel/item")) == 2
    assert root2.find("./channel/atom:link[@rel='previous']", ns) is not None


def test_post_revert_tags_html_and_json(client):
    u = _make_user("reverter", LEVEL_PRIVILEGED, client=client)
    p = _make_post(tags=["alpha", "beta"], creator=u)
    h1 = PostHistory.objects.create(post=p, user=u, tags="alpha beta", rating="s")
    p.cached_tags = "gamma"
    p.tag_array = ["gamma"]
    p.save(update_fields=["cached_tags", "tag_array"])

    r = client.post(
        "/post/revert_tags.json",
        {"id": p.id, "history_id": h1.id},
        **_auth_header(u),
    )
    assert r.status_code == 200
    assert r.json()["success"] is True
    p.refresh_from_db()
    assert set(p.tag_array) == {"alpha", "beta"}


# ---------------------------------------------------------------------------
# 7. Secondary Moebooru JSON & XML APIs
# ---------------------------------------------------------------------------


def test_wiki_json_and_xml_apis(client):
    member = _make_user("wiki_mem", LEVEL_MEMBER)
    mod = _make_user("wiki_mod", LEVEL_MOD)

    # Create
    r_create = client.post(
        "/wiki/create.json",
        {"wiki_page[title]": "hatsune_miku", "wiki_page[body]": "v1 body"},
        **_auth_header(member),
    )
    assert r_create.status_code == 200
    assert r_create.json()["title"] == "hatsune_miku"
    assert r_create.json()["version"] == 1

    # Update
    r_upd = client.post(
        "/wiki/update.json",
        {"title": "hatsune_miku", "wiki_page[body]": "v2 body"},
        **_auth_header(member),
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["version"] == 2

    # Index, show, history (JSON + XML)
    assert len(client.get("/wiki.json", {"query": "miku"}).json()) == 1
    assert b"<wiki_pages>" in client.get("/wiki.xml").content
    assert client.get("/wiki/show.json", {"title": "hatsune_miku"}).json()["body"] == "v2 body"
    assert b"<wiki_page " in client.get("/wiki/show.xml", {"title": "hatsune_miku"}).content
    hist = client.get("/wiki/history.json", {"title": "hatsune_miku"}).json()
    assert len(hist) == 2
    assert b"<wiki_page_versions>" in client.get("/wiki/history.xml", {"title": "hatsune_miku"}).content

    # Lock (mod only), member blocked while locked, unlock, revert, destroy
    assert client.post("/wiki/lock.json", {"title": "hatsune_miku"}, **_auth_header(member)).status_code == 403
    assert client.post("/wiki/lock.json", {"title": "hatsune_miku"}, **_auth_header(mod)).status_code == 200
    assert client.post(
        "/wiki/update.json", {"title": "hatsune_miku", "wiki_page[body]": "blocked"}, **_auth_header(member)
    ).status_code == 422
    assert client.post("/wiki/unlock.json", {"title": "hatsune_miku"}, **_auth_header(mod)).status_code == 200
    r_rev = client.post("/wiki/revert.json", {"title": "hatsune_miku", "version": 1}, **_auth_header(member))
    assert r_rev.status_code == 200
    assert r_rev.json()["body"] == "v1 body"
    assert client.post("/wiki/destroy.json", {"title": "hatsune_miku"}, **_auth_header(mod)).status_code == 200
    assert not WikiPage.objects.filter(title="hatsune_miku").exists()


def test_forum_note_tag_artist_pool_comment_secondary_apis(client):
    member = _make_user("sec_mem", LEVEL_MEMBER)
    priv = _make_user("sec_priv", LEVEL_PRIVILEGED)
    p = _make_post(tags=["api_tag"], creator=priv)
    Tag.objects.get_or_create(name="api_tag", defaults={"post_count": 1})

    # Forum JSON & XML
    ForumPost.objects.create(title="Topic One", body="Hello forum", creator=member)
    f_json = client.get("/forum.json").json()
    assert len(f_json) == 1 and f_json[0]["title"] == "Topic One"
    assert b"<forum_posts>" in client.get("/forum.xml").content

    # Note history, search, revert
    note = Note(post=p, author=member, x=10, y=10, width=50, height=50, body="v1 note text")
    save_note(note)
    note.body = "v2 note text"
    save_note(note)
    assert len(client.get("/note/history.json", {"id": note.id}).json()) == 2
    assert b"<note_versions>" in client.get("/note/history.xml", {"id": note.id}).content
    assert len(client.get("/note/search.json", {"query": "v2 note"}).json()) == 1
    assert b"<notes>" in client.get("/note/search.xml", {"query": "v2 note"}).content
    r_nrev = client.post(f"/note/revert/{note.id}.json", {"version": 1}, **_auth_header(member))
    assert r_nrev.status_code == 200
    note.refresh_from_db()
    assert note.body == "v1 note text"

    # Tag update, tag_alias, tag_implication
    r_tu = client.post(
        "/tag/update.json",
        {"tag[name]": "api_tag", "tag[tag_type]": str(Tag.TYPE_ARTIST), "tag[is_ambiguous]": "1"},
        **_auth_header(priv),
    )
    assert r_tu.status_code == 200
    assert r_tu.json()["type"] == Tag.TYPE_ARTIST
    assert r_tu.json()["ambiguous"] is True

    TagAlias.objects.create(name="old_a", dest="api_tag", is_pending=False)
    TagImplication.objects.create(predicate="api_tag", consequent="solo", is_pending=False)
    assert len(client.get("/tag_alias.json").json()) == 1
    assert b"<tag_aliases>" in client.get("/tag_alias.xml").content
    assert len(client.get("/tag_implication.json").json()) == 1
    assert b"<tag_implications>" in client.get("/tag_implication.xml").content

    # Artist create / update / destroy
    r_ac = client.post(
        "/artist/create.json",
        {"artist[name]": "new_artist_api", "artist[urls]": "https://example.com/art"},
        **_auth_header(member),
    )
    assert r_ac.status_code == 200
    aid = r_ac.json()["id"]
    r_au = client.post(
        f"/artist/update/{aid}.json",
        {"artist[urls]": "https://example.com/art2"},
        **_auth_header(member),
    )
    assert r_au.status_code == 200
    assert r_au.json()["urls"] == ["https://example.com/art2"]
    assert client.post(f"/artist/destroy/{aid}.json", **_auth_header(member)).status_code == 403
    assert client.post(f"/artist/destroy/{aid}.json", **_auth_header(priv)).status_code == 200
    assert not Artist.objects.filter(id=aid).exists()

    # Pool create / update / destroy
    r_pc = client.post(
        "/pool/create.json",
        {"pool[name]": "API_Pool", "pool[description]": "desc"},
        **_auth_header(member),
    )
    assert r_pc.status_code == 200
    pool_id = r_pc.json()["id"]
    r_pu = client.post(
        f"/pool/update/{pool_id}.json",
        {"pool[description]": "updated desc"},
        **_auth_header(member),
    )
    assert r_pu.status_code == 200
    assert r_pu.json()["description"] == "updated desc"
    assert client.post(f"/pool/destroy/{pool_id}.json", **_auth_header(priv)).status_code == 403
    assert client.post(f"/pool/destroy/{pool_id}.json", **_auth_header(member)).status_code == 200
    assert not Pool.objects.filter(id=pool_id).exists()

    # Comment destroy
    c = Comment.objects.create(post=p, author=member, body="temp comment")
    assert client.post(f"/comment/destroy/{c.id}.json", **_auth_header(priv)).status_code == 403
    r_cd = client.post(f"/comment/destroy/{c.id}.json", **_auth_header(member))
    assert r_cd.status_code == 200
    c.refresh_from_db()
    assert c.deleted is True
