"""
Brute-force / enumeration / spam protection on the credential endpoints
(booru_core.ratelimit + the wiring in user_login / user_check /
user_signup / user_reset_password).

Moebooru ships none of this; the budgets here bound (a) password brute
force, (b) username enumeration through /user/check/, (c) account spam,
and (d) mailbox-reset flooding. Counters are DB-backed (LoginAttempt) so
all Granian workers share one budget — a per-process cache would
multiply every limit by the worker count.
"""
from __future__ import annotations

import pytest
from urllib.parse import unquote

from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from booru_core.models import LEVEL_MEMBER, LoginAttempt, UserProfile
from booru_core import ratelimit

User = get_user_model()

LOGIN_LIMIT = ratelimit.POLICIES["login"][1]          # 10
CHECK_NAME_LIMIT = ratelimit.POLICIES["check_name"][1]  # 10
CHECK_IP_LIMIT = ratelimit.POLICIES["check_ip"][1]      # 200
SIGNUP_LIMIT = ratelimit.POLICIES["signup_ip"][1]       # 5
RESET_NAME_LIMIT = ratelimit.POLICIES["reset_name"][1]  # 5

PASSWORD = "testpass123"


@pytest.fixture
def client():
    return Client()


def _member(username: str) -> User:
    user = User.objects.create_user(
        username=username, email=f"{username}@example.com",
        password=PASSWORD)
    UserProfile.objects.filter(user=user).update(level=LEVEL_MEMBER)
    return user


# ---------------------------------------------------------------------------
# the primitives (booru_core.ratelimit)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestPrimitives:
    def test_record_accumulates_and_window_resets(self, db):
        assert ratelimit.record("login", "1.2.3.4", "alice") == 1
        assert ratelimit.record("login", "1.2.3.4", "alice") == 2

    def test_window_expiry_restarts_the_count(self, db):
        from datetime import timedelta

        ratelimit.record("login", "1.2.3.4", "alice")
        row = LoginAttempt.objects.get(key="login:1.2.3.4:alice")
        # last event 16 minutes ago → outside the 15-minute window
        row.updated_at = timezone.now() - timedelta(minutes=16)
        row.save(update_fields=["updated_at"])
        assert ratelimit.record("login", "1.2.3.4", "alice") == 1

    def test_is_limited_at_budget(self, db):
        for _ in range(LOGIN_LIMIT):
            ratelimit.record("login", "1.2.3.4", "alice")
        assert ratelimit.is_limited("login", "1.2.3.4", "alice")
        assert not ratelimit.is_limited("login", "1.2.3.4", "bob")

    def test_is_limited_releases_after_window(self, db):
        from datetime import timedelta

        for _ in range(LOGIN_LIMIT):
            ratelimit.record("login", "1.2.3.4", "alice")
        row = LoginAttempt.objects.get(key="login:1.2.3.4:alice")
        row.updated_at = timezone.now() - timedelta(minutes=16)
        row.save(update_fields=["updated_at"])
        assert not ratelimit.is_limited("login", "1.2.3.4", "alice")
        # the stale counter is deleted on sight
        assert not LoginAttempt.objects.filter(
            key="login:1.2.3.4:alice").exists()

    def test_keys_are_per_endpoint_and_casefolded(self, db):
        ratelimit.record("login", "1.2.3.4", "Alice")
        assert LoginAttempt.objects.get().key == "login:1.2.3.4:alice"
        assert not ratelimit.is_limited("check_name", "1.2.3.4", "alice")

    def test_clear_drops_the_counter(self, db):
        ratelimit.record("login", "1.2.3.4", "alice")
        ratelimit.clear("login", "1.2.3.4", "alice")
        assert not LoginAttempt.objects.filter(
            key="login:1.2.3.4:alice").exists()


# ---------------------------------------------------------------------------
# /login/ (user_login)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestLoginLockout:
    def test_budget_spent_refuses_even_correct_password(self, client, db):
        _member("victim")
        for _ in range(LOGIN_LIMIT):
            resp = client.post("/login/", {
                "user[name]": "victim", "user[password]": "wrong"})
            assert resp.status_code == 200
            assert "Failed to sign in." in resp.content.decode()
        # budget spent: even the right password is refused now
        resp = client.post("/login/", {
            "user[name]": "victim", "user[password]": PASSWORD})
        body = resp.content.decode()
        assert "Too many failed sign-in attempts" in body
        assert not client.session.get("_auth_user_id")

    def test_success_clears_the_counter(self, client, db):
        _member("victim")
        for _ in range(LOGIN_LIMIT - 1):
            client.post("/login/", {
                "user[name]": "victim", "user[password]": "wrong"})
        resp = client.post("/login/", {
            "user[name]": "victim", "user[password]": PASSWORD})
        assert resp.status_code == 302  # logged in
        assert not LoginAttempt.objects.filter(
            key="login:127.0.0.1:victim").exists()
        # a later wrong login starts a fresh budget (not an instant lock)
        client.logout()
        resp = client.post("/login/", {
            "user[name]": "victim", "user[password]": "wrong"})
        assert "Failed to sign in." in resp.content.decode()

    def test_budgets_are_per_account(self, client, db):
        _member("victim")
        _member("other")
        for _ in range(LOGIN_LIMIT):
            client.post("/login/", {
                "user[name]": "victim", "user[password]": "wrong"})
        # a different account is unaffected
        resp = client.post("/login/", {
            "user[name]": "other", "user[password]": PASSWORD})
        assert resp.status_code == 302


# ---------------------------------------------------------------------------
# /user/check/ (user_check)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCheckBudgets:
    def test_wrong_password_budget_masks_existence(self, client, db):
        _member("victim")
        for _ in range(CHECK_NAME_LIMIT):
            resp = client.post("/user/check/", {
                "username": "victim", "password": "wrong"})
            assert resp.json()["response"] == "wrong-password"
            assert resp.json()["exists"] is True
        # over budget: the response must be indistinguishable from an
        # unknown user — no existence leak even while locked out
        resp = client.post("/user/check/", {
            "username": "victim", "password": PASSWORD})
        data = resp.json()
        assert data["response"] == "unknown-user"
        assert data["exists"] is False
        assert "id" not in data

    def test_per_ip_flood_cap(self, client, db):
        from datetime import timedelta

        # pre-spend the per-IP budget (one request is one DB row — 200
        # live POSTs would test the same path far more slowly)
        LoginAttempt.objects.create(
            key=f"check_ip:127.0.0.1:",
            failures=CHECK_IP_LIMIT,
            updated_at=timezone.now() - timedelta(seconds=1),
        )
        _member("victim")
        resp = client.post("/user/check/", {
            "username": "victim", "password": PASSWORD})
        data = resp.json()
        assert data["response"] == "unknown-user"
        assert data["exists"] is False


# ---------------------------------------------------------------------------
# /user/signup/ (user_signup)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSignupBudget:
    def test_valid_signups_capped_per_ip(self, client, db):
        for n in range(SIGNUP_LIMIT):
            name = f"spammer{n}"
            resp = client.post("/register/", {
                "user[name]": name,
                "user[email]": f"{name}@example.com",
                "user[password]": PASSWORD,
                "user[password_confirmation]": PASSWORD,
            })
            assert resp.status_code == 302, name
        # budget spent: a further VALID signup is refused
        resp = client.post("/register/", {
            "user[name]": "spammer_more",
            "user[email]": "spammer_more@example.com",
            "user[password]": PASSWORD,
            "user[password_confirmation]": PASSWORD,
        })
        assert resp.status_code == 200
        assert "Too many signups from your address" in resp.content.decode()
        assert not User.objects.filter(username="spammer_more").exists()
        assert User.objects.filter(username__startswith="spammer").count() \
            == SIGNUP_LIMIT

    def test_invalid_signups_are_free(self, client, db):
        # failed validation creates no row — it must not spend the budget
        for _ in range(SIGNUP_LIMIT * 2):
            client.post("/register/", {
                "user[name]": "a",  # too short
                "user[email]": "",
                "user[password]": PASSWORD,
                "user[password_confirmation]": PASSWORD,
            })
        resp = client.post("/register/", {
            "user[name]": "freshuser",
            "user[email]": "",
            "user[password]": PASSWORD,
            "user[password_confirmation]": PASSWORD,
        })
        assert resp.status_code == 302


# ---------------------------------------------------------------------------
# /user/reset_password/ (user_reset_password)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestResetBudget:
    def test_forced_reset_capped_per_account(self, client, db):
        victim = _member("victim")
        for _ in range(RESET_NAME_LIMIT):
            resp = client.post("/user/reset_password/", {
                "user[name]": "victim",
                "user[email]": "victim@example.com",
            })
            assert resp.status_code == 302
        # each of the five resets rewrote the password — now the budget
        # is spent and the sixth must be refused before any rewrite
        victim.refresh_from_db()
        current = _current_password(victim)
        resp = client.post("/user/reset_password/", {
            "user[name]": "victim",
            "user[email]": "victim@example.com",
        })
        assert "Too many reset attempts" in unquote(resp.url)
        victim.refresh_from_db()
        assert victim.check_password(current)  # untouched

    def test_budget_is_per_account(self, client, db):
        _member("victim")
        _member("other")
        for _ in range(RESET_NAME_LIMIT):
            client.post("/user/reset_password/", {
                "user[name]": "victim",
                "user[email]": "victim@example.com",
            })
        resp = client.post("/user/reset_password/", {
            "user[name]": "other",
            "user[email]": "other@example.com",
        })
        assert "Too many" not in unquote(resp.url)


def _current_password(user: User) -> str:
    """The password of a just-reset account: the one in the last e-mail."""
    from django.core import mail

    import re

    msg = mail.outbox[-1]
    html = next(c for c, m in msg.alternatives if m == "text/html")
    return re.search(r"<code>([^<]+)</code>", html).group(1)
