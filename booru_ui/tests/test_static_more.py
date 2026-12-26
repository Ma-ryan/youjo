"""
Tests for the /static/more site map (Moebooru ``static#more`` port).

Covers the anonymous / logged-in / admin variants and that every internal
link on the page resolves. Every Moebooru feature the map lists is a real
page now — the last stub, /user/reset_password/, was ported to a real
e-mail-based reset (test_reset_password.py) — so no feature-stub pages
remain. Also covers the legacy /more/ redirect.
"""
from __future__ import annotations

import re

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import LEVEL_ADMIN, LEVEL_MOD, UserProfile

User = get_user_model()

# Every Moebooru feature linked from the site map is a real page now — the
# feature-stub mechanism (feature_stub view + stub templates) was removed
# once the last stub, /user/reset_password/, was ported. The full porting
# trail: the 5 report pages (test_reports.py), /job_task/ (test_job_tasks.py),
# the admin user tools (test_admin_user.py), the 4 popular pages
# (test_popular.py), /tag/cloud/ (test_tag_cloud.py), the 3 popular tag
# pages (test_tag_popular.py), /user/invites/ (test_user_invites.py),
# /inline/ (test_inline.py), /post/atom/ (test_atom.py), the bookmarklet
# help page (test_bookmarklet.py — /static/bookmarklet/ now 301s to
# /help/bookmarklet), /tag/mass_edit/ (mod-only; test_tag_mass_edit.py),
# /static/terms_of_service/ (test_terms_of_service.py), /post/similar/
# (test_similar.py), and /user/reset_password/ (test_reset_password.py).
# Moebooru shows different user links per viewer (static#more parity).
# Real pages shown to every logged-in user on the map (Moebooru parity: the
# link is listed for all logged-in members; non-janitors get a 403).
JANITOR_LINKS = {"/user/invites/": "Invites"}
# The admin section links (real pages; see test_admin_user).
ADMIN_LINKS = {
    "/admin/edit_user/": "Edit User",
    "/admin/reset_password/": "Reset Password (Admin)",
}


@pytest.fixture
def client(db):
    return Client()


def _make_user(username: str, level: int = 20):
    user = User.objects.create_user(username=username, password="pw12345!")
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


# ---------------------------------------------------------------------------
# The site map itself
# ---------------------------------------------------------------------------


def test_static_more_renders_anonymous(client):
    resp = client.get("/static/more/")
    assert resp.status_code == 200
    body = resp.content.decode()
    for heading in (
        "Posts", "Tools", "Reports", "Tags", "Notes", "Artist", "Pools",
        "Comments", "Forum", "Wiki", "Miscellaneous", "Users",
    ):
        assert f"<h4>{heading}</h4>" in body, f"missing section {heading!r}"
    # anonymous user section
    assert 'href="/login/"' in body
    assert 'href="/register/"' in body
    # source code links in order: youjo, Moebooru, Danbooru
    i_youjo = body.index('href="https://github.com/Ma-ryan/youjo"')
    i_moebooru = body.index('href="https://github.com/moebooru/moebooru"')
    i_danbooru = body.index('href="https://github.com/danbooru/danbooru"')
    assert i_youjo < i_moebooru < i_danbooru
    assert "r888888888/danbooru" not in body
    # no logged-in / admin sections
    assert "<h4>Admin</h4>" not in body
    assert 'href="/dmail/inbox/"' not in body


def test_static_more_logged_in_sections(client):
    _make_user("moreUser")
    client.login(username="moreUser", password="pw12345!")
    body = client.get("/static/more/").content.decode()
    # logged-in user section (Moebooru parity: the site map lists no dmail
    # entry — dmail lives in the account menu only, like Moebooru's
    # layouts/_menu.html.erb "My Mail")
    assert 'href="/account/"' in body
    more_block = body.split('<div id="static-more">')[1]
    more_block = more_block.split('<div class="footer"')[0]
    assert 'href="/dmail/inbox/"' not in more_block
    assert 'href="/user/moreUser/"' in body
    assert 'href="/login/"' not in body
    # a plain member sees no admin section
    assert "<h4>Admin</h4>" not in body
    assert "/admin/edit_user/" not in body


def test_static_more_admin_section(client):
    _make_user("moreAdmin", LEVEL_ADMIN)
    client.login(username="moreAdmin", password="pw12345!")
    body = client.get("/static/more/").content.decode()
    assert "<h4>Admin</h4>" in body
    assert 'href="/admin/edit_user/"' in body
    assert 'href="/admin/reset_password/"' in body


def test_static_more_mod_is_not_admin(client):
    _make_user("moreMod", LEVEL_MOD)
    client.login(username="moreMod", password="pw12345!")
    body = client.get("/static/more/").content.decode()
    assert "<h4>Admin</h4>" not in body


def test_legacy_more_redirects_to_static_more(client):
    resp = client.get("/more/")
    assert resp.status_code == 302
    assert resp["Location"] == "/static/more/"


# ---------------------------------------------------------------------------
# Site-map feature links (every listed feature is a real page now)
# ---------------------------------------------------------------------------


def test_site_map_links_anon_features(client):
    # The anonymous map offers the password-reset page (a real page now,
    # not a stub) and must not leak janitor/admin links.
    body_anon = client.get("/static/more/").content.decode()
    assert 'href="/user/reset_password/"' in body_anon
    assert "/user/invites/" not in body_anon
    assert "/admin/edit_user/" not in body_anon


def test_site_map_links_admin_features(client):
    _make_user("moreAdmin2", LEVEL_ADMIN)
    client.login(username="moreAdmin2", password="pw12345!")
    body_admin = client.get("/static/more/").content.decode()
    for path in {**JANITOR_LINKS, **ADMIN_LINKS}:
        assert f'href="{path}"' in body_admin, f"admin map missing {path}"
    # a logged-in user no longer sees the anon reset link
    assert "/user/reset_password/" not in body_admin


# ---------------------------------------------------------------------------
# Link crawl
# ---------------------------------------------------------------------------


def _crawl(client, logged_in_as: str | None):
    body = client.get("/static/more/").content.decode()
    hrefs = re.findall(r'href="([^"]+)"', body)
    internal = [
        h for h in hrefs
        if h.startswith("/") or h.startswith("?")
    ]
    internal = [h for h in internal if not h.startswith("/favicon.ico")]
    assert internal, "no internal links found"
    for h in internal:
        path = h.split("#")[0]
        resp = client.get(path)
        assert resp.status_code in (200, 302), (
            f"{path} -> {resp.status_code}"
        )


def test_all_internal_links_resolve_anonymous(client):
    _crawl(client, None)


def test_all_internal_links_resolve_logged_in(client):
    _make_user("moreCrawl", LEVEL_ADMIN)
    client.login(username="moreCrawl", password="pw12345!")
    _crawl(client, "moreCrawl")


def test_source_url_prominent_across_pages_and_configurable(client, settings):
    default_url = "https://github.com/Ma-ryan/youjo"
    for path in ("/", "/static/more/", "/help/api", "/post/browse/"):
        body = client.get(path).content.decode()
        assert f'href="{default_url}"' in body, f"missing default source link on {path}"

    custom_url = "https://git.example.org/fork/youjo"
    settings.SOURCE_URL = custom_url
    for path in ("/", "/static/more/", "/help/api", "/post/browse/"):
        body = client.get(path).content.decode()
        assert f'href="{custom_url}"' in body, f"missing overridden source link on {path}"

    # Non-http(s) scheme falls back safely to the default repository URL
    settings.SOURCE_URL = "javascript:alert(1)"
    body = client.get("/").content.decode()
    assert "javascript:alert(1)" not in body
    assert f'href="{default_url}"' in body
