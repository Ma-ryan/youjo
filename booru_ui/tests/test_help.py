"""
Help section tests (Moebooru HelpController port).

The /help/ index must only link to topics that actually exist on youjo
(Moebooru's own index lists pages youjo never had), and every help topic
must render.
"""
from __future__ import annotations

import re

import pytest
from django.test import Client


@pytest.fixture
def client(db):
    return Client()


@pytest.mark.django_db
def test_help_index_lists_topics(client):
    resp = client.get("/help/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "<h1>Help</h1>" in body
    for topic in (
        "about", "faq", "start", "users", "posts", "tags", "alias",
        "implication", "ratings", "voting", "favorites", "comments",
        "dtext", "dmail", "notes", "pools", "post_relationships",
        "image_sampling",
        "forum", "wiki", "artists", "bookmarklet", "cheatsheet", "api",
    ):
        assert f'/help/{topic}' in body, f"index missing link to /help/{topic}"


@pytest.mark.django_db
def test_help_index_links_all_resolve(client):
    body = client.get("/help/").content.decode()
    links = re.findall(r'href="(/help/[^"]+)"', body)
    assert links
    for link in links:
        assert client.get(link).status_code == 200, f"broken help link {link}"


@pytest.mark.django_db
def test_all_help_topics_render(client):
    from booru_ui.views import _HELP_TOPICS

    assert len(_HELP_TOPICS) == 18
    for topic in _HELP_TOPICS:
        resp = client.get(f"/help/{topic}")
        assert resp.status_code == 200, topic
        assert "<h1>" in resp.content.decode(), topic


@pytest.mark.django_db
def test_help_unknown_topic_404(client):
    assert client.get("/help/nope").status_code == 404
    # the literal routes still take precedence over the <topic> pattern
    for literal in ("ratings", "tags", "alias", "implication", "artists"):
        assert client.get(f"/help/{literal}").status_code == 200, literal


@pytest.mark.django_db
def test_cheatsheet_documents_youjo_metatags(client):
    body = client.get("/help/cheatsheet").content.decode()
    # search metatags implemented in booru_core.search
    for token in (
        "vote:3:bob", "-vote:bob", "fav:bob", "sub:alice:name",
        "status:active", "shown:only", "holds:only", "unlocked:rating",
        "parent:none", "ext:jpg", "pool:10", "order:vote", "order:fav",
        "ratio:16:9", "limit:50", "md5:foo",
    ):
        assert token in body, token
    # tagging metatags implemented in booru_core.services
    for token in (
        "artist:wakatsuki_sana", "character:gasai_yuno",
        "copyright:mirai_nikki", "circle:skytank", "faults:cropped",
        "ambiguous:sakura", "hold", "unhold", "+flag",
        "source:http://site.com/page", "rating:questionable",
        "parent:1234", "child:1234", "pool:10",
    ):
        assert token in body, token


@pytest.mark.django_db
def test_help_pages_do_not_advertise_missing_features(client):
    # Moebooru features youjo does not have must not be documented as if
    # they existed.
    for topic in _HELP_TOPICS_ALL:
        body = client.get(f"/help/{topic}").content.decode().lower()
        for missing in ("bookmarklet", "firefox extension", "tag script", "mass tag edit"):
            assert missing not in body, f"{topic} advertises {missing!r}"


_HELP_TOPICS_ALL = [
    "about", "faq", "start", "users", "posts", "voting", "favorites",
    "comments", "dmail", "dtext", "notes", "pools", "post_relationships",
    "image_sampling", "forum", "wiki", "cheatsheet", "api",
]
