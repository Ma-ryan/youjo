"""
Artist registry tests: /artist/ index (Moebooru artist#index parity),
show (wiki redirect), create/edit/delete (member/privileged), notes via
the wiki page, alias/group relations, URL search, and the /artists/
legacy redirect.
"""
from __future__ import annotations

from urllib.parse import unquote

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.artists import (
    ArtistError,
    create_artist,
    normalize_artist_name,
    update_artist,
)
from booru_core.models import (
    Artist,
    LEVEL_MEMBER,
    LEVEL_PRIVILEGED,
    Post,
    Tag,
    WikiPage,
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


def _artist(name: str, **kw) -> Artist:
    return Artist.objects.create(name=normalize_artist_name(name), **kw)


def _tagged_post(tags: list[str], source: str = "") -> Post:
    post = Post.objects.create(
        md5=f"{Post.objects.count() + 1:032x}",
        file_ext="jpg",
        file_size=1024,
        width=100,
        height=100,
        status=Post.STATUS_ACTIVE,
        source=source,
        cached_tags=" ".join(sorted(tags)),
        tag_array=sorted(tags),
    )
    touch_tags(tags, +1)
    return post


def _create(client: Client, name: str, **fields) -> "Client.Response":
    data = {"artist[name]": name}
    data.update(fields)
    return client.post("/artist/new/", data)


# ---------------------------------------------------------------------------
# engine
# ---------------------------------------------------------------------------

def test_normalize_artist_name():
    assert normalize_artist_name("  Foo Bar ") == "foo_bar"
    assert normalize_artist_name("ALICE") == "alice"
    assert normalize_artist_name("") == ""


@pytest.mark.django_db
def test_create_artist_validation(db):
    user = _make_user("creator")
    with pytest.raises(ArtistError, match="can't be blank"):
        create_artist(user, "  ", "", "", "", "")
    _artist("foo")
    with pytest.raises(ArtistError, match="already exists"):
        create_artist(user, "foo", "", "", "", "")
    # self-reference in the child lists is rejected
    with pytest.raises(ArtistError, match="alias or member of itself"):
        create_artist(user, "solo", "", "solo", "", "")
    with pytest.raises(ArtistError, match="alias and a member"):
        create_artist(user, "both", "", "x", "x", "")


@pytest.mark.django_db
def test_create_artist_relations_and_notes(db):
    user = _make_user("creator")
    artist = create_artist(
        user,
        "foo bar",
        "https://foo.example",
        "baz, qux",
        "circle member",
        "h4. Notes body",
    )
    assert artist.name == "foo_bar"
    assert artist.urls == "https://foo.example"
    baz = Artist.objects.get(name="baz")
    qux = Artist.objects.get(name="qux")
    member = Artist.objects.get(name="circle_member")
    assert baz.alias_id == artist.id and qux.alias_id == artist.id
    assert member.group_id == artist.id
    page = WikiPage.objects.get(title="foo_bar")
    assert page.body == "h4. Notes body"
    assert page.user_id == user.id


@pytest.mark.django_db
def test_update_artist_renames_and_follows_wiki(db):
    user = _make_user("creator")
    artist = create_artist(user, "old_name", "", "", "", "notes here")
    update_artist(artist, user, "new name", "", "", "", "")
    artist.refresh_from_db()
    assert artist.name == "new_name"
    assert WikiPage.objects.filter(title="new_name").exists()
    assert not WikiPage.objects.filter(title="old_name").exists()


@pytest.mark.django_db
def test_update_artist_reassigns_children(db):
    user = _make_user("creator")
    a = create_artist(user, "a", "", "b, c", "", "")
    b = Artist.objects.get(name="b")
    assert b.alias_id == a.id
    # drop c, add d
    update_artist(a, user, "a", "", "b, d", "", "")
    b.refresh_from_db()
    c = Artist.objects.get(name="c")
    d = Artist.objects.get(name="d")
    assert b.alias_id == a.id
    assert c.alias_id is None
    assert d.alias_id == a.id


# ---------------------------------------------------------------------------
# /artist/ index
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_index_empty(client, db):
    html = client.get("/artist/").content.decode()
    # Moebooru artist/index.html.erb: no page heading, just the empty state
    assert "No artists found." in html
    assert "<h3>" not in html
    assert 'class="sidebar"' not in html


def test_index_last_modified_format_and_plain_updater(client, db):
    """Moebooru: 'Nov 20 2026, 19:24' (no comma after the day) and a
    plain-text 'Updated by' column."""
    from datetime import datetime

    from django.utils import timezone

    a = _artist("date_probe")
    Artist.objects.filter(id=a.id).update(
        updated_at=timezone.make_aware(datetime(2026, 11, 20, 19, 24))
    )
    html = client.get("/artist/").content.decode()
    assert "Nov 20 2026, 19:24" in html
    assert "Nov 20, 2026" not in html


@pytest.mark.django_db
def test_index_lists_with_permission_links(client):
    a = _artist("alpha")
    _artist("beta")
    # guest: no E/D links
    guest = client.get("/artist/").content.decode()
    assert "alpha" in guest and "beta" in guest
    assert f'/artist/{a.id}/edit/' not in guest
    assert f'/artist/{a.id}/delete/' not in guest
    assert '/?tags=alpha' in guest
    # member: E links, no D
    _make_user("member", client=client)
    member = client.get("/artist/").content.decode()
    assert f'/artist/{a.id}/edit/' in member
    assert f'/artist/{a.id}/delete/' not in member
    # privileged: D links too
    priv = Client()
    _make_user("priv", LEVEL_PRIVILEGED, priv)
    html = priv.get("/artist/").content.decode()
    assert f'/artist/{a.id}/delete/' in html


@pytest.mark.django_db
def test_index_shows_alias_and_group(client):
    parent = _artist("parent")
    group = _artist("circle")
    _artist("kid", alias=parent, group=group)
    html = client.get("/artist/").content.decode()
    assert f'&rarr; <a href="/artist/{parent.id}/" title="is an alias of">parent</a>' in html
    assert f'[<a href="/artist/{group.id}/" title="is a member of">circle</a>]' in html


@pytest.mark.django_db
def test_index_name_filter_is_normalized_prefix(client):
    _artist("foo_bar")
    _artist("foobar")
    _artist("bar_foo")
    # "Foo" → normalized prefix "foo": matches foo_bar and foobar only
    html = client.get("/artist/?name=Foo").content.decode()
    assert "foo_bar" in html and "foobar" in html
    assert "bar_foo" not in html


@pytest.mark.django_db
def test_index_url_filter(client):
    _artist("linked", urls="https://linked.example/blog\nhttps://elsewhere.example")
    _artist("unlinked", urls="https://other.example")
    html = client.get("/artist/?url=linked.example").content.decode()
    assert "linked" in html and "unlinked" not in html


@pytest.mark.django_db
def test_index_json_branch(client):
    # Moebooru `match "artist(.:format)" => "artist#index"` — /artist.json
    # serves the page as a bare JSON array (the edit form's "Find
    # artists" link posts {url, limit} to it).
    _artist("linked", urls="https://linked.example/blog\nhttps://elsewhere.example")
    _artist("unlinked", urls="https://other.example")
    # GET with a url filter
    resp = client.get("/artist.json", {"url": "linked.example"})
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("application/json")
    data = resp.json()
    assert isinstance(data, list)
    assert [a["name"] for a in data] == ["linked"]
    assert all("id" in a and "name" in a for a in data)
    # POST (the RelatedTags artist-url branch)
    resp = client.post("/artist.json", {"url": "linked.example", "limit": "10"})
    assert resp.json() == data
    # name prefix filter + unfiltered first-25
    _artist("zz_last")
    assert [a["name"] for a in client.get("/artist.json", {"name": "linked"}).json()] == ["linked"]
    unfiltered = client.get("/artist.json").json()
    assert len(unfiltered) == 3


@pytest.mark.django_db
def test_index_order_date(client):
    from datetime import timedelta

    from django.utils import timezone

    _artist("older")
    newer = _artist("newer")
    newer.updated_at = timezone.now() + timedelta(minutes=5)
    newer.save(update_fields=["updated_at"])
    html = client.get("/artist/?order=date").content.decode()
    # anchor on the rows' P links — the bare words occur earlier in
    # "placeholder" inside the search form
    assert html.index('href="/?tags=newer"') < html.index('href="/?tags=older"')


@pytest.mark.django_db
def test_index_pagination(client):
    for i in range(30):
        _artist(f"artist_{i:02d}")
    html = client.get("/artist/").content.decode()
    assert "Next &#8594;" in html
    # boxed paginator: page numbers, not just arrows
    assert '<em class="current" aria-label="Page 1" aria-current="page">1</em>' in html
    assert 'href="/artist/?page=2"' in html
    # 25/page unfiltered → 5 on page 2
    page2 = client.get("/artist/?page=2").content.decode()
    assert page2.count('title="Find"') == 5
    assert "&#8592; Previous" in page2
    assert '<em class="current" aria-label="Page 2" aria-current="page">2</em>' in page2
    # 50/page when filtered → all 30 on one page
    filtered = client.get("/artist/?name=artist_").content.decode()
    assert "Next &#8594;" not in filtered


# ---------------------------------------------------------------------------
# /artist/<id>/ show + name show
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_show_redirects_to_wiki(client):
    a = _artist("blue_pencil")
    resp = client.get(f"/artist/{a.id}/")
    assert resp.status_code == 302
    assert resp["Location"] == "/wiki/show/?title=blue_pencil"
    assert client.get("/artist/9999/").status_code == 404


@pytest.mark.django_db
def test_show_by_name(client):
    _artist("known_artist")
    resp = client.get("/artist/show/?name=Known_Artist")
    assert resp.status_code == 302
    assert resp["Location"] == "/wiki/show/?title=known_artist"
    # unknown → create form pre-filled
    resp = client.get("/artist/show/?name=unknown_artist")
    assert resp.status_code == 302
    assert resp["Location"] == "/artist/new/?name=unknown_artist"


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_new_requires_login(client):
    resp = client.get("/artist/new/")
    assert resp.status_code == 302
    assert "login" in resp["Location"]


@pytest.mark.django_db
def test_new_prefills_from_name(client):
    _tagged_post(["mario"], source="https://mario.example/profile")
    _tagged_post(["mario"], source="not-a-url")
    _make_user("member", client=client)
    html = client.get("/artist/new/?name=mario").content.decode()
    assert 'value="mario"' in html
    assert "https://mario.example/profile" in html


@pytest.mark.django_db
def test_new_creates(client):
    _make_user("member", client=client)
    resp = _create(
        client,
        "Mario Kart",
        **{
            "artist[urls]": "https://mk.example",
            "artist[alias_names]": "mk_artist",
            "artist[member_names]": "nintendo",
            "artist[notes]": "h4. About",
        },
    )
    assert resp.status_code == 302
    artist = Artist.objects.get(name="mario_kart")
    assert unquote(resp["Location"]) == f"/artist/{artist.id}/?notice=Artist created"
    assert Artist.objects.get(name="mk_artist").alias_id == artist.id
    assert Artist.objects.get(name="nintendo").group_id == artist.id
    assert WikiPage.objects.get(title="mario_kart").body == "h4. About"


@pytest.mark.django_db
def test_new_duplicate_shows_error(client):
    _artist("taken")
    _make_user("member", client=client)
    resp = _create(client, "taken")
    assert resp.status_code == 200
    assert "Artist already exists" in resp.content.decode()


@pytest.mark.django_db
def test_new_alias_of_flow(client):
    parent = _artist("reference")
    _make_user("member", client=client)
    html = client.get(f"/artist/new/?alias_of={parent.id}").content.decode()
    assert "Alias for" in html
    assert f'name="artist[alias_of]" value="{parent.id}"' in html
    resp = _create(client, "alt_name", **{"artist[alias_of]": str(parent.id)})
    assert resp.status_code == 302
    assert Artist.objects.get(name="alt_name").alias_id == parent.id


# ---------------------------------------------------------------------------
# edit / update
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_commit_relations_is_constant_round_trips():
    """_commit_relations must not be O(N) queries (Moebooru loops
    find_or_create_by per name): one fetch for existing children, one
    bulk_create for the missing ones, one UPDATE for the re-point. The
    query count must not grow with the number of names."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from booru_core.artists import _commit_relations

    parent = _artist("parent-artist")
    updater = _make_user("relBatch")

    with CaptureQueriesContext(connection) as ctx5:
        _commit_relations(parent, [f"alias-{i}" for i in range(5)], [], updater)
    n5 = len(ctx5.captured_queries)
    assert Artist.objects.filter(alias=parent).count() == 5
    for i in range(5):
        child = Artist.objects.get(name=f"alias-{i}")
        assert child.alias_id == parent.id
        assert child.updater_id == updater.id

    # a bigger list (with several pre-existing children) must cost the
    # same number of round-trips
    with CaptureQueriesContext(connection) as ctx8:
        _commit_relations(parent, [f"alias-{i}" for i in range(8)], [], updater)
    assert len(ctx8.captured_queries) == n5
    assert Artist.objects.filter(alias=parent).count() == 8


@pytest.mark.django_db
def test_edit_requires_member(client):
    a = _artist("some_artist")
    _make_user("sub", level=10, client=client)
    assert client.get(f"/artist/{a.id}/edit/").status_code == 403


@pytest.mark.django_db
def test_edit_prefills_from_wiki(client):
    a = _artist("pencil", urls="https://p.example")
    WikiPage.objects.create(title="pencil", body="h4. bio")
    _make_user("member", client=client)
    html = client.get(f"/artist/{a.id}/edit/").content.decode()
    assert 'value="pencil"' in html
    assert "https://p.example" in html
    assert "h4. bio" in html
    assert 'action="/artist/%d/update/"' % a.id in html


@pytest.mark.django_db
def test_update_persists(client):
    a = _artist("pencil")
    _make_user("member", client=client)
    resp = client.post(
        f"/artist/{a.id}/update/",
        {
            "artist[name]": "pencil",
            "artist[urls]": "https://p.example/new",
            "artist[alias_names]": "pen_artist",
            "artist[member_names]": "",
            "artist[notes]": "updated notes",
        },
    )
    assert resp.status_code == 302
    assert unquote(resp["Location"]) == f"/artist/{a.id}/?notice=Artist updated"
    a.refresh_from_db()
    assert a.urls == "https://p.example/new"
    assert Artist.objects.get(name="pen_artist").alias_id == a.id
    assert WikiPage.objects.get(title="pencil").body == "updated notes"


@pytest.mark.django_db
def test_update_rejects_locked_notes(client):
    a = _artist("locked_artist")
    WikiPage.objects.create(title="locked_artist", body="x", is_locked=True)
    _make_user("member", client=client)
    resp = client.post(
        f"/artist/{a.id}/update/",
        {
            "artist[name]": "locked_artist",
            "artist[urls]": "",
            "artist[alias_names]": "",
            "artist[member_names]": "",
            "artist[notes]": "should fail",
        },
    )
    assert resp.status_code == 302
    assert "error=" in resp["Location"]
    assert WikiPage.objects.get(title="locked_artist").body == "x"


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_delete_permissions(client):
    a = _artist("doomed")
    resp = client.get(f"/artist/{a.id}/delete/")
    assert resp.status_code == 302 and "login" in resp["Location"]
    _make_user("member", client=client)
    assert client.get(f"/artist/{a.id}/delete/").status_code == 403


@pytest.mark.django_db
def test_delete_unlinks_children(client):
    parent = _artist("parent")
    child = _artist("child", alias=parent)
    _make_user("priv", LEVEL_PRIVILEGED, client=client)
    # GET → confirmation page
    html = client.get(f"/artist/{parent.id}/delete/").content.decode()
    assert "delete" in html.lower()
    # POST commit=Yes → deleted, child unlinked (SET_NULL)
    resp = client.post(f"/artist/{parent.id}/delete/", {"commit": "Yes"})
    assert resp.status_code == 302
    assert unquote(resp["Location"]) == "/artist/?notice=Artist deleted"
    assert not Artist.objects.filter(id=parent.id).exists()
    child.refresh_from_db()
    assert child.alias_id is None


# ---------------------------------------------------------------------------
# preview
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_preview_renders_dtext(client, db):
    resp = client.post("/artist/preview/", {"artist[notes]": "[b]bold[/b] text"})
    assert resp.status_code == 200
    assert "<strong>bold</strong>" in resp.content.decode()
    assert client.get("/artist/preview/").status_code == 405


# ---------------------------------------------------------------------------
# legacy /artists/ + wiki artist block + nav
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_legacy_artists_url_redirects(client, db):
    resp = client.get("/artists/?name=foo&order=date")
    assert resp.status_code == 302
    assert resp["Location"] == "/artist/?name=foo&order=date"


@pytest.mark.django_db
def test_wiki_show_artist_block(client):
    parent = _artist("studio")
    _artist("member_one", group=parent)
    a = _artist("lead_artist", alias=parent, urls="https://lead.example")
    # the artist's own page: info table + subnavbar actions
    member_one = Artist.objects.get(name="member_one")
    _make_user("member", client=client)
    html = client.get("/wiki/show/?title=lead_artist").content.decode()
    assert "<th>Alias for</th>" in html
    assert f'<a href="/artist/{parent.id}/">{parent.name}</a>' in html
    assert "<a href=\"https://lead.example\">https://lead.example</a>" in html
    assert f'/artist/{a.id}/edit/' in html
    assert "Alias Artist" not in html  # an alias artist can't be aliased again
    # the parent's page lists its members and aliases
    parent_html = client.get("/wiki/show/?title=studio").content.decode()
    assert f'<a href="/artist/{member_one.id}/">{member_one.name}</a>' in parent_html
    assert f'<a href="/artist/{a.id}/">{a.name}</a>' in parent_html
    assert f"/artist/new/?alias_of={parent.id}" in parent_html
    # an artist-type tag WITHOUT a registry entry offers Create Artist
    _tagged_post(["ghost_artist"])
    Tag.objects.filter(name="ghost_artist").update(tag_type=Tag.TYPE_ARTIST)
    ghost_html = client.get("/wiki/show/?title=ghost_artist").content.decode()
    assert "/artist/new/?name=ghost_artist" in ghost_html
    # a non-artist tag gets no artist links
    _tagged_post(["plain_tag"])
    plain_html = client.get("/wiki/show/?title=plain_tag").content.decode()
    assert "Edit Artist" not in plain_html
    assert "Create Artist" not in plain_html


@pytest.mark.django_db
def test_nav_links_to_singular_artist(client, db):
    html = client.get("/").content.decode()
    # Moebooru menu labels (layouts/_menu.html.erb + en.yml)
    assert '<a href="/artist/?order=date">Artists</a>' in html
    assert '<a href="/artist/">View Artists</a>' in html
    assert '<a class="help-item artist" href="/help/artists">Artist Help</a>' in html


@pytest.mark.django_db
def test_help_artists_renders(client, db):
    html = client.get("/help/artists").content.decode()
    assert "Help: Artists" in html
    assert "/artist/new/" in html


@pytest.mark.django_db
def test_commit_notes_locked_race_converts_to_artist_error(db, monkeypatch):
    """A mod locking the artist's wiki page between the caller's check
    and the save's row lock must fail with the same "Notes are locked"
    error as the pre-lock check (no 500, no write)."""
    from booru_core import artists
    from booru_core.services import find_wiki_page, save_wiki_page

    user = _make_user("editor")
    artist = _artist("racy artist")
    page = WikiPage(title=artist.name, body="v1", user=user)
    save_wiki_page(page)
    stale = find_wiki_page(artist.name)  # the caller's pre-lock read

    page.is_locked = True                # locked in the DB in between
    page.user = user
    save_wiki_page(page, allow_locked=True)

    monkeypatch.setattr(artists, "find_wiki_page", lambda name: stale)
    with pytest.raises(ArtistError, match="Notes are locked"):
        artists._commit_notes(artist, "v2 sneak", user)
    saved = find_wiki_page(artist.name)
    assert saved.body == "v1"
