"""Tests for the related-tags API — Moebooru ``tag#related``.

Covers:
* ``Tag.calculate_related`` / ``calculate_related_by_type`` /
  ``find_related`` / the ``Tag#related`` counter cache
* the ``/tag/related.json`` view: ``Tag.scan_tags`` normalization,
  alias resolution, wildcard patterns, the ``type=`` branch, and
  JSON content negotiation
"""
from datetime import timedelta

import pytest
from django.utils import timezone

from booru_core.models import Post, Tag, TagAlias
from booru_core.services import touch_tags

pytestmark = pytest.mark.django_db


def _post(factory, tags, status=Post.STATUS_ACTIVE):
    """Create a post carrying ``tags`` and register the tags."""
    p = factory(tag_array=list(tags), status=status)
    touch_tags(tags)
    return p


def _tag(name, tag_type=Tag.TYPE_GENERAL, count=0) -> Tag:
    t, _ = Tag.objects.get_or_create(
        name=name, defaults={"tag_type": tag_type, "post_count": count}
    )
    return t


# ---------------------------------------------------------------------------
# Tag.calculate_related
# ---------------------------------------------------------------------------


class TestCalculateRelated:
    def test_empty_input(self):
        assert Tag.calculate_related([]) == []
        assert Tag.calculate_related("") == []

    def test_string_input(self, post_factory):
        _post(post_factory, ["fox", "red"])
        assert Tag.calculate_related("fox") == [["fox", 1], ["red", 1]]

    def test_cooccurrence_counts(self, post_factory):
        _post(post_factory, ["fox", "red"])
        _post(post_factory, ["fox", "red"])
        _post(post_factory, ["fox", "blue"])
        _post(post_factory, ["cat"])  # unrelated
        assert Tag.calculate_related("fox") == [
            ["fox", 3],
            ["red", 2],
            ["blue", 1],
        ]

    def test_deleted_posts_excluded(self, post_factory):
        _post(post_factory, ["fox", "red"], status=Post.STATUS_DELETED)
        _post(post_factory, ["fox", "red"])
        assert Tag.calculate_related("fox") == [["fox", 1], ["red", 1]]

    def test_pending_posts_included(self, post_factory):
        # Moebooru ``Post.available`` = active + pending
        _post(post_factory, ["fox", "red"], status=Post.STATUS_PENDING)
        assert Tag.calculate_related("fox") == [["fox", 1], ["red", 1]]

    def test_multiple_tags_all_required(self, post_factory):
        _post(post_factory, ["a", "b"])
        _post(post_factory, ["a"])
        _post(post_factory, ["b", "c"])
        assert Tag.calculate_related(["a", "b"]) == [["a", 1], ["b", 1]]

    def test_limit(self, post_factory):
        _post(post_factory, ["x", "a", "b", "c"])
        assert Tag.calculate_related("x", limit=2) == [["a", 1], ["b", 1]]

    def test_limit_none_returns_all(self, post_factory):
        _post(post_factory, ["x", "a", "b", "c"])
        assert Tag.calculate_related("x", limit=None) == [
            ["a", 1],
            ["b", 1],
            ["c", 1],
            ["x", 1],
        ]

    def test_tiebreak_by_name(self, post_factory):
        _post(post_factory, ["x", "zeta", "alpha"])
        assert Tag.calculate_related("x") == [
            ["alpha", 1],
            ["x", 1],
            ["zeta", 1],
        ]

    def test_no_matching_posts(self, post_factory):
        _post(post_factory, ["cat"])
        assert Tag.calculate_related("fox") == []


# ---------------------------------------------------------------------------
# Tag.calculate_related_by_type
# ---------------------------------------------------------------------------


class TestCalculateRelatedByType:
    def _setup(self, post_factory):
        _tag("artist_a", Tag.TYPE_ARTIST)
        _tag("artist_b", Tag.TYPE_ARTIST)
        _tag("general_g", Tag.TYPE_GENERAL)
        _post(post_factory, ["fox", "artist_a", "general_g"])
        _post(post_factory, ["fox", "artist_a"])

    def test_only_matching_type(self, post_factory):
        self._setup(post_factory)
        assert Tag.calculate_related_by_type("fox", Tag.TYPE_ARTIST) == [
            {"name": "artist_a", "post_count": 2},
        ]

    def test_general_type(self, post_factory):
        # the input tag itself is general and co-occurs with both posts
        self._setup(post_factory)
        assert Tag.calculate_related_by_type("fox", Tag.TYPE_GENERAL) == [
            {"name": "fox", "post_count": 2},
            {"name": "general_g", "post_count": 1},
        ]

    def test_no_match(self, post_factory):
        self._setup(post_factory)
        assert Tag.calculate_related_by_type("fox", Tag.TYPE_COPYRIGHT) == []

    def test_deleted_posts_excluded(self, post_factory):
        _tag("artist_a", Tag.TYPE_ARTIST)
        _post(post_factory, ["fox", "artist_a"], status=Post.STATUS_DELETED)
        assert Tag.calculate_related_by_type("fox", Tag.TYPE_ARTIST) == []

    def test_limit(self, post_factory):
        for i in range(30):
            _tag(f"artist_{i:02d}", Tag.TYPE_ARTIST)
            _post(post_factory, ["fox", f"artist_{i:02d}"])
        rows = Tag.calculate_related_by_type("fox", Tag.TYPE_ARTIST)
        assert len(rows) == 25
        assert rows[0] == {"name": "artist_00", "post_count": 1}

    def test_limit_parameter(self, post_factory):
        for i in range(3):
            _tag(f"artist_{i}", Tag.TYPE_ARTIST)
            _post(post_factory, ["fox", f"artist_{i}"])
        rows = Tag.calculate_related_by_type("fox", Tag.TYPE_ARTIST, limit=1)
        assert rows == [{"name": "artist_0", "post_count": 1}]


# ---------------------------------------------------------------------------
# Tag.find_related
# ---------------------------------------------------------------------------


class TestFindRelated:
    def test_single_known_tag(self, post_factory):
        _post(post_factory, ["fox", "red"])
        assert Tag.find_related("fox") == [["fox", 1], ["red", 1]]

    def test_single_unknown_tag(self):
        assert Tag.find_related("zzznope") == []

    def test_empty_string(self):
        assert Tag.find_related("") == []

    def test_multiple_tags(self, post_factory):
        _post(post_factory, ["a", "b", "c"])
        assert Tag.find_related(["a", "b"]) == [["a", 1], ["b", 1], ["c", 1]]

    def test_single_element_list(self, post_factory):
        _post(post_factory, ["fox", "red"])
        assert Tag.find_related(["fox"]) == Tag.find_related("fox")


# ---------------------------------------------------------------------------
# Tag#related — the counter cache
# ---------------------------------------------------------------------------


class TestRelatedCache:
    def _hours(self, tag) -> float:
        return (tag.cached_related_expires_on - timezone.now()).total_seconds() / 3600

    def test_populates_cache(self, post_factory):
        _post(post_factory, ["fox", "red"])
        tag = Tag.objects.get(name="fox")
        assert tag.cached_related == ""
        assert tag.cached_related_expires_on is None
        assert tag.related() == [["fox", 1], ["red", 1]]
        tag.refresh_from_db()
        assert tag.cached_related == "fox,1,red,1"
        assert tag.cached_related_expires_on is not None

    def test_fresh_cache_served_without_recompute(self, post_factory):
        _post(post_factory, ["fox", "red"])
        tag = Tag.objects.get(name="fox")
        tag.related()  # populate
        _post(post_factory, ["fox", "blue"])  # arrives after the cache
        tag.refresh_from_db()
        assert tag.related() == [["fox", 1], ["red", 1]]  # stale on purpose

    def test_expired_cache_recomputed(self, post_factory):
        _post(post_factory, ["fox", "red"])
        tag = Tag.objects.get(name="fox")
        tag.related()
        _post(post_factory, ["fox", "blue"])
        Tag.objects.filter(id=tag.id).update(
            cached_related_expires_on=timezone.now() - timedelta(hours=1)
        )
        tag.refresh_from_db()
        assert tag.related() == [["fox", 2], ["blue", 1], ["red", 1]]
        tag.refresh_from_db()
        assert "blue,1" in tag.cached_related

    def test_expiry_window_is_post_count_div_3(self):
        # 90 posts → 30h (inside the 12..8760 clamp)
        tag = Tag.objects.create(name="midtag", post_count=90)
        tag.related()
        tag.refresh_from_db()
        assert 29.9 < self._hours(tag) <= 30

    def test_expiry_clamped_to_minimum_12h(self, post_factory):
        _post(post_factory, ["fox"])  # post_count 1 → 0h → 12h
        tag = Tag.objects.get(name="fox")
        tag.related()
        tag.refresh_from_db()
        assert 11.9 < self._hours(tag) <= 12

    def test_expiry_clamped_to_maximum_8760h(self):
        tag = Tag.objects.create(name="bigtag", post_count=100_000)  # → 8760h
        tag.related()
        tag.refresh_from_db()
        assert 8759.9 < self._hours(tag) <= 8760

    def test_refresh_does_not_bump_updated_at(self, post_factory):
        _post(post_factory, ["fox"])
        tag = Tag.objects.get(name="fox")
        old_updated = tag.updated_at
        tag.related()
        tag.refresh_from_db()
        assert tag.updated_at == old_updated

    def test_tag_with_no_posts(self):
        tag = Tag.objects.create(name="lonely", post_count=0)
        assert tag.related() == []
        tag.refresh_from_db()
        assert tag.cached_related == ""
        assert tag.cached_related_expires_on is not None  # still stamped


# ---------------------------------------------------------------------------
# /tag/related.json — content negotiation
# ---------------------------------------------------------------------------


class TestViewNegotiation:
    def test_json_path(self, client, post_factory):
        _post(post_factory, ["fox", "red"])
        resp = client.get("/tag/related.json", {"tags": "fox"})
        assert resp.status_code == 200
        assert resp.json() == {"fox": [["fox", 1], ["red", 1]]}

    def test_bare_path_with_json_accept(self, client, post_factory):
        _post(post_factory, ["fox"])
        resp = client.get(
            "/tag/related/", {"tags": "fox"}, HTTP_ACCEPT="application/json"
        )
        assert resp.status_code == 200
        assert resp.json() == {"fox": [["fox", 1]]}

    def test_bare_path_html_request_is_406(self, client):
        # Moebooru's respond_to declares only xml/json → no HTML format
        resp = client.get("/tag/related/", {"tags": "fox"})
        assert resp.status_code == 406

    def test_post_method(self, client, post_factory):
        # Moebooru: match ... :via => [:post, :get]
        _post(post_factory, ["fox"])
        resp = client.post("/tag/related.json", {"tags": "fox"})
        assert resp.status_code == 200
        assert resp.json() == {"fox": [["fox", 1]]}

    def test_anonymous_allowed(self, client, post_factory):
        # tag#related has no auth before_action in Moebooru
        _post(post_factory, ["fox"])
        assert client.get("/tag/related.json", {"tags": "fox"}).status_code == 200


# ---------------------------------------------------------------------------
# /tag/related.json — Tag.scan_tags normalization
# ---------------------------------------------------------------------------


class TestTagScanning:
    def test_empty_tags(self, client):
        assert client.get("/tag/related.json", {"tags": ""}).json() == {}

    def test_missing_param(self, client):
        assert client.get("/tag/related.json").json() == {}

    def test_space_separated(self, client, post_factory):
        _post(post_factory, ["fox", "cat"])
        resp = client.get("/tag/related.json", {"tags": "fox cat"})
        assert set(resp.json()) == {"fox", "cat"}

    def test_commas_are_stripped(self, client, post_factory):
        # Moebooru gsub(/[%,]/, "") — "fox,cat" becomes "foxcat"
        _post(post_factory, ["foxcat"])
        resp = client.get("/tag/related.json", {"tags": "fox,cat"})
        assert list(resp.json()) == ["foxcat"]

    def test_percents_are_stripped(self, client, post_factory):
        _post(post_factory, ["fox20bar"])
        resp = client.get("/tag/related.json", {"tags": "fox%20bar"})
        assert list(resp.json()) == ["fox20bar"]

    def test_downcased(self, client, post_factory):
        _post(post_factory, ["fox"])
        resp = client.get("/tag/related.json", {"tags": "FOX"})
        assert list(resp.json()) == ["fox"]

    def test_deduped(self, client, post_factory):
        _post(post_factory, ["fox"])
        resp = client.get("/tag/related.json", {"tags": "fox fox fox"})
        assert list(resp.json()) == ["fox"]

    def test_key_order_plain_tags_then_patterns(self, client, post_factory):
        _post(post_factory, ["fox", "cat", "foxhound"])
        resp = client.get("/tag/related.json", {"tags": "cat fox fox*"})
        assert list(resp.json()) == ["cat", "fox", "fox*"]


# ---------------------------------------------------------------------------
# /tag/related.json — alias resolution
# ---------------------------------------------------------------------------


class TestAliasResolution:
    def test_plain_branch_resolves_aliases(self, client, post_factory):
        _post(post_factory, ["beta", "gamma"])
        TagAlias.objects.create(name="alpha", dest="beta", is_pending=False)
        resp = client.get("/tag/related.json", {"tags": "alpha"})
        assert resp.json() == {"beta": [["beta", 1], ["gamma", 1]]}

    def test_pending_alias_not_applied(self, client, post_factory):
        _post(post_factory, ["beta"])
        TagAlias.objects.create(name="alpha", dest="beta", is_pending=True)
        resp = client.get("/tag/related.json", {"tags": "alpha"})
        assert resp.json() == {"alpha": []}

    def test_type_branch_resolves_aliases(self, client, post_factory):
        _tag("artist_a", Tag.TYPE_ARTIST)
        _post(post_factory, ["beta", "artist_a"])
        TagAlias.objects.create(name="alpha", dest="beta", is_pending=False)
        resp = client.get(
            "/tag/related.json", {"tags": "alpha", "type": "Artist"}
        )
        assert resp.json() == {"beta": [{"name": "artist_a", "post_count": 1}]}

    def test_patterns_are_not_aliased(self, client, post_factory):
        # Moebooru partitions wildcards before to_aliased
        _tag("foxhound", count=3)
        TagAlias.objects.create(name="fox", dest="dog", is_pending=False)
        resp = client.get("/tag/related.json", {"tags": "fox*"})
        assert resp.json() == {"fox*": [["foxhound", 3]]}


# ---------------------------------------------------------------------------
# /tag/related.json — wildcard patterns
# ---------------------------------------------------------------------------


class TestPatterns:
    def test_prefix_wildcard(self, client):
        _tag("fox", count=5)
        _tag("foxhound", count=3)
        _tag("fox_bar", count=2)
        _tag("cat", count=9)
        resp = client.get("/tag/related.json", {"tags": "fox*"})
        assert resp.json() == {
            "fox*": [["fox", 5], ["fox_bar", 2], ["foxhound", 3]]
        }

    def test_suffix_wildcard(self, client):
        _tag("fox", count=5)
        _tag("cat", count=9)
        resp = client.get("/tag/related.json", {"tags": "*ox"})
        assert resp.json() == {"*ox": [["fox", 5]]}

    def test_middle_wildcard(self, client):
        # LIKE is a full-string match: fox*r = fox + anything + r
        _tag("foxxr", count=4)
        _tag("foxhound", count=3)
        resp = client.get("/tag/related.json", {"tags": "fox*r"})
        assert resp.json() == {"fox*r": [["foxxr", 4]]}

    def test_underscore_is_literal(self, client):
        # Moebooru to_escaped_for_sql_like escapes _ (no single-char match):
        # an unescaped fo_% pattern would match foaxy too
        _tag("fo_xy", count=2)
        _tag("foaxy", count=4)
        resp = client.get("/tag/related.json", {"tags": "fo_*"})
        assert resp.json() == {"fo_*": [["fo_xy", 2]]}

    def test_no_containment_wrap(self, client):
        # Unlike tag#index, a bare term is an exact match, not %term%
        _tag("re_zero", count=7)
        resp = client.get("/tag/related.json", {"tags": "zero"})
        assert resp.json() == {"zero": []}

    def test_pattern_with_no_matches(self, client):
        _tag("cat", count=9)
        resp = client.get("/tag/related.json", {"tags": "dog*"})
        assert resp.json() == {"dog*": []}


# ---------------------------------------------------------------------------
# /tag/related.json — the type= branch
# ---------------------------------------------------------------------------


class TestTypeBranch:
    def _setup(self, post_factory):
        _tag("artist_a", Tag.TYPE_ARTIST)
        _tag("artist_b", Tag.TYPE_ARTIST)
        _tag("char_c", Tag.TYPE_CHARACTER)
        _post(post_factory, ["fox", "artist_a", "artist_b", "char_c"])
        _post(post_factory, ["fox", "artist_a"])

    def test_dict_shape_and_counts(self, client, post_factory):
        self._setup(post_factory)
        resp = client.get("/tag/related.json", {"tags": "fox", "type": "Artist"})
        assert resp.json() == {
            "fox": [
                {"name": "artist_a", "post_count": 2},
                {"name": "artist_b", "post_count": 1},
            ]
        }

    def test_type_is_case_insensitive(self, client, post_factory):
        self._setup(post_factory)
        for raw in ("artist", "ARTIST", "Artist"):
            resp = client.get(
                "/tag/related.json", {"tags": "fox", "type": raw}
            )
            assert resp.json()["fox"][0] == {"name": "artist_a", "post_count": 2}

    def test_short_aliases(self, client, post_factory):
        # Moebooru CONFIG["tag_types"]: "art" => 1, "char" => 4
        self._setup(post_factory)
        assert client.get(
            "/tag/related.json", {"tags": "fox", "type": "art"}
        ).json()["fox"][0]["name"] == "artist_a"
        assert client.get(
            "/tag/related.json", {"tags": "fox", "type": "char"}
        ).json() == {"fox": [{"name": "char_c", "post_count": 1}]}

    def test_unknown_type_yields_empty(self, client, post_factory):
        self._setup(post_factory)
        resp = client.get("/tag/related.json", {"tags": "fox", "type": "Nope"})
        assert resp.json() == {"fox": []}

    def test_blank_type_uses_plain_branch(self, client, post_factory):
        self._setup(post_factory)
        resp = client.get("/tag/related.json", {"tags": "fox", "type": ""})
        # plain branch: list-of-pairs shape, all co-occurring tags
        assert all(isinstance(row, list) for row in resp.json()["fox"])

    def test_multiple_tags(self, client, post_factory):
        self._setup(post_factory)
        _post(post_factory, ["cat", "artist_a"])
        resp = client.get(
            "/tag/related.json", {"tags": "fox cat", "type": "Artist"}
        )
        assert resp.json() == {
            "fox": [
                {"name": "artist_a", "post_count": 2},
                {"name": "artist_b", "post_count": 1},
            ],
            "cat": [{"name": "artist_a", "post_count": 1}],
        }

    def test_unknown_tag_in_type_branch(self, client, post_factory):
        self._setup(post_factory)
        resp = client.get(
            "/tag/related.json", {"tags": "zzznope", "type": "Artist"}
        )
        assert resp.json() == {"zzznope": []}


# ---------------------------------------------------------------------------
# /tag/related.json — input cap
# ---------------------------------------------------------------------------

class TestInputCap:
    def test_tag_list_capped_at_50(self, client):
        """Moebooru is uncapped; each tag below costs a heavy per-tag
        query, so an anonymous hundreds-of-tags request is bounded to
        TAG_RELATED_MAX_TAGS tags."""
        tags = " ".join(f"tag{i:02d}" for i in range(60))
        resp = client.get("/tag/related.json", {"tags": tags})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 50
        assert "tag00" in data
        assert "tag49" in data
        assert "tag59" not in data
