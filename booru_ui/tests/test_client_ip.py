"""
Client-IP resolution behind a reverse proxy + fail-closed settings.

Regression context: before ``client_ip`` existed, every request used
``REMOTE_ADDR`` as the client address. Behind the shipped nginx proxy
(deploy/nginx.conf.example sets ``proxy_set_header X-Forwarded-For``)
REMOTE_ADDR is the proxy's own address, so:

* IP bans never matched a real client (ban 203.0.113.5, ban 10.0.0.0/8 —
  nothing ever redirected),
* banning 127.0.0.1/8 "worked" by banning every visitor,
* the CanNotBanSelf guard compared against the proxy address,
* wiki/batch history rows logged the proxy for everyone.

``client_ip`` honours X-Forwarded-For only for requests arriving from a
hop listed in ``TRUSTED_PROXY_CIDRS``, walking the chain from the nearest
hop outward to the first untrusted address — a direct attacker cannot
spoof the header, because with an untrusted REMOTE_ADDR it is ignored.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import Client
from django.utils import timezone

from booru_core.models import IpBan
from booru_ui.middleware import client_ip


def _request(remote_addr: str, xff: str | None = None) -> SimpleNamespace:
    meta = {"REMOTE_ADDR": remote_addr}
    if xff is not None:
        meta["HTTP_X_FORWARDED_FOR"] = xff
    return SimpleNamespace(META=meta)


# ---------------------------------------------------------------------------
# client_ip (pure function)
# ---------------------------------------------------------------------------


class TestClientIp:
    def test_no_proxy_configured_uses_remote_addr(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "")
        # a direct connection can carry a forged X-Forwarded-For — it must
        # be ignored when nothing is a trusted proxy
        assert client_ip(_request("10.1.2.3", xff="1.1.1.1")) == "10.1.2.3"

    def test_single_proxy_honours_xff(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/8")
        assert client_ip(_request("127.0.0.1", xff="203.0.113.5")) == "203.0.113.5"

    def test_multi_hop_walks_to_first_untrusted(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "10.0.0.0/8")
        # REMOTE_ADDR = innermost proxy; XFF leftmost = the client
        req = _request("10.0.0.2", xff="198.51.100.9, 10.0.0.1")
        assert client_ip(req) == "198.51.100.9"

    def test_entirely_trusted_chain_returns_leftmost(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "10.0.0.0/8")
        req = _request("10.0.0.2", xff="10.0.0.9, 10.0.0.1")
        assert client_ip(req) == "10.0.0.9"

    def test_untrusted_remote_addr_ignores_xff(self, monkeypatch):
        """The spoofing vector: the connection is direct (REMOTE_ADDR not
        in the trusted set), so a forged X-Forwarded-For must not escape
        a ban."""
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/8")
        assert client_ip(_request("203.0.113.9", xff="1.1.1.1")) == "203.0.113.9"

    def test_proxy_without_xff_falls_back_to_remote_addr(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/8")
        assert client_ip(_request("127.0.0.1")) == "127.0.0.1"

    def test_malformed_hop_treated_as_client(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/8")
        assert client_ip(_request("127.0.0.1", xff="garbage")) == "garbage"

    def test_ipv6_proxy(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "::1/128")
        assert client_ip(_request("::1", xff="2001:db8::5")) == "2001:db8::5"

    def test_invalid_trusted_cidrs_rejected(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "not-a-cidr")
        with pytest.raises(ImproperlyConfigured):
            client_ip(_request("1.2.3.4"))


# ---------------------------------------------------------------------------
# Enforcement through the proxy (middleware + /banned/ page)
# ---------------------------------------------------------------------------


@pytest.fixture
def client():
    return Client()


class TestBanBehindProxy:
    def test_ban_matches_real_client_behind_proxy(self, client, db, monkeypatch):
        """The headline regression: the ban exists for the *client's*
        address; the request arrives from the trusted proxy. Before
        client_ip, REMOTE_ADDR (127.0.0.1) was checked and the ban was
        dead."""
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/8")
        IpBan.objects.create(ip_addr="203.0.113.5", reason="abuse")
        resp = client.get("/", REMOTE_ADDR="127.0.0.1",
                          HTTP_X_FORWARDED_FOR="203.0.113.5")
        assert resp.status_code == 302
        assert resp.url == "/banned/"
        body = client.get("/banned/", REMOTE_ADDR="127.0.0.1",
                          HTTP_X_FORWARDED_FOR="203.0.113.5")
        assert body.status_code == 200
        assert "abuse" in body.content.decode()

    def test_unbanned_client_behind_proxy_passes(self, client, db, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/8")
        IpBan.objects.create(ip_addr="203.0.113.5")
        resp = client.get("/", REMOTE_ADDR="127.0.0.1",
                          HTTP_X_FORWARDED_FOR="198.51.100.7")
        assert resp.status_code == 200

    def test_multi_hop_ban_behind_proxy(self, client, db, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "10.0.0.0/8,127.0.0.1/8")
        IpBan.objects.create(ip_addr="198.51.100.0/24")
        resp = client.get("/", REMOTE_ADDR="127.0.0.1",
                          HTTP_X_FORWARDED_FOR="198.51.100.9, 10.0.0.2")
        assert resp.status_code == 302
        assert resp.url == "/banned/"

    def test_forged_xff_cannot_escape_ban(self, client, db, monkeypatch):
        """Direct connection (untrusted REMOTE_ADDR) with a forged
        X-Forwarded-For: the ban on the *real* address still applies."""
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/8")
        IpBan.objects.create(ip_addr="203.0.113.9")
        resp = client.get("/", REMOTE_ADDR="203.0.113.9",
                          HTTP_X_FORWARDED_FOR="1.1.1.1")
        assert resp.status_code == 302
        assert resp.url == "/banned/"


# ---------------------------------------------------------------------------
# CanNotBanSelf behind the proxy
# ---------------------------------------------------------------------------


class TestBanSelfBehindProxy:
    def test_cannot_ban_own_real_address(self, client, db, monkeypatch):
        from booru_core.models import LEVEL_MOD, UserProfile
        from django.contrib.auth import get_user_model

        User = get_user_model()
        user = User.objects.create_user(username="mod", password="pw12345!")
        UserProfile.objects.filter(user=user).update(level=LEVEL_MOD)
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/8")
        client.login(username="mod", password="pw12345!")
        # the moderator's real address (behind the proxy) is 198.51.100.7;
        # banning a range containing it must be refused even though
        # REMOTE_ADDR is 127.0.0.1
        resp = client.post("/blocks/block_ip/", {
            "ban[ip_addr]": "198.51.100.0/24",
            "ban[reason]": "",
            "ban[duration]": "",
        }, REMOTE_ADDR="127.0.0.1", HTTP_X_FORWARDED_FOR="198.51.100.7")
        assert resp.status_code == 400
        assert "can not ban yourself" in resp.content.decode()
        assert IpBan.objects.count() == 0


# ---------------------------------------------------------------------------
# Fail-closed secret key
# ---------------------------------------------------------------------------


class TestSecretKeyPolicy:
    def test_dev_secret_refused_when_debug_off(self):
        from config import settings as cfg

        with pytest.raises(ImproperlyConfigured):
            cfg._resolve_secret_key(None, debug=False)
        with pytest.raises(ImproperlyConfigured):
            cfg._resolve_secret_key(cfg._INSECURE_DEV_SECRET, debug=False)

    def test_dev_secret_accepted_when_debug_on(self):
        from config import settings as cfg

        assert cfg._resolve_secret_key(None, debug=True) == cfg._INSECURE_DEV_SECRET
        assert (cfg._resolve_secret_key(cfg._INSECURE_DEV_SECRET, debug=True)
                == cfg._INSECURE_DEV_SECRET)

    def test_explicit_secret_always_wins(self):
        from config import settings as cfg

        assert cfg._resolve_secret_key("a-unique-value", debug=False) == "a-unique-value"
        assert cfg._resolve_secret_key("a-unique-value", debug=True) == "a-unique-value"


class TestEmailBackendPolicy:
    def test_console_never_the_production_default(self):
        from config import settings as cfg

        # The console backend prints the full message body to the server
        # log — the password-reset mail carries the plaintext throwaway
        # password, so console must not be the DEBUG=0 default.
        assert cfg._resolve_email_backend(False, None) == \
            "django.core.mail.backends.smtp.EmailBackend"
        assert cfg._resolve_email_backend(True, None) == \
            "django.core.mail.backends.console.EmailBackend"

    def test_explicit_backend_always_wins(self):
        from config import settings as cfg

        console = "django.core.mail.backends.console.EmailBackend"
        assert cfg._resolve_email_backend(False, console) == console
        assert cfg._resolve_email_backend(True, console) == console


class TestBanSetCache:
    def test_ban_set_is_cached_within_ttl(self, client, db, monkeypatch):
        """Lifting a ban takes up to the TTL to take effect: the in-
        process cache serves the parsed active-ban set for
        IP_BAN_CACHE_TTL, so a deleted row still blocks until then — and
        the (now empty) set is re-read once the TTL passes."""
        from booru_ui import middleware

        monkeypatch.setenv("IP_BAN_CACHE_TTL", "30")
        IpBan.objects.create(ip_addr="203.0.113.5", reason="abuse")
        assert client.get("/", REMOTE_ADDR="203.0.113.5").status_code == 302
        IpBan.objects.all().delete()
        assert client.get("/", REMOTE_ADDR="203.0.113.5").status_code == 302
        # stamp the cache entry as expired → the ban set is re-read
        middleware._ban_cache = (timezone.now(), ())
        assert client.get("/", REMOTE_ADDR="203.0.113.5").status_code == 200

    def test_expired_bans_are_excluded_when_caching(self, client, db):
        from datetime import timedelta

        IpBan.objects.create(
            ip_addr="203.0.113.5", reason="old",
            expires_at=timezone.now() - timedelta(hours=1),
        )
        assert client.get("/", REMOTE_ADDR="203.0.113.5").status_code == 200
