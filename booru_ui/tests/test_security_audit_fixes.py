"""Regression tests verifying all security and functional fixes from the audit."""
from __future__ import annotations

import ipaddress
import os
import re
import tempfile

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core import jobs, ratelimit, services
from booru_core.artists import ArtistError, create_artist, update_artist
from booru_core.dtext import dtext_parse
from booru_core.inlines import format_inlines
from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_CONTRIBUTOR,
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    Artist,
    Ban,
    Dmail,
    ForumPost,
    Inline,
    InlineImage,
    IpBan,
    JobTask,
    Pool,
    Post,
    TagSubscription,
    UserProfile,
    WikiPage,
)
from booru_core.search import SearchQuery
from booru_media import download, httpfetch, ingest, search_cache
from booru_media.processor import UnsupportedImageError

User = get_user_model()
pytestmark = pytest.mark.django_db


def _make_user(username: str, level: int = LEVEL_MEMBER, email: str = "") -> User:
    user = User.objects.create_user(username=username, password="OldPassword123!", email=email)
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _make_post(creator=None, **kw) -> Post:
    import hashlib

    seed = f"{Post.objects.count()}-{kw}".encode()
    defaults = {
        "md5": hashlib.md5(seed).hexdigest(),
        "file_ext": "jpg",
        "file_size": 100,
        "width": 800,
        "height": 600,
        "rating": "s",
        "status": Post.STATUS_ACTIVE,
        "creator": creator,
        "tag_array": ["tag_a"],
    }
    defaults.update(kw)
    return Post.objects.create(**defaults)


# ---------------------------------------------------------------------------
# S-1: DText & Inlines HTML attribute breakout, 4300-digit int, LIFO blocks
# ---------------------------------------------------------------------------

def test_dtext_angle_url_cannot_break_out_via_inline_tags():
    cases = [
        "<<http://a.example/ http://b.example/x|click>>",
        "<<http://a.example/[[wiki]]|click>>",
        "<<http://a.example/[b]bold[/b]|click>>",
        "<<http://a.example/post #1|click>>",
    ]
    href_re = re.compile(r'<a href="([^"]*)"')
    for src in cases:
        out = dtext_parse(src)
        for href in href_re.findall(out):
            assert not re.search(r'[\s<>"\']', href), (src, out, href)


def test_dtext_long_numeric_id_does_not_500():
    big = "9" * 5000
    out = dtext_parse(f"post #{big} comment #{big} forum #{big} pool #{big}")
    assert big in out


def test_dtext_unclosed_blocks_close_in_lifo_order():
    out = dtext_parse("[spoiler]\n[quote]\nhello")
    assert out.endswith("</div></blockquote></div>")


def test_inlines_not_substituted_inside_href_or_anchor(tmp_path):
    user = _make_user("inl_u")
    inline = Inline.objects.create(user=user)
    InlineImage.objects.create(
        inline=inline, sequence=1, md5="a" * 32, file_ext="jpg", width=10, height=10
    )
    html = dtext_parse(f"<<https://example.com/inline#{inline.id}|see inline#{inline.id}>>")
    rendered = format_inlines(html, 1)
    assert f'href="https://example.com/inline#{inline.id}"' in rendered
    assert '<div class="inline-image"' not in rendered


def test_preview_endpoints_set_sandbox_csp():
    client = Client()
    resp = client.get("/wiki/preview/?body=[b]hi[/b]")
    assert resp.status_code == 200
    assert "sandbox" in resp["Content-Security-Policy"]

    _make_user("dmprev")
    client.login(username="dmprev", password="OldPassword123!")
    resp2 = client.get("/dmail/preview/?body=[b]hi[/b]")
    assert resp2.status_code == 200
    assert "sandbox" in resp2["Content-Security-Policy"]


# ---------------------------------------------------------------------------
# S-2: Artist URL scheme validation + safe rendering
# ---------------------------------------------------------------------------

def test_artist_urls_reject_non_http_schemes_and_template_guards_legacy():
    u = _make_user("art_u")
    with pytest.raises(ArtistError, match="http://"):
        create_artist(u, "bad_art", "javascript:alert(1)", "", "", "")

    a = create_artist(u, "good_art", "https://good.example/1", "", "", "")
    with pytest.raises(ArtistError, match="http://"):
        update_artist(a, u, "good_art", "data:text/html,hi", "", "", "")

    # Even if a legacy row already contains a non-HTTP URL, wiki_show does not link it.
    Artist.objects.filter(id=a.id).update(urls="javascript:alert(1)\nhttps://good.example/1")
    client = Client()
    html = client.get("/wiki/show/?title=good_art").content.decode()
    assert 'href="javascript:' not in html
    assert '<a href="https://good.example/1">https://good.example/1</a>' in html


# ---------------------------------------------------------------------------
# S-3 & B-6: data-confirm replaces broken/unsafe inline onsubmit handlers
# ---------------------------------------------------------------------------

def test_tag_subscription_and_avatar_use_data_confirm():
    client = Client()
    u = _make_user("conf_u")
    p = _make_post(creator=u)
    UserProfile.objects.filter(user=u).update(avatar_post=p)
    TagSubscription.objects.create(user=u, name="bob's favs", tag_query="tag_a")
    client.login(username="conf_u", password="OldPassword123!")

    sub_html = client.get("/tag_subscription/").content.decode()
    assert "onsubmit=" not in sub_html
    assert "data-confirm=" in sub_html

    prof_html = client.get(f"/user/{u.username}/").content.decode()
    assert "Remove this user's avatar?')" not in prof_html
    assert 'data-confirm="Remove this user\'s avatar?"' in prof_html


# ---------------------------------------------------------------------------
# S-4: Wiki rename authorization & revert lock privilege escalation
# ---------------------------------------------------------------------------

def test_wiki_edit_blocks_member_rename():
    client = Client()
    m = _make_user("wmember", LEVEL_MEMBER)
    page = WikiPage(title="orig_page", body="v1", user=m)
    services.save_wiki_page(page)

    client.login(username="wmember", password="OldPassword123!")
    resp = client.post(
        "/wiki/edit/?title=orig_page",
        {"wiki_page[title]": "renamed_page", "wiki_page[body]": "v2"},
    )
    assert resp.status_code == 403
    page.refresh_from_db()
    assert page.title == "orig_page"


def test_wiki_revert_does_not_relock_unlocked_page():
    m = _make_user("wrev", LEVEL_MEMBER)
    page = WikiPage(title="lock_hist", body="v1", user=m)
    services.save_wiki_page(page)
    page.is_locked = True
    services.save_wiki_page(page, allow_locked=True)  # v2 (is_locked=True)
    page.is_locked = False
    services.save_wiki_page(page, allow_locked=True)  # v3 (is_locked=False)
    page.body = "v4"
    services.save_wiki_page(page)

    services.revert_wiki_page(page, 2)
    page.refresh_from_db()
    assert page.is_locked is False


# ---------------------------------------------------------------------------
# S-5: Cross-user inline media file deletion prevented
# ---------------------------------------------------------------------------

def test_inline_quota_failure_preserves_other_users_shared_md5_files(tmp_path, settings, monkeypatch):
    import pyvips

    settings.MEDIA_ROOT = str(tmp_path)
    u1 = _make_user("inl_owner")
    u2 = _make_user("inl_other")
    g1 = Inline.objects.create(user=u1)
    g2 = Inline.objects.create(user=u2)

    img_bytes = pyvips.Image.black(32, 32, bands=3).write_to_buffer(".jpg")
    from django.core.files.uploadedfile import SimpleUploadedFile

    im1 = services.add_inline_image(g1, u1, file=SimpleUploadedFile("a.jpg", img_bytes))
    orig_path = tmp_path / im1.preview_path
    assert orig_path.is_file()

    # Force u2's group quota to fail (0 images allowed)
    monkeypatch.setattr(services, "_inline_max_group_images", lambda: 0)
    with pytest.raises(services.InlineImageError, match="full"):
        services.add_inline_image(g2, u2, file=SimpleUploadedFile("b.jpg", img_bytes))

    # u1's media file MUST still exist on disk
    assert orig_path.is_file()


# ---------------------------------------------------------------------------
# S-6: Dmail private thread isolation
# ---------------------------------------------------------------------------

def test_dmail_thread_does_not_leak_other_party_messages():
    client = Client()
    alice = _make_user("dm_alice")
    bob = _make_user("dm_bob")
    carol = _make_user("dm_carol")

    root = Dmail.objects.create(to=bob, sender=alice, title="t", body="root A->B")
    # Secret message between Bob and Carol sharing the same parent_id
    secret = Dmail.objects.create(
        to=carol, sender=bob, title="t", body="SECRET_BOB_CAROL", parent=root
    )
    # Alice sends another message to Bob in the same thread
    reply = Dmail.objects.create(to=bob, sender=alice, title="t", body="followup", parent=root)

    client.login(username="dm_alice", password="OldPassword123!")
    html = client.get(f"/dmail/{reply.id}/").content.decode()
    assert "SECRET_BOB_CAROL" not in html
    assert "root A-&gt;B" in html or "root A->B" in html

    # Compose also refuses attaching a parent_id that does not include the recipient
    client.post("/dmail/compose/", {
        "dmail[to_name]": "dm_carol",
        "dmail[title]": "hijack",
        "dmail[body]": "hi",
        "dmail[parent_id]": str(root.id),
    })
    sent = Dmail.objects.get(sender=alice, to=carol)
    assert sent.parent_id is None
    assert secret.id is not None


# ---------------------------------------------------------------------------
# S-7: search_cache magic-byte allowlist & ingest on-disk size cap
# ---------------------------------------------------------------------------

def test_search_cache_rejects_svg(tmp_path):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>'
    with pytest.raises(UnsupportedImageError):
        search_cache.save_search_image(svg, tmp_path)


def test_ingest_materialize_caps_existing_temp_file(monkeypatch):
    monkeypatch.setattr(download, "MAX_IMAGE_SIZE", 1024)
    with tempfile.NamedTemporaryFile(delete=False) as tf:
        tf.write(b"\x00" * 2048)
        tf.flush()
        path = tf.name

    class _FakeUploaded:
        def __init__(self, f):
            self.file = f
            self.size = 2048

    try:
        with open(path, "rb") as fh:
            with pytest.raises(UnsupportedImageError, match="too large"):
                ingest._materialize(_FakeUploaded(fh))
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# S-10, S-12, S-13, S-14, S-15, S-16, S-17, S-18, S-21, S-22, S-25, S-26
# ---------------------------------------------------------------------------

def test_open_redirect_backslash_blocked_and_batch_update_requires_post():
    client = Client()
    _make_user("redir_u")
    resp = client.post("/login/", {
        "user[name]": "redir_u",
        "user[password]": "OldPassword123!",
        "url": "/\\evil.example",
    })
    assert resp.status_code == 302
    assert resp["Location"] == "/account/"

    # GET /post/update_batch/ must return 405, not 302 open redirect
    assert client.get("/post/update_batch/?url=/\\evil.example").status_code == 405

    tos = client.get("/static/terms_of_service/?url=/\\evil.example").content.decode()
    assert "evil.example" not in tos


def test_banned_mod_loses_privileged_visibility_and_cookies():
    client = Client()
    mod = _make_user("banmod", LEVEL_MOD)
    other = _make_user("other_u")
    TagSubscription.objects.create(
        user=other, name="priv", tag_query="tag_a", is_visible_on_profile=False
    )
    client.login(username="banmod", password="OldPassword123!")
    Ban.objects.create(user=mod, reason="abuse", banned_by=None)

    # API hides other users' private subscriptions from banned mods
    resp = client.get("/tag_subscription/index.json")
    assert resp.status_code == 200
    assert all(s["name"] != "priv" for s in resp.json())

    # UserCookieMiddleware does not set mod_pending for banned mods
    resp_html = client.get("/")
    assert "mod_pending" not in resp_html.cookies


def test_post_browse_cache_control_for_authenticated_user():
    client = Client()
    _make_user("br_u")
    client.login(username="br_u", password="OldPassword123!")
    resp = client.get("/post/browse/")
    assert resp.status_code == 200
    assert "private" in resp["Cache-Control"]
    assert "no-store" in resp["Cache-Control"]
    assert "Cookie" in resp["Vary"]


def test_forum_reply_to_reply_rejected():
    u = _make_user("for_u")
    topic = services.create_forum_post(creator=u, title="Topic", body="Body")
    reply = services.create_forum_post(creator=u, body="Reply 1", parent_id=topic.id)
    with pytest.raises(services.ForumError, match="Topic not found"):
        services.create_forum_post(creator=u, body="Nested", parent_id=reply.id)


def test_forum_mark_all_read_requires_post():
    client = Client()
    _make_user("fm_u")
    client.login(username="fm_u", password="OldPassword123!")
    assert client.get("/forum/mark_all_read/").status_code == 405


def test_httpfetch_blocks_multicast():
    assert httpfetch._is_allowed(ipaddress.ip_address("224.0.0.1")) is False
    assert httpfetch._is_allowed(ipaddress.ip_address("ff02::1")) is False


def test_ip_ban_matches_ipv4_mapped_ipv6():
    IpBan.objects.create(ip_addr="203.0.113.0/24", reason="test")
    client = Client()
    resp = client.get("/", REMOTE_ADDR="::ffff:203.0.113.42")
    assert resp.status_code == 302
    assert resp["Location"] == "/banned/"


def test_change_email_rejects_malformed_and_logout_clears_cookies():
    client = Client()
    _make_user("em_u", email="ok@example.com")
    client.login(username="em_u", password="OldPassword123!")

    resp = client.post("/user/email/", {
        "user[current_password]": "OldPassword123!",
        "user[email]": "bad@invalid\r\nBcc:x@y.com",
    })
    assert resp.status_code == 200
    assert "Email address is invalid" in resp.content.decode()

    out = client.post("/logout/")
    assert out.status_code == 302
    for name in ("user_id", "has_mail", "mod_pending"):
        assert out.cookies[name]["max-age"] == 0


def test_ratelimit_long_username_does_not_500():
    long_name = "a" * 500
    count = ratelimit.record("login", "198.51.100.1", long_name)
    assert count == 1
    assert ratelimit.is_limited("login", "198.51.100.1", long_name) is False


def test_range_header_negative_suffix_returns_416(tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.X_ACCEL_PREFIX = ""
    f = tmp_path / "image" / "ab" / ("a" * 32 + ".jpg")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"0123456789")
    client = Client()
    resp = client.get(f"/data/image/ab/{'a' * 32}.jpg", HTTP_RANGE="bytes=--5")
    assert resp.status_code == 416


# ---------------------------------------------------------------------------
# B-5, B-7, & Backend Logic Fixes
# ---------------------------------------------------------------------------

def test_change_password_keeps_user_logged_in():
    client = Client()
    _make_user("pw_u")
    client.login(username="pw_u", password="OldPassword123!")
    resp = client.post("/user/password/", {
        "user[current_password]": "OldPassword123!",
        "user[password]": "NewPassword456!",
        "user[password_confirmation]": "NewPassword456!",
    })
    assert resp.status_code == 302
    follow = client.get(resp["Location"])
    assert follow.status_code == 200  # NOT redirected to /login/!


def test_malformed_query_params_do_not_500():
    client = Client()
    assert client.get("/?limit=abc").status_code == 200
    assert client.get("/comment/search/?query=%3C").status_code == 200
    assert client.get("/pool/?query=%3C").status_code == 200
    assert client.get("/user/?level=--1&id=99999999999999999999").status_code == 200
    assert client.get("/post/popular_by_day/?year=9999&month=12&day=31").status_code == 400
    assert client.get("/wiki/show/?title=nonexistent&version=--1").status_code == 200
    assert client.get("/history/?search=post:99999999999999999999").status_code == 200


def test_multi_sub_with_random_and_portrait_ordering_does_not_500():
    u = _make_user("subord")
    TagSubscription.objects.create(user=u, name="s1", tag_query="tag_a")
    TagSubscription.objects.create(user=u, name="s2", tag_query="tag_b")
    _make_post(creator=u, tag_array=["tag_a"])
    _make_post(creator=u, tag_array=["tag_b"])

    for order in ("order:random", "order:portrait", "order:landscape"):
        rows = list(SearchQuery.parse(f"sub:subord {order}").apply(Post.objects.all()))
        assert len(rows) == 2


def test_single_sub_preserves_pool_filter():
    u = _make_user("subpool")
    p1 = _make_post(creator=u, tag_array=["tag_a"])
    p2 = _make_post(creator=u, tag_array=["tag_a"])
    pool = Pool.objects.create(name="p_one", creator=u)
    services.add_pool_post(pool, p1.id, user=u)
    TagSubscription.objects.create(user=u, name="inpool", tag_query=f"pool:{pool.id}")

    got = [p.id for p in SearchQuery.parse("sub:subpool:inpool").apply(Post.objects.all())]
    assert got == [p1.id]
    assert p2.id not in got


def test_post_delete_and_undelete_update_parent_has_children_and_no_self_parent():
    client = Client()
    mod = _make_user("pmod", LEVEL_MOD)
    parent = _make_post(creator=mod)
    child = _make_post(creator=mod)
    services.set_post_parent(child, parent.id)
    child.save(update_fields=["parent"])
    parent.refresh_from_db()
    assert parent.has_children is True

    client.login(username="pmod", password="OldPassword123!")
    client.post(f"/post/{child.id}/delete/", {"reason": "dup"})
    parent.refresh_from_db()
    assert parent.has_children is False

    client.post(f"/post/{child.id}/undelete/")
    parent.refresh_from_db()
    assert parent.has_children is True

    # Self-parenting must be ignored
    client.post(f"/post/{parent.id}/update/", {
        "post[tags]": "tag_a",
        "post[parent_id]": str(parent.id),
    })
    parent.refresh_from_db()
    assert parent.parent_id is None


def test_avatar_crop_rejects_nan_and_forum_edit_rejects_blank():
    client = Client()
    u = _make_user("misc_u")
    p = _make_post(creator=u)
    topic = services.create_forum_post(creator=u, title="Real", body="Content")
    client.login(username="misc_u", password="OldPassword123!")

    resp = client.post(f"/user/set_avatar/{p.id}/", {
        "left": "nan", "right": "1", "top": "0", "bottom": "1",
    })
    assert resp.status_code == 400

    resp2 = client.post(f"/forum/{topic.id}/edit/", {
        "forum_post[title]": "   ", "forum_post[body]": "   ",
    })
    assert resp2.status_code == 200
    topic.refresh_from_db()
    assert topic.title == "Real"
    assert topic.body == "Content"


def test_recurring_job_not_stranded_when_not_due():
    from django.utils import timezone

    task = JobTask.objects.create(
        task_type="periodic_maintenance",
        status=JobTask.STATUS_PROCESSING,
        repeat_count=-1,
        data={"next_run": int(timezone.now().timestamp()) + 3600},
    )
    assert jobs.execute_task(task) is False
    task.refresh_from_db()
    assert task.status == JobTask.STATUS_PENDING
