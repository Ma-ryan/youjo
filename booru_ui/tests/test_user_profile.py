"""
Profile page tests (Moebooru user#show / yande.re profile parity).

Covers the stats table (votes ★ row with vote:>=N order:vote links, edits /
tag edits / note edits / wiki edits / forum post counts), the right-hand
tag table (favorite + uploaded artists/copyrights/characters/circles,
favourite tags row), the section order (tag subscriptions → favourites →
uploads), and the favourite-tag add/remove endpoints.
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_MEMBER,
    FavoriteTag,
    ForumPost,
    Note,
    NoteVersion,
    Post,
    PostHistory,
    PostVote,
    Tag,
    TagSubscription,
    WikiPage,
    WikiPageVersion,
)
from booru_core.services import touch_tags

User = get_user_model()


@pytest.fixture
def client():
    return Client()


def _make_user(username: str, client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    user.profile.level = LEVEL_MEMBER
    user.profile.save(update_fields=["level"])
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


def _post(tags: list[str] | None = None, creator=None, **kw) -> Post:
    return Post.objects.create(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=1024,
        width=100,
        height=100,
        status=Post.STATUS_ACTIVE,
        cached_tags=" ".join(sorted(tags or [])),
        tag_array=sorted(tags or []),
        creator=creator,
        **kw,
    )


def _ensure_tag(name: str, tag_type: int = Tag.TYPE_GENERAL):
    tag, _ = Tag.objects.get_or_create(name=name, defaults={"tag_type": tag_type})
    return tag


# ---------------------------------------------------------------------------
# Stats table
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_profile_votes_star_row(client):
    owner = _make_user("starr")
    p1, p2, p3, p3b = (
        _post(["a"], creator=owner), _post(["b"], creator=owner),
        _post(["c"], creator=owner), _post(["d"], creator=owner),
    )
    PostVote.objects.create(post=p1, user=owner, score=1)
    PostVote.objects.create(post=p2, user=owner, score=2)
    PostVote.objects.create(post=p3, user=owner, score=3)
    PostVote.objects.create(post=p3b, user=owner, score=3)

    html = client.get("/user/starr/").content.decode()
    star_html = '<span class="score-on score-voted score-visible">★</span></a>'
    assert f'<a class="star" href="/?tags=vote:%3E%3D1:starr%20order:vote">1 {star_html}' in html
    assert f'<a class="star" href="/?tags=vote:%3E%3D2:starr%20order:vote">1 {star_html}' in html
    assert f'<a class="star" href="/?tags=vote:%3E%3D3:starr%20order:vote">2 {star_html}' in html


@pytest.mark.django_db
def test_profile_edit_counts(client):
    owner = _make_user("edcount")
    post = _post(["a"], creator=owner)
    PostHistory.objects.create(post=post, user=owner, tags="b", tags_previous="a")
    PostHistory.objects.create(post=post, user=owner, rating="s", rating_previous="q")
    note = Note.objects.create(post=post, author=owner, x=0, y=0, width=1, height=1, body="n")
    NoteVersion.objects.create(note=note, post=post, author=owner, version=1)
    wiki = WikiPage.objects.create(title="w")
    WikiPageVersion.objects.create(wiki_page=wiki, user=owner, title="w", body="b", version=1)
    ForumPost.objects.create(creator=owner, title="t", body="b")
    ForumPost.objects.create(creator=owner, title="t2", body="b")

    html = client.get("/user/edcount/").content.decode()

    def row_count(label: str) -> int:
        import re as _re

        start = html.index(f"<strong>{label}</strong>")
        seg = html[start:html.index("</tr>", start)]
        return int(_re.search(r">(\d+)<", seg).group(1))

    assert row_count("Edits") == 4          # 2 post + 1 note + 1 wiki
    assert row_count("Tag Edits") == 2
    assert row_count("Note Edits") == 1
    assert row_count("Wiki Edits") == 1
    assert row_count("User Forum Posts") == 2
    assert "/history/?search=user:edcount" in html
    assert "/history/?search=type:posts%20user:edcount" in html
    assert f"/note/history/?user_id={owner.id}" in html
    assert f"/wiki/recent_changes/?user_id={owner.id}" in html


# ---------------------------------------------------------------------------
# Right-hand tag table
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_profile_favorite_and_uploaded_typed_tags(client):
    owner = _make_user("typed")
    # tags the user uploads (artist + character + circle types)
    _ensure_tag("up_artist", Tag.TYPE_ARTIST)
    _ensure_tag("up_char", Tag.TYPE_CHARACTER)
    _ensure_tag("up_circle", Tag.TYPE_CIRCLE)
    _ensure_tag("plain_tag", Tag.TYPE_GENERAL)
    for _ in range(3):
        _post(["up_artist", "up_char", "up_circle", "plain_tag"], creator=owner)

    # a post by someone else, favourited by the user (artist + character)
    _ensure_tag("fav_artist", Tag.TYPE_ARTIST)
    _ensure_tag("fav_char", Tag.TYPE_CHARACTER)
    other_post = _post(["fav_artist", "fav_char"])
    PostVote.objects.create(post=other_post, user=owner, score=3)

    html = client.get("/user/typed/").content.decode()

    def row(label: str) -> str:
        start = html.index(f"<th>{label}</th>")
        return html[start:html.index("</tr>", start)]

    assert "up_artist" in row("Uploaded Artists")
    assert "up_char" in row("Uploaded Characters")
    assert "up_circle" in row("Uploaded Circles")
    assert "up_artist" not in row("Uploaded Characters")
    assert "plain_tag" in row("Uploaded Tags")

    assert "fav_artist" in row("Favorite Artists")
    assert "fav_char" in row("Favorite Characters")
    assert "fav_artist" not in row("Favorite Copyrights")
    # favorite rows link to vote:3:<user> <tag> order:vote
    assert "/?tags=vote:3:typed%20fav_artist%20order:vote" in html


@pytest.mark.django_db
def test_profile_typed_rows_blank_when_empty(client):
    owner = _make_user("notyped")
    html = client.get("/user/notyped/").content.decode()
    for label in ("Favorite Artists", "Favorite Copyrights", "Favorite Characters",
                  "Favorite Tags", "Uploaded Tags", "Uploaded Artists",
                  "Uploaded Copyrights", "Uploaded Characters", "Uploaded Circles"):
        start = html.index(f"<th>{label}</th>")
        row = html[start:html.index("</tr>", start)]
        # no tag links in an empty row (yande.re leaves the cell blank)
        assert '<a href="/?tags=' not in row, label


# ---------------------------------------------------------------------------
# Section order: tag subscriptions → favourites → uploads
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_profile_section_order(client):
    owner = _make_user("orderly")
    TagSubscription.objects.create(
        user=owner, name="miku", tag_query="hatsune_miku", is_visible_on_profile=True
    )
    sub_post = _post(["hatsune_miku"], creator=owner)
    own_post = _post(["own_tag"], creator=owner)
    fav_post = _post(["fav_tag"])
    PostVote.objects.create(post=fav_post, user=owner, score=3)

    html = client.get("/user/orderly/").content.decode()
    i_sub = html.index("Tag Subscription: miku")
    i_fav = html.index("Favourites</a>")
    i_up = html.index("Uploads</a>")
    assert i_sub < i_fav < i_up
    # each strip contains its own posts
    assert f'id="p{sub_post.id}"' in html[i_sub:i_fav]
    assert f'id="p{fav_post.id}"' in html[i_fav:i_up]
    assert f'id="p{own_post.id}"' in html[i_up:]


# ---------------------------------------------------------------------------
# Favourite tags (yande.re "Favorite Tags" row)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_favorite_tag_add_remove_flow(client):
    owner = _make_user("favtags", client=client)
    _ensure_tag("pinned_tag")
    next_url = f"/user/{owner.username}/"

    # anonymous cannot
    anon = Client()
    assert anon.post("/user/favorite_tags/add/", {"name": "pinned_tag"}).status_code == 302
    assert FavoriteTag.objects.count() == 0

    # add an existing tag (case and whitespace normalize to pinned_tag)
    resp = client.post(
        "/user/favorite_tags/add/", {"name": "  Pinned Tag  ", "next": next_url}
    )
    assert resp.status_code == 302
    assert resp["Location"] == next_url
    assert FavoriteTag.objects.filter(user=owner, tag__name="pinned_tag").exists()

    # duplicate add is a no-op
    client.post("/user/favorite_tags/add/", {"name": "pinned_tag", "next": next_url})
    assert FavoriteTag.objects.filter(user=owner).count() == 1

    # shown on the profile (normalized, linked)
    html = client.get(next_url).content.decode()
    assert '<a href="/?tags=pinned_tag">pinned tag</a>' in html
    # owner sees the add form and a remove button
    assert 'action="/user/favorite_tags/add/"' in html
    assert 'action="/user/favorite_tags/remove/"' in html

    # someone else's profile: read-only row
    viewer = Client()
    _make_user("favtags_viewer")
    assert viewer.login(username="favtags_viewer", password="testpass123")
    html2 = viewer.get(next_url).content.decode()
    assert "pinned tag" in html2
    assert 'action="/user/favorite_tags/add/"' not in html2
    assert 'action="/user/favorite_tags/remove/"' not in html2

    # remove
    client.post(
        "/user/favorite_tags/remove/", {"name": "pinned_tag", "next": next_url}
    )
    assert not FavoriteTag.objects.filter(user=owner).exists()


@pytest.mark.django_db
def test_favorite_tag_validation(client, monkeypatch):
    owner = _make_user("favtagsval", client=client)
    next_url = f"/user/{owner.username}/"

    assert client.post(
        "/user/favorite_tags/add/", {"name": "", "next": next_url}
    ).status_code == 400
    assert client.post(
        "/user/favorite_tags/add/", {"name": "no_such_tag_zz", "next": next_url}
    ).status_code == 404

    # cap (FAVORITE_TAG_CAP)
    import booru_ui.views as views

    monkeypatch.setattr(views, "FAVORITE_TAG_CAP", 2)
    _ensure_tag("cap_a")
    _ensure_tag("cap_b")
    _ensure_tag("cap_c")
    client.post("/user/favorite_tags/add/", {"name": "cap_a", "next": next_url})
    client.post("/user/favorite_tags/add/", {"name": "cap_b", "next": next_url})
    assert client.post(
        "/user/favorite_tags/add/", {"name": "cap_c", "next": next_url}
    ).status_code == 400
    assert FavoriteTag.objects.filter(user=owner).count() == 2


# ---------------------------------------------------------------------------
# Service helpers
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_user_typed_tag_helpers():
    from booru_core.services import user_favorited_tags, user_uploaded_tags

    owner = _make_user("helpers")
    _ensure_tag("h_artist", Tag.TYPE_ARTIST)
    _ensure_tag("h_char", Tag.TYPE_CHARACTER)
    _post(["h_artist", "h_char"], creator=owner)
    _post(["h_artist"], creator=owner)
    other = _post(["h_char"])
    PostVote.objects.create(post=other, user=owner, score=3)
    PostVote.objects.create(post=_post(["h_char"]), user=owner, score=1)

    up = user_uploaded_tags(owner, Tag.TYPE_ARTIST)
    assert [t["name"] for t in up] == ["h_artist"]
    assert up[0]["count"] == 2

    # weighted by vote score: 3 + 1 = 4
    fav = user_favorited_tags(owner, Tag.TYPE_CHARACTER)
    assert [t["name"] for t in fav] == ["h_char"]
    assert fav[0]["count"] == 4

    assert user_favorited_tags(owner, Tag.TYPE_COPYRIGHT) == []
