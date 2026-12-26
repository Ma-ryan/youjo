"""Pool history + post-page pool banner tests.

Covers the three fixes for:
* pool activity not appearing in /history/ (PoolHistory rows + merged
  history page with type:pools / pool:<id> search),
* ``Pool:<id>`` metatags not adding posts (case-insensitive metatags),
* no pool indication on the post page (status-notice banners +
  ?pool_id= following + change-sequence / transfer endpoints).
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_CONTRIBUTOR,
    LEVEL_MEMBER,
    Pool,
    PoolHistory,
    PoolPost,
    Post,
    UserProfile,
)
from booru_core.services import (
    add_pool_post,
    copy_pool,
    log_pool_history,
    pool_next_sequence,
    remove_pool_post,
    snapshot_pool,
    split_pool_metatags,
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
        user.profile = profile
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


def _make_pool(name: str, creator, **kw):
    defaults = dict(description="d", is_public=True, is_active=True)
    defaults.update(kw)
    return Pool.objects.create(name=name, creator=creator, **defaults)


def _rows(pool_id=None, action=None, **kw):
    qs = PoolHistory.objects.all()
    if pool_id is not None:
        qs = qs.filter(pool_id=pool_id)
    if action is not None:
        qs = qs.filter(action=action)
    return list(qs.order_by("id"))


# ---------------------------------------------------------------------------
# Service-level logging
# ---------------------------------------------------------------------------


def test_create_view_logs_pool_create(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    r = client.post("/pool/new/", {
        "pool[name]": "My Pool",
        "pool[description]": "hello",
        "pool[is_public]": "on",
    })
    assert r.status_code == 302
    pool = Pool.objects.get(name="My_Pool")
    rows = _rows(pool.id)
    assert len(rows) == 1
    row = rows[0]
    assert row.action == PoolHistory.ACTION_POOL_CREATE
    assert row.name == "My_Pool"
    assert row.name_previous is None
    assert row.is_public is True
    assert row.user_id == user.id


def test_history_pool_create_row_renders_moebooru_parts(client, post_factory):
    """Moebooru pools parts on the create row: ``name: <name-change>``,
    description text (multi-line behind a (show changes) toggle in the
    general views, expanded in the specific view); default public/active
    values are suppressed (Moebooru changes_to_default)."""
    user = _make_user("alice", LEVEL_MEMBER, client)
    r = client.post("/pool/new/", {
        "pool[name]": "New Pool",
        "pool[description]": "line one\nline two",
        "pool[is_public]": "on",
    })
    assert r.status_code == 302
    pool = Pool.objects.get(name="New_Pool")

    html = client.get("/history/?search=type:pools").content.decode()
    # scope to the first history table (the layout's floating-notice
    # container is a <table> too, so the document's first </table> is
    # not the table this slice ends at)
    start = html.index('<table width="100%"')
    table = html[start:html.index("</table>", start)]
    assert "name: <span class='name-change'>New_Pool</span>" in table
    # default public/active values are suppressed
    assert "public" not in table
    assert "+active" not in table and "-active" not in table
    # multi-line description is hidden behind a (show changes) toggle
    assert "(show changes)</a><div style='display: none;'>" in table
    # no previous description on a create row -> initial-diff (whole text new)
    assert "<div class='initial-diff text-block'>line one<br>line two</div>" in table

    # the specific view expands the description inline
    html = client.get(f"/history/?search=pool:{pool.id}").content.decode()
    start = html.index('<table width="100%"')
    table = html[start:html.index("</table>", start)]
    assert "(show changes)" not in table
    assert "<div class='initial-diff text-block'>line one<br>line two</div>" in table


def test_update_view_logs_only_changed_fields(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("orig", user, description="one")
    client.post(f"/pool/{pool.id}/edit/", {
        "pool[name]": "orig",
        "pool[description]": "two",
        "pool[is_public]": "on",
        "pool[is_active]": "on",
    })
    rows = _rows(pool.id)
    assert len(rows) == 1
    assert rows[0].action == PoolHistory.ACTION_POOL_UPDATE
    assert rows[0].description == "two"
    assert rows[0].description_previous == "one"
    # untouched fields are NULL
    assert rows[0].name is None
    assert rows[0].is_public is None

    # a no-op save writes nothing
    client.post(f"/pool/{pool.id}/edit/", {
        "pool[name]": "orig",
        "pool[description]": "two",
        "pool[is_public]": "on",
        "pool[is_active]": "on",
    })
    assert len(_rows(pool.id)) == 1


def test_destroy_view_logs_delete_and_row_survives(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("doomed", user)
    client.post(f"/pool/{pool.id}/delete/")
    assert not Pool.objects.filter(id=pool.id).exists()
    rows = _rows(pool.id)
    assert len(rows) == 1
    assert rows[0].action == PoolHistory.ACTION_POOL_DELETE
    assert rows[0].name == "doomed"
    assert rows[0].pool_id == pool.id  # denormalized — survives the delete


def test_add_remove_membership_logged(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("m", user)
    p1, p2 = post_factory(), post_factory()
    add_pool_post(pool, p1.id, user=user)
    add_pool_post(pool, p2.id, user=user)

    adds = _rows(pool.id, PoolHistory.ACTION_MEMBER_ADD)
    assert [r.post_id for r in adds] == [p1.id, p2.id]
    assert [r.sequence for r in adds] == ["1", "2"]
    assert all(r.active is True and r.active_previous is None for r in adds)

    remove_pool_post(pool, p1.id, user=user)
    rem = _rows(pool.id, PoolHistory.ACTION_MEMBER_REMOVE)
    assert len(rem) == 1
    assert rem[0].post_id == p1.id
    assert rem[0].active is False
    assert rem[0].active_previous is True

    # re-adding logs a MEMBER_ADD with active_previous False
    add_pool_post(pool, p1.id, user=user)
    readd = _rows(pool.id, PoolHistory.ACTION_MEMBER_ADD)
    assert len(readd) == 3
    assert readd[2].active_previous is False
    assert readd[2].post_id == p1.id


def test_reorder_logged_on_sequence_change(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("m", user)
    p1, p2 = post_factory(), post_factory()
    add_pool_post(pool, p1.id, user=user)
    add_pool_post(pool, p2.id, user=user)

    # pool#order form POST — only changed sequences log
    pp1 = PoolPost.objects.get(pool_id=pool.id, post_id=p1.id)
    pp2 = PoolPost.objects.get(pool_id=pool.id, post_id=p2.id)
    client.post(f"/pool/{pool.id}/order/", {
        f"pool_post_sequence[{pp1.id}]": "2",
        f"pool_post_sequence[{pp2.id}]": "1",
    })
    rows = _rows(pool.id, PoolHistory.ACTION_MEMBER_REORDER)
    assert len(rows) == 2
    by_post = {r.post_id: r for r in rows}
    assert by_post[p1.id].sequence == "2"
    assert by_post[p1.id].sequence_previous == "1"
    assert by_post[p2.id].sequence == "1"
    assert by_post[p2.id].sequence_previous == "2"

    # unchanged POST writes nothing new
    client.post(f"/pool/{pool.id}/order/", {
        f"pool_post_sequence[{pp1.id}]": "2",
        f"pool_post_sequence[{pp2.id}]": "1",
    })
    assert len(_rows(pool.id, PoolHistory.ACTION_MEMBER_REORDER)) == 2


def test_add_view_resequence_logs_reorder(client, post_factory):
    """pool:<n>:<seq> re-sequencing an existing member (metatag path) logs
    a MEMBER_REORDER row."""
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("m", user)
    p1 = post_factory()
    add_pool_post(pool, p1.id, user=user)
    r = client.post(f"/post/{p1.id}/update/", {
        "post[tags]": f"Pool:{pool.id}:5",
    })
    assert r.status_code == 302
    rows = _rows(pool.id, PoolHistory.ACTION_MEMBER_REORDER)
    assert len(rows) == 1
    assert rows[0].sequence == "5"
    assert rows[0].sequence_previous == "1"


def test_import_attributes_user(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("m", user)
    p1 = post_factory()
    # give it a tag so the import search finds it
    from booru_core.services import replace_post_tags
    replace_post_tags(p1, {"importme"}, set())
    client.post(f"/pool/{pool.id}/import/", {
        f"posts[{p1.id}]": "0",
    })
    adds = _rows(pool.id, PoolHistory.ACTION_MEMBER_ADD)
    assert len(adds) == 1
    assert adds[0].user_id == user.id


def test_copy_pool_logs_create_and_members(client, post_factory):
    user = _make_user("alice", LEVEL_CONTRIBUTOR, client)
    pool = _make_pool("src", user)
    p1, p2 = post_factory(), post_factory()
    add_pool_post(pool, p1.id, user=user)
    add_pool_post(pool, p2.id, user=user)

    r = client.post(f"/pool/{pool.id}/copy/", {"name": "cp"})
    assert r.status_code == 302
    new_pool = Pool.objects.get(name="cp")
    rows = _rows(new_pool.id)
    assert {r.action for r in rows} == {
        PoolHistory.ACTION_POOL_CREATE, PoolHistory.ACTION_MEMBER_ADD,
    }
    assert len([r for r in rows if r.action == PoolHistory.ACTION_MEMBER_ADD]) == 2
    assert all(r.user_id == user.id for r in rows)


# ---------------------------------------------------------------------------
# Metatag case-insensitivity (bug: "Pool:<id>" not adding posts)
# ---------------------------------------------------------------------------


def test_split_pool_metatags_case_insensitive():
    clean, metas = split_pool_metatags("Pool:3 -POOL:4 pool:x:2 Tag")
    assert clean == "tag"
    assert metas == ["pool:3", "-pool:4", "pool:x:2"]


def test_post_update_capital_pool_metatag_adds(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("target", user)
    p1 = post_factory()
    r = client.post(f"/post/{p1.id}/update/", {"post[tags]": "Pool:target"})
    assert r.status_code == 302
    p1.refresh_from_db()
    assert PoolPost.objects.filter(
        pool_id=pool.id, post_id=p1.id, active=True
    ).exists()
    # the metatag must not leak into the tags as a literal
    assert "pooltarget" not in p1.cached_tags.split()
    assert "pool:target" not in p1.cached_tags.split()


def test_post_update_capital_pool_id_metatag_adds(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("target", user)
    p1 = post_factory()
    r = client.post(f"/post/{p1.id}/update/", {"post[tags]": f"Pool:{pool.id}"})
    assert r.status_code == 302
    assert PoolPost.objects.filter(
        pool_id=pool.id, post_id=p1.id, active=True
    ).exists()


# ---------------------------------------------------------------------------
# Post-page pool banner (bug: no pool indication on the post page)
# ---------------------------------------------------------------------------


def test_post_detail_shows_pool_banner(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("banner_pool", user)
    p1, p2 = post_factory(), post_factory()
    add_pool_post(pool, p1.id, user=user)
    add_pool_post(pool, p2.id, user=user)

    r = client.get(f"/post/{p1.id}/")
    assert r.status_code == 200
    html = r.content.decode()
    assert 'id="pool%d"' % pool.id in html
    assert (f'This post is <span id="pool-seq-{pool.id}">#1</span> in the '
            f'<a href="/pool/{pool.id}/">banner pool</a> pool.') in html
    assert 'class="js-pool-remove"' in html
    assert 'class="js-pool-change"' in html
    # second member: prev link points at the first member
    r2 = client.get(f"/post/{p2.id}/")
    html2 = r2.content.decode()
    assert f"/post/{p1.id}/?pool_id={pool.id}" in html2
    assert (f'<span id="pool-seq-{pool.id}">#2</span> in the '
            f'<a href="/pool/{pool.id}/">banner pool</a> pool.') in html2
    # p1 has no prev link
    assert "&laquo; Previous" not in html


def test_post_detail_banner_hidden_actions_for_private_stranger(
        client, post_factory):
    creator = _make_user("creator", LEVEL_MEMBER, client)
    stranger = _make_user("bob", LEVEL_MEMBER)
    pool = _make_pool("secret", creator, is_public=False)
    p1 = post_factory()
    add_pool_post(pool, p1.id, user=creator)
    assert client.login(username="bob", password="testpass123")
    r = client.get(f"/post/{p1.id}/")
    html = r.content.decode()
    assert 'class="js-pool-remove"' not in html
    assert 'class="js-pool-change"' not in html
    # the banner itself is still shown (read-only indication)
    assert (f'in the <a href="/pool/{pool.id}/">secret</a> pool.') in html


def test_post_detail_pool_banner_anonymous(client, post_factory):
    """Anonymous visitors (user=None) must not 500 and see no actions."""
    user = _make_user("alice", LEVEL_MEMBER)
    pool = _make_pool("anon_pool", user)
    p1 = post_factory()
    add_pool_post(pool, p1.id, user=user)

    r = client.get(f"/post/{p1.id}/")
    assert r.status_code == 200
    html = r.content.decode()
    assert 'id="pool%d"' % pool.id in html
    assert "in the " in html
    assert 'class="js-pool-remove"' not in html
    assert 'class="js-pool-change"' not in html


def test_post_detail_pool_following_prev_next(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("follow", user)
    p1, p2, p3 = post_factory(), post_factory(), post_factory()
    add_pool_post(pool, p1.id, user=user)
    add_pool_post(pool, p2.id, user=user)
    add_pool_post(pool, p3.id, user=user)

    r = client.get(f"/post/{p2.id}/?pool_id={pool.id}")
    html = r.content.decode()
    # sidebar Previous/Next follow the pool chain with the param carried
    assert f"/post/{p1.id}/?pool_id={pool.id}" in html
    assert f"/post/{p3.id}/?pool_id={pool.id}" in html
    # chain end: first member has no prev link
    r1 = client.get(f"/post/{p1.id}/?pool_id={pool.id}")
    assert f"/post/{p1.id}/?pool_id={pool.id}" not in r1.content.decode()
    # unknown pool_id falls back to global ordering
    r9 = client.get(f"/post/{p2.id}/?pool_id=999999")
    assert r9.status_code == 200


def test_pool_change_sequence_endpoint(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("seq", user)
    p1 = post_factory()
    add_pool_post(pool, p1.id, user=user)

    r = client.post(
        f"/pool/{pool.id}/change_sequence/{p1.id}/",
        {"sequence": "7"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert r.status_code == 200
    assert PoolPost.objects.get(pool_id=pool.id, post_id=p1.id).sequence == "7"

    # invalid (space) → 400
    r = client.post(
        f"/pool/{pool.id}/change_sequence/{p1.id}/",
        {"sequence": "a b"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert r.status_code == 400

    # anonymous → 302/403 (login required)
    client2 = Client()
    r = client2.post(
        f"/pool/{pool.id}/change_sequence/{p1.id}/",
        {"sequence": "9"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert r.status_code in (301, 302)


def test_pool_change_sequence_denied_for_private_stranger(client, post_factory):
    creator = _make_user("creator", LEVEL_MEMBER, client)
    stranger = _make_user("bob", LEVEL_MEMBER)
    pool = _make_pool("secret", creator, is_public=False)
    p1 = post_factory()
    add_pool_post(pool, p1.id, user=creator)
    assert client.login(username="bob", password="testpass123")
    r = client.post(
        f"/pool/{pool.id}/change_sequence/{p1.id}/",
        {"sequence": "9"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert r.status_code == 403
    assert PoolPost.objects.get(pool_id=pool.id, post_id=p1.id).sequence == "1"


def test_pool_transfer_post_endpoint(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("tr", user)
    parent = post_factory()
    child = post_factory(parent=parent)
    add_pool_post(pool, child.id, user=user)

    r = client.post(
        f"/pool/{pool.id}/transfer_post/{child.id}/",
        {},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert r.status_code == 200
    assert not PoolPost.objects.filter(
        pool_id=pool.id, post_id=child.id, active=True
    ).exists()
    assert PoolPost.objects.filter(
        pool_id=pool.id, post_id=parent.id, active=True, sequence="1"
    ).exists()

    # no parent → 400
    p2 = post_factory()
    add_pool_post(pool, p2.id, user=user)
    r = client.post(
        f"/pool/{pool.id}/transfer_post/{p2.id}/",
        {},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Merged history page
# ---------------------------------------------------------------------------


def test_history_index_mixed_shows_pool_rows(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("hist_pool", user)
    p1 = post_factory()
    add_pool_post(pool, p1.id, user=user)  # member_add
    # a post save for a post row
    r = client.post(f"/post/{p1.id}/update/", {"post[tags]": "hello"})
    assert r.status_code == 302

    r = client.get("/history/")
    html = r.content.decode()
    # all-view: Type column header + plain-text type cells
    assert "<th>Type</th>" in html
    assert "<td>Pool</td>" in html and "<td>Post</td>" in html
    # Moebooru pools_posts membership markup: +post #N
    assert (f'<span class="added">+</span>'
            f'<a href="/post/{p1.id}/">post #{p1.id}</a>') in html
    assert f"/pool/{pool.id}/" in html
    assert f"/post/{p1.id}/" in html
    assert 'data-pool="' in html


def test_history_index_type_pools(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("tp", user)
    p1 = post_factory()
    add_pool_post(pool, p1.id, user=user)
    client.post(f"/post/{p1.id}/update/", {"post[tags]": "hello"})

    r = client.get("/history/?search=type:pools")
    html = r.content.decode()
    assert '<span class="added">+</span>' in html
    # no post rows on this page (post tag diffs render a tag link, and post
    # rows carry data-post)
    assert '<a href="/?tags=hello">' not in html
    assert 'data-post="' not in html


def test_history_index_pool_id_search(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool_a = _make_pool("pool_a", user)
    pool_b = _make_pool("pool_b", user)
    p1, p2 = post_factory(), post_factory()
    add_pool_post(pool_a, p1.id, user=user)
    add_pool_post(pool_b, p2.id, user=user)

    r = client.get(f"/history/?search=pool:{pool_a.id}")
    html = r.content.decode()
    assert f"/pool/{pool_a.id}/" in html
    assert f"/pool/{pool_b.id}/" not in html
    # specific-object header, id column omitted
    assert "History for pool:" in html


def test_history_index_user_filter_covers_pools(client, post_factory):
    alice = _make_user("alice", LEVEL_MEMBER)
    bob = _make_user("bob", LEVEL_MEMBER)
    pa = _make_pool("pa", alice)
    pb = _make_pool("pb", bob)
    p1, p2 = post_factory(), post_factory()
    add_pool_post(pa, p1.id, user=alice)
    add_pool_post(pb, p2.id, user=bob)

    r = client.get("/history/?search=user:alice")
    html = r.content.decode()
    assert f"/pool/{pa.id}/" in html
    assert f"/pool/{pb.id}/" not in html


def test_history_index_keyword_matches_pool_name(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER)
    pool = _make_pool("cherry_blossom", user)
    p1 = post_factory()
    add_pool_post(pool, p1.id, user=user)

    r = client.get("/history/?search=cherry")
    html = r.content.decode()
    assert f"/pool/{pool.id}/" in html
    assert '<span class="added">+</span>' in html


def test_history_index_type_posts_hides_pools(client, post_factory):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("hp", user)
    p1 = post_factory()
    add_pool_post(pool, p1.id, user=user)
    client.post(f"/post/{p1.id}/update/", {"post[tags]": "hello"})

    r = client.get("/history/?search=type:posts")
    html = r.content.decode()
    assert '<a href="/?tags=hello">' in html
    assert f"/pool/{pool.id}/" not in html
    assert 'data-pool="' not in html


def test_history_pool_delete_row_rendered_without_pool(client, post_factory):
    """youjo logs pool hard-deletes (Moebooru logs nothing for Pool#destroy);
    the audit row renders in the same -active/-public style Moebooru uses for
    deactivating a pool, and the id cell has no link (pool is gone)."""
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("gone", user)
    client.post(f"/pool/{pool.id}/delete/")

    r = client.get("/history/?search=type:pools")
    html = r.content.decode()
    assert '<span class="removed">-</span>active' in html
    assert f"/pool/{pool.id}/" not in html


def test_history_index_post_search_includes_pool_membership(client, post_factory):
    """post:<id> shows the post's own saves AND its pool membership events
    (adding/removing it to/from pools is part of the post's history)."""
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("ph", user)
    p1, other = post_factory(), post_factory()
    add_pool_post(pool, p1.id, user=user)
    add_pool_post(pool, other.id, user=user)
    client.post(f"/post/{p1.id}/update/", {"post[tags]": "hello"})
    remove_pool_post(pool, p1.id, user=user)

    r = client.get(f"/history/?search=post:{p1.id}")
    html = r.content.decode()
    # post save + membership add + membership remove
    assert '<a href="/?tags=hello">' in html
    assert (f'<span class="added">+</span>'
            f'<a href="/post/{p1.id}/">post #{p1.id}</a>') in html
    assert (f'<span class="removed">-</span>'
            f'<a href="/post/{p1.id}/">post #{p1.id}</a>') in html
    # membership rows are present (specific view omits the id column, so the
    # pool itself is only identified by the row's data-pool attribute)
    assert f'data-pool="{pool.id}"' in html
    # the other post's membership must not leak in
    assert f"/post/{other.id}/" not in html
    # specific-object header, id column omitted
    assert "History for post:" in html


def test_pool_history_post_reference_wording(client, post_factory):
    """Membership changes render Moebooru's pools_posts parts: ``+post #N`` /
    ``-post #N`` with a link to the post."""
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("wording", user)
    p1 = post_factory()
    add_pool_post(pool, p1.id, user=user)

    r = client.get(f"/history/?search=pool:{pool.id}")
    html = r.content.decode()
    assert (f'<span class="added">+</span>'
            f'<a href="/post/{p1.id}/">post #{p1.id}</a>') in html

    remove_pool_post(pool, p1.id, user=user)
    r = client.get(f"/history/?search=pool:{pool.id}")
    html = r.content.decode()
    assert (f'<span class="removed">-</span>'
            f'<a href="/post/{p1.id}/">post #{p1.id}</a>') in html


def test_pool_show_page_has_history_link(client, post_factory):
    """The pool page links to its own history (Moebooru pool#show footer)."""
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("linked", user)

    r = client.get(f"/pool/{pool.id}/")
    html = r.content.decode()
    assert f"/history/?search=pool%3A{pool.id}" in html
    assert ">History</a>" in html
