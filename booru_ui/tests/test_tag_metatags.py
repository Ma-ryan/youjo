"""
Tag-string metatags end-to-end (Moebooru commit_metatags / commit_tags,
spec §3.1/§3.2; yande.re cheat sheet TAGGING section).

Covers the upload path (metatags shape the initial state), the post#update
path (metatags execute after the form fields and are never stored as
literal tags), type prefixes / ambiguous: (Tag.tag_type / Tag.ambiguous),
permission gates (hold/unhold janitor+, +flag on active posts, rating
locks), the tagme fallback, and shown: search via the index view.
"""
from __future__ import annotations

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.contrib.auth import get_user_model

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_MEMBER,
    LEVEL_PRIVILEGED,
    Post,
    Tag,
    UserProfile,
)
from conftest import make_jpeg_bytes

User = get_user_model()


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def members(client):
    """Factory: create + log in a user at a level; returns the user."""

    def _make(username: str, level: int = LEVEL_MEMBER):
        user = User.objects.create_user(username=username, password="testpass123")
        profile = UserProfile.objects.get(user=user)
        profile.level = level
        profile.save(update_fields=["level"])
        if not client.login(username=username, password="testpass123"):
            raise AssertionError(f"login failed for {username}")
        return user

    return _make


@pytest.fixture
def media(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


def _upload(client, filename, tags, **extra):
    data = {
        "file": SimpleUploadedFile(filename, make_jpeg_bytes(300, 200, seed=1)),
        "tags": tags,
        "rating": "q",
        "source": "",
        "parent": "",
    }
    data.update(extra)
    return client.post("/upload/", data)


def _update(client, post: Post, tags: str):
    return client.post(f"/post/{post.id}/update/", {
        "post[tags]": tags,
        "post[rating]": post.rating,
        "post[source]": post.source,
        "post[parent_id]": "" if post.parent_id is None else str(post.parent_id),
    })


# ---------------------------------------------------------------------------
# Upload path (spec §3.1: metatags shape the initial state)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_upload_type_prefix_and_ambiguous(members, client, media):
    members("up1", LEVEL_PRIVILEGED)
    resp = _upload(client, "a.jpg", "artist:metatag_artist ambiguous:metatag_amb")
    assert resp.status_code == 302
    post = Post.objects.filter(creator__username="up1").first()
    # prefixes are dropped from the post's tags…
    assert "metatag_artist" in post.tag_array
    assert "metatag_amb" in post.tag_array
    assert "artist_metatag_artist" not in post.tag_array
    # …and applied to the Tag rows
    assert Tag.objects.get(name="metatag_artist").tag_type == Tag.TYPE_ARTIST
    assert Tag.objects.get(name="metatag_amb").ambiguous


@pytest.mark.django_db
def test_upload_hide_flag_source_metatags(members, client, media):
    members("up2", LEVEL_PRIVILEGED)
    resp = _upload(
        client, "b.jpg", "solo hide +flag source:http://metatag.example/9"
    )
    assert resp.status_code == 302
    post = Post.objects.filter(creator__username="up2").first()
    assert post.is_shown_in_index is False           # hide
    assert post.status == Post.STATUS_FLAGGED        # +flag
    assert post.source == "http://metatag.example/9"  # source:
    # none of them became literal tags
    assert set(post.tag_array) == {"solo"}


@pytest.mark.django_db
def test_upload_hold_and_bare_rating_metatags(members, client, media):
    members("up3", LEVEL_PRIVILEGED)
    _upload(client, "c.jpg", "solo hold e")
    post = Post.objects.filter(creator__username="up3").first()
    assert post.is_held is True                       # hold
    assert post.status == Post.STATUS_ACTIVE          # privileged → active
    assert post.rating == "e"                         # bare e → rating
    assert set(post.tag_array) == {"solo"}


@pytest.mark.django_db
def test_upload_tagme_fallback(members, client, media):
    members("up4", LEVEL_PRIVILEGED)
    # only metatags → the tag list is empty after partitioning → "tagme"
    _upload(client, "d.jpg", "hide")
    post = Post.objects.filter(creator__username="up4").first()
    assert post.tag_array == ["tagme"]


# ---------------------------------------------------------------------------
# post#update path (spec §3.2)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_update_metatags_not_stored_as_tags(members, client, post_factory):
    post = post_factory()
    members("ed1")
    resp = _update(
        client, post,
        "solo hold hide source:http://m.example rating:s e",
    )
    assert resp.status_code == 302
    post.refresh_from_db()
    assert not {"hold", "hide", "source_m_example",
                "rating_s", "source"} & set(post.tag_array)
    assert post.is_shown_in_index is False          # hide (member may hide)
    assert post.source == "http://m.example"
    assert post.rating == "e"                        # rating:s then bare e
    # hold needs janitor+ (or creator within 1 min) — non-creator member ignored
    assert post.is_held is False
    assert post.status == Post.STATUS_ACTIVE


@pytest.mark.django_db
def test_update_hold_unhold_janitor_only(members, client, post_factory):
    post = post_factory()
    members("jan1", LEVEL_ADMIN)
    _update(client, post, "solo hold")
    post.refresh_from_db()
    assert post.is_held is True

    _update(client, post, "solo unhold")
    post.refresh_from_db()
    assert post.is_held is False


@pytest.mark.django_db
def test_update_parent_child_metatags(members, client, post_factory):
    post = post_factory()
    parent = post_factory()
    child = post_factory()
    members("ed2")
    _update(client, post, f"solo parent:{parent.id} child:{child.id}")
    post.refresh_from_db()
    child.refresh_from_db()
    assert post.parent_id == parent.id
    assert child.parent_id == post.id
    assert "parent" not in " ".join(post.tag_array)

    # parent:none clears it again
    _update(client, post, "solo parent:none")
    post.refresh_from_db()
    assert post.parent_id is None


@pytest.mark.django_db
def test_update_rating_metatag_respects_lock(members, client, post_factory):
    post = post_factory(rating="s")
    post.is_rating_locked = True
    post.save(update_fields=["is_rating_locked"])
    members("ed3")
    _update(client, post, "solo rating:e")
    post.refresh_from_db()
    assert post.rating == "s"  # locked + non-creator → ignored


@pytest.mark.django_db
def test_update_type_prefix_sets_tag_type(members, client, post_factory):
    post = post_factory()
    members("ed4")
    _update(client, post, "solo character:metatag_char")
    post.refresh_from_db()
    assert "metatag_char" in post.tag_array
    assert Tag.objects.get(name="metatag_char").tag_type == Tag.TYPE_CHARACTER


@pytest.mark.django_db
def test_update_pool_metatag_still_works(members, client, post_factory):
    """Regression: pool:/-pool: keep flowing through the new pipeline."""
    post = post_factory()
    members("ed5")
    _update(client, post, "solo pool:metatag_pool")
    post.refresh_from_db()
    assert post.pool_posts.filter(pool__name="metatag_pool").exists()
    assert "pool_metatag_pool" not in post.tag_array


# ---------------------------------------------------------------------------
# shown: search (index view must honour an explicit shown: query)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_index_shown_metatags(members, client, post_factory):
    hidden = post_factory(tag_array=["shownonly_probe"], is_shown_in_index=False)
    shown = post_factory(tag_array=["shownonly_probe"], is_shown_in_index=True)
    members("view1")

    def ids(resp):
        return {p.id for p in resp.context["posts"]}

    # default index hides the hidden post
    assert ids(client.get("/", {"tags": "shownonly_probe"})) == {shown.id}

    # shown:true → only the shown one
    assert ids(client.get("/", {"tags": "shownonly_probe shown:true"})) == {shown.id}

    # shown:only → only the hidden one (would be empty without the
    # shown_specified bypass of the default is_shown_in_index filter)
    assert ids(client.get("/", {"tags": "shownonly_probe shown:only"})) == {hidden.id}

    # shown:all → both
    assert ids(client.get("/", {"tags": "shownonly_probe shown:all"})) == \
        {hidden.id, shown.id}
