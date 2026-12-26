"""
Tag index (/tag/) and tag detail (/tag/<name>/) tests:
Moebooru TagController#index parity (name wildcard filter, type filter,
name/count/date ordering, limit semantics, Posts/Name/Type/Action table)
and #show (wiki redirect) / #edit / #update (member tag editing).
"""
from __future__ import annotations

from urllib.parse import unquote

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_MEMBER,
    Tag,
)
from booru_core.services import touch_tags

User = get_user_model()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER, client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    profile = user.profile
    profile.level = level
    profile.save(update_fields=["level"])
    user.profile = profile
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


def _tag(name: str, count: int = 0, tag_type: int = Tag.TYPE_GENERAL,
         ambiguous: bool = False) -> Tag:
    tag = Tag.objects.create(name=name, tag_type=tag_type, ambiguous=ambiguous)
    if count:
        touch_tags([name], count)  # F() increment → post_count == count
    return tag


# ---------------------------------------------------------------------------
# /tag/ index
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_index_lists_tags_with_links_and_counts(client):
    _tag("blue_hair", count=3)
    html = client.get("/tag/").content.decode()
    assert '<a href="/wiki/show/?title=blue_hair">?</a>' in html
    assert '<a href="/?tags=blue_hair">blue_hair</a>' in html
    assert "<td class=\"num\">3</td>" in html
    # Moebooru tag/index.html.erb: no heading/sidebar; the Tags subnavbar
    assert "<h3>" not in html
    assert 'class="sidebar"' not in html
    assert '/tag/popular_by_day/' in html
    assert '/tag/alias/' in html
    assert '/tag/implication/' in html


@pytest.mark.django_db
def test_index_default_order_is_name(client):
    _tag("zeta")
    _tag("alpha")
    _tag("mid")
    html = client.get("/tag/").content.decode()
    assert html.index("alpha") < html.index("mid") < html.index("zeta")


@pytest.mark.django_db
def test_index_name_filter_is_contains_by_default(client):
    _tag("blue_hair")
    _tag("hairband")
    _tag("hat")
    html = client.get("/tag/?name=hair").content.decode()
    assert "blue_hair" in html and "hairband" in html
    assert "hat" not in html


@pytest.mark.django_db
def test_index_name_filter_wildcards(client):
    _tag("blue_hair")
    _tag("hairband")
    # `hair*` is a prefix, `*hair` a suffix (Moebooru tag#index)
    prefix = client.get("/tag/?name=hair%2A").content.decode()
    assert "hairband" in prefix and "blue_hair" not in prefix
    suffix = client.get("/tag/?name=%2Ahair").content.decode()
    assert "blue_hair" in suffix and "hairband" not in suffix


@pytest.mark.django_db
def test_index_name_filter_escapes_like_metacharacters(client):
    _tag("a_b")
    _tag("axb")
    # `_` is a single-character LIKE wildcard and must stay literal
    html = client.get("/tag/?name=a_b").content.decode()
    assert "a_b" in html
    assert "axb" not in html


@pytest.mark.django_db
def test_index_type_filter(client):
    _tag("general_tag")
    _tag("artist_tag", tag_type=Tag.TYPE_ARTIST)
    html = client.get("/tag/?type=1").content.decode()
    assert "artist_tag" in html
    assert "general_tag" not in html
    # an invalid type value is ignored, not treated as 0
    all_html = client.get("/tag/?type=banana").content.decode()
    assert "artist_tag" in all_html and "general_tag" in all_html


@pytest.mark.django_db
def test_index_order_count(client):
    _tag("low", count=1)
    _tag("high", count=9)
    _tag("mid", count=5)
    html = client.get("/tag/?order=count").content.decode()
    assert html.index("high") < html.index("mid") < html.index("low")


@pytest.mark.django_db
def test_index_order_date_newest_first(client):
    _tag("first")
    _tag("second")
    html = client.get("/tag/?order=date").content.decode()
    assert html.index("second") < html.index("first")


@pytest.mark.django_db
def test_index_limit_and_pagination(client):
    for i in range(65):
        _tag(f"tag{i:02d}")
    html = client.get("/tag/").content.decode()
    assert "Next &#8594;" in html
    assert '<em class="current" aria-label="Page 1" aria-current="page">1</em>' in html
    # 50/page by default → 15 on page 2
    page2 = client.get("/tag/?page=2").content.decode()
    assert page2.count("<td class=\"num\">0</td>") == 15
    assert "&#8592; Previous" in page2
    # limit=0 → 30/page (Moebooru HTML quirk)
    zero = client.get("/tag/?limit=0").content.decode()
    assert zero.count("<td class=\"num\">0</td>") == 30
    # explicit limit wins
    small = client.get("/tag/?limit=10").content.decode()
    assert small.count("<td class=\"num\">0</td>") == 10


@pytest.mark.django_db
def test_index_paginator_preserves_filters(client):
    for i in range(65):
        _tag(f"hair_{i:02d}" if i % 2 else f"other_{i:02d}")
    html = client.get("/tag/?name=hair&order=count&limit=10").content.decode()
    next_link = html.split('rel="next"')[1].split("href=\"", 1)[1].split("\"", 1)[0]
    for fragment in ("name=hair", "order=count", "limit=10", "page=2"):
        assert fragment in next_link


@pytest.mark.django_db
def test_index_ambiguous_and_action_links(client):
    _tag("plain_tag")
    fuzzy = _tag("fuzzy_tag", ambiguous=True)
    # guest: no Edit column, ambiguous marker in the Type cell
    guest = client.get("/tag/").content.decode()
    assert "<td>general, ambiguous</td>" in guest
    assert '/tag/plain_tag/edit/' not in guest
    # Moebooru: History links to /history/?search=tag:<id>
    assert f'/history/?search=tag:{fuzzy.id}' in guest
    # member: Edit link per row
    _make_user("member", client=client)
    member = client.get("/tag/").content.decode()
    assert f'/tag/plain_tag/edit/' in member
    assert f'/tag/fuzzy_tag/edit/' in member


@pytest.mark.django_db
def test_index_name_cell_carries_type_color_class(client):
    _tag("mario", tag_type=Tag.TYPE_CHARACTER)
    html = client.get("/tag/").content.decode()
    assert 'tag-type-character' in html


# ---------------------------------------------------------------------------
# /tag/<name>/ — show (Moebooru tag#show: redirect to the wiki page)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_tag_show_redirects_to_wiki(client):
    _tag("blue_hair")
    resp = client.get("/tag/blue_hair/")
    assert resp.status_code == 302
    assert resp["Location"] == "/wiki/show/?title=blue_hair"


@pytest.mark.django_db
def test_tag_show_normalizes_the_name(client):
    _tag("blue_hair")
    resp = client.get("/tag/Blue_Hair/")
    assert resp.status_code == 302
    assert resp["Location"] == "/wiki/show/?title=blue_hair"


@pytest.mark.django_db
def test_tag_show_404_for_unknown_tag(client):
    assert client.get("/tag/no_such_tag/").status_code == 404


@pytest.mark.django_db
def test_tag_detail_routes_do_not_shadow_rule_routes(client):
    # the literal /tag/alias/ + /tag/implication/ routes must still win
    # over /tag/<str:name>/
    assert client.get("/tag/alias/").status_code == 200
    assert client.get("/tag/implication/").status_code == 200
    assert "Edit tag" not in client.get("/tag/alias/").content.decode()


# ---------------------------------------------------------------------------
# /tag/<name>/edit/ + /tag/<name>/update/ — member tag editing
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_tag_edit_requires_login(client):
    _tag("blue_hair")
    resp = client.get("/tag/blue_hair/edit/")
    assert resp.status_code == 302
    assert "login" in resp["Location"]


@pytest.mark.django_db
def test_tag_edit_denied_below_member(client):
    _tag("blue_hair")
    _make_user("submember", level=10, client=client)
    assert client.get("/tag/blue_hair/edit/").status_code == 403


@pytest.mark.django_db
def test_tag_edit_renders_form(client):
    tag = _tag("blue_hair", tag_type=Tag.TYPE_ARTIST, ambiguous=True)
    _make_user("member", client=client)
    html = client.get(f"/tag/{tag.name}/edit/").content.decode()
    assert f'action="/tag/{tag.name}/update/"' in html
    assert f'name="display_name" value="{tag.name}" readonly' in html
    assert '<option value="1" selected>Artist</option>' in html
    assert 'name="tag[is_ambiguous]" value="1" checked' in html


@pytest.mark.django_db
def test_tag_edit_404_for_unknown_tag(client):
    _make_user("member", client=client)
    assert client.get("/tag/no_such_tag/edit/").status_code == 404


@pytest.mark.django_db
def test_tag_update_persists_type_and_ambiguity(client):
    tag = _tag("blue_hair")
    _make_user("member", client=client)
    resp = client.post(
        f"/tag/{tag.name}/update/",
        {"tag[tag_type]": str(Tag.TYPE_ARTIST), "tag[is_ambiguous]": "1"},
    )
    assert resp.status_code == 302
    assert unquote(resp["Location"]) == "/tag/?notice=Tag updated"
    tag.refresh_from_db()
    assert tag.tag_type == Tag.TYPE_ARTIST
    assert tag.ambiguous is True


@pytest.mark.django_db
def test_tag_update_clears_ambiguity_when_unset(client):
    tag = _tag("blue_hair", ambiguous=True)
    _make_user("member", client=client)
    client.post(f"/tag/{tag.name}/update/", {"tag[tag_type]": "0"})
    tag.refresh_from_db()
    assert tag.ambiguous is False
    assert tag.tag_type == Tag.TYPE_GENERAL


@pytest.mark.django_db
def test_tag_update_rejects_invalid_type(client):
    tag = _tag("blue_hair")
    _make_user("member", client=client)
    client.post(f"/tag/{tag.name}/update/", {"tag[tag_type]": "99"})
    tag.refresh_from_db()
    assert tag.tag_type == Tag.TYPE_GENERAL


@pytest.mark.django_db
def test_tag_update_denied_below_member(client):
    _tag("blue_hair")
    _make_user("submember", level=10, client=client)
    resp = client.post(f"/tag/blue_hair/update/", {"tag[tag_type]": "1"})
    assert resp.status_code == 403


@pytest.mark.django_db
def test_tag_update_requires_post(client):
    _tag("blue_hair")
    _make_user("member", client=client)
    resp = client.get("/tag/blue_hair/update/")
    assert resp.status_code == 302
    assert resp["Location"] == "/tag/blue_hair/edit/"


@pytest.mark.django_db
def test_legacy_tags_url_redirects_to_singular(client, db):
    # Moebooru serves the tag index at /tag (bots scrape the singular);
    # the legacy /tags/ 302s with the query string preserved.
    resp = client.get("/tags/?name=hair&order=count")
    assert resp.status_code == 302
    assert resp["Location"] == "/tag/?name=hair&order=count"
    resp = client.get("/tags/")
    assert resp.status_code == 302
    assert resp["Location"] == "/tag/"
