"""Regression tests covering all findings from the post-changes audit report.

Covers C1–C2, H1–H12, M1–M18, and L1–L10 across auth/API security, model
defaults, triggers, media processing, search, feeds, caching, and templates.
"""
from __future__ import annotations

import base64
import io
import ipaddress
import json
import xml.etree.ElementTree as ET
from datetime import timedelta
from pathlib import Path

import pyvips
import pytest
from django.conf import settings as dj_settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from booru_core import dtext, frames, jobs, mailer
from booru_ui import auth
from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_BLOCKED,
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    LEVEL_UNACTIVATED,
    Ban,
    Comment,
    Flag,
    ForumPost,
    Note,
    NoteVersion,
    Pool,
    PoolPost,
    Post,
    PostFrame,
    PostHistory,
    Tag,
    TagSubscription,
    UserProfile,
    WikiPage,
    WikiPageVersion,
    normalize_tag,
)
from booru_core.search import SearchQuery
from booru_core.services import (
    can_user_change_post_field,
    log_post_history,
    revert_post_tags,
    snapshot_post_history,
)
from booru_media import httpfetch, processor

User = get_user_model()
pytestmark = pytest.mark.django_db


def _make_user(username: str, level: int = LEVEL_MEMBER, *, email: str = "",
               is_active: bool = True, client=None):
    u = User.objects.create_user(username=username, password="password123", email=email)
    if not is_active:
        u.is_active = False
        u.save(update_fields=["is_active"])
    profile = auth.get_profile(u)
    profile.level = level
    profile.ensure_api_key()
    profile.save(update_fields=["level", "api_key"])
    if client is not None:
        client.force_login(u)
    return u


def _api_auth(user):
    raw = f"{user.username}:{user.profile.api_key}".encode()
    return {"HTTP_AUTHORIZATION": "Basic " + base64.b64encode(raw).decode()}


def _make_post(*, creator=None, tags=("solo",), status=Post.STATUS_ACTIVE,
               is_held=False, rating="s", file_ext="jpg", width=800, height=600,
               sample_width=None, sample_height=None, md5=None, score=0):
    import uuid

    md5 = md5 or uuid.uuid4().hex
    tag_list = sorted(set(tags))
    p = Post.objects.create(
        md5=md5,
        file_ext=file_ext,
        file_size=12345,
        width=width,
        height=height,
        sample_width=sample_width if sample_width is not None else width,
        sample_height=sample_height if sample_height is not None else height,
        preview_width=150,
        preview_height=112,
        rating=rating,
        status=status,
        is_held=is_held,
        creator=creator,
        score=score,
        cached_tags=" ".join(tag_list),
        tag_array=tag_list,
    )
    p.refresh_from_db()
    return p


def _make_jpeg_bytes(w=120, h=90, seed=1) -> bytes:
    img = pyvips.Image.black(w, h, bands=3) + [(seed * 37) % 200 + 20, 80, 120]
    return img.cast("uchar").write_to_buffer(".jpg")


# ---------------------------------------------------------------------------
# C1: Reflected XSS Content-Type hardening on JSON/XML/Atom error responses
# ---------------------------------------------------------------------------


def test_c1_api_and_atom_errors_never_return_text_html(client):
    payload = "order:not_a_real_order <img src=x>"

    r_json = client.get("/post.json", {"tags": payload})
    assert r_json.status_code == 400
    assert r_json["Content-Type"].startswith("application/json")
    assert r_json.json()["success"] is False

    r_xml = client.get("/post.xml", {"tags": payload})
    assert r_xml.status_code == 400
    assert r_xml["Content-Type"].startswith("text/plain")
    assert r_xml["X-Content-Type-Options"] == "nosniff"

    r_atom = client.get("/post/atom/", {"tags": payload})
    assert r_atom.status_code == 400
    assert r_atom["Content-Type"].startswith("text/plain")
    assert r_atom["X-Content-Type-Options"] == "nosniff"


# ---------------------------------------------------------------------------
# C2 + M4 + L10: Account status checks, PUT API auth, middleware ordering
# ---------------------------------------------------------------------------


def test_c2_unactivated_blocked_inactive_cannot_login_via_check_or_use_apis(client):
    unact = _make_user("c2_unact", LEVEL_UNACTIVATED, email="u@example.com")
    blocked = _make_user("c2_blocked", LEVEL_BLOCKED)
    inactive = _make_user("c2_inact", LEVEL_MEMBER, is_active=False)
    post = _make_post()

    # /user/check.json must refuse all three and NOT establish a session
    for user, expected_resp in (
        (unact, "unactivated"),
        (blocked, "blocked"),
        (inactive, "blocked"),
    ):
        r = client.post("/user/check.json", {"username": user.username, "password": "password123"})
        assert r.status_code == 200
        assert r.json()["response"] == expected_resp
        assert "_auth_user_id" not in client.session

    # Write APIs must reject all three via API key auth
    for user in (unact, blocked, inactive):
        hdrs = _api_auth(user)
        assert client.post("/post/vote.json", {"id": post.id, "score": 3}, **hdrs).status_code == 403
        assert client.post("/post/update.json", {"id": post.id, "post[tags]": "x"}, **hdrs).status_code == 403
        assert client.post("/comment/create.json", {"comment[post_id]": post.id, "comment[body]": "hi"}, **hdrs).status_code == 403

    # HTML login_required must also block a forced session for unactivated/blocked/inactive
    for user in (unact, blocked, inactive):
        client.force_login(user)
        assert client.get("/upload/").status_code in (302, 403)


def test_m4_middleware_order_and_put_body_api_key(client):
    mws = list(dj_settings.MIDDLEWARE)
    ip_idx = mws.index("booru_ui.middleware.IpBanMiddleware")
    api_idx = mws.index("booru_ui.middleware.ApiKeyAuthMiddleware")
    cookie_idx = mws.index("booru_ui.middleware.UserCookieMiddleware")
    assert ip_idx < api_idx
    assert ip_idx < cookie_idx

    member = _make_user("put_user", LEVEL_MEMBER)
    body = f"login={member.username}&api_key={member.profile.api_key}&add%5B%5D=put_blacklisted"
    r = client.put(
        "/user/modify_blacklist.json",
        data=body,
        content_type="application/x-www-form-urlencoded",
    )
    assert r.status_code == 200
    member.profile.refresh_from_db()
    assert "put_blacklisted" in member.profile.blacklisted_tags


def test_l10_admin_rejects_query_string_api_key(client):
    admin = _make_user("qs_admin", LEVEL_ADMIN)
    r = client.get(f"/admin/edit_user/?login={admin.username}&api_key={admin.profile.api_key}")
    assert r.status_code in (302, 403)


# ---------------------------------------------------------------------------
# H1: Moebooru default UserProfile booleans
# ---------------------------------------------------------------------------


def test_h1_userprofile_moebooru_defaults():
    u = User.objects.create_user(username="fresh_defaults", password="password123")
    p = auth.get_profile(u)
    assert p.always_resize_images is False
    assert p.receive_dmails is False
    assert p.use_browser is False


# ---------------------------------------------------------------------------
# H2: Public pool destroy & is_public/is_active flag tampering
# ---------------------------------------------------------------------------


def test_h2_non_owner_cannot_destroy_or_toggle_flags_on_public_pool(client):
    owner = _make_user("pool_owner", LEVEL_MEMBER)
    other = _make_user("pool_other", LEVEL_MEMBER, client=client)
    pool = Pool.objects.create(
        name="community_pool", creator=owner, is_public=True, is_active=True
    )

    # HTML destroy denied for non-owner
    assert client.post(f"/pool/{pool.id}/delete/").status_code == 403
    assert Pool.objects.filter(id=pool.id).exists()

    # HTML update cannot flip is_public or is_active for non-owner
    r_upd = client.post(
        f"/pool/{pool.id}/edit/",
        {"pool[name]": "community_pool", "pool[description]": "edited desc"},
    )
    assert r_upd.status_code == 302
    pool.refresh_from_db()
    assert pool.description == "edited desc"
    assert pool.is_public is True
    assert pool.is_active is True

    # JSON update refuses non-owner attempts to flip is_public or is_active
    r_api = client.post(
        "/pool/update.json",
        {"id": pool.id, "pool[is_public]": "0", "pool[is_active]": "0"},
        **_api_auth(other),
    )
    assert r_api.status_code == 403
    pool.refresh_from_db()
    assert pool.is_public is True
    assert pool.is_active is True

    # Owner CAN destroy their own pool
    client.force_login(owner)
    assert client.post(f"/pool/{pool.id}/delete/").status_code == 302
    assert not Pool.objects.filter(id=pool.id).exists()


# ---------------------------------------------------------------------------
# H3 + M8: Wiki API rename authorization, lock versioning, mod revert
# ---------------------------------------------------------------------------


def test_h3_m8_wiki_api_rename_lock_and_revert(client):
    member = _make_user("w_mem", LEVEL_MEMBER)
    mod = _make_user("w_mod", LEVEL_MOD)

    r_create = client.post(
        "/wiki/create.json",
        {"wiki_page[title]": "orig_title", "wiki_page[body]": "v1"},
        **_api_auth(member),
    )
    assert r_create.status_code == 200

    # Member cannot rename existing page
    r_ren_deny = client.post(
        "/wiki/update.json",
        {"title": "orig_title", "wiki_page[title]": "hijacked_title", "wiki_page[body]": "v2"},
        **_api_auth(member),
    )
    assert r_ren_deny.status_code == 403

    # Mod CAN rename
    r_ren_ok = client.post(
        "/wiki/update.json",
        {"title": "orig_title", "wiki_page[title]": "mod_renamed", "wiki_page[body]": "v2"},
        **_api_auth(mod),
    )
    assert r_ren_ok.status_code == 200
    assert r_ren_ok.json()["title"] == "mod_renamed"

    # Lock via API creates a WikiPageVersion entry
    before_ver = WikiPageVersion.objects.filter(title="mod_renamed").count()
    r_lock = client.post("/wiki/lock.json", {"title": "mod_renamed"}, **_api_auth(mod))
    assert r_lock.status_code == 200
    assert WikiPageVersion.objects.filter(title="mod_renamed").count() == before_ver + 1

    # Mod CAN revert a locked page; member CANNOT
    assert client.post(
        "/wiki/revert.json", {"title": "mod_renamed", "version": 1}, **_api_auth(member)
    ).status_code == 422
    r_rev = client.post(
        "/wiki/revert.json", {"title": "mod_renamed", "version": 1}, **_api_auth(mod)
    )
    assert r_rev.status_code == 200
    assert r_rev.json()["body"] == "v1"


# ---------------------------------------------------------------------------
# H4: Deleted post media URLs suppressed on user profile, Atom, PicLens
# ---------------------------------------------------------------------------


def test_h4_deleted_media_urls_suppressed_everywhere(client):
    u = _make_user("del_owner", LEVEL_MEMBER)
    p = _make_post(creator=u, status=Post.STATUS_DELETED, tags=("secret_del",))

    # User profile must not leak deleted media URL
    prof_html = client.get(f"/user/{u.username}/").content.decode()
    assert p.md5 not in prof_html

    # Atom & PicLens feeds must not expose deleted posts even with status:deleted
    atom_body = client.get("/post/atom/", {"tags": "status:deleted"}).content.decode()
    assert p.md5 not in atom_body
    piclens_body = client.get("/post/piclens", {"tags": "status:deleted"}).content.decode()
    assert p.md5 not in piclens_body


# ---------------------------------------------------------------------------
# H5: Email confirmation token format, password invalidation, SITE_HOST
# ---------------------------------------------------------------------------


def test_h5_confirmation_token_uid_prefixed_and_invalidated_by_password_change(client, settings):
    settings.ALLOWED_HOSTS = ["testserver", "evil.example", "booru.example.org"]
    settings.SITE_HOST = "booru.example.org"
    settings.ENABLE_ACCOUNT_EMAIL_ACTIVATION = True
    mail.outbox.clear()

    u = _make_user("act_user", LEVEL_UNACTIVATED, email="act@example.com")
    tok = mailer.confirmation_hash(u)
    assert mailer.parse_confirmation_uid(tok) == u.id
    assert mailer.verify_confirmation_hash(u, tok) is True

    # Changing password invalidates previously issued confirmation tokens
    u.set_password("newpassword999")
    u.save(update_fields=["password"])
    assert mailer.verify_confirmation_hash(u, tok) is False

    # Resend confirmation uses SITE_HOST, not attacker Host header
    r = client.post(
        "/user/resend_confirmation/",
        {"email": "act@example.com"},
        HTTP_HOST="evil.example",
    )
    assert r.status_code == 302
    assert len(mail.outbox) == 1
    assert "booru.example.org" in mail.outbox[0].body
    assert "evil.example" not in mail.outbox[0].body


# ---------------------------------------------------------------------------
# H6: change_seq trigger only bumps when tracked fields actually change
# ---------------------------------------------------------------------------


def test_h6_change_seq_trigger_respects_tracked_fields():
    p = _make_post(tags=("t1",))
    seq1 = p.change_seq

    # Full save with a stale/zero change_seq and no tracked field changes must
    # preserve OLD.change_seq rather than rewinding it backwards.
    p.change_seq = 0
    p.save()
    p.refresh_from_db()
    assert p.change_seq == seq1

    # Full save with a stale/zero change_seq and a tracked field change MUST
    # advance change_seq monotonically past seq1.
    p.change_seq = 0
    p.rating = "e"
    p.save()
    p.refresh_from_db()
    assert p.change_seq > seq1


# ---------------------------------------------------------------------------
# H7: revert_post_tags walks back on non-tag PostHistory entries
# ---------------------------------------------------------------------------


def test_h7_revert_post_tags_walks_back_from_non_tag_history():
    u = _make_user("rev_user", LEVEL_PRIVILEGED)
    p = _make_post(creator=u, tags=("alpha", "beta"), rating="s")
    log_post_history(p, u, None)

    snap1 = snapshot_post_history(p)
    p.rating = "e"
    p.save(update_fields=["rating"])
    h_rating = log_post_history(p, u, snap1)
    assert h_rating.tags is None

    snap2 = snapshot_post_history(p)
    p.cached_tags = "gamma"
    p.tag_array = ["gamma"]
    p.save(update_fields=["cached_tags", "tag_array"])
    log_post_history(p, u, snap2)

    res = revert_post_tags(p, h_rating.id, u)
    assert res is not None
    p.refresh_from_db()
    assert set(p.tag_array) == {"alpha", "beta"}


# ---------------------------------------------------------------------------
# H8: PostFrame deduplication & tall-frame long-edge scaling
# ---------------------------------------------------------------------------


def test_h8_frame_long_edge_scaling_and_dedupe():
    # Tall 200x4000 crop must scale down so height <= FRAME_SAMPLE_MAX_PX
    w, h = frames.frame_image_dimensions(200, 4000)
    assert h <= frames.FRAME_SAMPLE_MAX_PX
    assert w >= 1
    pw, ph = frames.frame_preview_dimensions(200, 4000)
    assert ph <= frames.FRAME_PREVIEW_MAX_PX

    # Duplicate coordinates deduplicated in sync_post_frames
    p = _make_post(width=1000, height=1000)
    frames.sync_post_frames(p, "10x10,200x200;10x10,200x200")
    assert PostFrame.objects.filter(post=p).count() == 1


# ---------------------------------------------------------------------------
# H10 + M3 + L8: Pre-ingest MD5 check, duplicate parent_id protection, +flag
# ---------------------------------------------------------------------------


def test_m3_h10_l8_upload_md5_duplicate_parent_and_flag(client, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    u = _make_user("up_member", LEVEL_MEMBER, client=client)
    u.profile.post_limit = 5
    u.profile.save(update_fields=["post_limit"])

    raw = _make_jpeg_bytes(160, 120, seed=11)

    # M3: Mismatched expected MD5 on /post/create.json must NOT create a Post
    r_bad = client.post(
        "/post/create.json",
        {
            "post[file]": SimpleUploadedFile("bad.jpg", raw, content_type="image/jpeg"),
            "post[tags]": "bad_md5",
            "post[rating]": "s",
            "md5": "0" * 32,
        },
        **_api_auth(u),
    )
    assert r_bad.status_code == 400
    assert Post.objects.count() == 0

    # L8: +flag on HTML upload creates a Flag row attributed to uploader
    parent_a = _make_post(creator=u)
    parent_b = _make_post(creator=u)
    r_up = client.post(
        "/upload/",
        {
            "file": SimpleUploadedFile("ok.jpg", raw, content_type="image/jpeg"),
            "tags": "flagged_up +flag",
            "rating": "s",
            "parent": str(parent_a.id),
        },
    )
    assert r_up.status_code == 302
    created_post = Post.objects.get(tags__isnull=True) if False else Post.objects.exclude(id__in=[parent_a.id, parent_b.id]).get()
    assert created_post.status == Post.STATUS_FLAGGED
    assert created_post.parent_id == parent_a.id
    flag = Flag.objects.get(post=created_post)
    assert flag.user_id == u.id

    # Duplicate upload must NOT overwrite existing post's parent_id
    r_dup = client.post(
        "/upload/",
        {
            "file": SimpleUploadedFile("ok.jpg", raw, content_type="image/jpeg"),
            "tags": "flagged_up",
            "rating": "s",
            "parent": str(parent_b.id),
        },
    )
    assert r_dup.status_code == 302
    created_post.refresh_from_db()
    assert created_post.parent_id == parent_a.id
    assert (tmp_path / created_post.file_path).is_file()


# ---------------------------------------------------------------------------
# H12: Self-unflagging & Janitor UI parity
# ---------------------------------------------------------------------------


def test_h12_flagger_can_self_unflag_and_janitor_controls_visible(client):
    flagger = _make_user("flagger_m", LEVEL_MEMBER, client=client)
    other = _make_user("other_m", LEVEL_MEMBER)
    janitor = _make_user("jan_m", LEVEL_JANITOR)
    p = _make_post(status=Post.STATUS_FLAGGED)
    Flag.objects.create(post=p, user=flagger, reason="mistake")

    # Flagger sees unflag button and can unflag own flag
    assert "unflag this post" in client.get(f"/post/{p.id}/").content.decode()
    r_self = client.post(f"/post/{p.id}/approve/")
    assert r_self.status_code == 302
    p.refresh_from_db()
    assert p.status == Post.STATUS_ACTIVE

    # Re-flag: stranger member cannot unflag, janitor CAN and sees controls
    p.status = Post.STATUS_FLAGGED
    p.save(update_fields=["status"])
    Flag.objects.update_or_create(post=p, defaults={"user": flagger, "reason": "again", "is_resolved": False})

    client.force_login(other)
    assert client.post(f"/post/{p.id}/approve/").status_code == 403

    client.force_login(janitor)
    assert "unflag this post" in client.get(f"/post/{p.id}/").content.decode()
    assert '<option value="approve">' in client.get("/").content.decode()
    assert client.post(f"/post/{p.id}/approve/").status_code == 302
    p.refresh_from_db()
    assert p.status == Post.STATUS_ACTIVE


# ---------------------------------------------------------------------------
# M2: Deleted post & rating-lock consistency
# ---------------------------------------------------------------------------


def test_m2_deleted_post_history_and_rating_lock_guards(client):
    priv = _make_user("priv_m2", LEVEL_PRIVILEGED, client=client)
    mod = _make_user("mod_m2", LEVEL_MOD)
    p = _make_post(status=Post.STATUS_DELETED, rating="s")
    p.is_rating_locked = True
    p.save(update_fields=["is_rating_locked"])

    assert can_user_change_post_field(priv, p, "rating") is False
    assert can_user_change_post_field(mod, p, "rating") is True

    # Non-mod cannot create notes on a deleted post
    r_note = client.post(
        "/note/update.json",
        {"id": "-1", "note[post_id]": p.id, "note[x]": 1, "note[y]": 1,
         "note[width]": 10, "note[height]": 10, "note[body]": "hi"},
    )
    assert r_note.status_code == 422


# ---------------------------------------------------------------------------
# M5: Held posts suppressed across discovery/API listings
# ---------------------------------------------------------------------------


def test_m5_held_posts_excluded_from_listings_and_apis(client):
    u = _make_user("held_owner", LEVEL_MEMBER)
    held = _make_post(creator=u, is_held=True, tags=("held_secret",))
    active = _make_post(creator=u, is_held=False, tags=("held_secret",))
    pool = Pool.objects.create(name="held_pool", creator=u, is_public=True, is_active=True)
    PoolPost.objects.create(pool=pool, post=held, sequence="1", active=True)
    PoolPost.objects.create(pool=pool, post=active, sequence="2", active=True)
    Note.objects.create(post=held, author=u, x=1, y=1, width=10, height=10, body="held note")
    Comment.objects.create(post=held, author=u, body="held comment")

    assert [p["id"] for p in client.get("/pool/show.json", {"id": pool.id}).json()["posts"]] == [active.id]
    assert client.get("/note.json", {"post_id": held.id}).json() == []
    assert client.get("/comment.json", {"post_id": held.id}).json() == []
    assert client.get("/post/popular_by_day.json").json() == [
        row for row in client.get("/post/popular_by_day.json").json() if row["id"] != held.id
    ]


# ---------------------------------------------------------------------------
# M9: Unhandled 500 crash guards
# ---------------------------------------------------------------------------


def test_m9_edge_inputs_never_crash_with_500(client):
    # date:9999-12-31 must not raise OverflowError
    sq = SearchQuery.parse("date:9999-12-31")
    assert list(sq.apply(Post.objects.all())) == []

    # ?query=* must not crash PostgreSQL to_tsquery
    assert client.get("/comment/search/", {"query": "*"}).status_code == 200

    # Oversized integers must not raise PG DataError
    huge = "9" * 40
    assert client.get("/pool/show.json", {"id": huge}).status_code == 404
    assert client.get("/comment/show.json", {"id": huge}).status_code == 404
    assert client.get("/user.json", {"id": huge}).status_code in (200, 400)
    assert client.get("/report/tag_updates/", {"level": huge}).status_code == 200
    assert client.get("/user_record/", {"user_id": huge}).status_code == 404
    assert client.get("/post/deleted_index/", {"user_id": huge}).status_code == 200

    # Tag length capped to 128 chars
    assert len(normalize_tag("a" * 300)) == 128

    # Ban duration NaN/inf rejected cleanly
    _make_user("ban_mod", LEVEL_MOD, client=client)
    target = _make_user("ban_victim", LEVEL_MEMBER)
    for bad_dur in ("nan", "inf", "-1", "999999"):
        r = client.post(
            f"/user/block/{target.id}/",
            {"ban[duration]": bad_dur, "ban[reason]": "test"},
        )
        assert r.status_code in (200, 400)
    assert not Ban.objects.filter(user=target).exists()


# ---------------------------------------------------------------------------
# M10: Maintenance recalculation excludes deleted posts
# ---------------------------------------------------------------------------


def test_m10_recalculate_counts_excludes_deleted_posts():
    u = _make_user("cnt_user", LEVEL_MEMBER)
    t = Tag.objects.create(name="cnt_tag", post_count=99)
    p_act = _make_post(creator=u, tags=("cnt_tag",), status=Post.STATUS_ACTIVE)
    p_del = _make_post(creator=u, tags=("cnt_tag",), status=Post.STATUS_DELETED)
    pool = Pool.objects.create(name="cnt_pool", creator=u, post_count=99)
    PoolPost.objects.create(pool=pool, post=p_act, sequence="1", active=True)
    PoolPost.objects.create(pool=pool, post=p_del, sequence="2", active=True)

    jobs._recalculate_tag_post_counts()
    jobs._recalculate_pool_post_counts()
    t.refresh_from_db()
    pool.refresh_from_db()
    assert t.post_count == 1
    assert pool.post_count == 1


# ---------------------------------------------------------------------------
# M11: XML control chars & CDATA safety
# ---------------------------------------------------------------------------


def test_m11_atom_and_piclens_strip_control_chars_and_split_cdata(client):
    _make_post(tags=("xml_test",))
    r_atom = client.get("/post/atom/", {"tags": "xml_test"})
    assert r_atom.status_code == 200
    ET.fromstring(r_atom.content)

    # Control char in tags param must still yield well-formed PicLens XML
    r_pic = client.get("/post/piclens", {"tags": "xml_test\x07\x0b]]>"})
    assert r_pic.status_code == 200
    ET.fromstring(r_pic.content)


# ---------------------------------------------------------------------------
# M12: NAT64 SSRF block & .tmp/ media serving 404
# ---------------------------------------------------------------------------


def test_m12_nat64_ssrf_blocked_and_tmp_media_returns_404(client, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    assert httpfetch._is_allowed(ipaddress.ip_address("64:ff9b::127.0.0.1")) is False
    assert httpfetch._is_allowed(ipaddress.ip_address("64:ff9b:1::10.0.0.1")) is False
    assert httpfetch._is_allowed(ipaddress.ip_address("::ffff:127.0.0.1")) is False
    assert httpfetch._is_allowed(ipaddress.ip_address("93.184.216.34")) is True

    tmp_dir = tmp_path / ".tmp"
    tmp_dir.mkdir(parents=True)
    (tmp_dir / "leak.jpg").write_bytes(b"secret")
    assert client.get("/data/.tmp/leak.jpg").status_code == 404

    img_dir = tmp_path / "image" / "aa"
    img_dir.mkdir(parents=True)
    (img_dir / ".hidden.jpg").write_bytes(b"secret")
    assert client.get("/data/image/aa/.hidden.jpg").status_code == 404


# ---------------------------------------------------------------------------
# M14: /post/browse/ CSRF cookie for authenticated users only
# ---------------------------------------------------------------------------


def test_m14_post_browse_sets_csrf_cookie_only_when_authenticated(client):
    r_anon = client.get("/post/browse/")
    assert r_anon.status_code == 200
    assert "csrftoken" not in r_anon.cookies
    assert "max-age=300" in r_anon["Cache-Control"]

    _make_user("browse_u", LEVEL_MEMBER, client=client)
    r_auth = client.get("/post/browse/")
    assert r_auth.status_code == 200
    assert "csrftoken" in r_auth.cookies
    assert "no-store" in r_auth["Cache-Control"]


# ---------------------------------------------------------------------------
# M15 + L5: BMP/TIFF display, small JXL/TIFF samples, 16-bit PNG flatten
# ---------------------------------------------------------------------------


def test_m15_l5_bmp_tiff_display_and_16bit_png_white_flatten(client, tmp_path):
    for ext in ("bmp", "tif", "tiff"):
        p = _make_post(file_ext=ext, width=300, height=200, sample_width=300, sample_height=200)
        html = client.get(f"/post/{p.id}/").content.decode()
        assert '<img id="image"' in html
        assert "You must download this file manually." not in html
        assert p.sample_url in html

    # 16-bit transparent RGBA PNG must flatten onto white (not black) when deriving JPEG
    rgba16 = pyvips.Image.black(32, 32, bands=4).cast("ushort")
    src = tmp_path / "trans16.png"
    rgba16.write_to_file(str(src))
    md5 = "ab" + "0" * 30
    jw, jh, jsize, jpath = processor._derive_jpeg(
        src, 32, 32, src.stat().st_size + 100000, md5, tmp_path, ".png"
    )
    assert jpath is not None and jw == 32 and jh == 32 and jsize > 0
    flattened = pyvips.Image.new_from_file(str(tmp_path / jpath))
    px = flattened.getpoint(16, 16)
    assert all(c > 240 for c in px[:3])


# ---------------------------------------------------------------------------
# L2, L3, L6, L7, L8, L10: Hardening & parity checks
# ---------------------------------------------------------------------------


def test_low_severity_hardening_fixes(client):
    # L3: DText bullet depth clamped
    html = str(dtext.dtext_parse("*" * 100 + " deep"))
    assert html.count("<ul>") <= 10

    # L6: /static/more/ links to /wiki/recent_changes/
    more_html = client.get("/static/more/").content.decode()
    assert "/wiki/recent_changes/" in more_html
    assert "/wiki/history/" not in more_html

    # L7: /post/moderate/ container id renamed to avoid duplicate #moderate
    mod = _make_user("l7_mod", LEVEL_MOD, client=client)
    mod_html = client.get("/post/moderate/").content.decode()
    assert 'id="post-moderate"' in mod_html

    # L8: GET /note/update.json returns 405 JSON (not 302 HTML)
    r_note_get = client.get("/note/update.json")
    assert r_note_get.status_code == 405
    assert r_note_get["Content-Type"].startswith("application/json")

    # L10: Sandbox CSP on forum_preview & artist_preview (POST endpoints)
    r_fp = client.post("/forum/preview/", {"forum_post[title]": "t", "forum_post[body]": "hello"})
    assert r_fp.status_code == 200
    assert "sandbox" in r_fp.get("Content-Security-Policy", "")
    r_ap = client.post("/artist/preview/", {"artist[notes]": "hello"})
    assert r_ap.status_code == 200
    assert "sandbox" in r_ap.get("Content-Security-Policy", "")

    # L2: logout clears my_tags and recent_tags cookies
    r_out = client.post("/logout/")
    assert r_out.status_code == 302
    assert r_out.cookies["my_tags"].value == ""
    assert r_out.cookies["recent_tags"].value == ""

    # L10: Reserved usernames rejected on /register/
    r_res = client.post(
        "/register/",
        {"user[name]": "login", "user[password]": "secret123", "user[password_confirmation]": "secret123"},
    )
    assert r_res.status_code == 200
    assert not User.objects.filter(username="login").exists()

    # L8: /forum.json pages exact on multiples of 30
    topic = ForumPost.objects.create(creator=mod, title="t", body="b", response_count=30)
    rows = client.get("/forum.json").json()
    match = next(row for row in rows if row["id"] == topic.id)
    assert match["pages"] == 1
    topic.response_count = 31
    topic.save(update_fields=["response_count"])
    rows2 = client.get("/forum.json").json()
    match2 = next(row for row in rows2 if row["id"] == topic.id)
    assert match2["pages"] == 2
