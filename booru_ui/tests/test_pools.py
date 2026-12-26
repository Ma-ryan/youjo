"""
Pool contract tests (Moebooru PoolController + Pool::PostMethods, modernised:
post_count maintained live, next/prev chain maintained on every add/remove).

Covers:
* services — name normalisation, permissions, find_by_name, next_sequence,
  add/remove (423 + re-activate + counter + chain), transfer-to-parent,
  sample selection, copy, metatag split/apply
* search compiler — pool:<int>/* /<pattern>, -pool:, default + overridden
  ordering (incl. portrait_pool)
* views — index (search/order/limit/posts:/pagination), show, create,
  update, destroy, add_post (423), remove_post (JSON), order, import, copy
* post#update pool metatags (spec §3.2)
* API v2 pools/pool_posts population (spec §1.2.5)
"""
from __future__ import annotations

import json
import re

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_CONTRIBUTOR,
    LEVEL_MOD,
    LEVEL_MEMBER,
    Pool,
    PoolPost,
    Post,
    UserProfile,
)
from booru_core.search import SearchError, SearchQuery
from booru_core.services import (
    PoolAccessDeniedError,
    PoolPostAlreadyExistsError,
    add_pool_post,
    apply_pool_metatags,
    can_user_update_pool,
    copy_pool,
    find_pool_by_name,
    get_pool_sample,
    get_pool_samples,
    normalize_pool_name,
    pool_next_sequence,
    remove_pool_post,
    split_pool_metatags,
    transfer_pool_post_to_parent,
    update_pool_links,
)

User = get_user_model()


@pytest.fixture
def client():
    return Client()


def _make_user(username: str, level: int | None = None,
               client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    if level is not None:
        profile = UserProfile.objects.get(user=user)
        profile.level = level
        profile.save()
        # create_user's profile signal already cached the level-20 profile
        # on this instance (reverse OneToOne cache) — re-cache the updated one.
        user.profile = profile
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


def _count(pool) -> int:
    pool.refresh_from_db()
    return pool.post_count


def _make_pool(name: str, creator, **kw):
    defaults = dict(description="d", is_public=True, is_active=True)
    defaults.update(kw)
    return Pool.objects.create(name=name, creator=creator, **defaults)


# ---------------------------------------------------------------------------
# Services
# ---------------------------------------------------------------------------


def test_normalize_pool_name():
    assert normalize_pool_name("My Pool") == "My_Pool"
    assert normalize_pool_name("a  b") == "a__b"
    assert normalize_pool_name("") == ""


def test_pretty_name(db):
    user = _make_user("c", LEVEL_MEMBER)
    assert _make_pool("my_pool", user).pretty_name == "my pool"


def test_can_user_update_pool(db):
    creator = _make_user("creator", LEVEL_MEMBER)
    other = _make_user("other", LEVEL_MEMBER)
    mod = _make_user("mod", LEVEL_MOD)
    pub = _make_pool("pub", creator)
    priv = _make_pool("priv", creator, is_public=False)
    assert can_user_update_pool(pub, other) is True
    assert can_user_update_pool(pub, None) is False
    assert can_user_update_pool(priv, creator) is True
    assert can_user_update_pool(priv, other) is False
    assert can_user_update_pool(priv, mod) is True


def test_find_pool_by_name(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    p = _make_pool("Summer", creator)
    assert find_pool_by_name("summer") == p
    assert find_pool_by_name("SUMMER") == p
    assert find_pool_by_name(str(p.id)) == p
    assert find_pool_by_name("999999") is None
    assert find_pool_by_name("nope") is None


def test_pool_next_sequence(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    pool = _make_pool("seq", creator)
    a, b = post_factory(), post_factory()
    assert pool_next_sequence(pool.id) == 1
    add_pool_post(pool, a.id, sequence="3")
    add_pool_post(pool, b.id, sequence="12abc")  # to_i → 12
    assert pool_next_sequence(pool.id) == 13


def test_add_pool_post_creates_and_counts(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    pool = _make_pool("p", creator)
    post = post_factory()
    add_pool_post(pool, post.id)
    pp = PoolPost.objects.get(pool=pool, post=post)
    assert pp.active is True
    assert pp.sequence == "1"
    assert _count(pool) == 1


def test_add_pool_post_reactivates_inactive(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    pool = _make_pool("p", creator)
    post = post_factory()
    add_pool_post(pool, post.id, sequence="5")
    remove_pool_post(pool, post.id)
    assert _count(pool) == 0
    add_pool_post(pool, post.id, sequence="9")
    pp = PoolPost.objects.get(pool=pool, post=post)
    assert pp.active is True and pp.sequence == "9"
    assert _count(pool) == 1


def test_add_pool_post_already_exists_raises(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    pool = _make_pool("p", creator)
    post = post_factory()
    add_pool_post(pool, post.id)
    with pytest.raises(PoolPostAlreadyExistsError):
        add_pool_post(pool, post.id)
    # ignore_already_exists re-sequences instead
    add_pool_post(pool, post.id, sequence="7", ignore_already_exists=True)
    assert PoolPost.objects.get(pool=pool, post=post).sequence == "7"
    assert _count(pool) == 1


def test_add_pool_post_denies_private_to_stranger(post_factory):
    creator = _make_user("creator", LEVEL_MEMBER)
    stranger = _make_user("stranger", LEVEL_MEMBER)
    pool = _make_pool("priv", creator, is_public=False)
    post = post_factory()
    with pytest.raises(PoolAccessDeniedError):
        add_pool_post(pool, post.id, user=stranger)
    assert PoolPost.objects.count() == 0


def test_add_remove_maintain_next_prev_chain(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    pool = _make_pool("p", creator)
    posts = [post_factory() for _ in range(4)]
    for i, p in enumerate(posts):
        add_pool_post(pool, p.id, sequence=str(i + 1), skip_update_pool_links=True)
    update_pool_links(pool.id)
    pps = {
        p.id: PoolPost.objects.get(pool=pool, post=p)
        for p in posts
    }
    assert pps[posts[0].id].prev_post_id is None
    assert pps[posts[0].id].next_post_id == posts[1].id
    assert pps[posts[2].id].next_post_id == posts[3].id
    assert pps[posts[3].id].next_post_id is None
    assert pps[posts[3].id].prev_post_id == posts[2].id
    # remove the middle one → chain re-links around it
    remove_pool_post(pool, posts[1].id)
    pps[posts[0].id] = PoolPost.objects.get(pool=pool, post=posts[0])
    assert pps[posts[0].id].next_post_id == posts[2].id
    assert _count(pool) == 3


def test_transfer_pool_post_to_parent(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    pool = _make_pool("p", creator)
    child, parent = post_factory(), post_factory()
    add_pool_post(pool, child.id, sequence="4")
    transfer_pool_post_to_parent(pool, child.id, parent.id)
    assert not PoolPost.objects.get(pool=pool, post=child).active
    pp = PoolPost.objects.get(pool=pool, post=parent)
    assert pp.active and pp.sequence == "4"
    # no-op when the parent is already a member
    add_pool_post(pool, child.id, sequence="8")
    transfer_pool_post_to_parent(pool, child.id, parent.id)
    assert PoolPost.objects.get(pool=pool, post=child).active


def test_get_pool_sample_prefers_index_shown(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    pool = _make_pool("p", creator)
    hidden = post_factory(is_shown_in_index=False)
    shown = post_factory(is_shown_in_index=True)
    add_pool_post(pool, hidden.id, sequence="1")
    add_pool_post(pool, shown.id, sequence="2")
    assert get_pool_sample(pool.id).id == shown.id


def test_get_pool_samples_bulk(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    pools = [_make_pool(f"p{i}", creator) for i in range(3)]
    posts = [post_factory() for _ in range(3)]
    for pool, post in zip(pools, posts):
        add_pool_post(pool, post.id)
    samples = get_pool_samples([p.id for p in pools])
    assert {pid: s.id for pid, s in samples.items()} == {
        pool.id: post.id for pool, post in zip(pools, posts)
    }


def test_copy_pool(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    old = _make_pool("orig", creator, description="keep me")
    a, b = post_factory(), post_factory()
    add_pool_post(old, a.id, sequence="1")
    add_pool_post(old, b.id, sequence="2")
    new = copy_pool(old, creator)
    assert new.name == "orig_(copy)"
    assert new.description == "keep me"
    assert new.creator_id == creator.id
    assert PoolPost.objects.filter(pool=new, post=a, active=True).exists()
    assert PoolPost.objects.filter(pool=new, post=b, active=True).exists()
    assert PoolPost.objects.get(pool=new, post=a).sequence == "1"
    assert new.post_count == 2


# ---------------------------------------------------------------------------
# Metatag services (spec §3.2)
# ---------------------------------------------------------------------------


def test_split_pool_metatags():
    clean, metas = split_pool_metatags("a pool:1 -pool:2 pool:x:3 b")
    assert clean == "a b"
    assert metas == ["pool:1", "-pool:2", "pool:x:3"]
    assert split_pool_metatags("just tags") == ("just tags", [])


def test_apply_pool_metatags_creates_private_pool(post_factory):
    user = _make_user("u", LEVEL_MEMBER)
    post = post_factory()
    applied = apply_pool_metatags(post, user, ["pool:summer_vibes"])
    assert applied == ["pool:summer_vibes"]
    pool = Pool.objects.get(name="summer_vibes")
    assert pool.is_public is False
    assert pool.creator_id == user.id
    assert PoolPost.objects.filter(pool=pool, post=post, active=True).exists()


def test_apply_pool_metatags_resequences(post_factory):
    user = _make_user("u", LEVEL_MEMBER)
    pool = _make_pool("p", user)
    post = post_factory()
    add_pool_post(pool, post.id, sequence="1")
    apply_pool_metatags(post, user, [f"pool:{pool.id}:5"])
    assert PoolPost.objects.get(pool=pool, post=post).sequence == "5"


def test_apply_pool_metatags_remove_and_parent(post_factory):
    user = _make_user("u", LEVEL_MEMBER)
    pool = _make_pool("p", user)
    child, parent = post_factory(), post_factory()
    child.parent_id = parent.id
    child.save(update_fields=["parent_id"])
    add_pool_post(pool, child.id, sequence="3")
    apply_pool_metatags(child, user, [f"-pool:{pool.id}:parent"])
    assert not PoolPost.objects.get(pool=pool, post=child).active
    assert PoolPost.objects.get(pool=pool, post=parent).active
    apply_pool_metatags(parent, user, [f"-pool:{pool.id}"])
    assert not PoolPost.objects.get(pool=pool, post=parent).active


def test_apply_pool_metatags_denied_for_private_stranger(post_factory):
    creator = _make_user("creator", LEVEL_MEMBER)
    stranger = _make_user("stranger", LEVEL_MEMBER)
    pool = _make_pool("priv", creator, is_public=False)
    post = post_factory()
    assert apply_pool_metatags(post, stranger, [f"pool:{pool.id}"]) == []
    assert not PoolPost.objects.filter(pool=pool, post=post, active=True).exists()


def test_apply_pool_metatags_missing_numeric_skipped(post_factory):
    user = _make_user("u", LEVEL_MEMBER)
    post = post_factory()
    assert apply_pool_metatags(post, user, ["pool:999999"]) == []
    assert PoolPost.objects.count() == 0


# ---------------------------------------------------------------------------
# Search compiler
# ---------------------------------------------------------------------------


def _pool_with_posts(post_factory, creator, name, posts, sequences=None):
    pool = _make_pool(name, creator)
    for i, p in enumerate(posts):
        seq = sequences[i] if sequences else str(i + 1)
        add_pool_post(pool, p.id, sequence=seq, skip_update_pool_links=True)
    update_pool_links(pool.id)
    return pool


def test_search_pool_int(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    a, b, c = post_factory(), post_factory(), post_factory()
    pool = _pool_with_posts(post_factory, creator, "one", [a, b])
    sq = SearchQuery.parse(f"pool:{pool.id}")
    ids = set(
        sq.apply(Post.objects.filter(id__in=[a.id, b.id, c.id]))
        .values_list("id", flat=True)
    )
    assert ids == {a.id, b.id}


def test_search_pool_star(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    a, b, c = post_factory(), post_factory(), post_factory()
    _pool_with_posts(post_factory, creator, "one", [a])
    sq = SearchQuery.parse("pool:*")
    ids = set(sq.apply(Post.objects.filter(id__in=[a.id, b.id, c.id]))
              .values_list("id", flat=True))
    assert ids == {a.id}


def test_search_pool_pattern(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    a, b = post_factory(), post_factory()
    _pool_with_posts(post_factory, creator, "summer_snow", [a])
    _pool_with_posts(post_factory, creator, "winter_snow", [b])
    sq = SearchQuery.parse("pool:snow")
    ids = set(sq.apply(Post.objects.filter(id__in=[a.id, b.id]))
              .values_list("id", flat=True))
    assert ids == {a.id, b.id}


def test_search_pool_exclusion(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    a, b = post_factory(), post_factory()
    p1 = _pool_with_posts(post_factory, creator, "keep", [a])
    p2 = _pool_with_posts(post_factory, creator, "drop", [b])
    sq = SearchQuery.parse(f"pool:* -pool:{p2.id}")
    ids = set(sq.apply(Post.objects.filter(id__in=[a.id, b.id]))
              .values_list("id", flat=True))
    assert ids == {a.id}


def test_search_pool_default_ordering(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    a, b = post_factory(), post_factory()
    pool = _pool_with_posts(post_factory, creator, "one", [a, b],
                            sequences=["10", "2"])
    sq = SearchQuery.parse(f"pool:{pool.id}")
    ids = list(sq.apply(Post.objects.filter(id__in=[a.id, b.id]))
               .values_list("id", flat=True))
    # natural sequence: "2" (post b) before "10" (post a)
    assert ids == [b.id, a.id]


def test_search_pool_order_overridden(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    a, b = post_factory(), post_factory()
    pool = _pool_with_posts(post_factory, creator, "one", [a, b])
    sq = SearchQuery.parse(f"pool:{pool.id} order:id")
    ids = list(sq.apply(Post.objects.filter(id__in=[a.id, b.id]))
               .values_list("id", flat=True))
    assert ids == sorted([a.id, b.id])


def test_search_portrait_pool(post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    a, b = post_factory(width=100, height=200), post_factory(width=200, height=100)
    pool = _pool_with_posts(post_factory, creator, "one", [a, b])
    sq = SearchQuery.parse(f"pool:{pool.id} order:portrait_pool")
    ids = list(sq.apply(Post.objects.filter(id__in=[a.id, b.id]))
               .values_list("id", flat=True))
    # portrait (ratio ASC): the tall post (a, ratio 0.5) first
    assert ids[0] == a.id


def test_search_pool_unknown_ok_and_broad(post_factory):
    sq = SearchQuery.parse("pool:5")
    assert sq.is_broad is False
    with pytest.raises(SearchError):
        SearchQuery.parse("pool:")


# ---------------------------------------------------------------------------
# Views — index / show
# ---------------------------------------------------------------------------


def test_pool_index_lists_pools(client, post_factory):
    creator = _make_user("c", LEVEL_MEMBER, client)
    a = post_factory()
    pool = _make_pool("alpha", creator)
    add_pool_post(pool, a.id)
    resp = client.get("/pool/")
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "alpha" in html
    assert "/pool/%d/" % pool.id in html


def test_pool_index_search(client, post_factory):
    creator = _make_user("c", LEVEL_MEMBER, client)
    _make_pool("snowy_landscape", creator, description="winter snow")
    _make_pool("desert", creator, description="sand")
    resp = client.get("/pool/", {"query": "snow"})
    html = resp.content.decode()
    assert "snowy landscape" in html  # pretty_name renders spaces
    assert ">desert<" not in html


def test_pool_index_layout_matches_moebooru(client, post_factory):
    """Moebooru pool/index.html.erb: no input placeholder, plain-text
    creator/post-count cells, boxed paginator (no 'page X / Y' counter)."""
    creator = _make_user("pooler", LEVEL_MEMBER, client)
    a = post_factory()
    pool = _make_pool("gamma", creator)
    add_pool_post(pool, a.id)
    html = client.get("/pool/").content.decode()
    assert '<input type="text" name="query" value="" size="40">' in html
    # plain-text columns: the creator username and post count are not links
    # (the nav has its own /user/ links, so check the exact cells)
    assert f"<td>{creator.username}</td>" in html
    assert f'<a href="/user/{creator.username}/">{creator.username}</a>' not in html
    assert f'href="/?tags=pool:{pool.id}"' not in html
    assert f">gamma</a>" in html  # the pool name is still linked
    assert "/ 1" not in html  # no 'page 1 / 1' counter


@pytest.mark.django_db
def test_pool_index_yande_paginator_and_zebra(client):
    """yande.re pool index: zebra starts at even (Moebooru
    cycle('even','odd')) and multi-page lists get yande.re's will_paginate
    markup (.pagination wrapper, em.current, previous_page/next_page)."""
    creator = _make_user("zpooler", LEVEL_MEMBER)
    for i in range(21):  # 2 pages of 20
        _make_pool(f"zp{i:02d}", creator)
    html = client.get("/pool/").content.decode()
    # scope to the pool table (the layout's floating-notice container
    # is a <table> too, with its own tbody)
    tbody = html.split('id="pool-index-table"')[1].split("<tbody>")[1].split("</tbody>")[0]
    assert '<tr class="even"' in tbody
    assert tbody.index('<tr class="even"') < tbody.index('<tr class="odd"')
    # yande.re paginator markup
    assert 'class="pagination"' in html
    assert '<em class="current" aria-label="Page 1" aria-current="page">1</em>' in html
    assert 'href="/pool/?page=2"' in html
    assert '<span class="previous_page disabled"' in html
    assert 'class="next_page"' in html
    assert "Next &#8594;" in html


def test_pool_index_order_and_limit(client, db):
    creator = _make_user("c", LEVEL_MEMBER)
    _make_pool("bbb", creator)
    _make_pool("aaa", creator)
    # name order (searching forces name default; use order:name explicitly)
    resp = client.get("/pool/", {"order": "name"})
    html = resp.content.decode()
    assert html.index("aaa") < html.index("bbb")


def test_pool_index_posts_range(client, post_factory):
    creator = _make_user("c", LEVEL_MEMBER)
    a, b = post_factory(), post_factory()
    p1 = _make_pool("one", creator)
    p2 = _make_pool("two", creator)
    add_pool_post(p1, a.id)
    add_pool_post(p2, b.id)
    add_pool_post(p2, post_factory().id)
    resp = client.get("/pool/", {"query": "posts:2-"})
    html = resp.content.decode()
    assert "two" in html
    assert ">one<" not in html


def test_pool_index_samples_json_is_script_safe(client, post_factory):
    """The hover-thumb payload is embedded in a <script> element, so it
    must use the script-context JSON escaping (no raw <, >, & and no
    U+2028/2029), not a plain json.dumps."""
    creator = _make_user("c", LEVEL_MEMBER)
    pool = _make_pool("samples", creator)
    add_pool_post(pool, post_factory().id)
    html = client.get("/pool/").content.decode()
    m = re.search(r"var POOL_SAMPLES = (.+);", html)
    assert m, "POOL_SAMPLES script payload missing"
    raw = m.group(1)
    assert "<" not in raw and ">" not in raw and "&" not in raw
    assert "\u2028" not in raw and "\u2029" not in raw
    data = json.loads(raw)
    assert data  # non-empty, and the escapes round-trip as valid JSON


def test_pool_show_grid_and_links(client, post_factory):
    creator = _make_user("c", LEVEL_MEMBER, client)
    a, b = post_factory(), post_factory()
    pool = _make_pool("showme", creator, description="desc")
    add_pool_post(pool, a.id)
    add_pool_post(pool, b.id)
    resp = client.get(f"/pool/{pool.id}/")
    html = resp.content.decode()
    assert "/post/%d/" % a.id in html
    assert "/post/%d/" % b.id in html
    assert "desc" in html
    assert f"/?tags=pool:{pool.id}" in html
    assert f"/pool/{pool.id}/edit/" in html
    assert f"/pool/{pool.id}/order/" in html


def test_pool_show_404(client, db):
    resp = client.get("/pool/999999/")
    assert resp.status_code == 404


def test_pool_show_hides_deleted_posts(client, post_factory):
    creator = _make_user("c", LEVEL_MEMBER, client)
    a = post_factory(status=Post.STATUS_DELETED)
    pool = _make_pool("d", creator)
    add_pool_post(pool, a.id)
    resp = client.get(f"/pool/{pool.id}/")
    assert f"/post/{a.id}/" not in resp.content.decode()


# ---------------------------------------------------------------------------
# Views — create / update / destroy
# ---------------------------------------------------------------------------


def test_pool_create_requires_login(client, db):
    resp = client.get("/pool/new/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


def test_pool_create(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    resp = client.post("/pool/new/", {
        "pool[name]": "My New Pool",
        "pool[description]": "hi",
        "pool[is_public]": "on",
    })
    assert resp.status_code == 302
    pool = Pool.objects.get(name="My_New_Pool")
    assert pool.creator_id == user.id
    assert pool.is_public is True
    assert "/pool/%d/" % pool.id in resp["Location"]


def test_pool_create_blank_and_duplicate(client, db):
    user = _make_user("u", LEVEL_MEMBER, client)
    _make_pool("taken", user)
    resp = client.post("/pool/new/", {"pool[name]": "   "})
    assert "Name can&#x27;t be blank." in resp.content.decode()
    resp = client.post("/pool/new/", {"pool[name]": "taken"})
    assert "Name has already been taken." in resp.content.decode()


def test_pool_update(client, db):
    creator = _make_user("creator", LEVEL_MEMBER, client)
    pool = _make_pool("old_name", creator, is_public=False)
    resp = client.post(f"/pool/{pool.id}/edit/", {
        "pool[name]": "New Name",
        "pool[description]": "d2",
        "pool[is_public]": "on",
        "pool[is_active]": "on",
    })
    assert resp.status_code == 302
    pool.refresh_from_db()
    assert pool.name == "New_Name" and pool.is_public is True


def test_pool_update_denied_for_private_stranger(client, db):
    creator = _make_user("creator", LEVEL_MEMBER)
    stranger = _make_user("stranger", LEVEL_MEMBER, client)
    pool = _make_pool("priv", creator, is_public=False)
    resp = client.post(f"/pool/{pool.id}/edit/", {"pool[name]": "x"})
    assert resp.status_code == 403


def test_pool_destroy(client, post_factory):
    creator = _make_user("creator", LEVEL_MEMBER, client)
    a = post_factory()
    pool = _make_pool("doomed", creator)
    add_pool_post(pool, a.id)
    assert client.get(f"/pool/{pool.id}/delete/").status_code == 200
    resp = client.post(f"/pool/{pool.id}/delete/")
    assert resp.status_code == 302
    assert not Pool.objects.filter(id=pool.id).exists()
    assert not PoolPost.objects.filter(pool_id=pool.id).exists()


def test_pool_destroy_denied(client, db):
    creator = _make_user("creator", LEVEL_MEMBER)
    stranger = _make_user("stranger", LEVEL_MEMBER, client)
    pool = _make_pool("priv", creator, is_public=False)
    assert client.post(f"/pool/{pool.id}/delete/").status_code == 403


# ---------------------------------------------------------------------------
# Views — add_post / remove_post / order / import / copy
# ---------------------------------------------------------------------------


def test_pool_add_post(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    pool = _make_pool("target", user)
    post = post_factory()
    resp = client.get(f"/pool/add_post/{post.id}/")
    assert resp.status_code == 200
    resp = client.post(f"/pool/add_post/{post.id}/", {
        "pool_id": str(pool.id),
        "pool[sequence]": "3",
    })
    assert resp.status_code == 302
    assert PoolPost.objects.get(pool=pool, post=post).sequence == "3"


def test_pool_add_post_already_exists_423(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    pool = _make_pool("target", user)
    post = post_factory()
    add_pool_post(pool, post.id)
    resp = client.post(f"/pool/add_post/{post.id}/", {"pool_id": str(pool.id)})
    assert resp.status_code == 423
    assert "Post already exists" in resp.content.decode()


def test_pool_add_post_private_denied(client, post_factory):
    creator = _make_user("creator", LEVEL_MEMBER)
    stranger = _make_user("stranger", LEVEL_MEMBER, client)
    pool = _make_pool("priv", creator, is_public=False)
    post = post_factory()
    assert client.post(f"/pool/add_post/{post.id}/",
                       {"pool_id": str(pool.id)}).status_code == 403


def test_pool_remove_post_json(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    pool = _make_pool("t", user)
    post = post_factory()
    add_pool_post(pool, post.id)
    resp = client.post(f"/pool/{pool.id}/remove_post/{post.id}/")
    assert resp.status_code == 200
    assert resp["X-Post-Id"] == str(post.id)
    assert json.loads(resp.content)["reason"] == "Post removed"
    assert not PoolPost.objects.get(pool=pool, post=post).active
    assert _count(pool) == 0


def test_pool_order(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    pool = _make_pool("t", user)
    a, b = post_factory(), post_factory()
    add_pool_post(pool, a.id, sequence="1")
    add_pool_post(pool, b.id, sequence="2")
    pp_a = PoolPost.objects.get(pool=pool, post=a)
    pp_b = PoolPost.objects.get(pool=pool, post=b)
    resp = client.post(f"/pool/{pool.id}/order/", {
        "pool_post_sequence[%d]" % pp_a.id: "5",
        "pool_post_sequence[%d]" % pp_b.id: "1",
    })
    assert resp.status_code == 302
    assert PoolPost.objects.get(id=pp_a.id).sequence == "5"
    assert PoolPost.objects.get(id=pp_b.id).sequence == "1"
    # chain rebuilt: b (seq 1) → a (seq 5)
    assert PoolPost.objects.get(id=pp_b.id).next_post_id == a.id
    assert PoolPost.objects.get(id=pp_a.id).prev_post_id == b.id


def test_pool_import(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    pool = _make_pool("t", user)
    p0, p1, p2 = (post_factory(cached_tags="imp%d" % i) for i in range(3))
    resp = client.get(f"/pool/{pool.id}/import/", {"query": ""})
    assert resp.status_code == 200
    # submitted values are sort keys (Moebooru); sequences are assigned in
    # ascending order of value via next_sequence → 1, 2, 3
    data = {
        "id": str(pool.id),
        "posts[%d]" % p0.id: "2",
        "posts[%d]" % p1.id: "0",
        "posts[%d]" % p2.id: "1",
    }
    resp = client.post(f"/pool/{pool.id}/import/", data)
    assert resp.status_code == 302
    assert PoolPost.objects.get(pool=pool, post=p1).sequence == "1"
    assert PoolPost.objects.get(pool=pool, post=p2).sequence == "2"
    assert PoolPost.objects.get(pool=pool, post=p0).sequence == "3"
    assert _count(pool) == 3


def test_pool_copy_requires_contributor(client, post_factory):
    creator = _make_user("creator", LEVEL_MEMBER)
    pool = _make_pool("orig", creator)
    resp = client.post(f"/pool/{pool.id}/copy/", {"name": "cp"})
    assert resp.status_code == 302  # anonymous → login redirect
    member = _make_user("member", LEVEL_MEMBER, client)
    resp = client.post(f"/pool/{pool.id}/copy/", {"name": "cp"})
    assert resp.status_code == 403
    contrib = _make_user("contrib", LEVEL_CONTRIBUTOR, client)
    resp = client.post(f"/pool/{pool.id}/copy/", {"name": "cp"})
    assert resp.status_code == 302
    assert Pool.objects.filter(name="cp", creator=contrib).exists()


# ---------------------------------------------------------------------------
# post#update pool metatags (spec §3.2)
# ---------------------------------------------------------------------------


def test_post_update_pool_metatag_adds_and_no_literal_tag(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    post = post_factory(cached_tags="a b")
    resp = client.post(f"/post/{post.id}/update/", {
        "post[tags]": "a b pool:my_pool",
        "post[is_shown_in_index]": "on",
    })
    assert resp.status_code == 302
    post.refresh_from_db()
    assert "pool_my_pool" not in post.tag_list
    pool = Pool.objects.get(name="my_pool")
    assert pool.is_public is False
    assert PoolPost.objects.filter(pool=pool, post=post, active=True).exists()


def test_post_update_pool_metatag_remove(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    pool = _make_pool("p", user)
    post = post_factory(cached_tags="a")
    add_pool_post(pool, post.id)
    client.post(f"/post/{post.id}/update/", {
        "post[tags]": f"a -pool:{pool.id}",
        "post[is_shown_in_index]": "on",
    })
    assert not PoolPost.objects.get(pool=pool, post=post).active


def test_post_update_pool_metatag_resequence(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    pool = _make_pool("p", user)
    post = post_factory(cached_tags="a")
    add_pool_post(pool, post.id, sequence="1")
    client.post(f"/post/{post.id}/update/", {
        "post[tags]": f"a pool:{pool.id}:9",
        "post[is_shown_in_index]": "on",
    })
    assert PoolPost.objects.get(pool=pool, post=post).sequence == "9"


# ---------------------------------------------------------------------------
# API v2 pools / pool_posts (spec §1.2.5)
# ---------------------------------------------------------------------------


def test_api_v2_includes_pools(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    pool = _make_pool("api_pool", user)
    post = post_factory()
    add_pool_post(pool, post.id, sequence="2")
    resp = client.get("/post/index.json", {
        "api_version": 2, "tags": f"id:{post.id}", "limit": 5,
    })
    data = json.loads(resp.content)
    assert len(data["pools"]) == 1
    assert data["pools"][0]["name"] == "api_pool"
    assert data["pools"][0]["post_count"] == 1
    assert data["pool_posts"][0]["pool_id"] == pool.id
    assert data["pool_posts"][0]["post_id"] == post.id
    assert data["pool_posts"][0]["sequence"] == "2"


def test_api_v2_include_pools_0_omits(client, post_factory):
    user = _make_user("u", LEVEL_MEMBER, client)
    pool = _make_pool("api_pool", user)
    post = post_factory()
    add_pool_post(pool, post.id)
    resp = client.get("/post/index.json", {
        "api_version": 2, "tags": f"id:{post.id}", "include_pools": "0",
    })
    data = json.loads(resp.content)
    assert "pools" not in data and "pool_posts" not in data


def test_pool_chain_rewrites_are_single_round_trips(post_factory):
    """update_pool_links and pool_next_sequence must each be ONE SQL
    round-trip no matter how large the pool is — the old versions loaded
    every active member into Python (O(pool) scan / full model fetch)."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    creator = _make_user("c", LEVEL_MEMBER)
    pool = _make_pool("perf", creator)
    posts = [post_factory() for _ in range(30)]
    for i, p in enumerate(posts):
        add_pool_post(pool, p.id, sequence=str(i + 1), skip_update_pool_links=True)

    with CaptureQueriesContext(connection) as ctx:
        update_pool_links(pool.id)
    assert len(ctx.captured_queries) == 1, [q["sql"] for q in ctx.captured_queries]
    # and the chain is actually right
    pps = {p.id: PoolPost.objects.get(pool=pool, post=p) for p in posts}
    assert pps[posts[0].id].prev_post_id is None
    assert pps[posts[-1].id].next_post_id is None
    for prev, nxt in zip(posts, posts[1:]):
        assert pps[prev.id].next_post_id == nxt.id
        assert pps[nxt.id].prev_post_id == prev.id

    with CaptureQueriesContext(connection) as ctx:
        assert pool_next_sequence(pool.id) == 31
    assert len(ctx.captured_queries) == 1, [q["sql"] for q in ctx.captured_queries]
