"""
Tests for the admin user tools (Moebooru ``admin#edit_user`` /
``admin#reset_password`` ports).

Covers access control (anonymous → login redirect, member/mod → 403,
admin → 200), the level select (only levels above Blocked), the edit_user
save (level change + notice, unknown user, invalid level) and the
reset_password flow (fresh random password works, old one doesn't, unknown
user notice).
"""
from __future__ import annotations

import re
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
    UserProfile,
)

User = get_user_model()


@pytest.fixture
def client(db):
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER) -> User:
    user = User.objects.create_user(username=username, password="pw12345!")
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _login_admin(client) -> str:
    name = "admin1"
    _make_user(name, LEVEL_ADMIN)
    client.login(username=name, password="pw12345!")
    return name


def _notice(resp) -> str:
    query = urlparse(resp["Location"]).query
    values = parse_qs(query).get("notice")
    return values[0] if values else ""


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["/admin/", "/admin/index/", "/admin/edit_user/", "/admin/reset_password/"],
)
def test_anonymous_goes_to_login(client, path):
    resp = client.get(path)
    assert resp.status_code == 302
    assert resp["Location"].startswith("/login/?url=")


@pytest.mark.parametrize("level", [LEVEL_MEMBER, LEVEL_PRIVILEGED, LEVEL_CONTRIBUTOR,
                                   LEVEL_JANITOR, LEVEL_MOD])
@pytest.mark.parametrize(
    "path",
    ["/admin/", "/admin/index/", "/admin/edit_user/", "/admin/reset_password/"],
)
def test_non_admin_gets_403(client, path, level):
    _make_user("someone", level)
    client.login(username="someone", password="pw12345!")
    assert client.get(path).status_code == 403


# ---------------------------------------------------------------------------
# admin#index — the dashboard
# ---------------------------------------------------------------------------


class TestAdminIndex:
    def test_both_routes_render(self, client):
        _login_admin(client)
        for path in ("/admin/", "/admin/index/"):
            resp = client.get(path)
            assert resp.status_code == 200

    def test_links_to_the_admin_tools(self, client):
        _login_admin(client)
        body = client.get("/admin/").content.decode()
        assert 'href="/admin/edit_user/">Edit User</a>' in body
        assert 'href="/admin/reset_password/">Reset Password</a>' in body

    def test_bare_admin_url_301s_to_slashed(self, client):
        # Moebooru routes get "admin" (no slash); Django's APPEND_SLASH
        # redirects to the registered /admin/
        _login_admin(client)
        resp = client.get("/admin", follow=False)
        assert resp.status_code == 301
        assert resp["Location"].endswith("/admin/")



# ---------------------------------------------------------------------------
# admin#edit_user
# ---------------------------------------------------------------------------


def test_edit_user_form_lists_levels_above_blocked(client):
    _login_admin(client)
    body = client.get("/admin/edit_user/").content.decode()
    assert 'action="/admin/edit_user/"' in body
    for level, label in [
        (LEVEL_MEMBER, "Member"), (LEVEL_PRIVILEGED, "Privileged"),
        (LEVEL_CONTRIBUTOR, "Contributor"), (LEVEL_JANITOR, "Janitor"),
        (LEVEL_MOD, "Mod"), (LEVEL_ADMIN, "Admin"),
    ]:
        assert f'<option value="{level}">{label} ({level})</option>' in body
    # Unactivated (0) and Blocked (10) are not assignable
    assert 'value="0"' not in body
    assert 'value="10"' not in body


def test_edit_user_updates_level(client):
    _login_admin(client)
    target = _make_user("target", LEVEL_MEMBER)
    resp = client.post("/admin/edit_user/",
                       {"user[name]": "target", "user[level]": str(LEVEL_MOD)})
    assert resp.status_code == 302
    assert _notice(resp) == "User updated"
    target.profile.refresh_from_db()
    assert target.profile.level == LEVEL_MOD


def test_edit_user_lookup_is_case_insensitive(client):
    _login_admin(client)
    target = _make_user("MiXeD", LEVEL_MEMBER)
    resp = client.post("/admin/edit_user/",
                       {"user[name]": "mixed", "user[level]": str(LEVEL_JANITOR)})
    assert _notice(resp) == "User updated"
    target.profile.refresh_from_db()
    assert target.profile.level == LEVEL_JANITOR


def test_edit_user_unknown_user(client):
    _login_admin(client)
    resp = client.post("/admin/edit_user/",
                       {"user[name]": "ghost", "user[level]": str(LEVEL_MOD)})
    assert resp.status_code == 302
    assert _notice(resp) == "User not found"


def test_edit_user_invalid_level_renders_error(client):
    _login_admin(client)
    target = _make_user("target2", LEVEL_MEMBER)
    resp = client.post("/admin/edit_user/",
                       {"user[name]": "target2", "user[level]": "10"})
    assert resp.status_code == 200
    assert "Invalid level selected." in resp.content.decode()
    target.profile.refresh_from_db()
    assert target.profile.level == LEVEL_MEMBER


# ---------------------------------------------------------------------------
# admin#reset_password
# ---------------------------------------------------------------------------


def test_reset_password_renders_form(client):
    _login_admin(client)
    body = client.get("/admin/reset_password/").content.decode()
    assert "<h4>Reset Password</h4>" in body
    assert 'action="/admin/reset_password/"' in body
    assert 'name="user[name]"' in body
    assert "Reset" in body


def test_reset_password_sets_new_random_password(client):
    _login_admin(client)
    target = _make_user("target3", LEVEL_MEMBER)
    resp = client.post("/admin/reset_password/", {"user[name]": "target3"})
    # success renders the form page (200) with the throwaway password in
    # the body only — a redirect Location would leak it to the access
    # log and to the Referer of any same-origin request made from that
    # page
    assert resp.status_code == 200
    assert "Location" not in resp
    body = resp.content.decode()
    match = re.search(r"Password reset to ([A-Za-z0-9]+)", body)
    assert match
    new_password = match.group(1)
    assert len(new_password) == 16  # 6 consonant-vowel pairs + 4 digits

    # the new password works, the old one no longer does
    target.refresh_from_db()
    assert target.check_password(new_password)
    assert not target.check_password("pw12345!")
    assert client.login(username="target3", password=new_password)


def test_reset_password_unknown_user(client):
    _login_admin(client)
    resp = client.post("/admin/reset_password/", {"user[name]": "ghost"})
    assert resp.status_code == 302
    assert _notice(resp) == "That account does not exist"
