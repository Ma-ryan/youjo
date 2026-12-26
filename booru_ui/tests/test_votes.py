"""
Votes & favourites tests: the cast_vote engine (Moebooru Post::VoteMethods),
the /post/<id>/vote/ JSON endpoint, the My Favourites page, the index heart
buttons, and the post-detail vote widget.
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_BLOCKED,
    LEVEL_MEMBER,
    Post,
    PostVote,
)
from booru_core.voting import VoteError, cast_vote, vote_score_for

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


def _post(**kw) -> Post:
    return Post.objects.create(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=1024,
        width=100,
        height=100,
        status=Post.STATUS_ACTIVE,
        **kw,
    )


def _vote(client: Client, post_id: int, score) -> "Client.Response":
    return client.post(f"/post/{post_id}/vote/", {"score": score})


def _body(resp: "Client.Response") -> str:
    """WhiteNoise serves static files as streaming responses."""
    if hasattr(resp, "streaming_content"):
        return b"".join(resp.streaming_content).decode()
    return resp.content.decode()


# ---------------------------------------------------------------------------
# cast_vote engine
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_cast_vote_adds_vote_and_increments_score():
    user = _make_user("voter1")
    post = _post()
    assert cast_vote(user, post, 1) == 1
    vote = PostVote.objects.get(user=user, post=post)
    assert vote.score == 1
    post.refresh_from_db()
    assert post.score == 1


@pytest.mark.django_db
def test_cast_vote_change_updates_by_delta():
    user = _make_user("voter2")
    post = _post()
    cast_vote(user, post, 1)
    assert cast_vote(user, post, 3) == 3
    assert PostVote.objects.get(user=user, post=post).score == 3
    post.refresh_from_db()
    assert post.score == 3


@pytest.mark.django_db
def test_cast_vote_repeating_same_score_is_noop():
    user = _make_user("voter3")
    post = _post(score=5)  # other voters' score already counted
    cast_vote(user, post, 2)
    assert cast_vote(user, post, 2) == 2
    post.refresh_from_db()
    assert post.score == 7


@pytest.mark.django_db
def test_cast_vote_remove_deletes_row_and_decrements():
    user = _make_user("voter4")
    post = _post()
    cast_vote(user, post, 3)
    assert cast_vote(user, post, 0) == 0
    assert not PostVote.objects.filter(user=user, post=post).exists()
    post.refresh_from_db()
    assert post.score == 0


@pytest.mark.django_db
def test_cast_vote_remove_when_unvoted_is_noop():
    user = _make_user("voter5")
    post = _post(score=2)
    assert cast_vote(user, post, 0) == 0
    assert not PostVote.objects.filter(user=user, post=post).exists()
    post.refresh_from_db()
    assert post.score == 2


@pytest.mark.django_db
@pytest.mark.parametrize("bad", [4, -1, "abc", None])
def test_cast_vote_invalid_scores_raise(bad):
    user = _make_user("voter6")
    post = _post()
    with pytest.raises(VoteError):
        cast_vote(user, post, bad)
    assert not PostVote.objects.filter(user=user, post=post).exists()
    post.refresh_from_db()
    assert post.score == 0


@pytest.mark.django_db
def test_vote_score_for_tracks_state():
    user = _make_user("voter7")
    post = _post()
    assert vote_score_for(user, post.id) == 0
    assert vote_score_for(None, post.id) == 0
    cast_vote(user, post, 2)
    assert vote_score_for(user, post.id) == 2
    cast_vote(user, post, 0)
    assert vote_score_for(user, post.id) == 0


@pytest.mark.django_db
def test_cast_vote_independent_per_user():
    alice = _make_user("voter8a")
    bob = _make_user("voter8b")
    post = _post()
    cast_vote(alice, post, 1)
    cast_vote(bob, post, 2)
    post.refresh_from_db()
    assert post.score == 3
    cast_vote(alice, post, 0)
    post.refresh_from_db()
    assert post.score == 2
    assert PostVote.objects.count() == 1


# ---------------------------------------------------------------------------
# /post/<id>/vote/ view
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_post_vote_anonymous_redirects_to_login(client):
    post = _post()
    resp = _vote(client, post.id, 1)
    assert resp.status_code == 302
    assert resp["Location"].startswith("/login/?url=")


@pytest.mark.django_db
def test_post_vote_non_member_denied(client):
    _make_user("lowly", level=LEVEL_BLOCKED, client=client)
    post = _post()
    resp = _vote(client, post.id, 1)
    assert resp.status_code == 403
    assert not PostVote.objects.exists()


@pytest.mark.django_db
def test_post_vote_missing_post_404(client):
    _make_user("voter10", client=client)
    resp = _vote(client, 99999999, 1)
    assert resp.status_code == 404


@pytest.mark.django_db
def test_post_vote_get_redirects_to_post(client):
    _make_user("voter11", client=client)
    post = _post()
    resp = client.get(f"/post/{post.id}/vote/")
    assert resp.status_code == 302
    assert resp["Location"] == f"/post/{post.id}/"


@pytest.mark.django_db
def test_post_vote_blank_score_returns_current_vote(client):
    # Moebooru post#vote: a blank score is not a vote — it returns the
    # voter's current vote (api: {vote: score}).
    _make_user("voter12", client=client)
    post = _post()
    resp = _vote(client, post.id, "")
    assert resp.status_code == 200
    assert resp.json() == {"vote": 0}
    _vote(client, post.id, 2)
    resp = _vote(client, post.id, "  ")
    assert resp.status_code == 200
    assert resp.json() == {"vote": 2}


@pytest.mark.django_db
def test_post_vote_out_of_range_424(client):
    # Moebooru: non-mods posting outside the allowed range get a 424.
    _make_user("voter13", client=client)
    post = _post()
    for bad in ("4", "-1", "9"):
        resp = _vote(client, post.id, bad)
        assert resp.status_code == 424
        assert "Invalid score" in resp.content.decode()
    assert not PostVote.objects.exists()


@pytest.mark.django_db
def test_post_vote_success_returns_json(client):
    # Moebooru respond_to_success payload: the widget reads posts[0].score
    # and re-renders "Favorited by" from voted_by (grouped by score).
    _make_user("voter14", client=client)
    post = _post()
    resp = _vote(client, post.id, 2)
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("application/json")
    data = resp.json()
    assert data["message"] == "Vote saved"
    assert data["posts"] == [{"id": post.id, "score": 2}]
    assert data["voted_by"] == {"0": [], "1": [], "2": [{"name": "voter14"}], "3": []}
    post.refresh_from_db()
    assert post.score == 2


@pytest.mark.django_db
def test_post_vote_change_and_remove_json(client):
    _make_user("voter15", client=client)
    post = _post()
    _vote(client, post.id, 1)
    resp = _vote(client, post.id, 3)
    data = resp.json()
    assert data["posts"] == [{"id": post.id, "score": 3}]
    assert data["voted_by"]["1"] == []
    assert data["voted_by"]["3"] == [{"name": "voter15"}]
    resp = _vote(client, post.id, 0)
    data = resp.json()
    assert data["posts"] == [{"id": post.id, "score": 0}]
    assert data["voted_by"]["3"] == []
    assert not PostVote.objects.exists()


# ---------------------------------------------------------------------------
# My Favourites page
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_favorites_anonymous_redirects_to_login(client):
    resp = client.get("/favorites/")
    assert resp.status_code == 302
    assert resp["Location"].startswith("/login/?url=")


@pytest.mark.django_db
def test_favorites_non_member_denied(client):
    _make_user("lowly2", level=LEVEL_BLOCKED, client=client)
    resp = client.get("/favorites/")
    assert resp.status_code == 403


@pytest.mark.django_db
def test_favorites_empty_state(client):
    _make_user("lone", client=client)
    resp = client.get("/favorites/")
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "My Favourites" in html
    assert "You haven't added any favourites yet" in html


@pytest.mark.django_db
def test_favorites_lists_only_favourited_posts(client):
    """Moebooru "My Favorites" is score-3 votes only (vote:3:<user>): a
    plain good/great vote (1/2) must not appear in the list."""
    _make_user("fav_user", client=client)
    p1, p2, p3 = _post(), _post(), _post()
    _vote(client, p1.id, 3)  # favourite
    _vote(client, p2.id, 1)  # good — not a favourite
    _vote(client, p3.id, 2)  # great — not a favourite
    html = client.get("/favorites/").content.decode()
    assert f'id="p{p1.id}"' in html
    assert f'id="p{p2.id}"' not in html
    assert f'id="p{p3.id}"' not in html
    assert "1 posts" in html


@pytest.mark.django_db
def test_favorites_pagination_30_per_page(client):
    _make_user("fav_pager", client=client)
    posts = [_post() for _ in range(32)]
    for p in posts:
        _vote(client, p.id, 3)

    html1 = client.get("/favorites/").content.decode()
    shown1 = [p for p in posts if f'id="p{p.id}"' in html1]
    assert len(shown1) == 30
    assert 'href="/favorites/?page=2"' in html1

    html2 = client.get("/favorites/", {"page": 2}).content.decode()
    shown2 = [p for p in posts if f'id="p{p.id}"' in html2]
    assert len(shown2) == 2
    assert 'href="/favorites/?page=1"' in html2  # previous link on page 2
    assert "32 posts" in html2


@pytest.mark.django_db
def test_favorites_page_has_no_remove_buttons(client):
    """Removal happens on the post page (star widget / Remove from
    Favorites) — the list is plain thumbnails."""
    _make_user("fav_remover", client=client)
    p = _post()
    _vote(client, p.id, 3)
    html = client.get("/favorites/").content.decode()
    assert "js-post-fav" not in html
    assert f'id="p{p.id}"' in html


# ---------------------------------------------------------------------------
# user profile favourites
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_user_profile_shows_favourites_count(client):
    owner = _make_user("profile_favs")
    p1, p2 = _post(), _post()
    cast_vote(owner, p1, 3)
    cast_vote(owner, p2, 1)  # not a favourite
    html = client.get(f"/user/{owner.username}/").content.decode()
    # favourites are the score-3 count of the votes ★ row (Moebooru user#show)
    star = '<span class="score-on score-voted score-visible">★</span></a>'
    assert (
        f'<a class="star" href="/?tags=vote:%3E%3D3:{owner.username}%20order:vote">1 {star}'
        in html
    )
    # the Favourites section links to the full list
    assert f'<a href="/user/{owner.username}/favorites/">Favourites</a>' in html


@pytest.mark.django_db
def test_user_profile_shows_favourites_section(client):
    """The profile page renders the user's favourited posts (like the
    Uploads strip), linking to the full list."""
    owner = _make_user("profile_fav_grid")
    p1, p2, p3 = _post(), _post(), _post()
    cast_vote(owner, p1, 3)
    cast_vote(owner, p2, 3)
    cast_vote(owner, p3, 2)  # not a favourite
    html = client.get(f"/user/{owner.username}/").content.decode()
    section = html.index('<h4><a href="/user/%s/favorites/">Favourites</a></h4>' % owner.username)
    tail = html[section:]
    assert f'id="p{p1.id}"' in tail
    assert f'id="p{p2.id}"' in tail
    assert f'id="p{p3.id}"' not in tail


@pytest.mark.django_db
def test_user_profile_favourites_section_empty_when_no_favourites(client):
    """The Favourites section is always rendered (yande.re layout); with no
    favourites its strip is simply empty."""
    owner = _make_user("profile_fav_none")
    html = client.get(f"/user/{owner.username}/").content.decode()
    i_fav = html.index('<h4><a href="/user/%s/favorites/">Favourites</a></h4>' % owner.username)
    i_up = html.index('<h4><a href="/?tags=user:%s">Uploads</a></h4>' % owner.username)
    assert i_fav < i_up
    import re as _re

    assert not _re.search(r'id="p\d', html[i_fav:i_up])


@pytest.mark.django_db
def test_user_favorites_page_lists_posts(client):
    """Public favourites list (Moebooru shows these via vote:3:<user>)."""
    owner = _make_user("pub_favs")
    p1, p2 = _post(), _post()
    cast_vote(owner, p1, 3)
    cast_vote(owner, p2, 2)  # not a favourite — must not be listed
    # guests can view it
    resp = client.get(f"/user/{owner.username}/favorites/")
    assert resp.status_code == 200
    html = resp.content.decode()
    assert f"{owner.username}'s Favourites" in html
    assert f'id="p{p1.id}"' in html
    assert f'id="p{p2.id}"' not in html
    assert "1 posts" in html


@pytest.mark.django_db
def test_user_favorites_empty_state(client):
    owner = _make_user("pub_favs_empty")
    html = client.get(f"/user/{owner.username}/favorites/").content.decode()
    assert f"{owner.username} hasn't favourited any posts yet" in html


@pytest.mark.django_db
def test_user_favorites_unknown_user_404(client):
    assert client.get("/user/nosuchuser_xyz/favorites/").status_code == 404


# ---------------------------------------------------------------------------
# index heart removal + post-detail vote widget
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_index_has_no_heart_overlay(client):
    """The thumbnail heart shortcut was removed — no js-post-fav markup
    for guests or members."""
    p = _post()
    assert "js-post-fav" not in client.get("/", {"limit": 10}).content.decode()
    _make_user("heartless", client=client)
    assert "js-post-fav" not in client.get("/", {"limit": 10}).content.decode()


@pytest.mark.django_db
def test_post_detail_vote_widget_for_member(client):
    _make_user("widget_user", client=client)
    p = _post()
    html = client.get(f"/post/{p.id}/").content.decode()
    # Moebooru vote_widget markup: 4 star-off links + the vote-up block
    assert (
        f'class="stars standard-vote-widget" data-post-id="{p.id}" data-user-vote="0"'
        in html
    )
    assert f'id="post-score-{p.id}"' in html
    for star in ("0", "1", "2", "3"):
        assert f'class="star star-{star} star-off" data-star="{star}"' in html
    assert '<span class="vote-up-block"><a class="star vote-up" href="#"></a></span>' in html


@pytest.mark.django_db
def test_post_detail_widget_reflects_current_vote(client):
    _make_user("widget_user2", client=client)
    p = _post()
    _vote(client, p.id, 2)
    html = client.get(f"/post/{p.id}/").content.decode()
    assert f'class="stars standard-vote-widget" data-post-id="{p.id}" data-user-vote="2"' in html
    # the live score (sum of votes) is shown in the Statistics block
    assert f'id="post-score-{p.id}">2</span>' in html


@pytest.mark.django_db
def test_post_detail_no_stars_for_guest(client):
    # Moebooru renders the widget span for everyone but fills it with
    # stars only for non-anonymous users.
    p = _post()
    html = client.get(f"/post/{p.id}/").content.decode()
    assert f'class="stars standard-vote-widget" data-post-id="{p.id}" data-user-vote="0"' in html
    assert "star-off" not in html


# ---------------------------------------------------------------------------
# "Favourited by" (post-detail Statistics block)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_favorited_by_empty_shows_no_one(client):
    p = _post()
    html = client.get(f"/post/{p.id}/").content.decode()
    assert 'Favorited by: <span id="favorited-by">no one</span>' in html


@pytest.mark.django_db
def test_favorited_by_lists_favourite_voters_only(client):
    alice = _make_user("fav_by_a")
    bob = _make_user("fav_by_b")
    carol = _make_user("fav_by_c")
    p = _post()
    cast_vote(alice, p, 3)  # favourite
    cast_vote(bob, p, 1)    # good — not listed
    cast_vote(carol, p, 2)  # great — not listed
    html = client.get(f"/post/{p.id}/").content.decode()
    assert f'<a href="/user/{alice.username}/">{alice.username}</a>' in html
    assert f"/user/{bob.username}/" not in html
    assert f"/user/{carol.username}/" not in html


@pytest.mark.django_db
def test_favorited_by_more_than_six_collapses(client):
    p = _post()
    names = []
    for i in range(9):
        u = _make_user(f"favby_{i}")
        cast_vote(u, p, 3)
        names.append(u.username)
    html = client.get(f"/post/{p.id}/").content.decode()
    # first 6 inline
    for name in names[:6]:
        assert f'<a href="/user/{name}/">{name}</a>' in html
    # remainder hidden behind "(3 more)"
    assert 'id="remaining-favs" style="display: none;"' in html
    assert 'class="js-favorite--show-more">3 more<' in html
    for name in names[6:]:
        assert f'<a href="/user/{name}/">{name}</a>' in html  # in the hidden span


# ---------------------------------------------------------------------------
# Options panel: Add / Remove from Favorites
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Options panel: Add / Remove from favourites (Moebooru #add-to-favs /
# #remove-from-favs — both <li>s always render; the JS shows exactly one)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_options_fav_links_rendered_for_member(client):
    _make_user("opt_add", client=client)
    p = _post()
    html = client.get(f"/post/{p.id}/").content.decode()
    assert '<li id="add-to-favs"><a href="#">Add to favorites</a></li>' in html
    assert '<li id="remove-from-favs"><a href="#">Remove from favorites</a></li>' in html


@pytest.mark.django_db
def test_options_fav_links_rendered_for_guest(client):
    # Moebooru renders both <li>s for anonymous viewers too (the JS
    # shows "Add to favorites", hides "Remove...", and a click redirects
    # to login — User.run_login).
    p = _post()
    html = client.get(f"/post/{p.id}/").content.decode()
    assert '<li id="add-to-favs"><a href="#">Add to favorites</a></li>' in html
    assert '<li id="remove-from-favs"><a href="#">Remove from favorites</a></li>' in html
    assert "js-fav-toggle" not in html


# ---------------------------------------------------------------------------
# account page + static assets
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_account_page_favourites_link(client):
    _make_user("acc_link", client=client)
    html = client.get("/account/").content.decode()
    assert '<a href="/favorites/">My Favourites</a>' in html


def test_served_assets_include_vote_hooks(client):
    js = _body(client.get("/static/booru_ui/js/main.js"))
    assert "js-post-fav" not in js  # heart shortcut removed
    assert "js-fav-toggle" not in js  # replaced by Moebooru's fav <li> pair
    assert "js-favorite--show-more" in js
    assert "standard-vote-widget" in js
    assert "post-score-" in js
    assert "vote-up" in js
    # Moebooru favorite.linkToUsers: 6 users inline (matches the
    # server-side favorite_list; the 7th duplicated into the "more" span
    # was a youjo drift)
    assert "users.slice(0, 6).map(favoriteLink)" in js
    css = _body(client.get("/static/booru_ui/css/style.css"))
    assert "button.js-post-fav" not in css
    assert "button.vote-btn" not in css
    assert ".standard-vote-widget" in css
    assert ".star-set-upto" in css
    assert ".star[data-star=\"1\"] { color: #0a0; }" in css
    assert "hide-advanced-editing" in css


# ---------------------------------------------------------------------------
# voted_by payload cap (Moebooru's p.voted_by is unbounded)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_post_vote_voted_by_is_capped(client):
    """A post with far more than 50 votes per score still returns at
    most 50 names per group in the voted_by payload (the widget's
    "Favorited by" line) — the whole vote table must not cross the wire
    on every vote."""
    _make_user("newvoter", LEVEL_MEMBER, client)
    post = _post()
    for i in range(55):
        cast_vote(_make_user(f"fan{i:02d}"), post, 3)
    resp = _vote(client, post.id, 3)
    assert resp.status_code == 200
    voted_by = resp.json()["voted_by"]
    assert len(voted_by["3"]) == 50
    assert sum(len(group) for group in voted_by.values()) <= 200
    # most recent first: the vote just cast is at the front
    assert voted_by["3"][0]["name"] == "newvoter"
