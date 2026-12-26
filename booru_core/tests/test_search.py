"""
Unit tests for the moebooru query compiler (spec: moebooru_specification.md).

Covers the §2.1-2.2 token cascade (bare s/q/e rating shortcuts, metatags,
exclusions, optionals, wildcards, 6-tag limits), the §2.3 range parser
(``..`` intervals, open intervals, comma sets, comparison operators),
§2.4 metatag handlers (parent includes self, -rating:, deleted:, ext:,
date:, ratio:, mpixels float, ...), §2.5 wildcard union pooling with the
``~no_matches~`` sentinel, §2.6 ordering, and SQL-injection safety
(everything is bound as a query parameter).
"""
from __future__ import annotations

import datetime

import pytest
from django.core.exceptions import EmptyResultSet
from django.db import connection
from django.db.models import Q

from booru_core.models import Post
from booru_core.search import (
    SearchError,
    SearchQuery,
    parse_page_param,
    parse_range,
)


def _compiled(qs) -> tuple[str, tuple]:
    compiler = qs.query.get_compiler(connection.alias)
    sql, params = compiler.as_sql()
    return sql, tuple(params)


def _sql(raw: str) -> tuple[str, tuple]:
    return _compiled(SearchQuery.parse(raw).apply(Post.objects.all()))


# ---------------------------------------------------------------------------
# Tag operators (spec §2.2 cascade)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_two_tags_containment():
    sq = SearchQuery.parse("tag1 tag2")
    assert sq.required == ["tag1", "tag2"]
    sql, params = _sql("tag1 tag2")
    assert "tag_array" in sql and "@>" in sql
    assert "tag1" in params and "tag2" in params


@pytest.mark.django_db
def test_exclusion():
    sq = SearchQuery.parse("-tag1")
    assert sq.excluded == ["tag1"]
    sql, params = _sql("-tag1")
    where = sql.split(" WHERE ", 1)[1]
    assert "&&" in where and "NOT" in where.upper()
    assert "tag1" in params


@pytest.mark.django_db
def test_optional_tags_overlap():
    sq = SearchQuery.parse("~a ~b")
    assert sq.optional == ["a", "b"]
    sql, params = _sql("~a ~b")
    where = sql.split(" WHERE ", 1)[1]
    assert "&&" in where and "NOT" not in where.upper()
    assert "a" in params and "b" in params


@pytest.mark.django_db
def test_mixed_operators():
    sq = SearchQuery.parse("tag1 -tag2 ~tag3 ~tag4")
    assert sq.required == ["tag1"]
    assert sq.excluded == ["tag2"]
    assert sq.optional == ["tag3", "tag4"]
    sql, _ = _sql("tag1 -tag2 ~tag3 ~tag4")
    # spec §2.5: optionals pool into ONE union group → one overlap for the
    # union + one for the exclusion = two `&&` operators total
    assert sql.count("@>") == 1
    assert sql.count("&&") == 2


def test_plus_prefix_is_inclusion():
    assert SearchQuery.parse("+tag").required == ["tag"]


def test_duplicate_tags_collapsed():
    # spec §2.1: tokens deduplicated, first occurrence wins
    assert SearchQuery.parse("a a b").required == ["a", "b"]
    sq = SearchQuery.parse("s s")
    assert len(sq.filters) == 1  # duplicate rating shortcut collapsed


def test_empty_query_matches_everything():
    sq = SearchQuery.parse("")
    assert sq.required == [] and sq.excluded == [] and sq.optional == []
    assert sq.filters == []
    assert sq.ordering == ["-id"]  # API default: id DESC


def test_tags_are_normalized_to_lowercase():
    assert SearchQuery.parse("Miku HATSUNE").required == ["miku", "hatsune"]


def test_special_chars_normalized_same_as_ingest():
    """Full Moebooru tag syntax: punctuation like `/`, `()`, `:`, `'`, `-`,
    and emoticons are preserved verbatim while whitespace, leading `-`/`~`,
    and backticks are normalized identically on ingest and search."""
    from booru_core.models import normalize_tag

    for raw in (
        "fate/stay_night",
        "Photoshop_(Medium)",
        "Girls'_Frontline",
        "t-shirt",
        "re:zero_kara_hajimeru_isekai_seikatsu",
        ":D",
        ":3",
        "^_^",
        "  spaced  ",
    ):
        sq = SearchQuery.parse(raw)
        assert sq.required == [normalize_tag(raw)], raw
        assert all("*" not in t for t in sq.required)
    assert normalize_tag("Photoshop_(Medium)") == "photoshop_(medium)"
    assert normalize_tag("Fate/Grand_Order") == "fate/grand_order"
    assert normalize_tag(":D") == ":d"
    assert normalize_tag("foo`bar") == "foobar"
    assert normalize_tag("---abc") == "abc"
    assert SearchQuery.parse("-:d ~:3").excluded == [":d"]
    assert SearchQuery.parse("-:d ~:3").optional == [":3"]


# ---------------------------------------------------------------------------
# rating (spec §2.2 bare shortcuts + §2.4 rating: / -rating:)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected", [
    ("rating:s", "s"), ("rating:safe", "s"),
    ("rating:q", "q"), ("rating:questionable", "q"),
    ("rating:e", "e"), ("rating:explicit", "e"),
    ("rating:S", "s"),  # token is lowercased first (spec §2.1)
])
def test_rating_variants(raw, expected):
    _, params = _sql(raw)
    assert expected in params


def test_rating_first_character_rule():
    # spec §2.4: rating: inspects the first character
    assert SearchQuery.parse("rating:sx").filters == [Q(rating="s")]
    assert SearchQuery.parse("rating:qwert").filters == [Q(rating="q")]


@pytest.mark.parametrize("raw", ["rating:x", "rating:"])
def test_rating_invalid(raw):
    with pytest.raises(SearchError):
        SearchQuery.parse(raw)


@pytest.mark.parametrize("raw,expected", [
    ("s", "s"), ("q", "q"), ("e", "e"), ("S", "s"), ("E", "e"),
])
def test_bare_rating_shortcuts(raw, expected):
    """Bare single-letter tokens are rating shortcuts, NOT tags (spec §2.2)."""
    sq = SearchQuery.parse(raw)
    assert sq.required == []
    assert sq.filters == [Q(rating=expected)]


def test_bare_rating_shortcut_combinable_with_tags():
    sq = SearchQuery.parse("s -hat *dog* cat")
    assert sq.filters == [Q(rating="s")]
    assert sq.required == ["cat"]
    assert sq.excluded == ["hat"]
    assert sq.wildcard_include == ["*dog*"]


def test_negated_rating():
    sq = SearchQuery.parse("-rating:e")
    assert sq.filters == [~Q(rating="e")]
    sql, params = _sql("-rating:e")
    where = sql.split(" WHERE ", 1)[1]
    assert "NOT" in where.upper()
    assert '"post"."rating"' in where
    assert "e" in params


# ---------------------------------------------------------------------------
# ordering (spec §2.6)
# ---------------------------------------------------------------------------
def test_order_score():
    sq = SearchQuery.parse("order:score")
    assert sq.ordering == ["-score", "-id"]
    sql, _ = _sql("order:score")
    assert '"post"."score" DESC' in sql and '"post"."id" DESC' in sql


def test_order_id_default_and_asc():
    assert SearchQuery.parse("").ordering == ["-id"]
    # spec §2.6: order:id sorts ASCENDING (id_desc is the API default)
    sq = SearchQuery.parse("order:id")
    assert sq.ordering == ["id"]
    sql, _ = _sql("order:id")
    assert 'ORDER BY "post"."id" ASC' in sql


@pytest.mark.parametrize("raw,ordering", [
    ("order:id_desc", ["-id"]),
    ("order:score_asc", ["score", "-id"]),
    ("order:height", ["-height", "-id"]),
    ("order:width", ["-width", "-id"]),
    ("order:file_size", ["-file_size", "-id"]),
    ("order:created", ["-created_at", "-id"]),
])
def test_order_keywords(raw, ordering):
    assert SearchQuery.parse(raw).ordering == ordering


def test_order_mpixels_uses_expression():
    sq = SearchQuery.parse("order:mpixels")
    assert sq.uses_mpixels
    assert sq.ordering == ["-_mpixels", "-id"]
    sql, _ = _sql("order:mpixels")
    assert '"post"."width" * "post"."height"' in sql
    assert "DESC" in sql


def test_order_random_portrait_landscape():
    assert SearchQuery.parse("order:random").ordering == ["__random"]
    assert SearchQuery.parse("order:portrait").ordering == ["__ratio"]
    assert SearchQuery.parse("order:landscape").ordering == ["-__ratio"]
    sql, _ = _sql("order:portrait")
    assert "ROUND" in sql.upper()


def test_order_change_supported():
    assert SearchQuery.parse("order:change").ordering == ["change_seq", "id"]
    assert SearchQuery.parse("order:change_desc").ordering == ["-change_seq", "-id"]
    assert SearchQuery.parse("order:change_asc").ordering == ["change_seq", "id"]
    assert SearchQuery.parse("change:10..20").filters == [Q(change_seq__range=(10, 20))]


def test_order_invalid():
    with pytest.raises(SearchError):
        SearchQuery.parse("order:banana")


# ---------------------------------------------------------------------------
# range parser (spec §2.3)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("value,expected", [
    ("1000..2000", ("between", (1000, 2000))),
    ("50..", ("gte", 50)),
    ("..50", ("lte", 50)),
    (">=10", ("gte", 10)),
    ("<20", ("lt", 20)),
    (">10", ("gt", 10)),
    ("=10", ("exact", 10)),
    ("10", ("exact", 10)),
    ("1,2,3", ("in", [1, 2, 3])),
])
def test_parse_range_int(value, expected):
    assert parse_range(value) == expected


@pytest.mark.parametrize("value,expected", [
    (">2.5", ("gt", 2.5)),
    ("..2.5", ("lte", 2.5)),
    ("1.5..3.5", ("between", (1.5, 3.5))),
    ("1.5", ("exact", 1.5)),
])
def test_parse_range_float(value, expected):
    assert parse_range(value, cast=float) == expected


@pytest.mark.parametrize("value", [
    "abc", "1..2..3", "..", ",", "1,2,x", ">x", "",
])
def test_parse_range_invalid(value):
    with pytest.raises(SearchError):
        parse_range(value)


def test_range_between_sql():
    sql, params = _sql("id:1000..2000")
    assert "BETWEEN" in sql.upper()
    assert 1000 in params and 2000 in params


def test_range_open_intervals_sql():
    sql, params = _sql("score:50..")
    assert '"post"."score" >=' in sql
    assert 50 in params
    sql, params = _sql("score:..50")
    assert '"post"."score" <=' in sql
    assert 50 in params


def test_discrete_set_sql():
    sql, params = _sql("id:10,20,30")
    assert "IN" in sql.upper()
    for v in (10, 20, 30):
        assert v in params


# ---------------------------------------------------------------------------
# numeric operators
# ---------------------------------------------------------------------------
def test_width_gt():
    sql, params = _sql("width:>1920")
    assert '"post"."width" >' in sql
    assert 1920 in params


@pytest.mark.parametrize("raw,expected", [
    ("height:>=500", 500),
    ("height:<1024", 1024),
    ("file_size:>1000000", 1000000),
    ("score:>5", 5),
    ("score:=0", 0),
])
def test_numeric_operators(raw, expected):
    _, params = _sql(raw)
    assert expected in params


def test_id_exact():
    # any id: form (exact or ranged) bypasses the deleted filter (spec §2.6)
    sq = SearchQuery.parse("id:123")
    assert sq.id_specified is True
    sql, params = _sql("id:123")
    assert '"post"."id" =' in sql and 123 in params


def test_id_with_operator_still_bypasses_deleted():
    sq = SearchQuery.parse("id:>100")
    assert sq.id_specified is True
    sql, params = _sql("id:>100")
    assert '"post"."id" >' in sql and 100 in params


def test_mpixels_float_annotation():
    sq = SearchQuery.parse("mpixels:>2.5")
    assert sq.uses_mpixels
    sql, params = _sql("mpixels:>2.5")
    # spec §2.4: width * height / 1000000.0 (float megapixels)
    assert '"post"."width" * "post"."height"' in sql
    assert 1000000.0 in params and 2.5 in params


def test_pixels_alias():
    sq = SearchQuery.parse("pixels:..1")
    assert sq.uses_mpixels
    _, params = _sql("pixels:..1")
    assert 1.0 in params


@pytest.mark.parametrize("raw", [
    "width:abc", "width:>", "width:100:50", "width:1.5", "width:1e3",
    "height:", "file_size:xx", "score:--5", "pixels:banana", "id:..",
])
def test_numeric_invalid(raw):
    with pytest.raises(SearchError):
        SearchQuery.parse(raw)


# ---------------------------------------------------------------------------
# other parameters (spec §2.4)
# ---------------------------------------------------------------------------
def test_md5_valid_and_invalid():
    sql, params = _sql("md5:0123456789abcdef0123456789abcdef")
    assert "0123456789abcdef0123456789abcdef" in params
    with pytest.raises(SearchError):
        SearchQuery.parse("md5:zzz")
    with pytest.raises(SearchError):
        SearchQuery.parse("md5:0123456789abcdef")  # too short


def test_md5_comma_list():
    _, params = _sql(
        "md5:0123456789abcdef0123456789abcdef,abcdefabcdefabcdefabcdefabcdefab"
    )
    assert "0123456789abcdef0123456789abcdef" in params
    assert "abcdefabcdefabcdefabcdefabcdefab" in params


def test_source_substring():
    sql, params = _sql("source:example.com")
    assert "LIKE" in sql.upper()
    assert "%example.com%" in params


def test_status_valid_and_invalid():
    _, params = _sql("status:active")
    assert "active" in params
    # an explicit status:deleted lifts the implicit hidden filter (parity
    # with deleted:) so the query is not cancelled by the outer exclude
    assert SearchQuery.parse("status:deleted").include_deleted is True
    assert SearchQuery.parse("status:active").include_deleted is False
    assert SearchQuery.parse("status:pending").include_deleted is False
    with pytest.raises(SearchError):
        SearchQuery.parse("status:banana")


def test_unknown_colon_tokens_treated_as_literal_tags():
    """Moebooru parity (Tag.parse_query): unknown prefixes with ':' fall
    through as literal tags so tags like `re:zero`, `rem_(re:zero)`, `:p`,
    and `fire_emblem:_three_houses` are searchable."""
    assert SearchQuery.parse("re:zero_kara_hajimeru_isekai_seikatsu").required == [
        "re:zero_kara_hajimeru_isekai_seikatsu"
    ]
    assert SearchQuery.parse(":p :d :3").required == [":p", ":d", ":3"]
    assert SearchQuery.parse("width").required == ["width"]
    assert SearchQuery.parse("bogus:1").required == ["bogus:1"]


def test_deleted_metatag():
    sq = SearchQuery.parse("deleted:true")
    assert sq.include_deleted is True
    _, params = _sql("deleted:true")
    assert "deleted" in params
    sq = SearchQuery.parse("deleted:all")
    assert sq.include_deleted is True
    assert sq.filters == []  # `all` lifts the hidden filter without status=
    with pytest.raises(SearchError):
        SearchQuery.parse("deleted:maybe")


def test_ext_metatag():
    sql, params = _sql("ext:jpg,png")
    assert "IN" in sql.upper()
    assert "jpg" in params and "png" in params
    with pytest.raises(SearchError):
        SearchQuery.parse("ext:")


def test_date_metatag():
    utc = datetime.timezone.utc
    sql, params = _sql("date:2026-01-01..2026-12-31")
    # Sargable timestamp bounds (no ::date cast so created_at btree index is used)
    assert "::DATE" not in sql.upper()
    assert ">=" in sql and "<" in sql
    assert datetime.datetime(2026, 1, 1, tzinfo=utc) in params
    assert datetime.datetime(2027, 1, 1, tzinfo=utc) in params
    _, params = _sql("date:2026-01-01")
    assert datetime.datetime(2026, 1, 1, tzinfo=utc) in params
    assert datetime.datetime(2026, 1, 2, tzinfo=utc) in params
    _, params = _sql("date:>=2026-01-01")
    assert datetime.datetime(2026, 1, 1, tzinfo=utc) in params
    with pytest.raises(SearchError):
        SearchQuery.parse("date:2026-13-99")
    with pytest.raises(SearchError):
        SearchQuery.parse("date:banana")


def test_ratio_rational():
    sq = SearchQuery.parse("ratio:16:9")
    assert sq.uses_ratio is True
    sql, params = _sql("ratio:16:9")
    # spec §2.4: 16:9 → round(16/9, 3) = 1.778
    assert 1.778 in params
    assert "ROUND" in sql.upper()
    # spec §2.4: denominator is GREATEST(1, height) — zero-height safe
    assert "GREATEST" in sql.upper()


@pytest.mark.django_db
def test_ratio_zero_height_is_protected(db):
    """A corrupt height=0 row must not blow up ratio: / order:portrait."""
    from booru_core.models import Post

    Post.objects.create(width=10, height=0, file_size=1, md5="z1" + "0" * 30,
                        file_ext="jpg", cached_tags="", tag_array=[])
    # 10 / GREATEST(1, 0) = 10.0 ≠ 1.778 → no match, no database error
    assert SearchQuery.parse("ratio:1.778").apply(Post.objects.all()).count() == 0
    assert SearchQuery.parse("order:portrait").apply(Post.objects.all()).count() == 1


def test_ratio_range():
    sq = SearchQuery.parse("ratio:1..2")
    assert sq.uses_ratio is True
    sql, params = _sql("ratio:1..2")
    assert "BETWEEN" in sql.upper()
    assert 1.0 in params and 2.0 in params


def test_shown_metatag():
    # spec §2.4 + cheat sheet: shown: filters on is_shown_in_index, not
    # status. true → shown only, only/false → hidden only, all → no filter.
    assert SearchQuery.parse("shown:true").filters == [
        Q(is_shown_in_index=True)
    ]
    assert SearchQuery.parse("shown:only").filters == [
        Q(is_shown_in_index=False)
    ]
    assert SearchQuery.parse("shown:false").filters == [
        Q(is_shown_in_index=False)
    ]
    assert SearchQuery.parse("shown:all").filters == []
    sq = SearchQuery.parse("shown:all")
    assert sq.shown_specified
    with pytest.raises(SearchError):
        SearchQuery.parse("shown:maybe")


# ---------------------------------------------------------------------------
# vote / fav metatags (spec §2.4)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def _vote_fixture():
    from django.contrib.auth.models import User

    from booru_core.models import PostVote

    bob = User.objects.create_user(username="bob", password="x")
    alice = User.objects.create_user(username="alice", password="x")
    p_bob3 = Post.objects.create(
        width=1, height=1, file_size=1, md5="a" * 31 + "1", file_ext="jpg",
        tag_array=["1girl"],
    )
    p_bob1 = Post.objects.create(
        width=1, height=1, file_size=1, md5="a" * 31 + "2", file_ext="jpg",
        tag_array=["solo"],
    )
    p_alice3 = Post.objects.create(
        width=1, height=1, file_size=1, md5="a" * 31 + "3", file_ext="jpg",
        tag_array=["group"],
    )
    p_novote = Post.objects.create(
        width=1, height=1, file_size=1, md5="a" * 31 + "4", file_ext="jpg",
        tag_array=["landscape"],
    )
    PostVote.objects.create(post=p_bob3, user=bob, score=3)
    PostVote.objects.create(post=p_bob1, user=bob, score=1)
    PostVote.objects.create(post=p_alice3, user=alice, score=3)
    return bob, alice, p_bob3, p_bob1, p_alice3, p_novote


@pytest.mark.django_db
def test_vote_exact_score():
    bob, alice, p_bob3, p_bob1, p_alice3, p_novote = _vote_fixture()
    qs = SearchQuery.parse("vote:3:bob").apply(Post.objects.all())
    assert {p.id for p in qs} == {p_bob3.id}


@pytest.mark.django_db
def test_vote_range_and_operators():
    bob, alice, p_bob3, p_bob1, p_alice3, p_novote = _vote_fixture()
    qs = SearchQuery.parse("vote:>=2:bob").apply(Post.objects.all())
    assert {p.id for p in qs} == {p_bob3.id}
    qs = SearchQuery.parse("vote:1..3:bob").apply(Post.objects.all())
    assert {p.id for p in qs} == {p_bob3.id, p_bob1.id}
    qs = SearchQuery.parse("vote:1,2:bob").apply(Post.objects.all())
    assert {p.id for p in qs} == {p_bob1.id}


@pytest.mark.django_db
def test_vote_case_insensitive_user():
    _, _, p_bob3, p_bob1, p_alice3, p_novote = _vote_fixture()
    qs = SearchQuery.parse("vote:3:BoB").apply(Post.objects.all())
    assert {p.id for p in qs} == {p_bob3.id}


@pytest.mark.django_db
def test_vote_unknown_or_missing_user_matches_nothing():
    bob, alice, p_bob3, p_bob1, p_alice3, p_novote = _vote_fixture()
    # Moebooru: unresolved user → v.user_id = NULL → no rows (not an error)
    assert SearchQuery.parse("vote:3:ghost").apply(Post.objects.all()).count() == 0
    assert SearchQuery.parse("vote:3").apply(Post.objects.all()).count() == 0


@pytest.mark.django_db
def test_vote_negated():
    bob, alice, p_bob3, p_bob1, p_alice3, p_novote = _vote_fixture()
    # posts bob has NOT voted on
    qs = SearchQuery.parse("-vote:bob").apply(Post.objects.all())
    assert {p.id for p in qs} == {p_alice3.id, p_novote.id}
    with pytest.raises(SearchError, match="no user named"):
        SearchQuery.parse("-vote:ghost")


@pytest.mark.django_db
def test_fav_metatag():
    # youjo unifies favourites into score-3 votes (PostVote docstring)
    bob, alice, p_bob3, p_bob1, p_alice3, p_novote = _vote_fixture()
    qs = SearchQuery.parse("fav:bob").apply(Post.objects.all())
    assert {p.id for p in qs} == {p_bob3.id}
    qs = SearchQuery.parse("fav:alice").apply(Post.objects.all())
    assert {p.id for p in qs} == {p_alice3.id}
    assert SearchQuery.parse("fav:ghost").apply(Post.objects.all()).count() == 0


@pytest.mark.django_db
def test_order_vote():
    from django.contrib.auth.models import User

    from booru_core.models import PostVote

    bob = User.objects.create_user(username="bob", password="x")
    p_old = Post.objects.create(
        width=1, height=1, file_size=1, md5="b" * 31 + "1", file_ext="jpg",
        tag_array=["1girl"],
    )
    p_new = Post.objects.create(
        width=1, height=1, file_size=1, md5="b" * 31 + "2", file_ext="jpg",
        tag_array=["solo"],
    )
    v1 = PostVote.objects.create(post=p_old, user=bob, score=1)
    PostVote.objects.create(post=p_new, user=bob, score=3)
    # make the older vote older so updated_at differs
    PostVote.objects.filter(pk=v1.pk).update(updated_at="2020-01-01T00:00:00Z")

    sq = SearchQuery.parse("vote:1..3:bob order:vote")
    assert sq.ordering == ["-votes__updated_at", "-id"]
    ids = [p.id for p in sq.apply(Post.objects.all())]
    assert ids == [p_new.id, p_old.id]

    # without a vote: search the clause is absent → default ordering
    sq = SearchQuery.parse("order:vote")
    assert sq.ordering == ["-id"]
    # and fav ordering likewise needs a fav: search
    assert SearchQuery.parse("order:fav").ordering == ["-id"]
    sq = SearchQuery.parse("fav:bob order:fav")
    assert sq.ordering == ["-votes__id", "-id"]


def test_holds_pending_metatags():
    assert SearchQuery.parse("holds:only").filters == [Q(is_held=True)]
    assert SearchQuery.parse("holds:false").filters == [Q(is_held=False)]
    assert SearchQuery.parse("pending:only").filters == [Q(status="pending")]
    assert SearchQuery.parse("pending:false").filters == [~Q(status="pending")]
    assert SearchQuery.parse("holds:all").filters == []
    with pytest.raises(SearchError):
        SearchQuery.parse("holds:maybe")


def test_unlocked_metatag():
    assert SearchQuery.parse("unlocked:rating").filters == [
        Q(is_rating_locked=False)
    ]
    with pytest.raises(SearchError):
        SearchQuery.parse("unlocked:note")


def test_limit_metatag():
    assert SearchQuery.parse("limit:500").limit_value == 500
    assert SearchQuery.parse("limit:99999").limit_value == 1000  # capped
    assert SearchQuery.parse("limit:0").limit_value == 1  # clamped ≥ 1
    with pytest.raises(SearchError):
        SearchQuery.parse("limit:xyz")


# ---------------------------------------------------------------------------
# tag-query limits (spec §2.5)
# ---------------------------------------------------------------------------
def test_required_tag_limit():
    SearchQuery.parse("a b c d f g")  # 6 is fine
    with pytest.raises(SearchError):
        SearchQuery.parse("a b c d f g h")  # 7 exceeds the limit


def test_excluded_tag_limit():
    SearchQuery.parse("-a -b -c -d -e -f")  # 6 is fine
    with pytest.raises(SearchError):
        SearchQuery.parse("-a -b -c -d -e -f -g")


# ---------------------------------------------------------------------------
# wildcards (spec §2.5)
# ---------------------------------------------------------------------------
def test_wildcard_suffix_parse():
    sq = SearchQuery.parse("*miku")
    assert sq.wildcard_include == ["*miku"]
    assert sq.required == []


def test_wildcard_prefix_parse():
    # user-typed `_` before the wildcard is literal and preserved
    sq = SearchQuery.parse("hatsune_*")
    assert sq.wildcard_include == ["hatsune_*"]


def test_wildcard_middle_parse():
    sq = SearchQuery.parse("Fate/Stay*Night")
    assert sq.wildcard_include == ["fate/stay*night"]


def test_wildcard_exclude_parse():
    sq = SearchQuery.parse("-hatsune_*")
    assert sq.wildcard_exclude == ["hatsune_*"]
    assert sq.excluded == []


def test_wildcard_optional_parse():
    """~*tag routes to the optional bucket (pooled into the union group)."""
    sq = SearchQuery.parse("~*rin")
    assert sq.wildcard_optional == ["*rin"]
    assert sq.wildcard_include == []
    assert sq.optional == []


def test_multiple_wildcards_pool_into_one_union_group():
    """spec §2.5: all positive wildcards append to q[:include] — one group."""
    sq = SearchQuery.parse("*hair *dress")
    assert sq.wildcard_include == ["*hair", "*dress"]


def test_wildcard_not_treated_as_literal_tag():
    sq = SearchQuery.parse("*miku solo")
    assert "*miku" not in sq.required and "miku*" not in sq.required
    assert sq.required == ["solo"]


def test_wildcard_boundary_underscores_are_literal():
    sq = SearchQuery.parse("*_hair")
    assert sq.wildcard_include == ["*_hair"]
    sq = SearchQuery.parse("hatsune_*")
    assert sq.wildcard_include == ["hatsune_*"]
    sq = SearchQuery.parse("*_a_*")
    assert sq.wildcard_include == ["*_a_*"]


def test_wildcard_preserves_moebooru_punctuation():
    from booru_core.search import _normalize_pattern

    assert _normalize_pattern("fate/*") == "fate/*"
    assert _normalize_pattern("Fate/Stay*Night") == "fate/stay*night"
    assert _normalize_pattern("*_(fate)") == "*_(fate)"
    assert _normalize_pattern("*") == "*"


@pytest.mark.django_db
def test_wildcards_are_union_not_conjunction(db):
    """`*hair *dress` = any post with ANY hair- or dress-tag (OR, not AND)."""
    from booru_core.models import Post, Tag

    for n in ("blue_hair", "white_dress", "pink_dress"):
        Tag.objects.update_or_create(name=n)
    Post.objects.create(width=10, height=10, file_size=1, md5="d1" + "0" * 30,
                        file_ext="jpg", cached_tags="blue_hair",
                        tag_array=["blue_hair"])
    Post.objects.create(width=10, height=10, file_size=1, md5="d2" + "0" * 30,
                        file_ext="jpg", cached_tags="white_dress",
                        tag_array=["white_dress"])
    Post.objects.create(width=10, height=10, file_size=1, md5="d3" + "0" * 30,
                        file_ext="jpg",
                        cached_tags="blue_hair white_dress",
                        tag_array=["blue_hair", "white_dress"])

    # union group: hair posts (1,3) + dress posts (2,3) = all three
    assert SearchQuery.parse("*hair *dress").apply(Post.objects.all()).count() == 3
    # each pattern alone (OR semantics, not AND)
    assert SearchQuery.parse("*hair").apply(Post.objects.all()).count() == 2
    assert SearchQuery.parse("*dress").apply(Post.objects.all()).count() == 2
    # required tag + unresolvable wildcard: the sentinel is the sole union
    # member the post must also hit → zero results
    assert SearchQuery.parse("blue_hair *zzz_never").apply(Post.objects.all()).count() == 0


@pytest.mark.django_db
def test_optional_wildcard_is_or_not_required(db):
    """`~*miku ~*rin` = any of (miku-tags ∪ rin-tags), not all of them."""
    from booru_core.models import Post, Tag

    Tag.objects.update_or_create(name="hatsune_miku")
    Tag.objects.update_or_create(name="megurine_luka_rin")
    Tag.objects.update_or_create(name="blush")
    Post.objects.create(width=10, height=10, file_size=1, md5="e1" + "0" * 30,
                        file_ext="jpg", cached_tags="hatsune_miku",
                        tag_array=["hatsune_miku"])
    Post.objects.create(width=10, height=10, file_size=1, md5="e2" + "0" * 30,
                        file_ext="jpg", cached_tags="megurine_luka_rin",
                        tag_array=["megurine_luka_rin"])
    Post.objects.create(width=10, height=10, file_size=1, md5="e3" + "0" * 30,
                        file_ext="jpg", cached_tags="blush",
                        tag_array=["blush"])

    # OR across patterns: miku post + rin post, not the blush post
    assert SearchQuery.parse("~*miku ~*rin").apply(Post.objects.all()).count() == 2
    # combined with a plain optional tag: blush post now matches too
    assert SearchQuery.parse("~blush ~*miku ~*rin").apply(Post.objects.all()).count() == 3
    # spec §2.5: a positive wildcard resolving to nothing appends the
    # ~no_matches~ sentinel → zero results (even as ~*optional)
    assert SearchQuery.parse("~*zzz_never").apply(Post.objects.all()).count() == 0
    assert SearchQuery.parse("*zzz_never").apply(Post.objects.all()).count() == 0
    # ...while a resolvable pattern in the same group still matches
    assert SearchQuery.parse("~*zzz_never ~*miku").apply(Post.objects.all()).count() == 1
    # a plain optional survives an unresolvable wildcard in the same group:
    # the sentinel is only a non-matching OR member, not a query killer
    assert SearchQuery.parse("~blush ~*zzz_never").apply(Post.objects.all()).count() == 1


@pytest.mark.django_db
def test_wildcard_suffix_underscore_is_strict(db):
    """`*_hair` matches tags ending in literal `_hair` — not `armchair`."""
    from booru_core.models import Post, Tag

    for n in ("blue_hair", "armchair", "chair"):
        Tag.objects.update_or_create(name=n)
    Post.objects.create(width=10, height=10, file_size=1, md5="f1" + "0" * 30,
                        file_ext="jpg", cached_tags="blue_hair",
                        tag_array=["blue_hair"])
    Post.objects.create(width=10, height=10, file_size=1, md5="f2" + "0" * 30,
                        file_ext="jpg", cached_tags="armchair",
                        tag_array=["armchair"])
    Post.objects.create(width=10, height=10, file_size=1, md5="f3" + "0" * 30,
                        file_ext="jpg", cached_tags="chair",
                        tag_array=["chair"])

    assert SearchQuery.parse("*_hair").apply(Post.objects.all()).count() == 1
    # contrast: `*hair` (no underscore) matches armchair too
    assert SearchQuery.parse("*hair").apply(Post.objects.all()).count() == 3


@pytest.mark.django_db
def test_wildcard_matches_moebooru_punctuated_tags(db):
    """`fate/*` and `*_(fate)` match stored Moebooru-syntax tags verbatim."""
    from booru_core.models import Post, Tag

    for n in ("fate/grand_order", "artoria_pendragon_(fate)"):
        Tag.objects.update_or_create(name=n)
    Post.objects.create(width=10, height=10, file_size=1, md5="g1" + "0" * 30,
                        file_ext="jpg",
                        cached_tags="artoria_pendragon_(fate) fate/grand_order",
                        tag_array=["artoria_pendragon_(fate)", "fate/grand_order"])

    assert SearchQuery.parse("fate/*").apply(Post.objects.all()).count() == 1
    assert SearchQuery.parse("*_(fate)").apply(Post.objects.all()).count() == 1


@pytest.mark.django_db
def test_wildcard_resolves_via_tag_table(db):
    from booru_core.models import Post, Tag

    for n in ("hatsune_miku", "hatsune_rin", "rin", "solo"):
        Tag.objects.update_or_create(name=n)
    Post.objects.create(width=10, height=10, file_size=1, md5="w1" + "0" * 30,
                        file_ext="jpg", cached_tags="hatsune_miku solo",
                        tag_array=["hatsune_miku", "solo"])
    Post.objects.create(width=10, height=10, file_size=1, md5="w2" + "0" * 30,
                        file_ext="jpg", cached_tags="hatsune_rin rin",
                        tag_array=["hatsune_rin", "rin"])
    Post.objects.create(width=10, height=10, file_size=1, md5="w3" + "0" * 30,
                        file_ext="jpg", cached_tags="solo blush",
                        tag_array=["solo", "blush"])

    # prefix wildcard: hatsune_* → hatsune_miku, hatsune_rin → posts 1+2
    assert SearchQuery.parse("hatsune_*").apply(Post.objects.all()).count() == 2
    # suffix wildcard: *rin → hatsune_rin, rin → post 2
    assert SearchQuery.parse("*rin").apply(Post.objects.all()).count() == 1
    # suffix wildcard: *solo → solo → posts 1+3
    assert SearchQuery.parse("*solo").apply(Post.objects.all()).count() == 2
    # exclusion wildcard: -hatsune_* → only post 3
    assert SearchQuery.parse("-hatsune_*").apply(Post.objects.all()).count() == 1
    # positive wildcard with zero resolved tags matches nothing (sentinel)
    assert SearchQuery.parse("zzz_never_*").apply(Post.objects.all()).count() == 0


# ---------------------------------------------------------------------------
# search aliases
# ---------------------------------------------------------------------------
def test_user_alias_maps_to_creator():
    sq = SearchQuery.parse("user:alice")
    assert sq.filters == [Q(creator__username__iexact="alice")]


def test_creator_alias():
    sq = SearchQuery.parse("creator:bob")
    assert sq.filters == [Q(creator__username__iexact="bob")]


def test_parent_id_filter_includes_parent_itself():
    """spec §2.4: parent:<id> compiles to (parent_id = id OR id = id)."""
    sql, params = _sql("parent:123")
    assert '"post"."parent_id" =' in sql
    assert '"post"."id" =' in sql
    assert "OR" in sql.upper()
    assert params.count(123) == 2


@pytest.mark.django_db
def test_parent_semantics_against_data(db):
    from booru_core.models import Post

    parent = Post.objects.create(width=10, height=10, file_size=1,
                                 md5="p1" + "0" * 30, file_ext="jpg",
                                 cached_tags="", tag_array=[])
    child = Post.objects.create(width=10, height=10, file_size=1,
                                md5="p2" + "0" * 30, file_ext="jpg",
                                cached_tags="", tag_array=[], parent=parent)
    other = Post.objects.create(width=10, height=10, file_size=1,
                                md5="p3" + "0" * 30, file_ext="jpg",
                                cached_tags="", tag_array=[])

    ids = set(
        SearchQuery.parse(f"parent:{parent.id}")
        .apply(Post.objects.all()).values_list("id", flat=True)
    )
    # the parent post itself is part of the result set
    assert ids == {parent.id, child.id}

    none_ids = set(
        SearchQuery.parse("parent:none")
        .apply(Post.objects.all()).values_list("id", flat=True)
    )
    # the parent and the unrelated post both have no parent; the child does not
    assert none_ids == {parent.id, other.id}


def test_parent_none_filter():
    sql, _ = _sql("parent:none")
    assert "IS NULL" in sql.upper()
    assert "parent_id" in sql


@pytest.mark.parametrize("raw", ["parent:abc", "parent:", "user:"])
def test_alias_invalid_values_raise(raw):
    with pytest.raises(SearchError):
        SearchQuery.parse(raw)


@pytest.mark.django_db
@pytest.mark.parametrize("raw", [
    "tag'; DROP TABLE post;--",
    "1girl OR 1=1",
    'tag"; SELECT * FROM auth_user;--',
    "tag) OR (1=1",
    "~'; DELETE FROM post WHERE '1'='1",
])
def test_injection_never_reaches_sql_template(db, raw):
    """Malicious tag text can only ever appear as a bound parameter —
    or is rejected outright at parse time (even safer: no SQL exists)."""
    try:
        sq = SearchQuery.parse(raw)
    except SearchError:
        return
    try:
        sql, params = _compiled(sq.apply(Post.objects.all()))
    except EmptyResultSet:
        return  # empty result set: nothing can be returned, no SQL to inspect
    lowered = sql.lower()
    assert "drop" not in lowered
    assert "delete" not in lowered
    assert "auth_user" not in lowered
    assert all(isinstance(p, (str, int)) for p in params)


@pytest.mark.parametrize("raw", [
    "width:1; DROP TABLE post",
    "order:score; DROP TABLE post",
    "md5:abcdef; DROP TABLE post",
])
def test_injection_in_parameter_values_rejected(raw):
    with pytest.raises(SearchError):
        SearchQuery.parse(raw)


def test_injection_tag_matches_nothing_and_does_not_error(db):
    from booru_core.models import Post

    sq = SearchQuery.parse("tag'; DROP TABLE post;--")
    qs = sq.apply(Post.objects.all())
    assert qs.count() == 0  # inert literal tag, no SQL error
    # the table is still alive
    assert Post.objects.count() == 0


# ---------------------------------------------------------------------------
# page parameter
# ---------------------------------------------------------------------------
def test_page_param_offset():
    assert parse_page_param("3") == (None, 3)
    assert parse_page_param(None) == (None, 1)
    assert parse_page_param("0") == (None, 1)


def test_page_param_keyset():
    assert parse_page_param("b12345") == (12345, 1)
    assert parse_page_param("B12345") == (12345, 1)


@pytest.mark.parametrize("raw", ["b", "babc", "1.5", "-2", "x", "b12x"])
def test_page_param_invalid(raw):
    with pytest.raises(SearchError):
        parse_page_param(raw)


# ---------------------------------------------------------------------------
# spec §2.4 — sub:<username>[:<name>] tag subscriptions (compiled at
# search time against the GIN-indexed tag_array; no result caching)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_subscription_search_resolves_and_filters(db):
    from django.contrib.auth.models import User

    from booru_core.models import TagSubscription

    user = User.objects.create_user(username="alice", password="x")
    TagSubscription.objects.create(
        user=user, name="miku_safe", tag_query="hatsune_miku rating:s"
    )

    Post.objects.create(
        width=100, height=100, file_size=100, md5="a" * 32, file_ext="jpg",
        rating="s", tag_array=["hatsune_miku", "solo"]
    )
    Post.objects.create(
        width=100, height=100, file_size=100, md5="b" * 32, file_ext="jpg",
        rating="e", tag_array=["hatsune_miku", "solo"]
    )

    qs = SearchQuery.parse("sub:alice:miku_safe").apply(Post.objects.all())
    assert qs.count() == 1
    assert qs.first().rating == "s"


@pytest.mark.django_db
def test_subscription_nonexistent_returns_empty(db):
    qs = SearchQuery.parse("sub:nobody:nothing").apply(Post.objects.all())
    assert qs.count() == 0


@pytest.mark.django_db
def test_subscription_recursion_guard(db):
    from django.contrib.auth.models import User

    from booru_core.models import TagSubscription

    user = User.objects.create_user(username="bob", password="x")
    TagSubscription.objects.create(
        user=user, name="loop", tag_query="sub:bob:loop"
    )
    with pytest.raises(SearchError, match="recursion limit"):
        SearchQuery.parse("sub:bob:loop")


@pytest.mark.django_db
def test_subscription_user_form_is_or_of_visible_subs(db):
    """``sub:<username>`` matches posts satisfying ANY of the user's
    profile-visible subscriptions (OR semantics)."""
    from django.contrib.auth.models import User

    from booru_core.models import TagSubscription

    user = User.objects.create_user(username="carol", password="x")
    TagSubscription.objects.create(user=user, name="miku", tag_query="hatsune_miku")
    TagSubscription.objects.create(user=user, name="gumi", tag_query="meiko")
    hidden = TagSubscription.objects.create(
        user=user, name="secret", tag_query="secret_tag",
        is_visible_on_profile=False,
    )

    p_miku = Post.objects.create(
        width=1, height=1, file_size=1, md5="c" * 32, file_ext="jpg",
        tag_array=["hatsune_miku"],
    )
    p_gumi = Post.objects.create(
        width=1, height=1, file_size=1, md5="d" * 32, file_ext="jpg",
        tag_array=["meiko"],
    )
    p_hidden = Post.objects.create(
        width=1, height=1, file_size=1, md5="e" * 32, file_ext="jpg",
        tag_array=["secret_tag"],
    )
    p_other = Post.objects.create(
        width=1, height=1, file_size=1, md5="f" * 32, file_ext="jpg",
        tag_array=["landscape"],
    )

    qs = SearchQuery.parse("sub:carol").apply(Post.objects.all())
    got = {p.id for p in qs}
    assert got == {p_miku.id, p_gumi.id}

    # hidden subs are skipped by the bare-user form...
    assert p_hidden.id not in got
    # ...but still reachable by explicit name.
    qs2 = SearchQuery.parse("sub:carol:secret").apply(Post.objects.all())
    assert {p.id for p in qs2} == {p_hidden.id}
    assert p_other.id not in {p.id for p in qs2}


@pytest.mark.django_db
def test_subscription_single_merges_with_outer_query(db):
    """A single subscription is merged into the outer query (AND)."""
    from django.contrib.auth.models import User

    from booru_core.models import TagSubscription

    user = User.objects.create_user(username="dave", password="x")
    TagSubscription.objects.create(
        user=user, name="miku", tag_query="hatsune_miku -solo"
    )

    p_both = Post.objects.create(
        width=1, height=1, file_size=1, md5="0" * 31 + "1", file_ext="jpg",
        tag_array=["hatsune_miku", "solo"],
    )
    p_ok = Post.objects.create(
        width=1, height=1, file_size=1, md5="0" * 31 + "2", file_ext="jpg",
        tag_array=["hatsune_miku", "group"],
    )
    p_no_sub_tag = Post.objects.create(
        width=1, height=1, file_size=1, md5="0" * 31 + "3", file_ext="jpg",
        tag_array=["group", "landscape"],
    )

    # outer tag + sub tag both required; sub exclusion applies
    qs = SearchQuery.parse("group sub:dave:miku").apply(Post.objects.all())
    assert {p.id for p in qs} == {p_ok.id}
    # without the outer tag: miku posts without solo
    qs2 = SearchQuery.parse("sub:dave:miku").apply(Post.objects.all())
    assert {p.id for p in qs2} == {p_ok.id}
    assert p_both.id not in {p.id for p in qs2}  # -solo from the sub
    assert p_no_sub_tag.id not in {p.id for p in qs2}


@pytest.mark.django_db
def test_subscription_case_insensitive_lookup(db):
    from django.contrib.auth.models import User

    from booru_core.models import TagSubscription

    user = User.objects.create_user(username="Erin", password="x")
    TagSubscription.objects.create(
        user=user, name="MySub", tag_query="hatsune_miku"
    )
    Post.objects.create(
        width=1, height=1, file_size=1, md5="1" * 32, file_ext="jpg",
        tag_array=["hatsune_miku"],
    )
    # username and sub name are matched case-insensitively
    qs = SearchQuery.parse("sub:erin:mysub").apply(Post.objects.all())
    assert qs.count() == 1


@pytest.mark.django_db
def test_subscription_multi_form_resolves_aliases(db):
    """``sub:<username>`` (multi-subscription): aliased tags inside the
    subscriptions are resolved (Moebooru ``TagAlias.to_aliased``). Before
    the fix the per-sub Q()s were built from the RAW tags — alias
    resolution only happened on the single-sub path (where the tokens are
    merged into the outer query), so an aliased tag worked for
    ``sub:alice:one`` but not for ``sub:alice``."""
    from django.contrib.auth.models import User

    from booru_core.models import TagAlias, TagSubscription

    user = User.objects.create_user(username="frank", password="x")
    TagAlias.objects.create(
        name="miku_alias", dest="hatsune_miku", is_pending=False
    )
    TagSubscription.objects.create(
        user=user, name="by_alias", tag_query="MIKU_ALIAS")  # case-normalized to miku_alias
    TagSubscription.objects.create(
        user=user, name="plain", tag_query="meiko")

    p_aliased = Post.objects.create(
        width=1, height=1, file_size=1, md5="2" * 32, file_ext="jpg",
        tag_array=["hatsune_miku"],
    )
    p_plain = Post.objects.create(
        width=1, height=1, file_size=1, md5="3" * 32, file_ext="jpg",
        tag_array=["meiko"],
    )

    # both subscriptions match — the aliased one through the alias
    qs = SearchQuery.parse("sub:frank").apply(Post.objects.all())
    assert {p.id for p in qs} == {p_aliased.id, p_plain.id}

    # ...and the single-sub form still resolves as before
    qs2 = SearchQuery.parse("sub:frank:by_alias").apply(Post.objects.all())
    assert {p.id for p in qs2} == {p_aliased.id}


@pytest.mark.django_db
def test_subscription_multi_pool_or_deduplicates(db):
    """``sub:<username>`` with subscriptions that join pools: a post
    matching two subscriptions (one per pool membership) is returned
    ONCE. The OR'd per-sub Q()s join pool_posts — without DISTINCT the
    post appeared once per matching pool row."""
    from django.contrib.auth.models import User

    from booru_core.models import Pool, PoolPost, TagSubscription

    user = User.objects.create_user(username="gina", password="x")
    pool_a = Pool.objects.create(name="one", creator=user)
    pool_b = Pool.objects.create(name="two", creator=user)
    TagSubscription.objects.create(
        user=user, name="one", tag_query=f"pool:{pool_a.id}")
    TagSubscription.objects.create(
        user=user, name="two", tag_query=f"pool:{pool_b.id}")

    post = Post.objects.create(
        width=1, height=1, file_size=1, md5="4" * 32, file_ext="jpg",
        tag_array=["group"],
    )
    PoolPost.objects.create(pool=pool_a, post=post, active=True)
    PoolPost.objects.create(pool=pool_b, post=post, active=True)
    p_other = Post.objects.create(
        width=1, height=1, file_size=1, md5="5" * 32, file_ext="jpg",
        tag_array=["group"],
    )
    PoolPost.objects.create(pool=pool_a, post=p_other, active=True)

    qs = SearchQuery.parse("sub:gina").apply(Post.objects.all())
    rows = list(qs)
    # no duplicate rows for the post in BOTH pools
    assert len(rows) == len({p.id for p in rows})
    assert sorted(p.id for p in rows) == sorted([post.id, p_other.id])
    assert qs.count() == 2


def test_subscription_empty_value_raises():
    with pytest.raises(SearchError, match="sub: requires"):
        SearchQuery.parse("sub:")
