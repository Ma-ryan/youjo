"""
API contract tests: exact moebooru JSON schema, types, aliases, paging
semantics, error handling — validated against a local client.
"""
from __future__ import annotations

import json
import re

import pytest
from django.test import Client

# spec §1.1: these media URL keys are omitted entirely when status == "deleted"
MEDIA_URL_KEYS = {"file_url", "jpeg_url", "sample_url"}

EXPECTED_POST_KEYS = {
    "id", "tags", "created_at", "updated_at", "creator_id", "approver_id",
    "author", "change", "source", "score", "md5", "file_size", "file_ext",
    "file_url", "is_shown_in_index",
    "preview_url", "preview_width", "preview_height",
    "actual_preview_width", "actual_preview_height",
    "sample_url", "sample_width", "sample_height", "sample_file_size",
    "jpeg_url", "jpeg_width", "jpeg_height", "jpeg_file_size",
    "rating", "has_children", "parent_id", "status",
    "width", "height", "is_held",
    "is_rating_locked", "is_note_locked", "is_pending",
    "last_noted_at", "last_commented_at",
    "frames_pending_string", "frames_pending", "frames_string", "frames",
}

EXPECTED_TAG_KEYS = {
    "id", "name", "type", "count", "post_count", "created_at", "updated_at",
    "ambiguous", "change",
}


@pytest.fixture
def client():
    return Client()


def _assert_post_shape(post: dict, model=None) -> None:
    status = post["status"]
    expected = set(EXPECTED_POST_KEYS)
    if status == "deleted":
        # spec §1.1: media URL keys are ENTIRELY omitted for deleted posts
        expected -= MEDIA_URL_KEYS
    if status in ("pending", "deleted"):
        # spec §1.2.3: flag_detail present iff pending/flagged/deleted
        expected.add("flag_detail")
    assert set(post.keys()) == expected

    # exact types (integers must not be strings, etc.)
    assert isinstance(post["id"], int)
    assert isinstance(post["created_at"], int)
    assert isinstance(post["updated_at"], int)
    assert isinstance(post["creator_id"], (int, type(None)))
    assert isinstance(post["approver_id"], (int, type(None)))
    assert isinstance(post["author"], str)
    assert isinstance(post["change"], int)
    assert isinstance(post["source"], str)
    assert isinstance(post["score"], int)
    assert isinstance(post["md5"], str)
    assert isinstance(post["file_size"], int)
    assert isinstance(post["file_ext"], str)
    assert isinstance(post["is_shown_in_index"], bool)
    assert isinstance(post["preview_width"], int)
    assert isinstance(post["actual_preview_width"], int)
    assert isinstance(post["sample_width"], int)   # never null — native fallback
    assert isinstance(post["sample_height"], int)
    assert isinstance(post["sample_file_size"], int)
    assert isinstance(post["jpeg_width"], int)
    assert isinstance(post["rating"], str)
    assert isinstance(post["has_children"], bool)
    assert isinstance(post["parent_id"], (int, type(None)))
    assert isinstance(post["status"], str)
    assert isinstance(post["width"], int)
    assert isinstance(post["height"], int)
    assert isinstance(post["is_held"], bool)
    assert isinstance(post["is_rating_locked"], bool)
    assert isinstance(post["is_note_locked"], bool)
    assert isinstance(post["is_pending"], bool)
    assert isinstance(post["last_noted_at"], int)
    assert isinstance(post["last_commented_at"], int)
    assert post["last_noted_at"] >= 0 and post["last_commented_at"] >= 0
    assert isinstance(post["frames_pending_string"], str)
    assert isinstance(post["frames_pending"], list)
    assert isinstance(post["frames_string"], str)
    assert isinstance(post["frames"], list)
    # spec §1.2.2: sample dims fall back to native dimensions
    assert post["sample_width"] > 0 and post["sample_height"] > 0
    # moebooru URL layout (present for every non-deleted post, absolute URL)
    md5 = post["md5"]
    if status != "deleted":
        ext = post["file_url"].rsplit(".", 1)[1]
        assert post["file_url"] == f"http://testserver/data/image/{md5[:2]}/{md5}.{ext}"
        assert post["jpeg_url"] in (
            post["file_url"],
            f"http://testserver/data/jpeg/{md5[:2]}/{md5}.jpg",
        )
        assert post["sample_url"] == f"http://testserver/data/sample/{md5[:2]}/{md5}.webp" or \
            post["sample_url"] == post["file_url"]  # no generated sample
    assert post["preview_url"] == f"http://testserver/data/preview/{md5[:2]}/{md5}.webp"
    if model is not None and model.has_jpeg:
        assert post["jpeg_width"] == model.jpeg_width
        assert post["jpeg_height"] == model.jpeg_height
        assert post["jpeg_file_size"] == model.jpeg_file_size
    else:
        assert post["jpeg_width"] == post["width"]
        assert post["jpeg_height"] == post["height"]
        assert post["jpeg_file_size"] == post["file_size"]
    # enums
    assert post["rating"] in ("s", "q", "e")
    assert post["status"] in ("active", "pending", "deleted")
    if model is not None:
        # Moebooru api_attributes: the stored column, not a status guess
        # (a deleted post keeps whatever its is_shown_in_index was)
        assert post["is_shown_in_index"] == bool(model.is_shown_in_index)
        assert post["is_held"] == bool(model.is_held)
    assert isinstance(post["is_held"], bool)
    assert post["is_pending"] == (post["status"] == "pending")
    # flag_detail contract (spec §1.2.3)
    if "flag_detail" in post:
        fd = post["flag_detail"]
        assert fd["post_id"] == post["id"]
        assert fd["reason"] == ""
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z",
                            fd["created_at"])
        if status == "pending":
            # system flag: user_id null, flagged_by "system"
            assert fd["user_id"] is None
            assert fd["flagged_by"] == "system"
        else:  # deleted + non-moderator viewer: flagger identity omitted
            assert "user_id" not in fd
            assert "flagged_by" not in fd
    # static images
    assert post["frames"] == [] and post["frames_pending"] == []
    assert post["frames_string"] == "" and post["frames_pending_string"] == ""
    assert isinstance(post["change"], int) and post["change"] >= 1
    if model is not None:
        model.refresh_from_db()
        assert post["change"] == model.change_seq


# ---------------------------------------------------------------------------
# /post/index.json
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_post_index_json_schema(client, seed_posts):
    resp = client.get("/post/index.json", {"limit": 5})
    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/json"
    data = json.loads(resp.content)
    assert isinstance(data, list) and len(data) == 5
    for post in data:
        _assert_post_shape(post)
    # newest first by default
    ids = [p["id"] for p in data]
    assert ids == sorted(ids, reverse=True)


@pytest.mark.django_db
def test_post_json_alias_same_payload(client, seed_posts):
    a = client.get("/post/index.json", {"limit": 5}).content
    b = client.get("/post.json", {"limit": 5}).content
    assert json.loads(a) == json.loads(b)


@pytest.mark.django_db
def test_default_limit_is_16(client, seed_posts):
    data = json.loads(client.get("/post/index.json").content)
    assert len(data) == 16


@pytest.mark.django_db
def test_limit_clamped_to_100(client, seed_posts):
    data = json.loads(client.get("/post/index.json", {"limit": 10000}).content)
    assert len(data) == 100


@pytest.mark.django_db
def test_tags_filter_requires_all_tags(client, seed_posts):
    data = json.loads(
        client.get("/post/index.json", {"tags": "1girl smile", "limit": 100}).content
    )
    assert data
    for post in data:
        tags = set(post["tags"].split())
        assert "1girl" in tags and "smile" in tags


@pytest.mark.django_db
def test_negative_tag_excludes(client, seed_posts):
    data = json.loads(
        client.get("/post/index.json", {"tags": "-1girl", "limit": 100}).content
    )
    for post in data:
        assert "1girl" not in post["tags"].split()


@pytest.mark.django_db
def test_rating_filter(client, seed_posts):
    data = json.loads(
        client.get("/post/index.json", {"tags": "rating:s", "limit": 100}).content
    )
    assert data
    assert all(p["rating"] == "s" for p in data)


@pytest.mark.django_db
def test_order_score(client, seed_posts):
    data = json.loads(
        client.get("/post/index.json", {"tags": "order:score", "limit": 100}).content
    )
    scores = [p["score"] for p in data]
    assert scores == sorted(scores, reverse=True)


@pytest.mark.django_db
def test_width_filter(client, seed_posts):
    data = json.loads(
        client.get("/post/index.json", {"tags": "width:>1900", "limit": 100}).content
    )
    assert data
    assert all(p["width"] > 1900 for p in data)


@pytest.mark.django_db
def test_width_range(client, seed_posts):
    """`width:600..1400` → BETWEEN (spec §2.3 replaces the old `>a:<b`)."""
    data = json.loads(
        client.get("/post/index.json", {"tags": "width:600..1400", "limit": 100}).content
    )
    assert all(600 <= p["width"] <= 1400 for p in data)


@pytest.mark.django_db
def test_keyset_pagination_before_id(client, seed_posts):
    first = json.loads(client.get("/post/index.json", {"limit": 5}).content)
    cutoff = first[0]["id"]
    data = json.loads(
        client.get("/post/index.json", {"page": f"b{cutoff}", "limit": 10}).content
    )
    assert data
    assert all(p["id"] < cutoff for p in data)
    ids = [p["id"] for p in data]
    assert ids == sorted(ids, reverse=True)


@pytest.mark.django_db
def test_offset_pagination_pages_disjoint(client, seed_posts):
    p1 = json.loads(client.get("/post/index.json", {"limit": 20, "page": 1}).content)
    p2 = json.loads(client.get("/post/index.json", {"limit": 20, "page": 2}).content)
    assert p1 and p2
    assert {p["id"] for p in p1}.isdisjoint({p["id"] for p in p2})


@pytest.mark.django_db
@pytest.mark.parametrize("tags", [
    "width:abc", "rating:zz", "order:nope", "md5:xyz", "id:nope", "score:xx",
])
def test_invalid_query_returns_400(client, seed_posts, tags):
    resp = client.get("/post/index.json", {"tags": tags})
    assert resp.status_code == 400
    assert "Invalid query" in resp.content.decode()


@pytest.mark.django_db
def test_injection_tag_returns_empty_not_error(client, seed_posts):
    resp = client.get("/post/index.json", {"tags": "tag' OR '1'='1"})
    assert resp.status_code == 200
    assert json.loads(resp.content) == []


@pytest.mark.django_db
def test_deleted_posts_hidden(client, seed_posts):
    from booru_core.models import Post

    p = Post.objects.filter(status=Post.STATUS_ACTIVE).first()
    p.status = Post.STATUS_DELETED
    p.save(update_fields=["status"])
    data = json.loads(client.get("/post/index.json", {"limit": 100}).content)
    assert all(x["id"] != p.id for x in data)


@pytest.mark.django_db
def test_bare_rating_shortcut(client, seed_posts):
    """Bare `s` is a rating shortcut (spec §2.2), not a literal tag."""
    data = json.loads(
        client.get("/post/index.json", {"tags": "s", "limit": 100}).content
    )
    assert data
    assert all(p["rating"] == "s" for p in data)


@pytest.mark.django_db
def test_double_dot_range_query(client, seed_posts):
    """`id:1000..2000` → BETWEEN (spec §2.3)."""
    from booru_core.models import Post

    mid = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("id")[500].id
    data = json.loads(
        client.get(
            "/post/index.json", {"tags": f"id:{mid - 1}..{mid + 1}", "limit": 100}
        ).content
    )
    assert data
    assert {p["id"] for p in data} <= {mid - 1, mid, mid + 1}


@pytest.mark.django_db
def test_comma_set_query(client, seed_posts):
    """`id:1,2,3` → IN (spec §2.3)."""
    from booru_core.models import Post

    ids = [p.id for p in Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("id")[:3]]
    data = json.loads(
        client.get("/post/index.json", {"tags": f"id:{','.join(map(str, ids))}"}).content
    )
    assert {p["id"] for p in data} == set(ids)


@pytest.mark.django_db
def test_deleted_post_visible_via_id_and_urls_omitted(client, seed_posts):
    """Spec Case 8: an explicit id: query surfaces deleted posts, with the
    media URL keys omitted and flag_detail present."""
    from booru_core.models import Post

    p = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    p.status = Post.STATUS_DELETED
    p.save(update_fields=["status"])

    # hidden from the default listing
    data = json.loads(client.get("/post/index.json", {"limit": 100}).content)
    assert all(x["id"] != p.id for x in data)

    data = json.loads(
        client.get("/post/index.json", {"tags": f"id:{p.id}"}).content
    )
    assert [x["id"] for x in data] == [p.id]
    _assert_post_shape(data[0], p)
    assert data[0]["status"] == "deleted"
    for key in MEDIA_URL_KEYS:
        assert key not in data[0]
    assert "flag_detail" in data[0]


@pytest.mark.django_db
def test_status_deleted_query(client, seed_posts):
    """status:deleted must surface deleted posts (not cancelled by the
    implicit status <> 'deleted' filter)."""
    from booru_core.models import Post

    p = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    p.status = Post.STATUS_DELETED
    p.save(update_fields=["status"])

    data = json.loads(
        client.get("/post/index.json", {"tags": "status:deleted", "limit": 100}).content
    )
    assert [x["id"] for x in data] == [p.id]
    _assert_post_shape(data[0], p)
    # default listing still hides it
    data = json.loads(client.get("/post/index.json", {"limit": 100}).content)
    assert all(x["id"] != p.id for x in data)


@pytest.mark.django_db
def test_deleted_all_metatag(client, seed_posts):
    from booru_core.models import Post

    p = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    p.status = Post.STATUS_DELETED
    p.save(update_fields=["status"])

    data = json.loads(
        client.get("/post/index.json", {"tags": "deleted:true", "limit": 100}).content
    )
    assert [x["id"] for x in data] == [p.id]


@pytest.mark.django_db
def test_pending_post_flag_detail(client, seed_posts):
    from booru_core.models import Post

    p = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    p.status = Post.STATUS_PENDING
    p.save(update_fields=["status"])

    data = json.loads(
        client.get("/post/index.json", {"tags": "pending:only", "limit": 100}).content
    )
    assert [x["id"] for x in data] == [p.id]
    _assert_post_shape(data[0], p)
    post = data[0]
    assert post["is_pending"] is True and post["is_held"] is False
    assert post["flag_detail"]["flagged_by"] == "system"
    # pending posts keep their media URLs
    assert post["file_url"]


@pytest.mark.django_db
def test_sample_dims_fall_back_to_native(client, seed_posts):
    """spec §1.2.2: no generated sample → sample dims = native dims, and
    sample_url stays a string (the image itself)."""
    from booru_core.models import Post

    p = Post.objects.filter(
        status=Post.STATUS_ACTIVE, sample_width__isnull=True
    ).order_by("id").first()
    assert p is not None  # the seed includes ≤1280px presets
    data = json.loads(
        client.get("/post/index.json", {"tags": f"id:{p.id}"}).content
    )
    post = data[0]
    _assert_post_shape(post, p)
    assert post["sample_width"] == post["width"]
    assert post["sample_height"] == post["height"]
    assert post["sample_file_size"] == 0
    assert post["sample_url"] == post["file_url"]


@pytest.mark.django_db
def test_author_falls_back_to_anonymous(client, seed_posts):
    data = json.loads(client.get("/post/index.json", {"limit": 5}).content)
    assert all(p["author"] == "Anonymous" for p in data)


@pytest.mark.django_db
def test_api_version_2_wrapper(client, seed_posts):
    """spec §1.2.5: api_version=2 wraps the array in an object."""
    from django.contrib.auth.models import User

    from booru_core.models import Post, PostVote

    # anonymous: no personal votes → empty map (Moebooru batch_api_data
    # :votes is the VIEWER's PostVote rows, never the global post score)
    resp = client.get("/post/index.json", {"limit": 5, "api_version": 2})
    assert resp.status_code == 200
    data = json.loads(resp.content)
    assert set(data.keys()) == {"posts", "tags", "votes", "pools", "pool_posts"}
    assert isinstance(data["posts"], list) and len(data["posts"]) == 5
    for post in data["posts"]:
        _assert_post_shape(post)
    assert isinstance(data["tags"], dict)
    assert data["votes"] == {}
    assert data["pools"] == [] and data["pool_posts"] == []

    user = User.objects.create_user(username="voter", password="x")
    target = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    PostVote.objects.create(user=user, post=target, score=3)
    client.login(username="voter", password="x")
    data = json.loads(
        client.get("/post/index.json", {"limit": 100, "api_version": 2}).content
    )
    assert data["votes"] == {str(target.id): 3}


@pytest.mark.django_db
def test_api_version_2_includes_omittable(client, seed_posts):
    data = json.loads(
        client.get(
            "/post/index.json",
            {"limit": 2, "api_version": 2,
             "include_tags": 0, "include_votes": 0, "include_pools": 0},
        ).content
    )
    assert set(data.keys()) == {"posts"}
    assert len(data["posts"]) == 2


@pytest.mark.django_db
def test_api_version_invalid(client, seed_posts):
    resp = client.get("/post/index.json", {"api_version": 3})
    assert resp.status_code == 400


@pytest.mark.django_db
def test_limit_metatag_wins_over_param(client, seed_posts):
    data = json.loads(
        client.get("/post/index.json", {"tags": "limit:7", "limit": 100}).content
    )
    assert len(data) == 7


@pytest.mark.django_db
def test_ext_metatag(client, seed_posts):
    data = json.loads(
        client.get("/post/index.json", {"tags": "ext:png", "limit": 100}).content
    )
    assert data
    assert all(p["file_ext"] == "png" for p in data)


# ---------------------------------------------------------------------------
# /tag/index.json
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_tag_index_json_schema(client, seed_posts):
    resp = client.get("/tag/index.json", {"limit": 10})
    assert resp.status_code == 200
    data = json.loads(resp.content)
    assert isinstance(data, list) and len(data) == 10
    for tag in data:
        assert set(tag.keys()) == EXPECTED_TAG_KEYS
        assert isinstance(tag["id"], int)
        assert isinstance(tag["name"], str)
        assert isinstance(tag["type"], int)
        assert isinstance(tag["count"], int)
        assert isinstance(tag["post_count"], int)
        assert tag["count"] == tag["post_count"]  # alias parity
        assert isinstance(tag["created_at"], int)
        assert isinstance(tag["updated_at"], int)
        assert isinstance(tag["ambiguous"], bool)
        assert isinstance(tag["change"], int)
        assert tag["type"] in (0, 1, 3, 4, 5, 6)


@pytest.mark.django_db
def test_tag_index_alias(client, seed_posts):
    a = client.get("/tag/index.json", {"limit": 5}).content
    b = client.get("/tag.json", {"limit": 5}).content
    assert json.loads(a) == json.loads(b)


@pytest.mark.django_db
def test_tag_order_count(client, seed_posts):
    data = json.loads(client.get("/tag/index.json", {"order": "count", "limit": 50}).content)
    counts = [t["count"] for t in data]
    assert counts == sorted(counts, reverse=True)


@pytest.mark.django_db
def test_tag_order_name(client, seed_posts):
    data = json.loads(client.get("/tag/index.json", {"order": "name", "limit": 50}).content)
    names = [t["name"] for t in data]
    assert names == sorted(names)


@pytest.mark.django_db
def test_tag_name_substring(client, seed_posts):
    data = json.loads(client.get("/tag/index.json", {"name": "miku", "limit": 50}).content)
    assert data
    assert all("miku" in t["name"] for t in data)


@pytest.mark.django_db
def test_tag_after_id_keyset_sync(client, seed_posts):
    """Scrapers sync tags via after_id: id > N, ascending, disjoint pages."""
    data = json.loads(
        client.get("/tag/index.json", {"after_id": 0, "limit": 10}).content
    )
    assert data
    ids = [t["id"] for t in data]
    assert ids == sorted(ids)  # ascending by id
    assert all(i > 0 for i in ids)

    data2 = json.loads(
        client.get(
            "/tag/index.json", {"after_id": ids[-1], "limit": 10}
        ).content
    )
    ids2 = [t["id"] for t in data2]
    assert all(i > ids[-1] for i in ids2)
    assert set(ids).isdisjoint(ids2)


@pytest.mark.django_db
def test_tag_limit_zero_returns_exhaustive_batch(client, seed_posts):
    """limit=0 is the scraper's 'give me everything' → 1000-row batch."""
    from booru_core.models import Tag

    data = json.loads(client.get("/tag/index.json", {"limit": 0}).content)
    assert len(data) == min(Tag.objects.count(), 1000)


@pytest.mark.django_db
def test_tag_limit_capped_at_1000(client, seed_posts):
    data = json.loads(
        client.get("/tag/index.json", {"limit": 100000}).content
    )
    assert len(data) <= 1000


# ---------------------------------------------------------------------------
# /tag/autocomplete.json — three-tier fuzzy matching (prefix → substring
# via pg_trgm GIN → fuzzy via the trigram % operator)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_tag_autocomplete_tier_ordering(client):
    from booru_core.models import Tag

    Tag.objects.create(name="solo", post_count=900)          # prefix
    Tag.objects.create(name="solo-poses", post_count=50)     # prefix
    Tag.objects.create(name="group-solo", post_count=5)      # substring only

    data = json.loads(client.get("/tag/autocomplete.json", {"q": "solo"}).content)
    names = [t["name"] for t in data["tags"]]
    # prefix tier first (count desc), then substring tier
    assert names == ["solo", "solo-poses", "group-solo"]
    assert [t["match"] for t in data["tags"]] == [
        "prefix", "prefix", "substring",
    ]


@pytest.mark.django_db
def test_tag_autocomplete_fuzzy_tier(client):
    """'slolo' shares no prefix/substring with 'solo' but has pg_trgm
    similarity ≈ 0.44 (≥ the 0.3 `%` threshold) → fuzzy tier."""
    from booru_core.models import Tag

    Tag.objects.create(name="solo", post_count=100)
    Tag.objects.create(name="vocaloid", post_count=100)  # similarity < 0.3

    data = json.loads(client.get("/tag/autocomplete.json", {"q": "slolo"}).content)
    names = [t["name"] for t in data["tags"]]
    assert names == ["solo"]
    assert data["tags"][0]["match"] == "fuzzy"


@pytest.mark.django_db
def test_tag_autocomplete_empty_and_short_queries(client):
    from booru_core.models import Tag

    Tag.objects.create(name="solo", post_count=100)
    assert json.loads(
        client.get("/tag/autocomplete.json", {"q": ""}).content
    )["tags"] == []
    # below the 2-char minimum — no results, no 500
    assert json.loads(
        client.get("/tag/autocomplete.json", {"q": "s"}).content
    )["tags"] == []


@pytest.mark.django_db
def test_tag_autocomplete_limit_default_and_cap(client):
    from booru_core.models import Tag

    for i in range(30):
        Tag.objects.create(name=f"alpha-{i:02d}", post_count=i)

    data = json.loads(client.get("/tag/autocomplete.json", {"q": "alpha"}).content)
    assert len(data["tags"]) == 12  # default limit

    data = json.loads(client.get(
        "/tag/autocomplete.json", {"q": "alpha", "limit": 999}
    ).content)
    assert len(data["tags"]) == 25  # capped
    # count-descending inside the prefix tier
    counts = [t["count"] for t in data["tags"]]
    assert counts == sorted(counts, reverse=True)


@pytest.mark.django_db
def test_tag_autocomplete_param_aliases_and_shape(client):
    from booru_core.models import Tag

    tag = Tag.objects.create(name="solo", tag_type=Tag.TYPE_ARTIST,
                             post_count=7)
    a = json.loads(client.get("/tag/autocomplete.json", {"q": "so"}).content)
    b = json.loads(client.get("/tag/autocomplete.json", {"query": "so"}).content)
    c = json.loads(client.get("/tag/autocomplete.json", {"name": "so"}).content)
    assert a == b == c
    (entry,) = a["tags"]
    assert set(entry.keys()) == {"id", "name", "count", "type", "match"}
    assert entry["id"] == tag.id
    assert entry["name"] == "solo"
    assert entry["count"] == 7
    assert entry["type"] == Tag.TYPE_ARTIST
    assert entry["match"] == "prefix"


@pytest.mark.django_db
def test_tag_autocomplete_no_duplicates(client):
    """A prefix match must not reappear from the substring or fuzzy tier."""
    from booru_core.models import Tag

    Tag.objects.create(name="solo", post_count=10)
    data = json.loads(client.get("/tag/autocomplete.json", {"q": "solo"}).content)
    names = [t["name"] for t in data["tags"]]
    assert names == ["solo"]


# ---------------------------------------------------------------------------
# /tag/summary.json — Moebooru-parity tag blob for client-side completion
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_tag_summary_blob_format(client):
    from booru_core.models import Tag, TagAlias

    Tag.objects.create(name="solo", post_count=10)
    Tag.objects.create(name="miku", tag_type=Tag.TYPE_CHARACTER, post_count=5)
    Tag.objects.create(name="ghost", post_count=0)  # excluded: no posts
    TagAlias.objects.create(name="hatsune-miku", dest="miku", is_pending=False)
    TagAlias.objects.create(name="draft-alias", dest="miku", is_pending=True)

    data = json.loads(client.get("/tag/summary.json").content)
    assert set(data.keys()) == {"version", "data"}
    assert isinstance(data["version"], int) and data["version"] > 0
    # type-prefixed, backtick-bounded, alias-embedded, space after EVERY
    # entry (including the last), zero-count tags excluded, aliases sorted
    # and pending aliases dropped.
    assert data["data"] == "0`solo` 4`miku`hatsune-miku` "


@pytest.mark.django_db
def test_tag_summary_unchanged(client):
    from booru_core.models import Tag, TagDataVersion

    Tag.objects.create(name="solo", post_count=10)
    version = TagDataVersion.current_version()
    data = json.loads(
        client.get("/tag/summary.json", {"version": version}).content
    )
    assert data == {"version": version, "unchanged": True}
    # a different version still gets the full blob
    other = json.loads(
        client.get("/tag/summary.json", {"version": version + 1}).content
    )
    assert "data" in other and other["version"] == version


@pytest.mark.django_db
def test_tag_summary_version_bumps_on_changes(client):
    """Bumps fire only when the summary blob can change (the old
    every-save bump invalidated every worker's cache and forced a full
    tag rescan on no-op saves): a visible tag create/delete, a
    name/type change, and the pending→approved alias flip; NOT an
    unchanged resave, a zero-count tag, or a pending alias draft."""
    from booru_core.models import Tag, TagAlias, TagDataVersion

    v0 = TagDataVersion.current_version()
    Tag.objects.create(name="solo", post_count=10)
    assert TagDataVersion.current_version() > v0

    # an unchanged resave cannot change the blob
    v1 = TagDataVersion.current_version()
    Tag.objects.get(name="solo").save(update_fields=["post_count"])
    assert TagDataVersion.current_version() == v1

    # a zero-count tag is invisible to the blob
    v2 = TagDataVersion.current_version()
    Tag.objects.create(name="ghost", post_count=0)
    assert TagDataVersion.current_version() == v2

    # a pending alias draft is invisible to the blob
    v3 = TagDataVersion.current_version()
    TagAlias.objects.create(name="alias-x", dest="solo", is_pending=True)
    assert TagDataVersion.current_version() == v3

    # approving it changes the blob
    v4 = TagDataVersion.current_version()
    alias = TagAlias.objects.get(name="alias-x")
    alias.is_pending = False
    alias.save()
    assert TagDataVersion.current_version() > v4

    # deleting a visible tag changes the blob
    v5 = TagDataVersion.current_version()
    Tag.objects.get(name="solo").delete()
    assert TagDataVersion.current_version() > v5


@pytest.mark.django_db
def test_touch_tags_bumps_version_only_on_membership_change(client):
    """touch_tags must bump when the completion blob changes: a brand-new
    tag row (no row to cross a boundary on) counts as 0 → 1, as do 1 → 0
    drops. Pure counter increments (5 → 6) must NOT bump, or every
    upload thrashes every client's localStorage cache."""
    from booru_core.models import Tag, TagDataVersion
    from booru_core.services import touch_tags

    # brand-new tag: no row exists yet -> blob gains it
    v0 = TagDataVersion.current_version()
    touch_tags(["brand_new_tag"], +1)
    assert Tag.objects.get(name="brand_new_tag").post_count == 1
    assert TagDataVersion.current_version() > v0

    # pure counter increment (5 -> 6): blob unchanged, no bump
    Tag.objects.filter(name="brand_new_tag").update(post_count=5)
    v1 = TagDataVersion.current_version()
    touch_tags(["brand_new_tag"], +1)
    assert Tag.objects.get(name="brand_new_tag").post_count == 6
    assert TagDataVersion.current_version() == v1

    # counter crosses back down 1 -> 0: blob loses it
    Tag.objects.filter(name="brand_new_tag").update(post_count=1)
    v2 = TagDataVersion.current_version()
    touch_tags(["brand_new_tag"], -1)
    assert TagDataVersion.current_version() > v2

    # decrement below zero is clamped at 0 and does not bump
    v3 = TagDataVersion.current_version()
    touch_tags(["brand_new_tag"], -1)
    assert Tag.objects.get(name="brand_new_tag").post_count == 0
    assert TagDataVersion.current_version() == v3


@pytest.mark.django_db
def test_tag_summary_page_exposes_version(client):
    """base.html injects the version (Moebooru's TagCompletion.init)."""
    resp = client.get("/")
    assert 'data-tag-data-version="' in resp.content.decode()


@pytest.mark.django_db
def test_wildcard_tag_query_matches_resolved_tags(client, seed_posts):
    """`*miku` resolves via the tag table to every tag ending in miku."""
    data = json.loads(
        client.get("/post/index.json", {"tags": "*miku", "limit": 100}).content
    )
    assert data
    for post in data:
        assert any(t.endswith("miku") for t in post["tags"].split())


@pytest.mark.django_db
def test_wildcard_prefix_query(client, seed_posts):
    data = json.loads(
        client.get("/post/index.json", {"tags": "hatsune_*", "limit": 100}).content
    )
    assert data
    for post in data:
        assert any(t.startswith("hatsune_") for t in post["tags"].split())


@pytest.mark.django_db
def test_user_alias_matches_creator(client, seed_posts):
    from django.contrib.auth.models import User

    from booru_core.models import Post

    user = User.objects.create_user(username="alice", password="x")
    p = Post.objects.filter(status=Post.STATUS_ACTIVE).first()
    p.creator = user
    p.save(update_fields=["creator"])

    by_creator = json.loads(
        client.get("/post/index.json", {"tags": "creator:alice", "limit": 100}).content
    )
    by_user = json.loads(
        client.get("/post/index.json", {"tags": "user:alice", "limit": 100}).content
    )
    assert [x["id"] for x in by_creator] == [x["id"] for x in by_user]
    assert p.id in [x["id"] for x in by_user]


@pytest.mark.django_db
def test_parent_filters(client, seed_posts):
    from booru_core.models import Post

    active = list(Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id")[:2])
    parent, child = active
    child.parent = parent
    child.save(update_fields=["parent"])

    data = json.loads(
        client.get("/post/index.json", {"tags": f"parent:{parent.id}", "limit": 100}).content
    )
    # spec §2.4: parent:<id> includes the parent post itself
    assert set(p["id"] for p in data) == {child.id, parent.id}

    data = json.loads(
        client.get("/post/index.json", {"tags": "parent:none", "limit": 100}).content
    )
    assert data
    assert all(p["parent_id"] is None for p in data)
    assert child.id not in [p["id"] for p in data]


# ---------------------------------------------------------------------------
# /help/api
# ---------------------------------------------------------------------------
def test_help_api_page(client, db):
    resp = client.get("/help/api")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "API" in body
    assert "/post/index.json" in body
    assert "/tag/index.json" in body
    assert "order:score" in body
    assert "/post/similar.json" in body
    assert "Similar search" in body


# ---------------------------------------------------------------------------
# /tag_subscription/index.json (Moebooru parity)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_tag_subscription_index_json(client, db):
    from django.contrib.auth import get_user_model

    from booru_core.models import TagSubscription

    User = get_user_model()
    user = User.objects.create_user(username="sub_user", password="x")
    TagSubscription.objects.create(
        user=user, name="vocaloid", tag_query="hatsune_miku rating:s"
    )
    TagSubscription.objects.create(
        user=user, name="hidden", tag_query="meiko",
        is_visible_on_profile=False,
    )

    # anonymous: profile-visible subscriptions only (the hidden one is
    # never leaked — the endpoint used to dump every user's rows)
    resp = client.get("/tag_subscription/index.json")
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("application/json")
    data = json.loads(resp.content)
    assert isinstance(data, list)
    assert [d["name"] for d in data] == ["vocaloid"]
    vocaloid = data[0]
    assert set(vocaloid.keys()) == {
        "id", "user_id", "name", "tag_query", "is_visible_on_profile",
    }
    assert vocaloid["user_id"] == user.id
    assert vocaloid["tag_query"] == "hatsune_miku rating:s"
    assert vocaloid["is_visible_on_profile"] is True

    # the owner sees their own hidden subscription too
    client.login(username="sub_user", password="x")
    data = json.loads(client.get("/tag_subscription/index.json").content)
    assert sorted(d["name"] for d in data) == ["hidden", "vocaloid"]
    client.logout()


@pytest.mark.django_db
def test_tag_subscription_json_alias_same_payload(client, db):
    from django.contrib.auth import get_user_model

    from booru_core.models import TagSubscription

    user = get_user_model().objects.create_user(username="sub_user2", password="x")
    TagSubscription.objects.create(user=user, name="a", tag_query="solo")

    a = json.loads(client.get("/tag_subscription/index.json").content)
    b = json.loads(client.get("/tag_subscription.json").content)
    assert a == b


@pytest.mark.django_db
def test_post_index_json_supports_sub_metatag(client, db):
    """The sub: metatag works through the public search endpoint."""
    from django.contrib.auth import get_user_model

    from booru_core.models import Post, TagSubscription

    user = get_user_model().objects.create_user(username="sub_searcher", password="x")
    TagSubscription.objects.create(
        user=user, name="miku", tag_query="hatsune_miku"
    )
    p = Post.objects.create(
        width=10, height=10, file_size=10, md5="2" * 32, file_ext="jpg",
        tag_array=["hatsune_miku", "solo"], status=Post.STATUS_ACTIVE,
    )
    Post.objects.create(
        width=10, height=10, file_size=10, md5="3" * 32, file_ext="jpg",
        tag_array=["landscape"], status=Post.STATUS_ACTIVE,
    )

    data = json.loads(
        client.get("/post/index.json", {"tags": "sub:sub_searcher:miku"}).content
    )
    assert [x["id"] for x in data] == [p.id]


# ---------------------------------------------------------------------------
# pagination clamps + per-process summary cache
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_post_index_page_and_before_id_clamped(client, db, post_factory):
    """Out-of-range pagination params must clamp to BIGINT, not 500
    (a 30-digit page=/before_id= used to hit the backend as an
    out-of-range integer → unhandled DataError): page caps at
    MAX_PAGE_NUMBER, before_id at 2**63-1 (also the page=b<id> keyset
    form)."""
    post_factory(cached_tags="clampme", tag_array=["clampme"])
    for params in (
        {"page": "99999999999999999999"},
        {"before_id": "99999999999999999999"},
        {"page": "b99999999999999999999"},
    ):
        resp = client.get("/post/index.json", params)
        assert resp.status_code == 200, (params, resp.content[:200])


@pytest.mark.django_db
def test_tag_summary_cache_publishes_forward_only(client, db):
    """A slower request finishing for an OLDER TagDataVersion must not
    evict the newer cached summary blob (the old clear()+set evicted
    version N+1 when version N finished late, forcing redundant
    full-table recomputes)."""
    from api import views as api_views

    from booru_core.models import Tag, TagDataVersion

    api_views._summary_cache = None
    Tag.objects.create(name="cachetest", post_count=1)
    v1 = json.loads(client.get("/tag/summary.json").content)["version"]
    TagDataVersion.bump()
    TagDataVersion.bump()
    v2 = TagDataVersion.current_version()
    assert v2 > v1
    assert json.loads(client.get("/tag/summary.json").content)["version"] == v2
    assert api_views._summary_cache is not None
    assert api_views._summary_cache[0] == v2

    # the slow reader still sees the old version
    TagDataVersion.objects.filter(pk=1).update(version=v1)
    assert json.loads(client.get("/tag/summary.json").content)["version"] == v1
    assert api_views._summary_cache[0] == v2, \
        "older version evicted the newer cached blob"


@pytest.mark.django_db
def test_tag_subscription_index_json_paginated(client, db):
    """The unpaginated version dumped every public subscription on the
    board in one response: page/limit now bound it (limit clamped
    to 1..100, pages in id order)."""
    from django.contrib.auth import get_user_model

    from booru_core.models import TagSubscription

    User = get_user_model()
    user = User.objects.create_user(username="subpag", password="x")
    for i in range(5):
        TagSubscription.objects.create(
            user=user, name=f"s{i}", tag_query="solo"
        )

    data = json.loads(client.get(
        "/tag_subscription/index.json", {"limit": 2, "page": 1}).content)
    assert [d["name"] for d in data] == ["s0", "s1"]
    data = json.loads(client.get(
        "/tag_subscription/index.json", {"limit": 2, "page": 3}).content)
    assert [d["name"] for d in data] == ["s4"]
    # the limit clamps to 1..100 (out-of-range values stay safe)
    data = json.loads(client.get(
        "/tag_subscription/index.json", {"limit": 999}).content)
    assert len(data) == 5
    data = json.loads(client.get(
        "/tag_subscription/index.json", {"limit": 0}).content)
    assert len(data) == 1
    data = json.loads(client.get(
        "/tag_subscription/index.json", {"page": 99999999999999999999}).content)
    assert data == []
