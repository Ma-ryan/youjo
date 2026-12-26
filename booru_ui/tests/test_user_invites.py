"""
Tests for /user/invites (Moebooru ``user#invites`` port).

A janitor+ vouches for an existing member: the member's level is raised to
at most Contributor and the inviter spends one admin-maintained invite.
Inviting *to* Contributor also approves the inviter's own pending posts.
A negative record filed by a mod+ blocks the invite for everyone but an
admin.
"""
from __future__ import annotations

import uuid
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_CONTRIBUTOR,
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    Flag,
    Post,
    PostVote,
    UserRecord,
    UserProfile,
)

User = get_user_model()

pytestmark = pytest.mark.django_db

PASSWORD = "pw12345!"


@pytest.fixture
def client(db):
    return Client()


def _make_user(name: str, level: int = LEVEL_MEMBER) -> User:
    user = User.objects.create_user(username=name, password=PASSWORD)
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _login(client: Client, name: str) -> None:
    assert client.login(username=name, password=PASSWORD)


def _notice(resp) -> str:
    query = urlparse(resp["Location"]).query
    values = parse_qs(query).get("notice")
    return values[0] if values else ""


def _post_invite(client: Client, name: str, level) -> None:
    return client.post(
        "/user/invites/",
        {"member[name]": name, "member[level]": str(level)},
    )


def _pending_post(creator, *, flag: bool = False) -> Post:
    post = Post.objects.create(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=1024,
        width=800,
        height=600,
        status=Post.STATUS_PENDING,
        cached_tags="tagme",
        tag_array=["tagme"],
        creator=creator,
    )
    if flag:
        Flag.objects.create(post=post, user=creator, reason="held")
    return post


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------


def test_anonymous_redirected_to_login(client):
    resp = client.get("/user/invites/")
    assert resp.status_code == 302
    assert resp["Location"] == "/login/?url=/user/invites/"


def test_member_denied(client):
    _make_user("plain")
    _login(client, "plain")
    resp = client.get("/user/invites/")
    assert resp.status_code == 403
    assert "Access denied." in resp.content.decode()


def test_member_post_denied(client):
    _make_user("plain")
    _login(client, "plain")
    resp = _post_invite(client, "plain", LEVEL_CONTRIBUTOR)
    assert resp.status_code == 403


def test_janitor_allowed(client):
    _make_user("jan", LEVEL_JANITOR)
    _login(client, "jan")
    assert client.get("/user/invites/").status_code == 200


# ---------------------------------------------------------------------------
# GET: page layout
# ---------------------------------------------------------------------------


def test_page_renders_form_and_sections(client):
    _make_user("jan", LEVEL_JANITOR)
    _login(client, "jan")
    body = client.get("/user/invites/").content.decode()
    assert "<h4>Invites</h4>" in body
    assert (
        "You can vouch for existing members and invite them "
        "to contributor status." in body
    )
    assert "<h6>Invite User</h6>" in body
    assert 'action="/user/invites/" method="post"' in body
    assert 'name="member[name]"' in body
    assert 'name="member[level]"' in body
    assert '<option value="33">Contributor (33)</option>' in body
    assert '<option value="30">Privileged (30)</option>' in body
    assert "<h6>Current Invites</h6>" in body
    assert "These are the users you have invited so far." in body
    assert "<th>User</th>" in body
    assert "<th>Posts</th>" in body
    assert "<th>Favorites</th>" in body


# ---------------------------------------------------------------------------
# POST: invite flow
# ---------------------------------------------------------------------------


def test_invite_spends_invite_and_raises_level(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    target = _make_user("target")
    UserProfile.objects.filter(user=jan).update(invite_count=2)
    jan.profile.refresh_from_db()
    _login(client, "jan")

    resp = _post_invite(client, "target", LEVEL_CONTRIBUTOR)
    assert resp.status_code == 302
    assert _notice(resp) == "User was invited"

    target.profile.refresh_from_db()
    jan.profile.refresh_from_db()
    assert target.profile.level == LEVEL_CONTRIBUTOR
    assert target.profile.invited_by_id == jan.id
    assert jan.profile.invite_count == 1


def test_invite_name_lookup_is_case_insensitive(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    target = _make_user("Target")
    UserProfile.objects.filter(user=jan).update(invite_count=1)
    _login(client, "jan")

    resp = _post_invite(client, "tArGeT", LEVEL_CONTRIBUTOR)
    assert _notice(resp) == "User was invited"
    target.profile.refresh_from_db()
    assert target.profile.level == LEVEL_CONTRIBUTOR


def test_no_invites(client):
    jan = _make_user("jan", LEVEL_JANITOR)  # invite_count 0
    target = _make_user("target")
    _login(client, "jan")

    resp = _post_invite(client, "target", LEVEL_CONTRIBUTOR)
    assert resp.status_code == 302
    assert _notice(resp) == "You have no invites for use"
    target.profile.refresh_from_db()
    assert target.profile.level == LEVEL_MEMBER
    assert target.profile.invited_by_id is None


def test_unknown_account(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    UserProfile.objects.filter(user=jan).update(invite_count=1)
    _login(client, "jan")

    resp = _post_invite(client, "nobody", LEVEL_CONTRIBUTOR)
    assert _notice(resp) == "Account not found"
    jan.profile.refresh_from_db()
    assert jan.profile.invite_count == 1  # not spent


def test_level_capped_at_contributor(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    target = _make_user("target")
    UserProfile.objects.filter(user=jan).update(invite_count=2)
    _login(client, "jan")

    _post_invite(client, "target", LEVEL_ADMIN)  # 50 — hand-crafted
    target.profile.refresh_from_db()
    assert target.profile.level == LEVEL_CONTRIBUTOR


def test_invite_level_must_strictly_raise(client):
    """A crafted level can no longer pass through unchecked: the Moebooru
    ``level.to_i`` quirk let a hand-crafted form demote a janitor/mod to
    0 (or no-op at the invitee's own level). An invite must strictly
    raise the invitee — everything else is rejected without spending an
    invite."""
    jan = _make_user("jan", LEVEL_JANITOR)
    target = _make_user("target")
    UserProfile.objects.filter(user=jan).update(invite_count=2)
    _login(client, "jan")

    # same level → rejected, level untouched
    _post_invite(client, "target", LEVEL_MEMBER)
    target.profile.refresh_from_db()
    assert target.profile.level == LEVEL_MEMBER

    # garbage level (to_i → 0) → rejected (the old parity quirk)
    _post_invite(client, "target", "abc")
    target.profile.refresh_from_db()
    assert target.profile.level == LEVEL_MEMBER

    jan.profile.refresh_from_db()
    assert jan.profile.invite_count == 2


def test_privileged_invite_does_not_approve_inviter_posts(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    target = _make_user("target")
    post = _pending_post(jan)
    UserProfile.objects.filter(user=jan).update(invite_count=1)
    _login(client, "jan")

    resp = _post_invite(client, "target", LEVEL_PRIVILEGED)
    assert _notice(resp) == "User was invited"
    post.refresh_from_db()
    assert post.status == Post.STATUS_PENDING
    assert post.approver_id is None


def test_contributor_invite_approves_inviter_pending_posts(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    target = _make_user("target")
    flagged = _pending_post(jan, flag=True)
    plain = _pending_post(jan)
    # another user's pending post must stay untouched
    other = _make_user("other", LEVEL_JANITOR)
    other_post = _pending_post(other)
    UserProfile.objects.filter(user=jan).update(invite_count=1)
    _login(client, "jan")

    resp = _post_invite(client, "target", LEVEL_CONTRIBUTOR)
    assert _notice(resp) == "User was invited"

    for post in (flagged, plain):
        post.refresh_from_db()
        assert post.status == Post.STATUS_ACTIVE
        assert post.approver_id == jan.id
    flagged.flag_detail.refresh_from_db()
    assert flagged.flag_detail.is_resolved is True
    other_post.refresh_from_db()
    assert other_post.status == Post.STATUS_PENDING


def test_post_without_member_redirects_quietly(client):
    _make_user("jan", LEVEL_JANITOR)
    _login(client, "jan")
    resp = client.post("/user/invites/")
    assert resp.status_code == 302
    assert resp["Location"] == "/user/invites/"


# ---------------------------------------------------------------------------
# POST: negative records
# ---------------------------------------------------------------------------


def _negative_record(target, reporter):
    UserRecord.objects.create(
        user=target, record_by=reporter, is_positive=False, comment="bad"
    )


def test_negative_record_blocks_janitor(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    mod = _make_user("mod", LEVEL_MOD)
    target = _make_user("target")
    _negative_record(target, mod)
    UserProfile.objects.filter(user=jan).update(invite_count=1)
    _login(client, "jan")

    resp = _post_invite(client, "target", LEVEL_CONTRIBUTOR)
    assert _notice(resp) == (
        "This use has a negative record and must be invited by an admin"
    )
    target.profile.refresh_from_db()
    jan.profile.refresh_from_db()
    assert target.profile.level == LEVEL_MEMBER
    assert target.profile.invited_by_id is None
    assert jan.profile.invite_count == 1  # not spent


def test_admin_can_invite_past_negative_record(client):
    admin = _make_user("boss", LEVEL_ADMIN)
    mod = _make_user("mod", LEVEL_MOD)
    target = _make_user("target")
    _negative_record(target, mod)
    UserProfile.objects.filter(user=admin).update(invite_count=1)
    _login(client, "boss")

    resp = _post_invite(client, "target", LEVEL_CONTRIBUTOR)
    assert _notice(resp) == "User was invited"
    target.profile.refresh_from_db()
    assert target.profile.level == LEVEL_CONTRIBUTOR
    assert target.profile.invited_by_id == admin.id


def test_negative_record_by_member_does_not_block(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    member = _make_user("member", LEVEL_MEMBER)
    target = _make_user("target")
    _negative_record(target, member)  # reporter below Mod
    UserProfile.objects.filter(user=jan).update(invite_count=1)
    _login(client, "jan")

    resp = _post_invite(client, "target", LEVEL_CONTRIBUTOR)
    assert _notice(resp) == "User was invited"


def test_positive_record_does_not_block(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    mod = _make_user("mod", LEVEL_MOD)
    target = _make_user("target")
    UserRecord.objects.create(
        user=target, record_by=mod, is_positive=True, comment="good"
    )
    UserProfile.objects.filter(user=jan).update(invite_count=1)
    _login(client, "jan")

    resp = _post_invite(client, "target", LEVEL_CONTRIBUTOR)
    assert _notice(resp) == "User was invited"


# ---------------------------------------------------------------------------
# GET: current invites list
# ---------------------------------------------------------------------------


def test_current_invites_lists_users_with_counts(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    UserProfile.objects.filter(user=jan).update(invite_count=2)
    zed = _make_user("Zed")
    ann = _make_user("ann")
    _login(client, "jan")
    _post_invite(client, "Zed", LEVEL_PRIVILEGED)
    _post_invite(client, "ann", LEVEL_CONTRIBUTOR)

    ann_post = Post.objects.create(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=1024,
        width=800,
        height=600,
        status=Post.STATUS_ACTIVE,
        cached_tags="tagme",
        tag_array=["tagme"],
        creator=ann,
    )
    PostVote.objects.create(post=ann_post, user=ann, score=3)

    body = client.get("/user/invites/").content.decode()
    # case-insensitive order: ann before Zed
    assert body.index('/user/ann/') < body.index('/user/Zed/')
    # ann: 1 post (any status counts), 1 favourite
    assert '<a href="/?tags=user%3Aann">1</a>' in body
    assert (
        '<a href="/?tags=vote%3A3%3Aann%20order%3Avote">1</a>' in body
    )
    # zed: nothing
    assert '<a href="/?tags=user%3AZed">0</a>' in body
    assert (
        '<a href="/?tags=vote%3A3%3AZed%20order%3Avote">0</a>' in body
    )


def test_current_invites_only_shows_own(client):
    jan = _make_user("jan", LEVEL_JANITOR)
    other = _make_user("other", LEVEL_JANITOR)
    target = _make_user("target")
    UserProfile.objects.filter(user=other).update(invite_count=1)
    _login(client, "other")
    _post_invite(client, "target", LEVEL_CONTRIBUTOR)

    _login(client, "jan")
    body = client.get("/user/invites/").content.decode()
    assert "/user/target/" not in body
