"""
Tests for user blocking (Moebooru ``user#block`` / ``#unblock`` port):
revives the Ban system (model/login-refusal/profile-notice/dmail rules
pre-existed; nothing created or removed Ban rows). Covers the ban form
(GET/POST), duration semantics (days, blank = permanent), the
moderator-cannot-be-banned guard, the unblock checkbox flow, the
blocked-users page wiring, and the end-to-end effect (a user banned
through the form is refused at login and on protected pages).
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from urllib.parse import unquote

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_CONTRIBUTOR,
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    Ban,
    UserProfile,
)

User = get_user_model()


@pytest.fixture
def client():
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER) -> User:
    user = User.objects.create_user(username=username, password="pw12345!")
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _login(client, username: str) -> bool:
    return client.login(username=username, password="pw12345!")


# ---------------------------------------------------------------------------
# Permissions (Moebooru before_action :mod_only)
# ---------------------------------------------------------------------------


class TestPermissions:
    def test_anonymous_redirected(self, client, db):
        u = _make_user("target")
        resp = client.get(f"/user/block/{u.id}/")
        assert resp.status_code == 302
        assert resp.url.startswith("/login/")
        resp = client.post("/user/unblock/")
        assert resp.status_code == 302
        assert resp.url.startswith("/login/")

    def test_below_mod_denied(self, client, db):
        u = _make_user("target")
        for i, level in enumerate((LEVEL_MEMBER, LEVEL_JANITOR)):
            name = f"low{i}"
            _make_user(name, level)
            _login(client, name)
            assert client.get(f"/user/block/{u.id}/").status_code == 403
            assert client.post("/user/unblock/").status_code == 403
            client.logout()

    def test_mod_allowed(self, client, db):
        u = _make_user("target")
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        assert client.get(f"/user/block/{u.id}/").status_code == 200
        assert client.get("/user/blocked/").status_code == 200


# ---------------------------------------------------------------------------
# user#block
# ---------------------------------------------------------------------------


class TestBlock:
    def test_get_renders_form(self, client, db):
        u = _make_user("target")
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        body = client.get(f"/user/block/{u.id}/").content.decode()
        assert f"/user/{u.username}/" in body
        assert 'name="ban[reason]"' in body
        assert 'name="ban[duration]"' in body
        assert "permanent" in body  # placeholder: blank = permanent

    def test_unknown_user_404(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        assert client.get("/user/block/999999/").status_code == 404

    def test_create_ban_with_duration(self, client, db):
        u = _make_user("target")
        mod = _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        before = timezone.now()
        resp = client.post(f"/user/block/{u.id}/", {
            "ban[reason]": "spam",
            "ban[duration]": "7",
        })
        assert resp.status_code == 302
        assert unquote(resp.url) == "/user/blocked/?notice=User target blocked."
        ban = Ban.objects.get()
        assert ban.user_id == u.id
        assert ban.reason == "spam"
        assert ban.banned_by_id == mod.id
        assert ban.expires_at is not None
        # 7 days out, give or take a few minutes
        delta = (ban.expires_at - before).total_seconds()
        assert 7 * 86400 - 600 < delta < 7 * 86400 + 600
        assert ban.is_active()

    def test_blank_duration_is_permanent(self, client, db):
        u = _make_user("target")
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        client.post(f"/user/block/{u.id}/", {
            "ban[reason]": "",
            "ban[duration]": "",
        })
        ban = Ban.objects.get()
        assert ban.expires_at is None
        assert ban.reason == ""
        assert ban.is_active()

    def test_invalid_duration_rejected(self, client, db):
        u = _make_user("target")
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        resp = client.post(f"/user/block/{u.id}/", {
            "ban[reason]": "spam",
            "ban[duration]": "forever",
        })
        assert resp.status_code == 200  # form re-rendered
        assert "Invalid duration" in resp.content.decode()
        assert Ban.objects.count() == 0

    def test_moderators_cannot_be_banned(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        for level, name in ((LEVEL_MOD, "modtarget"), (LEVEL_ADMIN, "admtarget")):
            target = _make_user(name, level)
            resp = client.post(f"/user/block/{target.id}/", {
                "ban[reason]": "spam",
                "ban[duration]": "",
            })
            assert resp.status_code == 200
            assert "can not ban other moderators" in resp.content.decode()
            assert Ban.objects.count() == 0

    def test_contributor_can_be_banned(self, client, db):
        target = _make_user("contrib", LEVEL_CONTRIBUTOR)
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        resp = client.post(f"/user/block/{target.id}/", {
            "ban[reason]": "griefing",
            "ban[duration]": "",
        })
        assert resp.status_code == 302
        assert Ban.objects.filter(user=target).count() == 1

    def test_banned_user_refused_at_login(self, client, db):
        target = _make_user("target")
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        client.post(f"/user/block/{target.id}/", {
            "ban[reason]": "spam",
            "ban[duration]": "",
        })
        client.logout()
        resp = client.post("/login/", {
            "user[name]": "target",
            "user[password]": "pw12345!",
        })
        assert resp.status_code == 200
        assert "This account is blocked." in resp.content.decode()

    def test_banned_user_gets_403_on_protected_pages(self, client, db):
        target = _make_user("target")
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        client.post(f"/user/block/{target.id}/", {
            "ban[reason]": "",
            "ban[duration]": "",
        })
        client.logout()
        # re-login is refused (above); an established session is refused
        # by the level decorators' ban check (force_login bypasses the
        # login view, not the per-request decorator)
        client.force_login(target)
        assert client.get("/post/moderate/").status_code == 403
        assert client.get("/upload/").status_code == 403


# ---------------------------------------------------------------------------
# user#unblock + the blocked-users page
# ---------------------------------------------------------------------------


class TestUnblock:
    def test_get_redirects_to_blocked(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        resp = client.get("/user/unblock/")
        assert resp.status_code == 302
        assert resp.url == "/user/blocked/"

    def test_unblocks_checked_users(self, client, db):
        a = _make_user("usera")
        b = _make_user("userb")
        _make_user("mod", LEVEL_MOD)
        Ban.objects.create(user=a, reason="a")
        Ban.objects.create(user=b, reason="b")
        _login(client, "mod")
        resp = client.post("/user/unblock/", {f"user[{a.id}]": "1"})
        assert resp.status_code == 302
        assert unquote(resp.url).startswith("/user/blocked/?notice=")
        assert Ban.objects.filter(user=a).count() == 0
        assert Ban.objects.filter(user=b).count() == 1

    def test_unblock_removes_all_bans_per_user(self, client, db):
        a = _make_user("usera")
        _make_user("mod", LEVEL_MOD)
        Ban.objects.create(user=a, reason="first")
        Ban.objects.create(user=a, reason="second")
        _login(client, "mod")
        resp = client.post("/user/unblock/", {f"user[{a.id}]": "1"})
        assert "2 bans removed" in unquote(resp.url)
        assert Ban.objects.count() == 0

    def test_no_checkboxes_no_bans_removed(self, client, db):
        a = _make_user("usera")
        _make_user("mod", LEVEL_MOD)
        Ban.objects.create(user=a, reason="x")
        _login(client, "mod")
        client.post("/user/unblock/", {})
        assert Ban.objects.count() == 1

    def test_blocked_page_renders_form_and_checkboxes(self, client, db):
        a = _make_user("usera")
        _make_user("mod", LEVEL_MOD)
        Ban.objects.create(user=a, reason="spam", banned_by=None)
        _login(client, "mod")
        body = client.get("/user/blocked/").content.decode()
        assert 'name="user[%d]"' % a.id in body
        assert 'action="/user/unblock/"' in body
        assert "Unblock" in body
        assert "spam" in body
        assert "never" in body  # permanent ban

    def test_blocked_page_notice(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        body = client.get("/user/blocked/?notice=User+x+blocked.").content.decode()
        assert "User x blocked." in body


# ---------------------------------------------------------------------------
# The Ban link on the user page (mod+ viewers)
# ---------------------------------------------------------------------------


class TestBanLink:
    def test_mod_sees_ban_link(self, client, db):
        _make_user("target")
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        body = client.get("/user/target/").content.decode()
        assert 'href="/user/block/' in body

    def test_member_does_not(self, client, db):
        _make_user("target")
        _make_user("member")
        _login(client, "member")
        body = client.get("/user/target/").content.decode()
        assert 'href="/user/block/' not in body

    def test_ban_link_works_round_trip(self, client, db):
        """Click path: user page → Ban link → form → submit → blocked page."""
        target = _make_user("target")
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        body = client.get("/user/target/").content.decode()
        assert f'href="/user/block/{target.id}/"' in body
        resp = client.post(f"/user/block/{target.id}/", {
            "ban[reason]": "test",
            "ban[duration]": "1",
        })
        assert resp.status_code == 302
        body = client.get("/user/blocked/").content.decode()
        assert "test" in body
        # profile page shows the reason (pre-existing behaviour)
        body = client.get("/user/target/").content.decode()
        assert "reason: test" in body
