"""
Tests for the Atom feed (Moebooru ``post#atom`` port).

Covers the feed envelope (xmlns/title/self-link/feed-updated), per-entry
fields (id/title/updated/enclosure/summary/escaped-html content/author),
the 40-item limit, ``tags`` query filtering, deleted/not-shown visibility,
the ``verbose`` dimension/source block, anonymous access, empty feeds, and
400s on invalid queries.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from booru_core.models import Post, _iso8601

ATOM_URL = "/post/atom/"


@pytest.fixture
def client(db):
    return Client()


def _post(post_factory, **kw):
    return post_factory(**kw)


def _body(client, url: str = ATOM_URL) -> str:
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.content.decode()


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------


def test_feed_envelope(client, post_factory):
    _post(post_factory, cached_tags="a b")
    resp = client.get(ATOM_URL)
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("application/atom+xml")
    body = resp.content.decode()
    assert '<feed xmlns="http://www.w3.org/2005/Atom">' in body
    assert "<title>youjo</title>" in body
    assert '<link href="http://testserver/"/>' in body
    assert body.count("<entry>") == 1
    assert body.rstrip().endswith("</feed>")


def test_feed_self_link_echoes_tags_query(client, post_factory):
    _post(post_factory, cached_tags="a", tag_array=["a"])
    body = _body(client, ATOM_URL + "?tags=a")
    assert '<link href="http://testserver/?tags=a"/>' in body
    assert "<id>http://testserver/?tags=a</id>" in body


def test_feed_updated_is_newest_created_at(client, post_factory):
    old = _post(post_factory, created_at=timezone.now() - timedelta(days=5))
    new = _post(post_factory, created_at=timezone.now() - timedelta(days=1))
    body = _body(client)
    # feed-level <updated> is the newest post's created_at; it lives before
    # the first entry (entries use updated_at instead).
    feed_part = body.split("<entry>")[0]
    assert f"<updated>{_iso8601(new.created_at)}</updated>" in feed_part
    assert f"<updated>{_iso8601(old.created_at)}</updated>" not in feed_part


def test_empty_feed(client, post_factory):
    body = _body(client)
    assert body.count("<entry>") == 0
    assert "<updated>" not in body
    assert "<title>youjo</title>" in body


def test_feed_is_well_formed_xml(client, post_factory, db):
    import xml.etree.ElementTree as ET

    from django.contrib.auth import get_user_model

    User = get_user_model()
    user = User.objects.create_user(username="bob", password="x")
    _post(post_factory, cached_tags='x&y <z>"w"', width=10, height=20,
          source='http://e.com/a?b=1&c="2"', creator=user)
    _post(post_factory, cached_tags="plain", width=30, height=40)
    body = _body(client, ATOM_URL + "?verbose=1")
    root = ET.fromstring(body)  # raises if not well-formed
    ns = "{http://www.w3.org/2005/Atom}"
    assert root.tag == f"{ns}feed"
    assert root.findtext(f"{ns}title") == "youjo"
    entries = root.findall(f"{ns}entry")
    assert len(entries) == 2
    # newest first: the second-created (plain) post leads, the detail post is next
    e = entries[1]
    assert e.findtext(f"{ns}title") == 'x&y <z>"w" [10x20]'
    assert e.findtext(f"{ns}summary") == 'x&y <z>"w"'
    assert e.findtext(f"{ns}author/{ns}name") == "bob"
    # the <content> text is the (escaped-for-XML) HTML body; after the XML
    # parse it is the raw HTML string again:
    content = e.findtext(f"{ns}content")
    assert "<img src=" in content  # the image tag (HTML, not XML)
    assert "<p>Image data:</p>" in content
    # the source URL's & and " were entity-escaped when the HTML was built,
    # so they survive as &amp; / &quot; in the parsed content:
    assert 'href="http://e.com/a?b=1&amp;c=&quot;2&quot;"' in content


# ---------------------------------------------------------------------------
# Entry fields
# ---------------------------------------------------------------------------


def test_entry_fields(client, post_factory, db):
    User = get_user_model()
    user = User.objects.create_user(username="alice", password="x")
    p = _post(
        post_factory,
        cached_tags="artist:foo general:bar",
        width=800,
        height=600,
        source="http://example.com/src",
        creator=user,
    )
    body = _body(client)
    assert f"<title>artist:foo general:bar [800x600]</title>" in body
    assert "<summary>artist:foo general:bar</summary>" in body
    assert f"<id>http://testserver/post/{p.id}/</id>" in body
    assert f'<link rel="enclosure" href="http://testserver{p.preview_url}"/>' in body
    assert "<name>alice</name>" in body
    assert "<uri>http://testserver/user/alice/</uri>" in body
    # entry <updated> uses updated_at
    assert f"<updated>{_iso8601(p.updated_at)}</updated>" in body


def test_anonymous_author_when_no_creator(client, post_factory):
    p = _post(post_factory, cached_tags="t")
    body = _body(client)
    assert "<name>Anonymous</name>" in body
    assert "<uri>http://testserver/user/</uri>" in body
    # the image still links to the (creator-less) post
    assert f'&lt;a href="http://testserver/post/{p.id}/"&gt;' in body


def test_content_is_escaped_html(client, post_factory):
    p = _post(post_factory, cached_tags="t")
    body = _body(client)
    # type="html" content is escaped (RFC 4282), so tags appear as entities
    assert '<content type="html">' in body
    assert f'&lt;img src="http://testserver{p.preview_url}" alt=""&gt;' in body
    assert "<img src=" not in body  # no raw (unescaped) img tag in the XML


def test_title_and_summary_escape_special_chars(client, post_factory):
    p = _post(post_factory, cached_tags='a<b&"c"')
    body = _body(client)
    # cached_tags with markup is escaped in <title>/<summary> (text content
    # escapes & < >; quotes need no escaping in character data)
    assert "<title>a&lt;b&amp;\"c\" [" in body
    assert "<summary>a&lt;b&amp;\"c\"</summary>" in body


# ---------------------------------------------------------------------------
# verbose
# ---------------------------------------------------------------------------


def test_verbose_shows_dimension_and_source(client, post_factory):
    p = _post(
        post_factory,
        cached_tags="t",
        width=800,
        height=600,
        source="http://example.com/s",
    )
    body = _body(client, ATOM_URL + "?verbose=1")
    assert "Image data:" in body
    assert "Dimension: 800x600" in body
    assert 'rel="nofollow"' in body
    assert "http://example.com/s" in body


def test_verbose_omits_source_when_blank(client, post_factory):
    _post(post_factory, cached_tags="t", width=800, height=600)
    body = _body(client, ATOM_URL + "?verbose=1")
    assert "Image data:" in body
    assert "Dimension: 800x600" in body
    assert "Source:" not in body


@pytest.mark.parametrize("src", [
    " javascript:alert(1)",     # leading space: urlsplit scheme == "" (WHATWG executes)
    "//evil.example/steal",     # protocol-relative
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "JAVASCRIPT:alert(1)",      # scheme is case-insensitive
])
def test_verbose_source_non_http_not_linked(client, post_factory, src):
    """XSS guard (Moebooru links post.source unconditionally): only an
    explicit http/https scheme is linked. ``''``/protocol-relative/
    javascript:/data: URIs — which WHATWG-URL feed readers will execute
    — must render as escaped text, never an href."""
    _post(post_factory, cached_tags="t", width=100, height=100, source=src)
    body = _body(client, ATOM_URL + "?verbose=1")
    # the source text is present (escaped) but never as a link target
    assert "Source:" in body
    assert f'href="{src}"' not in body
    # the strict check: no href attribute in the feed may carry a
    # non-http(s) scheme (the post link + preview are http(s) already)
    for href in re.findall(r'href="([^"]*)"', body):
        assert href.split(":", 1)[0].lower() in ("http", "https"), href


def test_non_verbose_has_no_data_block(client, post_factory):
    _post(post_factory, cached_tags="t", width=800, height=600,
          source="http://example.com/s")
    body = _body(client)
    assert "Image data:" not in body
    assert "Dimension:" not in body


def test_verbose_empty_param_is_falsy(client, post_factory):
    _post(post_factory, cached_tags="t", width=800, height=600)
    body = _body(client, ATOM_URL + "?verbose=")
    assert "Image data:" not in body


# ---------------------------------------------------------------------------
# Limit + ordering + filtering
# ---------------------------------------------------------------------------


def test_limit_is_40(client, post_factory):
    for _ in range(45):
        _post(post_factory)
    body = _body(client)
    assert body.count("<entry>") == 40


def test_newest_first(client, post_factory):
    old = _post(post_factory, created_at=timezone.now() - timedelta(days=2))
    new = _post(post_factory, created_at=timezone.now() - timedelta(days=1))
    body = _body(client)
    # default ordering is -id; the newer post (higher id) comes first
    assert body.index(f"/post/{new.id}/") < body.index(f"/post/{old.id}/")


def test_tags_query_filters(client, post_factory):
    a = _post(post_factory, cached_tags="alpha", tag_array=["alpha"])
    b = _post(post_factory, cached_tags="beta", tag_array=["beta"])
    body = _body(client, ATOM_URL + "?tags=alpha")
    assert f"/post/{a.id}/" in body
    assert f"/post/{b.id}/" not in body


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------


def test_excludes_deleted(client, post_factory):
    active = _post(post_factory)
    deleted = _post(post_factory, status=Post.STATUS_DELETED)
    body = _body(client)
    assert f"/post/{active.id}/" in body
    assert f"/post/{deleted.id}/" not in body


def test_excludes_not_shown(client, post_factory):
    shown = _post(post_factory, is_shown_in_index=True)
    hidden = _post(post_factory, is_shown_in_index=False)
    body = _body(client)
    assert f"/post/{shown.id}/" in body
    assert f"/post/{hidden.id}/" not in body


def test_shown_only_includes_hidden(client, post_factory):
    hidden = _post(post_factory, is_shown_in_index=False)
    body = _body(client, ATOM_URL + "?tags=shown:only")
    assert f"/post/{hidden.id}/" in body


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def test_invalid_query_is_400(client, post_factory):
    resp = client.get(ATOM_URL + "?tags=score:abc")
    assert resp.status_code == 400
    assert b"Invalid query" in resp.content


# ---------------------------------------------------------------------------
# Root alias (Moebooru routes.rb also maps /atom to post#atom)
# ---------------------------------------------------------------------------


def test_root_atom_alias(client, post_factory):
    _post(post_factory, cached_tags="t")
    resp = client.get("/atom/")
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("application/atom+xml")
    assert resp.content.decode().count("<entry>") == 1
