"""
Avatar + user record tests (Moebooru user#set_avatar / #remove_avatar and
UserRecordController).

Avatars: the avatar is the source post's sample/preview rendered into the
125x125 box (Moebooru's pre-cropped data/avatars files are not ported).
Records: positive/negative reputation marks; the profile "Record" row is
the net count (positive minus negative) or "None".
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    Comment,
    ForumPost,
    Post,
    UserRecord,
)

User = get_user_model()


@pytest.fixture
def client(db):
    """Client fixture — depends on ``db`` so every test in this module can
    hit the database (matches the module's ``@pytest.mark.django_db``-free
    style)."""
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER, client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    user.profile.level = level
    user.profile.save(update_fields=["level"])
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


def _post(creator=None, **kw) -> Post:
    defaults = dict(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=1024,
        width=800,
        height=600,
        status=Post.STATUS_ACTIVE,
        cached_tags="tagme",
        tag_array=["tagme"],
    )
    defaults.update(kw)
    if creator is not None:
        defaults["creator"] = creator
    return Post.objects.create(**defaults)


# ---------------------------------------------------------------------------
# Avatars
# ---------------------------------------------------------------------------


def test_set_avatar_requires_login(client):
    post = _post()
    resp = client.get(f"/user/set_avatar/{post.id}/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


def test_set_avatar_get_renders_post_and_form(client):
    user = _make_user("avset", client=client)
    post = _post()
    resp = client.get(f"/user/set_avatar/{post.id}/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert post.preview_url in body
    assert "Set avatar" in body
    assert f'form method="post" action="/user/set_avatar/{post.id}/"' in body


# Moebooru set_avatar crop params: left/right/top/bottom fractions 0..1
WHOLE_IMAGE_CROP = {"left": "0", "top": "0", "right": "1", "bottom": "1"}


def test_set_avatar_post_sets_avatar(client):
    user = _make_user("avset", client=client)
    post = _post()
    resp = client.post(f"/user/set_avatar/{post.id}/", data=WHOLE_IMAGE_CROP)
    assert resp.status_code == 302
    assert resp["Location"] == f"/user/{user.username}/"
    user.profile.refresh_from_db()
    assert user.profile.avatar_post_id == post.id
    assert user.profile.has_avatar()
    assert user.profile.avatar_url() == post.preview_url


def test_set_avatar_stores_crop_region(client):
    user = _make_user("avcrop", client=client)
    post = _post(sample_width=800, sample_height=600)
    resp = client.post(
        f"/user/set_avatar/{post.id}/",
        data={"left": "0.25", "top": "0.25", "right": "0.75", "bottom": "0.75"},
    )
    assert resp.status_code == 302
    user.profile.refresh_from_db()
    assert (
        user.profile.avatar_left,
        user.profile.avatar_right,
        user.profile.avatar_top,
        user.profile.avatar_bottom,
    ) == (0.25, 0.75, 0.25, 0.75)
    assert user.profile.has_avatar_crop()
    # crop: 400x300 px of the sample, longest side 125 → scale 0.3125
    rendered = user.profile.avatar_render()
    assert rendered["box_width"] == 125
    assert rendered["box_height"] == 93.75
    assert rendered["img_width"] == 250
    assert rendered["img_height"] == 187.5
    assert rendered["img_left"] == -62.5
    assert rendered["img_top"] == -46.88


def test_set_avatar_invalid_crop_rejected(client):
    user = _make_user("avbadcrop", client=client)
    post = _post()
    # top >= bottom is invalid (Moebooru User#set_avatar validation)
    resp = client.post(
        f"/user/set_avatar/{post.id}/",
        data={"left": "0", "top": "0.5", "right": "1", "bottom": "0.25"},
    )
    assert resp.status_code == 400
    assert "Invalid avatar crop" in resp.content.decode()
    user.profile.refresh_from_db()
    assert user.profile.avatar_post_id is None
    # out-of-range values are rejected too
    resp = client.post(
        f"/user/set_avatar/{post.id}/",
        data={"left": "0", "top": "0", "right": "1.5", "bottom": "1"},
    )
    assert resp.status_code == 400


def test_set_avatar_without_crop_rejected(client):
    # Moebooru parity: the form always sends the (JS-filled) crop; a POST
    # without it is an invalid region, not an implicit whole-image set.
    user = _make_user("avnocrop", client=client)
    post = _post()
    resp = client.post(f"/user/set_avatar/{post.id}/")
    assert resp.status_code == 400
    assert "Invalid avatar crop" in resp.content.decode()


def test_avatar_render_center_square_without_crop(client):
    # Legacy avatars (crop fractions all zero) keep the old behaviour:
    # the centre square, a 125x125 box.
    user = User.objects.create_user(username="avlegacy", password="x")
    post = _post(sample_width=800, sample_height=600)
    user.profile.avatar_post = post
    user.profile.save()
    rendered = user.profile.avatar_render()
    assert rendered["box_width"] == 125
    assert rendered["box_height"] == 125
    assert rendered["img_height"] == 125  # the shorter side fills the box
    assert rendered["img_top"] == 0
    assert rendered["img_left"] < 0  # horizontally centred


def test_avatar_crop_rendered_in_profile(client):
    user = _make_user("avrender", client=client)
    post = _post(sample_width=800, sample_height=600)
    user.profile.avatar_post = post
    user.profile.avatar_left = 0.25
    user.profile.avatar_right = 0.75
    user.profile.avatar_top = 0.25
    user.profile.avatar_bottom = 0.75
    user.profile.save()
    body = client.get(f"/user/{user.username}/").content.decode()
    # the CSS-crop rendering: 125x93.75 box with the offset, oversized img
    assert 'class="avatar"' in body
    assert "width:125.0px;height:93.75px" in body
    assert "left:-62.5px;top:-46.88px" in body


def test_set_avatar_page_has_crop_ui(client):
    user = _make_user("avcropui", client=client)
    post = _post()
    body = client.get(f"/user/set_avatar/{post.id}/").content.decode()
    assert "js-image-crop" in body
    assert "js-image-crop--box" in body
    assert 'data-dir="nw"' in body and 'data-dir="se"' in body
    assert 'name="left"' in body and 'name="bottom"' in body
    assert "js-image-crop--preview" in body
    # no saved avatar yet: the form is pre-filled with zeros
    assert 'name="left" id="left" class="js-image-crop--coord" value="0"' in body


def test_set_avatar_page_prefills_saved_crop(client):
    user = _make_user("avprefill", client=client)
    post = _post(sample_width=800, sample_height=600)
    user.profile.avatar_post = post
    user.profile.avatar_left = 0.1
    user.profile.avatar_right = 0.6
    user.profile.avatar_top = 0.2
    user.profile.avatar_bottom = 0.8
    user.profile.save()
    body = client.get(f"/user/set_avatar/{post.id}/").content.decode()
    assert 'value="0.1"' in body
    assert 'value="0.6"' in body
    assert "Remove avatar" in body


def test_profile_shows_avatar_with_edit_and_remove(client):
    user = _make_user("avshow", client=client)
    post = _post()
    user.profile.avatar_post = post
    user.profile.save(update_fields=["avatar_post"])
    body = client.get(f"/user/{user.username}/").content.decode()
    assert 'class="avatar"' in body
    assert post.preview_url in body
    assert f"/user/set_avatar/{post.id}/" in body  # Edit link
    assert f"/user/remove_avatar/{user.id}/" in body  # Remove form


def test_profile_without_avatar_is_plain(client):
    user = _make_user("noavatar", client=client)
    body = client.get(f"/user/{user.username}/").content.decode()
    assert 'class="avatar"' not in body


def test_set_avatar_deleted_post_404(client):
    user = _make_user("avdel", client=client)
    post = _post(status=Post.STATUS_DELETED)
    resp = client.get(f"/user/set_avatar/{post.id}/")
    assert resp.status_code == 404


def test_avatar_hidden_when_post_deleted(client):
    user = _make_user("avhidelater", client=client)
    post = _post()
    user.profile.avatar_post = post
    user.profile.save(update_fields=["avatar_post"])
    post.status = Post.STATUS_DELETED
    post.save(update_fields=["status"])
    user.profile.refresh_from_db()
    assert not user.profile.has_avatar()
    body = client.get(f"/user/{user.username}/").content.decode()
    assert 'class="avatar"' not in body


def test_remove_avatar_self(client):
    user = _make_user("avrem", client=client)
    post = _post()
    user.profile.avatar_post = post
    user.profile.save(update_fields=["avatar_post"])
    resp = client.post(f"/user/remove_avatar/{user.id}/")
    assert resp.status_code == 302
    user.profile.refresh_from_db()
    assert user.profile.avatar_post_id is None


def test_remove_avatar_other_user_denied_for_member(client):
    owner = _make_user("avowner")
    post = _post()
    owner.profile.avatar_post = post
    owner.profile.save(update_fields=["avatar_post"])
    other = _make_user("avother", client=client)
    resp = client.post(f"/user/remove_avatar/{owner.id}/")
    assert resp.status_code == 403
    owner.profile.refresh_from_db()
    assert owner.profile.avatar_post_id == post.id


def test_remove_avatar_other_user_allowed_for_mod(client):
    owner = _make_user("avowner2")
    post = _post()
    owner.profile.avatar_post = post
    owner.profile.save(update_fields=["avatar_post"])
    mod = _make_user("avmod", level=LEVEL_MOD, client=client)
    resp = client.post(f"/user/remove_avatar/{owner.id}/")
    assert resp.status_code == 302
    owner.profile.refresh_from_db()
    assert owner.profile.avatar_post_id is None


def test_remove_avatar_requires_login(client):
    owner = _make_user("avnologin")
    resp = client.post(f"/user/remove_avatar/{owner.id}/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


def test_set_avatar_unknown_post_404(client):
    _make_user("av404", client=client)
    assert client.get("/user/set_avatar/999999/").status_code == 404


def test_post_options_include_set_avatar_link(client):
    _make_user("avlink", client=client)
    post = _post()
    body = client.get(f"/post/{post.id}/").content.decode()
    assert f"/user/set_avatar/{post.id}/" in body


def test_post_options_set_avatar_visible_when_logged_out(client):
    # Moebooru _options_panel renders the Set avatar link unconditionally
    # (unless deleted); anonymous clicks hit the login-required action.
    post = _post()
    body = client.get(f"/post/{post.id}/").content.decode()
    assert f'<li id="set-avatar"><a href="/user/set_avatar/{post.id}/">Set avatar</a></li>' in body


def test_comment_renders_author_avatar(client):
    commenter = _make_user("avcomment")
    post = _post()
    avatar_post = _post()
    commenter.profile.avatar_post = avatar_post
    commenter.profile.save(update_fields=["avatar_post"])
    Comment.objects.create(post=post, author=commenter, body="hello")
    body = client.get(f"/post/{post.id}/").content.decode()
    assert "comment-avatar-container" in body
    assert avatar_post.preview_url in body


def test_comment_without_avatar_has_no_container(client):
    commenter = _make_user("noavcomment")
    post = _post()
    Comment.objects.create(post=post, author=commenter, body="hello")
    body = client.get(f"/post/{post.id}/").content.decode()
    assert "comment-avatar-container" not in body


def test_forum_post_renders_creator_avatar(client):
    creator = _make_user("avforum")
    avatar_post = _post()
    creator.profile.avatar_post = avatar_post
    creator.profile.save(update_fields=["avatar_post"])
    topic = ForumPost.objects.create(
        title="Topic", body="Topic body", creator=creator
    )
    body = client.get(f"/forum/{topic.id}/").content.decode()
    assert "forum-avatar-container" in body
    assert avatar_post.preview_url in body


# ---------------------------------------------------------------------------
# User records
# ---------------------------------------------------------------------------


def _privileged(client: Client):
    return _make_user("recpriv", level=LEVEL_PRIVILEGED, client=client)


def test_record_index_public_and_empty(client):
    resp = client.get("/user_record/")
    assert resp.status_code == 200
    assert "No records" in resp.content.decode()


def test_record_index_requires_user_for_filter(client):
    resp = client.get("/user_record/?user_id=999999")
    assert resp.status_code == 404


def test_record_create_requires_login(client):
    target = _make_user("rectarget1")
    resp = client.post(
        "/user_record/create/",
        {"user_id": target.id, "is_positive": "1", "comment": "great"},
    )
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]
    assert UserRecord.objects.count() == 0


def test_record_create_denied_for_member(client):
    member = _make_user("rectarget2", client=client)
    target = _make_user("rectarget3")
    resp = client.post(
        "/user_record/create/",
        {"user_id": target.id, "is_positive": "1", "comment": "great"},
    )
    assert resp.status_code == 403
    assert UserRecord.objects.count() == 0


def test_record_create_positive_and_negative(client):
    priv = _privileged(client)
    target = _make_user("rectarget4")
    resp = client.post(
        "/user_record/create/",
        {"user_id": target.id, "is_positive": "1", "comment": "helpful"},
    )
    assert resp.status_code == 302
    assert resp["Location"] == f"/user_record/?user_id={target.id}"
    resp = client.post(
        "/user_record/create/",
        {"user_id": target.id, "comment": "rude"},
    )
    assert resp.status_code == 302
    records = list(UserRecord.objects.filter(user=target).order_by("id"))
    assert [r.is_positive for r in records] == [True, False]
    assert all(r.record_by_id == priv.id for r in records)


def test_record_cannot_record_self(client):
    priv = _privileged(client)
    resp = client.post(
        "/user_record/create/",
        {"user_id": priv.id, "is_positive": "1", "comment": "me?"},
    )
    assert resp.status_code == 400
    assert "cannot create a record for yourself" in resp.content.decode()
    assert UserRecord.objects.count() == 0


def test_record_create_get_renders_form(client):
    priv = _privileged(client)
    target = _make_user("rectarget5")
    resp = client.get(f"/user_record/create/?user_id={target.id}")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Add record for" in body
    assert f'name="user_id" value="{target.id}"' in body


def test_record_profile_row_net_count(client):
    priv = _privileged(client)
    target = _make_user("recnet")
    for is_pos in (True, True, False):
        client.post(
            "/user_record/create/",
            {"user_id": target.id, **({"is_positive": "1"} if is_pos else {})},
        )
    body = client.get(f"/user/{target.username}/").content.decode()
    # 2 positive - 1 negative = 1, followed by the Add record link
    assert "<strong>Record</strong>" in body
    assert (
        f'1\n        (<a href="/user_record/?user_id={target.id}">Add record</a>)'
    ) in body


def test_record_profile_row_none_when_empty(client):
    _make_user("recnone", client=client)
    body = client.get("/user/recnone/").content.decode()
    assert "<strong>Record</strong>" in body
    assert "None" in body.split("<strong>Record</strong>")[1][:80]


def test_record_index_lists_records_with_delete_for_reporter(client):
    priv = _privileged(client)
    target = _make_user("reclist")
    client.post(
        "/user_record/create/",
        {"user_id": target.id, "is_positive": "1", "comment": "solid work"},
    )
    record = UserRecord.objects.get(user=target)
    body = client.get(f"/user_record/?user_id={target.id}").content.decode()
    assert "solid work" in body
    assert "reclist" in body
    assert "recpriv" in body
    # the reporter sees the delete form
    assert f'name="id" value="{record.id}"' in body
    assert "#3465a4" in body  # positive marker colour


def test_record_index_all_records_links_user_to_profile(client):
    priv = _privileged(client)
    target = _make_user("recall")
    client.post(
        "/user_record/create/",
        {"user_id": target.id, "comment": "negative"},
    )
    body = client.get("/user_record/").content.decode()
    assert 'href="/user_record/?user_id=%d"' % target.id in body
    assert "#cc0000" in body  # negative marker colour


def test_record_delete_by_reporter(client):
    priv = _privileged(client)
    target = _make_user("recdel1")
    client.post(
        "/user_record/create/",
        {"user_id": target.id, "is_positive": "1", "comment": "x"},
    )
    record = UserRecord.objects.get(user=target)
    resp = client.post("/user_record/delete/", {"id": record.id, "user_id": target.id})
    assert resp.status_code == 302
    assert not UserRecord.objects.filter(id=record.id).exists()


def test_record_delete_by_mod(client):
    priv = _privileged(client)
    target = _make_user("recdel2")
    client.post(
        "/user_record/create/",
        {"user_id": target.id, "comment": "x"},
    )
    record = UserRecord.objects.get(user=target)
    mod = _make_user("recmod", level=LEVEL_MOD, client=client)
    resp = client.post("/user_record/delete/", {"id": record.id})
    assert resp.status_code == 302
    assert not UserRecord.objects.filter(id=record.id).exists()


def test_record_delete_denied_for_other_members(client):
    priv = _privileged(client)
    target = _make_user("recdel3")
    client.post(
        "/user_record/create/",
        {"user_id": target.id, "comment": "x"},
    )
    record = UserRecord.objects.get(user=target)
    stranger = _make_user("recstranger", client=client)
    resp = client.post("/user_record/delete/", {"id": record.id})
    assert resp.status_code == 403
    assert UserRecord.objects.filter(id=record.id).exists()


def test_record_delete_unknown_id_404(client):
    _make_user("rec404", client=client)
    assert client.post("/user_record/delete/", {"id": 999999}).status_code == 404


def test_record_index_filters_by_user(client):
    priv = _privileged(client)
    a = _make_user("recfa")
    b = _make_user("recfb")
    client.post("/user_record/create/", {"user_id": a.id, "comment": "for a"})
    client.post("/user_record/create/", {"user_id": b.id, "comment": "for b"})
    body = client.get(f"/user_record/?user_id={a.id}").content.decode()
    assert "for a" in body
    assert "for b" not in body


# ---------------------------------------------------------------------------
# remove_avatar — banned / anonymous viewers
# ---------------------------------------------------------------------------

def test_remove_avatar_banned_user_denied(client):
    """A banned user can't clear an avatar: the ban does not demote the
    level, and the ban check (decorator + guard) must stop it."""
    from booru_core.models import Ban

    viewer = _make_user("banavatar", LEVEL_MEMBER, client)
    post = _post(creator=viewer)
    viewer.profile.avatar_post = post
    viewer.profile.save(update_fields=["avatar_post"])
    Ban.objects.create(user=viewer, reason="test", banned_by=None)
    resp = client.post(f"/user/remove_avatar/{viewer.id}/")
    assert resp.status_code == 403
    viewer.profile.refresh_from_db()
    assert viewer.profile.avatar_post_id == post.id
