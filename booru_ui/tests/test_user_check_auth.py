"""
Tests for the login-popup JSON endpoints (Moebooru ``user#check``,
``user#authenticate``, ``user#autocomplete_name`` ports): the credential
check that the JS login popup fires (unknown-user / wrong-password /
success + session establishment), the logged-in "save session and hand
back the redirect target" step, and username completion.

youjo modernizations asserted here: ``user_check`` never returns a
``pass_hash`` (PBKDF2 hash must not be served), and ``user_authenticate``
rejects protocol-relative ``//`` redirect targets in addition to
Moebooru's leading-``/`` check.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import LEVEL_MEMBER, Ban, UserProfile

User = get_user_model()

pytestmark = pytest.mark.django_db


@pytest.fixture
def client():
    return Client()


def _make_user(
    username: str,
    level: int = LEVEL_MEMBER,
    email: str | None = None,
    use_browser: bool | None = None,
) -> User:
    user = User.objects.create_user(
        username=username, password="pw12345!", email=email
    )
    UserProfile.objects.filter(user=user).update(level=level)
    if use_browser is not None:
        UserProfile.objects.filter(user=user).update(use_browser=use_browser)
    user.profile.refresh_from_db()
    return user


def _login(client, username: str) -> None:
    client.login(username=username, password="pw12345!")


def _check(client, username: str, password: str = "pw12345!") -> dict:
    resp = client.post(
        "/user/check/", {"username": username, "password": password}
    )
    assert resp.status_code == 200
    return resp.json()


# ---------------------------------------------------------------------------
# /user/check/ — the login-popup credential check
# ---------------------------------------------------------------------------


class TestUserCheck:
    def test_get_is_404(self, client):
        # Moebooru route: post "user/check" — no GET route
        assert client.get("/user/check/").status_code == 404
        assert client.get("/user/check.json").status_code == 404

    def test_json_path_variant(self, client):
        # Moebooru's JS posts to /user/check.json (user.js checkXhr)
        user = _make_user("jsuser")
        resp = client.post(
            "/user/check.json",
            {"username": "jsuser", "password": "pw12345!"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["response"] == "success"
        assert data["id"] == user.id

    def test_unknown_user(self, client):
        _make_user("existing")
        data = _check(client, "no-such-user")
        assert data["response"] == "unknown-user"
        assert data["exists"] is False
        assert data["name"] == "no-such-user"
        assert data["success"] is True
        # unknown user → no id, no session, no hash
        assert "id" not in data
        assert "user_info" not in data
        assert "pass_hash" not in data
        assert client.get("/account/").status_code == 200
        assert "You are not logged in." in client.get(
            "/account/").content.decode()

    def test_wrong_password(self, client):
        user = _make_user("alice", email="alice@example.com")
        data = _check(client, "alice", password="nope")
        assert data["response"] == "wrong-password"
        assert data["exists"] is True
        assert data["id"] == user.id
        assert data["name"] == "alice"
        # email present → no_email False (returned even on failure,
        # "for UI cosmetics")
        assert data["no_email"] is False
        # wrong password → no session established
        assert "You are not logged in." in client.get(
            "/account/").content.decode()

    def test_success_establishes_session(self, client):
        user = _make_user("bob")
        data = _check(client, "bob")
        assert data["response"] == "success"
        assert data["success"] is True
        assert data["exists"] is True
        assert data["id"] == user.id
        assert data["name"] == "bob"
        assert data["no_email"] is True
        # Moebooru user_info_cookie: "id;level;use_browser" (default use_browser=0)
        assert data["user_info"] == f"{user.id};{LEVEL_MEMBER};0"
        # no PBKDF2 hash is ever served
        assert "pass_hash" not in data
        # session established → account page is no longer anonymous
        html = client.get("/account/").content.decode()
        assert "You are not logged in." not in html
        assert "bob" in html

    def test_case_insensitive_lookup(self, client):
        _make_user("MiXeD_Case")
        data = _check(client, "mixed_case")
        assert data["response"] == "success"
        assert data["name"] == "MiXeD_Case"

    def test_user_info_use_browser_true(self, client):
        user = _make_user("carol_browser", use_browser=True)
        data = _check(client, "carol_browser")
        assert data["user_info"] == f"{user.id};{LEVEL_MEMBER};1"

    def test_user_info_use_browser_false(self, client):
        user = _make_user("carol", use_browser=False)
        data = _check(client, "carol")
        assert data["user_info"] == f"{user.id};{LEVEL_MEMBER};0"

    def test_blocked_user_check_refused_and_no_session(
        self, client
    ):
        user = _make_user("doomed")
        Ban.objects.create(user=user, reason="spam", banned_by=None)
        data = _check(client, "doomed")
        assert data["response"] == "blocked"
        assert data["success"] is False
        # No session established for banned user
        assert "You are not logged in." in client.get(
            "/account/").content.decode()

    def test_empty_username(self, client):
        data = _check(client, "")
        assert data["response"] == "unknown-user"
        assert data["exists"] is False

    def test_missing_password_field(self, client):
        _make_user("dave")
        resp = client.post("/user/check/", {"username": "dave"})
        data = resp.json()
        # no password supplied → treated as wrong password
        assert data["response"] == "wrong-password"
        assert data["exists"] is True


# ---------------------------------------------------------------------------
# /user/authenticate/ — the logged-in "save session" step
# ---------------------------------------------------------------------------


class TestUserAuthenticate:
    def test_anonymous_redirected_to_login(self, client):
        resp = client.post("/user/authenticate/")
        assert resp.status_code == 302
        assert resp["Location"].startswith("/login/?url=")

    def test_get_is_404(self, client):
        user = _make_user("u1")
        _login(client, "u1")
        assert client.get("/user/authenticate/").status_code == 404
        assert client.get("/user/authenticate.json").status_code == 404

    def test_delete_is_404(self, client):
        user = _make_user("u1")
        _login(client, "u1")
        assert client.delete("/user/authenticate/").status_code == 404

    def test_post_html_redirects_to_account_by_default(self, client):
        user = _make_user("u1")
        _login(client, "u1")
        resp = client.post("/user/authenticate/")
        assert resp.status_code == 302
        assert resp["Location"] == "/account/"

    def test_post_same_site_url(self, client):
        user = _make_user("u1")
        _login(client, "u1")
        resp = client.post("/user/authenticate/", {"url": "/posts/"})
        assert resp.status_code == 302
        assert resp["Location"] == "/posts/"

    def test_post_rejects_protocol_relative_url(self, client):
        user = _make_user("u1")
        _login(client, "u1")
        resp = client.post(
            "/user/authenticate/", {"url": "//evil.example/"})
        assert resp.status_code == 302
        assert resp["Location"] == "/account/"

    def test_post_rejects_absolute_url(self, client):
        user = _make_user("u1")
        _login(client, "u1")
        resp = client.post(
            "/user/authenticate/",
            {"url": "https://evil.example/"})
        assert resp.status_code == 302
        assert resp["Location"] == "/account/"

    def test_post_json_path(self, client):
        user = _make_user("u1")
        _login(client, "u1")
        resp = client.post("/user/authenticate.json")
        assert resp.status_code == 200
        data = resp.json()
        assert data["message"] == "You are now logged in"
        assert data["success"] is True

    def test_post_accept_json_header(self, client):
        user = _make_user("u1")
        _login(client, "u1")
        resp = client.post(
            "/user/authenticate/", HTTP_ACCEPT="application/json")
        assert resp.status_code == 200
        assert resp.json()["message"] == "You are now logged in"

    def test_put_same_site_url(self, client):
        # the real Moebooru wire format (jQuery form serialization)
        user = _make_user("u1")
        _login(client, "u1")
        resp = client.put(
            "/user/authenticate/", "url=%2Fposts%2F",
            content_type="application/x-www-form-urlencoded",
        )
        assert resp.status_code == 302
        assert resp["Location"] == "/posts/"

    def test_put_json_path(self, client):
        user = _make_user("u1")
        _login(client, "u1")
        resp = client.put(
            "/user/authenticate.json", "url=%2Fposts%2F",
            content_type="application/x-www-form-urlencoded",
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_blocked_logged_in_user_gets_403(self, client):
        # The session is saved only after the login_required gate passes;
        # a blocked user never reaches the handler.
        user = _make_user("doomed")
        Ban.objects.create(user=user, reason="spam", banned_by=None)
        _login(client, "doomed")
        assert client.post("/user/authenticate/").status_code == 403


# ---------------------------------------------------------------------------
# /user/autocomplete_name/ — username completion
# ---------------------------------------------------------------------------


class TestUserAutocompleteName:
    def test_post_is_404(self, client):
        _make_user("u1")
        assert client.post(
            "/user/autocomplete_name/", {"term": "u"}).status_code == 404

    def test_missing_term_returns_empty(self, client):
        _make_user("someuser")
        resp = client.get("/user/autocomplete_name/")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_single_char_returns_empty(self, client):
        _make_user("someuser")
        resp = client.get("/user/autocomplete_name/?term=a")
        assert resp.json() == []

    def test_two_char_matches(self, client):
        _make_user("someuser")
        _make_user("otheruser")
        _make_user("unrelated")
        resp = client.get("/user/autocomplete_name/?term=some")
        assert resp.json() == ["someuser"]

    def test_case_insensitive(self, client):
        _make_user("MiXeD_Case")
        resp = client.get("/user/autocomplete_name/?term=mixed")
        assert resp.json() == ["MiXeD_Case"]

    def test_substring_match(self, client):
        _make_user("abracadabra")
        resp = client.get("/user/autocomplete_name/?term=cad")
        assert resp.json() == ["abracadabra"]

    def test_wildcard_underscore_is_literal(self, client):
        # "_" must be treated as a literal underscore, not a SQL-LIKE
        # single-char wildcard.
        _make_user("ab_c")
        _make_user("abc")
        _make_user("abxc")
        resp = client.get("/user/autocomplete_name/?term=ab_c")
        assert resp.json() == ["ab_c"]
        # but a plain "abc" still matches the "abc" name
        resp = client.get("/user/autocomplete_name/?term=abc")
        assert resp.json() == ["abc"]

    def test_wildcard_percent_is_literal(self, client):
        # "%" must be treated as a literal percent, not a SQL-LIKE
        # multi-char wildcard.
        _make_user("a%b")
        _make_user("axxb")
        resp = client.get(
            "/user/autocomplete_name/?term=" + "a%25b")
        assert resp.json() == ["a%b"]
        resp = client.get("/user/autocomplete_name/?term=axb")
        assert resp.json() == []

    def test_backslash_is_literal(self, client):
        _make_user("a\\b")
        _make_user("ab")
        resp = client.get(
            "/user/autocomplete_name/?term=" + "a%5Cb")
        assert resp.json() == ["a\\b"]

    def test_order_length_then_name(self, client):
        # Moebooru orders by LENGTH(name) then name.
        _make_user("abba")  # len 4
        _make_user("aba")   # len 3
        _make_user("ab")    # len 2
        _make_user("aab")   # len 3
        resp = client.get("/user/autocomplete_name/?term=ab")
        assert resp.json() == ["ab", "aab", "aba", "abba"]

    def test_limit_20(self, client):
        for i in range(30):
            _make_user(f"user{i:02d}")
        resp = client.get("/user/autocomplete_name/?term=user")
        names = resp.json()
        assert len(names) == 20

    def test_json_path_variant(self, client):
        _make_user("someuser")
        resp = client.get("/user/autocomplete_name.json?term=some")
        assert resp.json() == ["someuser"]
