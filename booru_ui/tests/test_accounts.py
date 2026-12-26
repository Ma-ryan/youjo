"""
Account & privilege contract tests (Moebooru UserController + the
post-lifecycle privilege rules from the spec).

Covers:
* signup (open registration, starting_level = Member 20)
* login (case-insensitive, url redirect, blocked accounts) / logout
* My Account page, user profile (level visibility rule), settings,
  change password / change email
* upload: login required, 24h member quota (421), privileged → active,
  member → pending
* post#update: rating-lock rules, lock checkboxes (privileged+),
  deleted posts locked for non-mods
* note/comment creation gating (note lock → 422)
* flag / delete / approve / undelete + moderate & blocked-users pages
* JSON API flag_detail visibility (spec §1.2.3)
"""
from __future__ import annotations

import json

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from booru_core.models import (
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    MEMBER_POST_LIMIT,
    Ban,
    Flag,
    Post,
    UserProfile,
)

from conftest import make_jpeg_bytes

User = get_user_model()


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def members(client):
    """Factory: create + log in a user at a level; returns the user."""

    def _make(username: str = "member", level: int = LEVEL_MEMBER):
        user = User.objects.create_user(username=username, password="testpass123")
        profile = UserProfile.objects.get(user=user)
        profile.level = level
        profile.save(update_fields=["level"])
        if not client.login(username=username, password="testpass123"):
            raise AssertionError(f"login failed for {username}")
        return user

    return _make


@pytest.fixture
def media(tmp_path, settings):
    """Uploads land in a temp dir, never the repo."""
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


def _anonymous_client():
    return Client()


# ---------------------------------------------------------------------------
# Signup
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_signup_creates_member_and_logs_in(client):
    resp = client.post("/register/", {
        "user[name]": "newbie",
        "user[email]": "newbie@example.com",
        "user[password]": "secret5",
        "user[password_confirmation]": "secret5",
    })
    assert resp.status_code == 302
    from urllib.parse import urlparse, parse_qs
    loc = urlparse(resp["Location"])
    assert loc.path == "/account/"
    assert parse_qs(loc.query)["notice"] == ["New account created"]
    user = User.objects.get(username="newbie")
    assert user.profile.level == LEVEL_MEMBER
    assert user.check_password("secret5")
    # logged in
    assert client.get("/account/").content.decode().find("Hello newbie!") != -1


@pytest.mark.django_db
def test_signup_validation(client):
    base = {
        "user[email]": "x@example.com",
        "user[password]": "secret5",
        "user[password_confirmation]": "secret5",
    }
    # name too short / bad chars
    for name in ("ab", "bad name"):
        resp = client.post("/register/", {**base, "user[name]": name})
        assert resp.status_code == 200, name
        assert "status-notice" in resp.content.decode()
    # duplicate, case-insensitively (Moebooru name_normalized semantics)
    User.objects.create_user(username="upper", password="whatever1")
    resp = client.post("/register/", {**base, "user[name]": "UPPER"})
    assert resp.status_code == 200
    assert "already taken" in resp.content.decode()
    # short password / mismatch
    resp = client.post("/register/", {**base, "user[name]": "okname",
                                      "user[password]": "1234"})
    assert resp.status_code == 200
    assert client.post("/register/", {
        "user[name]": "okname",
        "user[email]": "",
        "user[password]": "secret5",
        "user[password_confirmation]": "different",
    }).status_code == 200
    assert not User.objects.filter(username__in=("okname",)).exists()


# ---------------------------------------------------------------------------
# Login / logout
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_login_case_insensitive_and_redirect(members, client):
    members("loginuser")
    client.logout()
    resp = client.post("/login/", {
        "user[name]": "LOGINUSER",
        "user[password]": "testpass123",
        "url": "/post/1/",
    })
    assert resp.status_code == 302
    assert resp["Location"] == "/post/1/"


@pytest.mark.django_db
def test_login_wrong_password_and_open_redirect(members, client):
    members("loginuser")
    client.logout()
    resp = client.post("/login/", {
        "user[name]": "loginuser",
        "user[password]": "wrong",
    })
    assert resp.status_code == 200
    assert "Failed to sign in." in resp.content.decode()
    # url param must be same-site
    resp = client.post("/login/", {
        "user[name]": "loginuser",
        "user[password]": "testpass123",
        "url": "https://evil.example/",
    })
    assert resp["Location"] == "/account/"


@pytest.mark.django_db
def test_login_blocked_account(members, client):
    user = members("banned")
    Ban.objects.create(user=user, reason="spam", banned_by=None)
    client.logout()
    resp = client.post("/login/", {
        "user[name]": "banned",
        "user[password]": "testpass123",
    })
    assert resp.status_code == 200
    assert "This account is blocked." in resp.content.decode()


@pytest.mark.django_db
def test_logout(members, client):
    members("out")
    resp = client.post("/logout/")
    assert resp.status_code == 302
    from urllib.parse import urlparse, parse_qs
    assert parse_qs(urlparse(resp["Location"]).query)["notice"] == ["You are now logged out"]
    assert "You are not logged in." in client.get("/account/").content.decode()


# ---------------------------------------------------------------------------
# My Account page
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_account_page_anonymous(client):
    html = client.get("/account/").content.decode()
    assert "You are not logged in." in html
    assert "/login/" in html and "/register/" in html


@pytest.mark.django_db
def test_account_page_links_by_level(members, client):
    members("jane", LEVEL_JANITOR)
    html = client.get("/account/").content.decode()
    assert "Hello jane!" in html
    assert "/user/jane/" in html
    assert "/user/settings/" in html
    assert "/user/password/" in html
    # janitor sees moderator tools
    assert "/post/moderate/" in html
    # but not the mod-only blocked users page
    assert "/user/blocked/" not in html

    client.logout()
    members("mod", LEVEL_MOD)
    html = client.get("/account/").content.decode()
    assert "/user/blocked/" in html


# ---------------------------------------------------------------------------
# User profile (user#show)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_user_profile_basics(members, client, media):
    user = members("profiler")
    # one upload so the profile has content
    client.post("/upload/", {
        "file": SimpleUploadedFile("a.jpg", make_jpeg_bytes(300, 200, seed=7)),
        "tags": "solo",
        "rating": "s",
        "source": "",
    })
    html = client.get("/user/profiler/").content.decode()
    assert "profiler" in html
    assert "Join Date" in html
    assert f"user:{'profiler'}" in html
    assert "Uploads" in html


@pytest.mark.django_db
def test_user_profile_level_visibility(members, client):
    members("levelpeek")
    client.logout()
    # create users at different levels, view as an anonymous user
    for name, level in (("plainmember", LEVEL_MEMBER),
                        ("plainpriv", LEVEL_PRIVILEGED),
                        ("janitorjoe", LEVEL_JANITOR)):
        u = User.objects.create_user(username=name, password="testpass123")
        UserProfile.objects.filter(user=u).update(level=level)

    import re

    anon = _anonymous_client()

    def level_name(html):
        m = re.search(r"<strong>Level</strong>\s*</td>\s*<td>([^<]*)", html)
        return m.group(1).strip() if m else None

    # Member (20) and Privileged (30) are within 20..33 → hidden
    assert level_name(anon.get("/user/plainmember/").content.decode()) is None
    assert level_name(anon.get("/user/plainpriv/").content.decode()) is None
    # Janitor (35) is > 33 → visible
    assert level_name(anon.get("/user/janitorjoe/").content.decode()) == "Janitor"

    # a mod sees all levels
    members("themod", LEVEL_MOD)
    assert level_name(client.get("/user/plainmember/").content.decode()) == "Member"
    assert level_name(client.get("/user/plainpriv/").content.decode()) == "Privileged"


@pytest.mark.django_db
def test_user_profile_ban_reason_and_404(members, client):
    from django.utils import timezone

    from django.utils import timezone

    user = members("doomed")
    Ban.objects.create(user=user, reason="griefing", banned_by=None,
                       expires_at=timezone.now() + timezone.timedelta(days=1))
    members("peekmod", LEVEL_MOD)
    html = client.get("/user/doomed/").content.decode()
    assert "griefing" in html

    assert client.get("/user/nosuchuser/").status_code == 404


# ---------------------------------------------------------------------------
# Settings (user#edit / change_password / change_email)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_settings_requires_login(client):
    resp = client.get("/user/settings/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


@pytest.mark.django_db
def test_settings_save_preferences(members, client):
    user = members("prefs")
    resp = client.post("/user/settings/", {
        "user[blacklisted_tags]": "low quality\nduplicate",
        "user[show_samples]": "on",
        "user[use_browser]": "on",
    })
    assert resp.status_code == 200
    profile = UserProfile.objects.get(user=user)
    assert profile.blacklisted_tags == "low quality\nduplicate"
    assert profile.show_samples is True
    assert profile.use_browser is True
    assert profile.always_resize_images is False  # checkbox not sent


@pytest.mark.django_db
def test_settings_cancel(members, client):
    members("canceller")
    resp = client.post("/user/settings/", {"commit": "Cancel"})
    assert resp.status_code == 302
    assert resp["Location"] == "/account/"


@pytest.mark.django_db
def test_change_password(members, client):
    user = members("pw")
    # wrong current password
    resp = client.post("/user/password/", {
        "user[current_password]": "wrong",
        "user[password]": "brandnew5",
        "user[password_confirmation]": "brandnew5",
    })
    assert "Invalid current password." in resp.content.decode()
    # success
    resp = client.post("/user/password/", {
        "user[current_password]": "testpass123",
        "user[password]": "brandnew5",
        "user[password_confirmation]": "brandnew5",
    })
    assert resp.status_code == 302
    user.refresh_from_db()
    assert user.check_password("brandnew5")
    # can re-login with the new password
    client.logout()
    assert client.login(username="pw", password="brandnew5")


@pytest.mark.django_db
def test_change_email(members, client):
    user = members("mail")
    resp = client.post("/user/email/", {
        "user[current_password]": "testpass123",
        "user[email]": "new@example.com",
    })
    assert resp.status_code == 302
    user.refresh_from_db()
    assert user.email == "new@example.com"


# ---------------------------------------------------------------------------
# Upload: login, quota, privilege-based status
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_upload_requires_login(client, media):
    resp = client.get("/upload/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"] and "url=" in resp["Location"]


@pytest.mark.django_db
def test_upload_member_pending_privileged_active(members, client, media):
    members("uploader", LEVEL_MEMBER)
    # NB: uploads must differ in size — make_jpeg_bytes() output for the
    # same dimensions is byte-identical, which would trip MD5 dedup.
    resp = client.post("/upload/", {
        "file": SimpleUploadedFile("m.jpg", make_jpeg_bytes(300, 200)),
        "tags": "solo",
        "rating": "s",
        "source": "",
    })
    assert resp.status_code == 302
    member_post = Post.objects.filter(creator__username="uploader").first()
    assert member_post.status == Post.STATUS_PENDING

    client.logout()
    members("power", LEVEL_PRIVILEGED)
    client.post("/upload/", {
        "file": SimpleUploadedFile("p.jpg", make_jpeg_bytes(320, 210)),
        "tags": "solo",
        "rating": "s",
        "source": "",
    })
    power_post = Post.objects.filter(creator__username="power").first()
    assert power_post.status == Post.STATUS_ACTIVE


@pytest.mark.django_db
def test_upload_daily_quota_421(members, client, media):
    user = members("limited", LEVEL_MEMBER)
    # seed MEMBER_POST_LIMIT uploads from the last 24h (direct DB rows)
    from django.utils import timezone

    for i in range(MEMBER_POST_LIMIT):
        Post.objects.create(
            md5=f"ab{i:030d}", file_ext="jpg", file_size=1000,
            width=100, height= 100, sample_width=100, sample_height=100,
            sample_file_size=0, preview_width=150, preview_height=150,
            actual_preview_width=150, actual_preview_height=150,
            rating="s", source="", creator=user,
            status=Post.STATUS_PENDING, cached_tags="", tag_array=[],
        )
    resp = client.post("/upload/", {
        "file": SimpleUploadedFile("q.jpg", make_jpeg_bytes(340, 220)),
        "tags": "solo",
        "rating": "s",
        "source": "",
    })
    assert resp.status_code == 421
    assert "Daily limit exceeded" in resp.content.decode()

    # privileged users are exempt
    client.logout()
    members("rich", LEVEL_PRIVILEGED)
    for i in range(MEMBER_POST_LIMIT):
        Post.objects.create(
            md5=f"cd{i:030d}", file_ext="jpg", file_size=1000,
            width=100, height=100, sample_width=100, sample_height=100,
            sample_file_size=0, preview_width=150, preview_height=150,
            actual_preview_width=150, actual_preview_height=150,
            rating="s", source="", creator=User.objects.get(username="rich"),
            status=Post.STATUS_ACTIVE, cached_tags="", tag_array=[],
        )
    resp = client.post("/upload/", {
        "file": SimpleUploadedFile("r.jpg", make_jpeg_bytes(360, 230)),
        "tags": "solo",
        "rating": "s",
        "source": "",
    })
    assert resp.status_code == 302


@pytest.mark.django_db
def test_upload_parent_link(members, client, media, post_factory):
    members("uploader", LEVEL_MEMBER)
    parent = post_factory(cached_tags="parent-tags")
    resp = client.post("/upload/", {
        "file": SimpleUploadedFile("m.jpg", make_jpeg_bytes(300, 201)),
        "tags": "solo",
        "rating": "s",
        "source": "",
        "parent": str(parent.id),
    })
    assert resp.status_code == 302
    post = Post.objects.filter(creator__username="uploader").first()
    assert post.parent_id == parent.id
    parent.refresh_from_db()
    assert parent.has_children is True


@pytest.mark.django_db
def test_upload_parent_invalid_ignored(members, client, media, post_factory):
    members("uploader", LEVEL_MEMBER)
    parent = post_factory()
    resp = client.post("/upload/", {
        "file": SimpleUploadedFile("m.jpg", make_jpeg_bytes(300, 203)),
        "tags": "solo",
        "rating": "s",
        "source": "",
        "parent": "999999",  # does not exist
    })
    assert resp.status_code == 302
    post = Post.objects.filter(creator__username="uploader").first()
    assert post.parent_id is None
    parent.refresh_from_db()
    assert parent.has_children is False  # no orphaned flag

    # a deleted post cannot be a parent (post_update parity)
    deleted = post_factory(status=Post.STATUS_DELETED)
    resp = client.post("/upload/", {
        "file": SimpleUploadedFile("n.jpg", make_jpeg_bytes(300, 204)),
        "tags": "solo",
        "rating": "s",
        "source": "",
        "parent": str(deleted.id),
    })
    assert resp.status_code == 302
    child = Post.objects.filter(creator__username="uploader").order_by("id").last()
    assert child.parent_id is None


@pytest.mark.django_db
def test_upload_error_preserves_form_values(members, client, media):
    members("uploader", LEVEL_MEMBER)
    resp = client.post("/upload/", {
        # no file + non-URL source → 400 re-render with the typed values
        # preserved (Moebooru ensure_tempfile_exists: no tempfile was
        # written for a non-URL source)
        "tags": "1girl solo",
        "rating": "e",
        "source": "art by someone",
        "parent": "12345",
    })
    assert resp.status_code == 400
    body = resp.content.decode()
    assert "File not found, try uploading again." in body
    # tags live in the multi-line textarea (value is element content)
    assert ">1girl solo</textarea>" in body
    assert 'value="art by someone"' in body
    assert 'value="12345"' in body
    assert 'name="rating" value="e" id="rating-e" checked' in body


@pytest.mark.django_db
def test_upload_page_layout(members, client, media):
    """yande.re post#upload parity: File/Source/Tags/Parent/Rating table,
    tag-autocomplete hook, parent preview, related-tag help links."""
    members("uploader", LEVEL_MEMBER)
    resp = client.get("/upload/")
    assert resp.status_code == 200
    body = resp.content.decode()
    for needle in (
        'name="file"', "Find artist",
        '<textarea name="tags" id="tags"',
        'data-tag-data-version=',
        'name="parent"', 'id="related"', "Related tags",
        "Related artists", "Related characters", "Related copyrights",
        "Related circles", 'name="rating" value="e"',
        'name="rating" value="q"', 'name="rating" value="s"',
    ):
        assert needle in body, f"missing {needle!r}"
    # youjo is English-only — no language selector on the page
    assert "language-selector" not in body
    # the default rating is Questionable, and the preview starts at "none"
    assert 'id="rating-q" checked' in body
    assert ">none<" in body


# ---------------------------------------------------------------------------
# post#update privilege rules
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_update_rating_locked_rules(members, client, seed_posts):
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    post.is_rating_locked = True
    post.rating = "s"
    post.save(update_fields=["is_rating_locked", "rating"])

    # plain member: rating change ignored
    members("lockedout")
    client.post(f"/post/{post.id}/update/", {
        "post[tags]": post.cached_tags,
        "post[rating]": "e",
        "post[source]": post.source,
        "post[parent_id]": "",
    })
    post.refresh_from_db()
    assert post.rating == "s"

    # the creator of a locked post may still change it
    client.logout()
    creator = User.objects.create_user(username="creator1", password="testpass123")
    post.creator = creator
    post.save(update_fields=["creator"])
    assert client.login(username="creator1", password="testpass123")
    client.post(f"/post/{post.id}/update/", {
        "post[tags]": post.cached_tags,
        "post[rating]": "e",
        "post[source]": post.source,
        "post[parent_id]": "",
    })
    post.refresh_from_db()
    assert post.rating == "e"

    # a mod can change any locked rating (Moebooru can_change_rating?:
    # has_permission == mod-or-higher or creator)
    post.rating = "s"
    post.save(update_fields=["rating"])
    client.logout()
    members("modfix", LEVEL_MOD)
    client.post(f"/post/{post.id}/update/", {
        "post[tags]": post.cached_tags,
        "post[rating]": "q",
        "post[source]": post.source,
        "post[parent_id]": "",
    })
    post.refresh_from_db()
    assert post.rating == "q"


@pytest.mark.django_db
def test_update_lock_checkboxes_privileged_only(members, client, seed_posts):
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()

    # member: lock checkboxes are ignored server-side
    members("nolocks")
    client.post(f"/post/{post.id}/update/", {
        "post[tags]": post.cached_tags,
        "post[rating]": post.rating,
        "post[source]": post.source,
        "post[parent_id]": "",
        "post[is_note_locked]": "on",
        "post[is_rating_locked]": "on",
    })
    post.refresh_from_db()
    assert post.is_note_locked is False
    assert post.is_rating_locked is False

    # privileged: applied
    client.logout()
    members("lockmaster", LEVEL_PRIVILEGED)
    client.post(f"/post/{post.id}/update/", {
        "post[tags]": post.cached_tags,
        "post[rating]": post.rating,
        "post[source]": post.source,
        "post[parent_id]": "",
        "post[is_note_locked]": "on",
        "post[is_rating_locked]": "on",
    })
    post.refresh_from_db()
    assert post.is_note_locked is True
    assert post.is_rating_locked is True


@pytest.mark.django_db
def test_update_deleted_post_locked(members, client, seed_posts):
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    post.status = Post.STATUS_DELETED
    post.save(update_fields=["status"])

    members("toodeleted")
    resp = client.post(f"/post/{post.id}/update/", {
        "post[tags]": "x",
        "post[rating]": "s",
        "post[source]": "",
        "post[parent_id]": "",
    })
    assert resp.status_code == 422

    client.logout()
    members("modedit", LEVEL_MOD)
    resp = client.post(f"/post/{post.id}/update/", {
        "post[tags]": "fixed",
        "post[rating]": "s",
        "post[source]": "",
        "post[parent_id]": "",
    })
    assert resp.status_code == 302
    post.refresh_from_db()
    assert post.tag_list == ["fixed"]


# ---------------------------------------------------------------------------
# Notes & comments gating
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_note_create_locked_422(members, client, seed_posts):
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    post.is_note_locked = True
    post.save(update_fields=["is_note_locked"])

    members("noter")
    resp = client.post("/note/update/", {
        "id": "-1",
        "note[post_id]": str(post.id),
        "note[body]": "hair",
    }, HTTP_ACCEPT="application/json")
    assert resp.status_code == 422
    assert json.loads(resp.content)["reason"] == "Post is locked"


@pytest.mark.django_db
def test_note_and_comment_require_login(client, seed_posts):
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    resp = client.post("/note/update/", {
        "id": "-1",
        "note[post_id]": str(post.id),
        "note[body]": "anon?",
    })
    assert resp.status_code == 302 and "/login/" in resp["Location"]
    resp = client.post("/comment/create/", {
        "comment[post_id]": str(post.id),
        "comment[body]": "anon?",
    })
    assert resp.status_code == 302 and "/login/" in resp["Location"]


# ---------------------------------------------------------------------------
# Flag / delete / approve / undelete
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_flag_flow(members, client, seed_posts):
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    flagger = members("flagger")

    # anonymous cannot flag
    resp = _anonymous_client().get(f"/post/{post.id}/flag/")
    assert resp.status_code == 302 and "/login/" in resp["Location"]

    # empty reason rejected
    resp = client.post(f"/post/{post.id}/flag/", {"reason": ""})
    assert resp.status_code == 400

    resp = client.post(f"/post/{post.id}/flag/", {"reason": "duplicate of 123"})
    assert resp.status_code == 302
    post.refresh_from_db()
    assert post.status == Post.STATUS_FLAGGED
    flag = Flag.objects.get(post=post)
    assert flag.reason == "duplicate of 123"
    assert flag.user_id == flagger.id

    # the show page carries the notice
    html = client.get(f"/post/{post.id}/").content.decode()
    assert "flagged for deletion by" in html
    assert "duplicate of 123" in html


@pytest.mark.django_db
def test_delete_permissions(members, client, seed_posts):
    from django.utils import timezone

    from django.utils import timezone

    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    creator = User.objects.create_user(username="deleter", password="testpass123")
    post.creator = creator
    post.created_at = timezone.now()  # inside the 24h creator window
    post.save(update_fields=["creator", "created_at"])

    # an unrelated member may not delete
    members("bystander")
    resp = client.post(f"/post/{post.id}/delete/", {"reason": ""})
    assert resp.status_code == 403

    # the creator may (within the 24h window)
    client.logout()
    assert client.login(username="deleter", password="testpass123")
    resp = client.post(f"/post/{post.id}/delete/", {"reason": "self delete"})
    assert resp.status_code == 302
    post.refresh_from_db()
    assert post.status == Post.STATUS_DELETED
    assert Flag.objects.get(post=post).reason == "self delete"

    # ...but not after the window (janitor can still)
    old = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    old.creator = creator
    old.created_at = timezone.now() - timezone.timedelta(days=2)
    old.save(update_fields=["creator", "created_at"])
    resp = client.post(f"/post/{old.id}/delete/", {"reason": ""})
    assert resp.status_code == 403

    # janitors cannot delete (Moebooru can_user_delete? = mod+ or creator)
    client.logout()
    members("janitor", LEVEL_JANITOR)
    resp = client.post(f"/post/{old.id}/delete/", {"reason": "janitor clean-up"})
    assert resp.status_code == 403

    client.logout()
    members("mod", LEVEL_MOD)
    resp = client.post(f"/post/{old.id}/delete/", {"reason": "mod clean-up"})
    assert resp.status_code == 302


@pytest.mark.django_db
def test_approve_and_undelete(members, client, seed_posts):
    pending = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    pending.status = Post.STATUS_PENDING
    pending.save(update_fields=["status"])

    # members get 403
    members("noapprove")
    assert client.post(f"/post/{pending.id}/approve/").status_code == 403

    client.logout()
    janitor = members("approver", LEVEL_JANITOR)
    resp = client.post(f"/post/{pending.id}/approve/")
    assert resp.status_code == 302
    pending.refresh_from_db()
    assert pending.status == Post.STATUS_ACTIVE
    assert pending.approver_id == janitor.id

    pending.status = Post.STATUS_DELETED
    pending.save(update_fields=["status"])
    resp = client.post(f"/post/{pending.id}/undelete/")
    assert resp.status_code == 302
    pending.refresh_from_db()
    assert pending.status == Post.STATUS_ACTIVE


def _forms_inside_p(html: str) -> int:
    """Count <form> start tags that occur while a <p> is open (source
    level — the browser parser would implicitly close the <p>, breaking
    the layout)."""
    from html.parser import HTMLParser

    class _Checker(HTMLParser):
        p_depth = 0
        forms_in_p = 0

        def handle_starttag(self, tag, attrs):
            if tag == "p":
                self.p_depth += 1
            elif tag == "form" and self.p_depth:
                self.forms_in_p += 1

        def handle_endtag(self, tag):
            if tag == "p" and self.p_depth:
                self.p_depth -= 1

    c = _Checker()
    c.feed(html)
    return c.forms_in_p


@pytest.mark.django_db
def test_post_page_approve_controls_are_post_forms(members, client, seed_posts):
    """Regression: the approve/undelete/unflag controls on the post page
    must be POST forms — when they were plain GET links, clicking them
    405'd (post#approve/post#undelete are @require_POST) — and they must
    not sit inside a <p> (the parser implicitly closes the paragraph at
    a <form>, which broke the status-notice layout)."""
    post = Post.objects.order_by("-id").first()
    post.status = Post.STATUS_PENDING
    post.save(update_fields=["status"])

    members("approver", LEVEL_JANITOR)
    body = client.get(f"/post/{post.id}/").content.decode()
    assert f'<form method="post" action="/post/{post.id}/approve/"' in body
    assert f'href="/post/{post.id}/approve/"' not in body
    assert f'href="/post/{post.id}/undelete/"' not in body
    assert _forms_inside_p(body) == 0

    post.status = Post.STATUS_DELETED
    post.save(update_fields=["status"])
    body = client.get(f"/post/{post.id}/").content.decode()
    # status notice + sidebar both offer the undelete form
    assert body.count(
        f'<form method="post" action="/post/{post.id}/undelete/"'
    ) == 2
    assert f'href="/post/{post.id}/undelete/"' not in body

    # flagged post: the unflag control is a form for mods (and the flagger)
    client.logout()
    members("modcheck", LEVEL_MOD)
    post.status = Post.STATUS_FLAGGED
    post.save(update_fields=["status"])
    body = client.get(f"/post/{post.id}/").content.decode()
    assert f'<form method="post" action="/post/{post.id}/approve/"' in body
    assert f'href="/post/{post.id}/approve/"' not in body


@pytest.mark.django_db
def test_moderate_and_blocked_pages_by_level(members, client, seed_posts):
    pending = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    pending.status = Post.STATUS_PENDING
    pending.save(update_fields=["status"])

    members("modpeek", LEVEL_MOD)
    html = client.get("/post/moderate/").content.decode()
    assert f"/post/{pending.id}/" in html
    assert "Approve" in html

    client.get("/user/blocked/")  # mod: 200
    assert client.get("/user/blocked/").status_code == 200

    # janitor: moderate ok, blocked denied
    client.logout()
    members("janpeek", LEVEL_JANITOR)
    assert client.get("/post/moderate/").status_code == 200
    assert client.get("/user/blocked/").status_code == 403

    # member: both denied
    client.logout()
    members("mempeek")
    assert client.get("/post/moderate/").status_code == 403
    assert client.get("/user/blocked/").status_code == 403


# ---------------------------------------------------------------------------
# JSON API flag_detail (spec §1.2.3)
# ---------------------------------------------------------------------------

def _post_json(client, post_id: int) -> dict:
    import orjson

    resp = client.get("/post/index.json", {"tags": f"id:{post_id}", "limit": 5})
    assert resp.status_code == 200
    return orjson.loads(resp.content)[0]


@pytest.mark.django_db
def test_api_flag_detail_visibility(members, client, seed_posts):
    top3 = list(Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id")[:3])
    flagged, deleted, pending = top3
    flagged.status = Post.STATUS_FLAGGED
    deleted.status = Post.STATUS_DELETED
    pending.status = Post.STATUS_PENDING
    flagged.save(update_fields=["status"])
    deleted.save(update_fields=["status"])
    pending.save(update_fields=["status"])
    Flag.objects.create(post=flagged, user=User.objects.create_user(
        username="modflag", password="x"), reason="dup")
    Flag.objects.create(post=deleted, user=User.objects.create_user(
        username="moddel", password="x"), reason="bad")

    anon = _anonymous_client()
    d = _post_json(anon, flagged.id)
    assert d["flag_detail"]["flagged_by"] == "modflag"
    assert d["flag_detail"]["user_id"] == User.objects.get(username="modflag").id

    d = _post_json(anon, pending.id)
    assert d["flag_detail"]["user_id"] is None
    assert d["flag_detail"]["flagged_by"] == "system"

    # deleted: anonymous viewer gets NO flagger identity
    d = _post_json(anon, deleted.id)
    assert "user_id" not in d["flag_detail"]
    assert "flagged_by" not in d["flag_detail"]

    # mod viewer sees the flagger on deleted posts
    members("apimod", LEVEL_MOD)
    d = _post_json(client, deleted.id)
    assert d["flag_detail"]["flagged_by"] == "moddel"


@pytest.mark.django_db
def test_api_pending_without_flag_is_system(client, seed_posts):
    pending = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    pending.status = Post.STATUS_PENDING
    pending.save(update_fields=["status"])
    d = _post_json(_anonymous_client(), pending.id)
    assert d["flag_detail"]["flagged_by"] == "system"
    assert d["flag_detail"]["reason"] == ""
