"""
Tests for IP banning (Moebooru ``IpBans`` + ``BlocksController`` +
``BannedController`` port): the model (normalization, containment,
expiry), the site-wide enforcement middleware (redirect to /banned/,
self-healing of expired bans, the banned page staying reachable), the
block_ip action (validation, permanent/duration, the CanNotBanSelf
guard), unblock_ip, and the blocked-users page's IP section.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from urllib.parse import unquote

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_MEMBER,
    LEVEL_MOD,
    IpBan,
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
# The model
# ---------------------------------------------------------------------------


class TestModel:
    def test_normalize_single_and_range(self):
        assert IpBan.normalize("192.168.1.5") == "192.168.1.5"
        assert IpBan.normalize("192.168.1.0/24") == "192.168.1.0/24"
        # host bits are stripped, like Postgres inet
        assert IpBan.normalize("192.168.1.77/24") == "192.168.1.0/24"
        assert IpBan.normalize("  10.0.0.1  ") == "10.0.0.1"

    def test_normalize_invalid(self):
        for bad in ("", "abc", "1.2.3", "1.2.3.4.5", "1.2.3.4/33", "10.0.0.1/"):
            with pytest.raises(ValueError):
                IpBan.normalize(bad)

    def test_contains_ip(self):
        single = IpBan(ip_addr="10.1.2.3")
        assert single.contains_ip("10.1.2.3")
        assert not single.contains_ip("10.1.2.4")

        subnet = IpBan(ip_addr="10.1.0.0/16")
        assert subnet.contains_ip("10.1.99.1")
        assert not subnet.contains_ip("10.2.0.1")

    def test_contains_ip_mixed_families_never_match(self):
        v4 = IpBan(ip_addr="10.0.0.0/8")
        assert not v4.contains_ip("::1")
        v6 = IpBan(ip_addr="fe80::/10")
        assert not v6.contains_ip("10.0.0.1")
        assert v6.contains_ip("fe80::1")

    def test_is_active(self):
        assert IpBan(ip_addr="1.1.1.1").is_active()  # permanent
        expired = IpBan(ip_addr="1.1.1.1",
                        expires_at=timezone.now() - timezone.timedelta(hours=1))
        assert not expired.is_active()
        future = IpBan(ip_addr="1.1.1.1",
                       expires_at=timezone.now() + timezone.timedelta(hours=1))
        assert future.is_active()


# ---------------------------------------------------------------------------
# The enforcement middleware
# ---------------------------------------------------------------------------


class TestMiddleware:
    def test_banned_ip_is_redirected_everywhere(self, client, db):
        IpBan.objects.create(ip_addr="10.0.0.0/8", reason="abuse")
        for path in ("/", "/post/1/", "/upload/", "/login/"):
            resp = client.get(path, REMOTE_ADDR="10.1.2.3")
            assert resp.status_code == 302, path
            assert resp.url == "/banned/"

    def test_other_ips_pass(self, client, db):
        IpBan.objects.create(ip_addr="10.0.0.0/8")
        resp = client.get("/", REMOTE_ADDR="192.168.1.1")
        assert resp.status_code == 200

    def test_banned_page_stays_reachable(self, client, db):
        IpBan.objects.create(ip_addr="10.0.0.0/8", reason="abuse")
        resp = client.get("/banned/", REMOTE_ADDR="10.1.2.3")
        assert resp.status_code == 200
        assert "You have been banned" in resp.content.decode()
        assert "abuse" in resp.content.decode()

    def test_expired_ban_auto_deleted_and_client_allowed(self, client, db):
        IpBan.objects.create(
            ip_addr="10.0.0.0/8",
            expires_at=timezone.now() - timezone.timedelta(hours=1),
        )
        resp = client.get("/", REMOTE_ADDR="10.1.2.3")
        assert resp.status_code == 200
        assert IpBan.objects.count() == 0

    def test_unexpired_ban_for_same_ip_not_collateral(self, client, db):
        IpBan.objects.create(
            ip_addr="10.1.2.3",
            expires_at=timezone.now() - timezone.timedelta(hours=1),
        )
        live = IpBan.objects.create(ip_addr="10.1.2.0/24")
        resp = client.get("/", REMOTE_ADDR="10.1.2.3")
        assert resp.status_code == 302  # still banned (the live one)
        assert resp.url == "/banned/"
        assert IpBan.objects.count() == 1
        assert IpBan.objects.get().id == live.id


# ---------------------------------------------------------------------------
# The /banned/ page
# ---------------------------------------------------------------------------


class TestBannedPage:
    def test_no_ban_redirects_home(self, client, db):
        resp = client.get("/banned/")
        assert resp.status_code == 302
        assert resp.url == "/"

    def test_permanent_ban_text(self, client, db):
        IpBan.objects.create(ip_addr="10.0.0.0/8", reason="ddos")
        body = client.get("/banned/", REMOTE_ADDR="10.9.9.9").content.decode()
        assert "This ban is permanent." in body
        assert "ddos" in body

    def test_expiring_ban_text(self, client, db):
        IpBan.objects.create(
            ip_addr="10.0.0.0/8",
            expires_at=timezone.now() + timezone.timedelta(days=2),
        )
        body = client.get("/banned/", REMOTE_ADDR="10.9.9.9").content.decode()
        assert "This will expire in 2 days." in body


# ---------------------------------------------------------------------------
# blocks#block_ip
# ---------------------------------------------------------------------------


class TestBlockIp:
    def test_permissions(self, client, db):
        assert client.post("/blocks/block_ip/").status_code == 302  # anon → login
        _make_user("m")
        _login(client, "m")
        assert client.post("/blocks/block_ip/").status_code == 403
        assert client.post("/blocks/unblock_ip/").status_code == 403
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        assert client.post("/blocks/unblock_ip/").status_code == 302

    def test_get_redirects_to_blocked_page(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        resp = client.get("/blocks/block_ip/")
        assert resp.status_code == 302
        assert resp.url == "/user/blocked/"

    def test_create_ban(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        resp = client.post("/blocks/block_ip/", {
            "ban[ip_addr]": "203.0.113.0/24",
            "ban[reason]": "scraping",
            "ban[duration]": "3",
        }, REMOTE_ADDR="198.51.100.1")
        assert resp.status_code == 302
        assert unquote(resp.url) == "/user/blocked/?notice=IP 203.0.113.0/24 blocked."
        ban = IpBan.objects.get()
        assert ban.ip_addr == "203.0.113.0/24"
        assert ban.reason == "scraping"
        assert ban.banned_by.username == "mod"
        assert ban.expires_at is not None
        assert ban.is_active()

    def test_blank_duration_is_permanent(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        client.post("/blocks/block_ip/", {
            "ban[ip_addr]": "203.0.113.9",
            "ban[reason]": "",
            "ban[duration]": "",
        }, REMOTE_ADDR="198.51.100.1")
        ban = IpBan.objects.get()
        assert ban.ip_addr == "203.0.113.9"
        assert ban.expires_at is None

    def test_invalid_ip_rejected(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        resp = client.post("/blocks/block_ip/", {
            "ban[ip_addr]": "not-an-ip",
            "ban[reason]": "x",
            "ban[duration]": "",
        }, REMOTE_ADDR="198.51.100.1")
        assert resp.status_code == 400
        assert "Invalid IP address" in resp.content.decode()
        assert IpBan.objects.count() == 0

    def test_invalid_duration_rejected(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        resp = client.post("/blocks/block_ip/", {
            "ban[ip_addr]": "203.0.113.9",
            "ban[reason]": "x",
            "ban[duration]": "forever",
        }, REMOTE_ADDR="198.51.100.1")
        assert resp.status_code == 400
        assert "Invalid duration" in resp.content.decode()
        assert IpBan.objects.count() == 0

    def test_cannot_ban_self(self, client, db):
        """Moebooru CanNotBanSelf: a range containing the moderator's own
        address is refused (their transaction rolled the insert back)."""
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        resp = client.post("/blocks/block_ip/", {
            "ban[ip_addr]": "127.0.0.1/8",
            "ban[reason]": "oops",
            "ban[duration]": "",
        }, REMOTE_ADDR="127.0.0.1")
        assert resp.status_code == 400
        assert "can not ban yourself" in resp.content.decode()
        assert IpBan.objects.count() == 0

    def test_cannot_ban_self_single_ip(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        resp = client.post("/blocks/block_ip/", {
            "ban[ip_addr]": "198.51.100.7",
            "ban[reason]": "",
            "ban[duration]": "",
        }, REMOTE_ADDR="198.51.100.7")
        assert resp.status_code == 400
        assert IpBan.objects.count() == 0


# ---------------------------------------------------------------------------
# blocks#unblock_ip
# ---------------------------------------------------------------------------


class TestUnblockIp:
    def test_removes_checked_bans(self, client, db):
        _make_user("mod", LEVEL_MOD)
        a = IpBan.objects.create(ip_addr="1.1.1.1")
        b = IpBan.objects.create(ip_addr="2.2.2.0/24")
        _login(client, "mod")
        resp = client.post("/blocks/unblock_ip/", {f"ip_ban[{a.id}]": "1"})
        assert resp.status_code == 302
        assert unquote(resp.url) == "/user/blocked/?notice=1 IP ban removed."
        assert IpBan.objects.count() == 1
        assert IpBan.objects.get().id == b.id

    def test_no_checkboxes_nothing_removed(self, client, db):
        _make_user("mod", LEVEL_MOD)
        IpBan.objects.create(ip_addr="1.1.1.1")
        _login(client, "mod")
        client.post("/blocks/unblock_ip/", {})
        assert IpBan.objects.count() == 1


# ---------------------------------------------------------------------------
# The blocked-users page's IP section
# ---------------------------------------------------------------------------


class TestBlockedPageIps:
    def test_renders_ip_section_and_form(self, client, db):
        _make_user("mod", LEVEL_MOD)
        ban = IpBan.objects.create(ip_addr="203.0.113.0/24", reason="scraping")
        _login(client, "mod")
        body = client.get("/user/blocked/").content.decode()
        assert "Blocked IPs" in body
        assert f'name="ip_ban[{ban.id}]"' in body
        assert "203.0.113.0/24" in body
        assert "scraping" in body
        assert 'name="ban[ip_addr]"' in body
        assert "IP masks may be used, such as 127.0.0.1/24" in body
        assert 'action="/blocks/block_ip/"' in body
        assert 'action="/blocks/unblock_ip/"' in body

    def test_empty_ip_section(self, client, db):
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        body = client.get("/user/blocked/").content.decode()
        assert "No IP addresses are currently blocked." in body

    def test_end_to_end_block_and_unblock(self, client, db):
        """Block an IP through the form, watch it get enforced, unblock."""
        _make_user("mod", LEVEL_MOD)
        _login(client, "mod")
        client.post("/blocks/block_ip/", {
            "ban[ip_addr]": "203.0.113.44",
            "ban[reason]": "test",
            "ban[duration]": "",
        }, REMOTE_ADDR="198.51.100.1")
        ban = IpBan.objects.get()
        # the ban now redirects that IP site-wide
        assert client.get("/", REMOTE_ADDR="203.0.113.44").url == "/banned/"
        # unblock from the blocked page
        client.post("/blocks/unblock_ip/", {f"ip_ban[{ban.id}]": "1"})
        assert IpBan.objects.count() == 0
        assert client.get("/", REMOTE_ADDR="203.0.113.44").status_code == 200
