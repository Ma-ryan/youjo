"""
Post history contract tests (Moebooru HistoryController + History#undo,
modernised: one PostHistory row per save with value/previous pairs).

Covers:
* log_post_history — initial rows (create), change rows, no-op saves
* create_post_for_ingestion logs the initial row
* post#update logs an audit row; parent invariant via set_post_parent
* history#index — empty, ordering/pagination (20/page), post:/user:/change:
  filters, keyword search, type: acceptance
* history rendering — rating arrow, tag +/- diff, source, locks, shown,
  parent, initial-default suppression, show_all_tags, obsolete marking
* history#undo — login gate, restore, obsolete skip, redo, per-field
  permission denial, multiple-rows-need-privileged
* post page links to the filtered history
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    Post,
    PostHistory,
    UserProfile,
)
from booru_core.services import (
    create_post_for_ingestion,
    log_post_history,
    snapshot_post_history,
)

User = get_user_model()


@pytest.fixture
def client():
    return Client()


def _make_user(username: str, level: int = None, client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    if level is not None:
        profile = UserProfile.objects.get(user=user)
        profile.level = level
        profile.save()
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


@pytest.fixture
def members(client):
    return lambda username="member", level=None: _make_user(
        username, level, client
    )


def _json(client: Client, resp) -> dict:
    assert resp.status_code in (200, 400, 403), resp.content
    return json.loads(resp.content)


def _edit_and_log(post, user, **fields):
    """Apply field changes, save, and write the audit row (previous = the
    pre-change state). Mirrors post_update: the post is persisted before
    log_post_history reads its current values."""
    prev = snapshot_post_history(post)
    for key, value in fields.items():
        setattr(post, key, value)
    post.save()
    return log_post_history(post, user, prev)


# ---------------------------------------------------------------------------
# Logging service
# ---------------------------------------------------------------------------


def test_initial_row_logs_all_fields_with_null_previous(post_factory):
    post = post_factory(cached_tags="a b", rating="s", source="http://x")
    row = log_post_history(post, None, None)
    assert row is not None
    assert row.tags == "a b" and row.tags_previous is None
    assert row.rating == "s" and row.rating_previous is None
    assert row.source == "http://x" and row.source_previous is None
    assert row.parent_id is None and row.parent_id_previous is None
    assert row.is_shown_in_index is True
    assert row.is_shown_in_index_previous is None
    assert row.user is None


def test_log_records_only_changed_fields(post_factory):
    post = post_factory(cached_tags="a b", rating="q")
    prev = snapshot_post_history(post)
    post.rating = "s"
    post.cached_tags = "a b c"
    row = log_post_history(post, None, prev)
    assert row.rating == "s" and row.rating_previous == "q"
    assert row.tags == "a b c" and row.tags_previous == "a b"
    assert row.source is None
    assert row.parent_id is None
    assert row.is_rating_locked is None


def test_noop_save_logs_nothing(post_factory):
    post = post_factory()
    assert log_post_history(post, None, snapshot_post_history(post)) is None
    assert PostHistory.objects.count() == 0


def test_create_post_logs_initial_row(db):
    proc = SimpleNamespace(
        md5="a" * 32, ext="jpg", file_size=100, width=100, height=100,
        sample_width=None, sample_height=None, sample_file_size=0,
        preview_width=150, preview_height=150,
        actual_preview_width=150, actual_preview_height=150,
        image_hash=0,
    )
    post, created = create_post_for_ingestion(proc, tags=["x"], rating="s")
    assert created
    row = PostHistory.objects.filter(post=post).get()
    assert row.tags == "x" and row.tags_previous is None
    assert row.rating == "s" and row.rating_previous is None


# ---------------------------------------------------------------------------
# post#update integration
# ---------------------------------------------------------------------------


def test_post_update_logs_history(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a", creator=alice)
    resp = client.post(
        f"/post/{post.id}/update/",
        {"post[tags]": "a b", "post[rating]": "s"},
    )
    assert resp.status_code == 302
    row = PostHistory.objects.filter(post=post).latest("id")
    assert row.user == alice
    assert row.tags == "a b" and row.tags_previous == "a"
    assert row.rating == "s" and row.rating_previous == "q"


def test_post_update_noop_logs_nothing(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a")
    client.post(
        f"/post/{post.id}/update/",
        {"post[tags]": "a", "post[is_shown_in_index]": "on"},
    )
    assert PostHistory.objects.filter(post=post).count() == 0


def test_parent_change_logged_and_invariant(client, members, post_factory):
    _make_user("alice", client=client)
    parent = post_factory()
    child = post_factory()
    resp = client.post(
        f"/post/{child.id}/update/",
        {"post[tags]": "", "post[parent_id]": str(parent.id)},
    )
    assert resp.status_code == 302
    row = PostHistory.objects.filter(post=child).latest("id")
    assert row.parent_id == parent.id and row.parent_id_previous is None
    parent.refresh_from_db()
    assert parent.has_children


# ---------------------------------------------------------------------------
# history#index
# ---------------------------------------------------------------------------


def test_history_index_empty(client, db):
    resp = client.get("/history/")
    assert resp.status_code == 200
    html = resp.content.decode()
    # Moebooru renders the (row-less) table; there is no "No history" text
    assert '<table width="100%" class="highlightable" id="history">' in html
    assert '<tr class="even"' not in html


def test_history_index_lists_rows_newest_first(client, post_factory):
    p1 = post_factory(cached_tags="one")
    p2 = post_factory(cached_tags="two")
    r1 = log_post_history(p1, None, None)
    r2 = log_post_history(p2, None, None)
    assert r2.id > r1.id
    html = client.get("/history/").content.decode()
    # newest row rendered before the older one
    assert html.index(f'id="r{r2.id}"') < html.index(f'id="r{r1.id}"')
    assert html.count('<td style="background: rgb(') == 2


def test_history_index_post_filter(client, post_factory):
    p1 = post_factory(cached_tags="one")
    p2 = post_factory(cached_tags="two")
    log_post_history(p1, None, None)
    log_post_history(p2, None, None)
    html = client.get("/history/", {"search": f"post:{p2.id}"}).content.decode()
    assert (
        f'History for post: <a href="/post/{p2.id}/">{p2.id}</a>' in html
    )
    # only p2's row is shown
    assert html.count('<td style="background: rgb(') == 1
    # with show_post the id column is dropped, so the post link appears once
    # (in the "for post:" header) rather than per row
    assert html.count(f'href="/post/{p2.id}/"') == 1


def test_history_index_user_filter(client, members, post_factory):
    alice = _make_user("alice")
    bob = _make_user("bob")
    post = post_factory()
    r1 = log_post_history(post, alice, None)
    prev = snapshot_post_history(post)
    post.cached_tags = "x"
    r2 = log_post_history(post, bob, prev)

    html = client.get("/history/", {"search": "user:alice"}).content.decode()
    assert f'id="r{r1.id}"' in html and f'id="r{r2.id}"' not in html

    empty = client.get(
        "/history/", {"search": "user:nosuchuser"}
    ).content.decode()
    assert '<tr class="even"' not in empty


def test_history_index_change_filter(client, post_factory):
    post = post_factory(cached_tags="a")
    r1 = log_post_history(post, None, None)
    r2 = _edit_and_log(post, None, cached_tags="a b")
    html = client.get("/history/", {"search": f"change:{r2.id}"}).content.decode()
    assert f'id="r{r2.id}"' in html and f'id="r{r1.id}"' not in html


def test_history_index_keyword_search(client, post_factory):
    post = post_factory(cached_tags="sakura")
    log_post_history(post, None, None)
    assert b'sakura' in client.get("/history/", {"search": "sakura"}).content
    empty = client.get(
        "/history/", {"search": "zzznotfound"}
    ).content.decode()
    assert '<tr class="even"' not in empty


def test_history_index_type_term_accepted(client, post_factory):
    post = post_factory(cached_tags="x")
    log_post_history(post, None, None)
    resp = client.get("/history/", {"search": "type:posts"})
    assert resp.status_code == 200
    assert b'for post' not in resp.content


def test_history_index_paginates_20_per_page(client, post_factory):
    for i in range(21):
        p = post_factory(cached_tags=f"t{i}")
        log_post_history(p, None, None)
    page1 = client.get("/history/")
    assert page1.content.count(b'<td style="background: rgb(') == 20
    assert b'rel="next"' in page1.content
    assert b'<em class="current" aria-label="Page 1" aria-current="page">1</em>' in page1.content
    page2 = client.get("/history/", {"page": "2"})
    assert page2.content.count(b'<td style="background: rgb(') == 1
    assert b'rel="next"' not in page2.content
    assert b'<em class="current" aria-label="Page 2" aria-current="page">2</em>' in page2.content
    assert b'rel="prev"' in page2.content


# ---------------------------------------------------------------------------
# history rendering
# ---------------------------------------------------------------------------


def test_render_rating_arrow(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a")
    log_post_history(post, alice, None)
    prev = snapshot_post_history(post)
    post.rating = "s"
    log_post_history(post, alice, prev)
    html = client.get("/history/", {"search": f"post:{post.id}"}).content.decode()
    # Moebooru: rating:s&larr;q (no spaces), wrapped in changed-post-rating
    assert '<span class="changed-post-rating">rating:s&larr;q</span>' in html


def test_render_tag_diff(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a b")
    log_post_history(post, alice, None)
    prev = snapshot_post_history(post)
    post.cached_tags = "a b c"
    log_post_history(post, alice, prev)
    html = client.get("/history/", {"search": f"post:{post.id}"}).content.decode()
    # Moebooru tag_link: +/− mark in its own span, tag in a tag-type span
    assert '<span class="added">' in html
    assert '<a href="/?tags=c">c</a>' in html
    assert 'tag-type-' in html


def test_render_tag_removal(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a b")
    log_post_history(post, alice, None)
    prev = snapshot_post_history(post)
    post.cached_tags = "a"
    log_post_history(post, alice, prev)
    html = client.get("/history/", {"search": f"post:{post.id}"}).content.decode()
    assert '<span class="removed">' in html
    assert '<a href="/?tags=b">b</a>' in html


def test_render_source(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory()
    log_post_history(post, alice, None)
    prev = snapshot_post_history(post)
    post.source = "http://example.com"
    log_post_history(post, alice, prev)
    html = client.get("/history/", {"search": f"post:{post.id}"}).content.decode()
    # The initial row recorded source="" (the default), so the change reads
    # "from none" — exactly what yande.re renders for an empty previous.
    assert (
        "source changed from <span class='name-change'>none</span> "
        "to <span class='name-change'><a rel=\"nofollow\" "
        'href="http://example.com">http://example.com</a></span>' in html
    )


def test_render_locks_and_shown(client, members, post_factory):
    alice = _make_user("alice", level=LEVEL_PRIVILEGED, client=client)
    post = post_factory(cached_tags="a")
    log_post_history(post, alice, None)
    prev = snapshot_post_history(post)
    post.is_rating_locked = True
    post.is_shown_in_index = False
    log_post_history(post, alice, prev)
    html = client.get("/history/", {"search": f"post:{post.id}"}).content.decode()
    assert '<span class="added">+</span>rating-locked' in html
    assert '<span class="removed">-</span>shown' in html


def test_render_parent(client, members, post_factory):
    alice = _make_user("alice", client=client)
    parent = post_factory()
    child = post_factory()
    client.post(
        f"/post/{child.id}/update/",
        {"post[tags]": "", "post[parent_id]": str(parent.id)},
    )
    html = client.get(
        "/history/", {"search": f"post:{child.id}"}
    ).content.decode()
    # Moebooru: parent:<link> with no space after the colon
    assert f'parent:<a href="/post/{parent.id}/">{parent.id}</a>' in html


def test_initial_row_defaults_suppressed(client, post_factory):
    post = post_factory()  # all defaults: no tags, rating q, no source
    log_post_history(post, None, None)
    html = client.get("/history/", {"search": f"post:{post.id}"}).content.decode()
    # all-default initial row renders an empty change cell (no "created")
    assert '<td class="change"></td>' in html


def test_initial_row_shows_nondefault_values(client, post_factory):
    post = post_factory(cached_tags="a b", rating="s")
    log_post_history(post, None, None)
    html = client.get("/history/", {"search": f"post:{post.id}"}).content.decode()
    assert '<a href="/?tags=a">a</a>' in html
    assert "rating:s" in html
    assert "&larr;" not in html  # no previous for initial rows


def test_obsolete_latest_row_may_not_touch_field(client, members, post_factory):
    """A later save that doesn't touch a field must not mask the field's
    latest value for obsolete detection (row N-1 unchanged -> field's newest
    value still comes from row N-2)."""
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a")
    log_post_history(post, alice, None)
    row_rating = _edit_and_log(post, alice, rating="s")
    # a tag-only save afterwards: its rating columns are NULL
    row_tags = _edit_and_log(post, alice, cached_tags="a b")

    html = client.get("/history/", {"search": f"post:{post.id}"}).content.decode()
    # rating s is still the newest rating, so it must NOT be obsolete
    assert '<span class="changed-post-rating">rating:s&larr;q</span>' in html
    assert '<span class="obsolete"><span class="changed-post-rating">' not in html
    assert f'id="r{row_tags.id}"' in html and f'id="r{row_rating.id}"' in html


def test_show_all_tags_toggle(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a b")
    log_post_history(post, alice, None)
    prev = snapshot_post_history(post)
    post.cached_tags = "a b c"
    log_post_history(post, alice, prev)
    base = f"/history/?search=post%3A{post.id}"
    html = client.get(base).content.decode()
    assert '<span class="unchanged">' not in html
    html_all = client.get(base + "&show_all_tags=1").content.decode()
    assert '<span class="unchanged">' in html_all
    assert '<a href="/?tags=a">a</a>' in html_all
    # Moebooru toggle labels
    assert "Showing all tags" in html_all
    assert "Showing only changed tags" in html


def test_obsolete_marking(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a")
    log_post_history(post, alice, None)
    p1 = snapshot_post_history(post)
    post.cached_tags = "a x"
    log_post_history(post, alice, p1)
    p2 = snapshot_post_history(post)
    post.cached_tags = "a"  # x removed again
    row3 = log_post_history(post, alice, p2)

    # rating: change then change again
    p3 = snapshot_post_history(post)
    post.rating = "s"
    row4 = log_post_history(post, alice, p3)
    p4 = snapshot_post_history(post)
    post.rating = "e"
    row5 = log_post_history(post, alice, p4)

    html = client.get("/history/", {"search": f"post:{post.id}"}).content.decode()
    # the earlier rating change (s) is obsolete now that the rating is e
    assert ('<span class="obsolete">'
            '<span class="changed-post-rating">rating:s&larr;q</span></span>'
            in html)
    # the current rating change is not obsolete
    assert '<span class="changed-post-rating">rating:e&larr;s</span>' in html
    # the x added in row2 is obsolete (not in the latest tag set); the -x
    # removal in row3 is current (x is indeed gone from the latest tags)
    assert '<span class="obsolete">-</span>' not in html
    assert ('<span class="">-</span><span class="tag-type-general ">'
            '<a href="/?tags=x">x</a></span>') in html
    assert ('<span class="obsolete">+</span>'
            '<span class="tag-type-general obsolete">'
            '<a href="/?tags=x">x</a></span>') in html


# ---------------------------------------------------------------------------
# history#undo
# ---------------------------------------------------------------------------


def test_undo_requires_login(client, post_factory):
    post = post_factory(cached_tags="a")
    log_post_history(post, None, None)
    prev = snapshot_post_history(post)
    post.cached_tags = "a b"
    row2 = log_post_history(post, None, prev)
    resp = client.post("/history/undo/", {"id": str(row2.id)})
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


def test_undo_restores_previous_values(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a b")
    log_post_history(post, alice, None)
    prev = snapshot_post_history(post)
    post.cached_tags = "a b c"
    post.tag_array = ["a", "b", "c"]
    post.rating = "s"
    post.save()
    row = log_post_history(post, alice, prev)

    data = _json(
        client,
        client.post(
            "/history/undo/", {"id": str(row.id)}, HTTP_ACCEPT="application/json"
        ),
    )
    assert data["successful"] == 2
    assert data["failed"] == 0
    post.refresh_from_db()
    assert post.cached_tags == "a b"
    assert post.rating == "q"
    # the undo itself is logged
    undo_row = PostHistory.objects.filter(post=post).latest("id")
    assert undo_row.id != row.id
    assert undo_row.tags == "a b" and undo_row.tags_previous == "a b c"
    assert undo_row.rating == "q" and undo_row.rating_previous == "s"
    assert undo_row.user == alice


def test_undo_skips_obsolete_fields(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a")
    log_post_history(post, alice, None)
    row1 = _edit_and_log(post, alice, cached_tags="a b")
    _edit_and_log(post, alice, cached_tags="a b c")

    data = _json(
        client,
        client.post(
            "/history/undo/", {"id": str(row1.id)}, HTTP_ACCEPT="application/json"
        ),
    )
    assert data["successful"] == 0
    post.refresh_from_db()
    assert post.cached_tags == "a b c"
    assert PostHistory.objects.filter(post=post).count() == 3  # no new row


def test_redo_reapplies(client, members, post_factory):
    alice = _make_user("alice", client=client)
    post = post_factory(cached_tags="a b")
    log_post_history(post, alice, None)
    prev = snapshot_post_history(post)
    post.cached_tags = "a b c"
    post.tag_array = ["a", "b", "c"]
    post.save()
    row = log_post_history(post, alice, prev)

    client.post("/history/undo/", {"id": str(row.id)}, HTTP_ACCEPT="application/json")
    post.refresh_from_db()
    assert post.cached_tags == "a b"

    data = _json(
        client,
        client.post(
            "/history/undo/",
            {"id": str(row.id), "redo": "1"},
            HTTP_ACCEPT="application/json",
        ),
    )
    assert data["successful"] == 1
    post.refresh_from_db()
    assert post.cached_tags == "a b c"


def test_undo_denied_for_locked_rating_by_stranger(client, members, post_factory):
    bob = _make_user("bob")
    _make_user("carol", client=client)  # the requester
    post = post_factory(cached_tags="a", creator=bob, is_rating_locked=True)
    log_post_history(post, bob, None)
    prev = snapshot_post_history(post)
    post.rating = "s"
    post.save()
    row = log_post_history(post, bob, prev)

    data = _json(
        client,
        client.post(
            "/history/undo/", {"id": str(row.id)}, HTTP_ACCEPT="application/json"
        ),
    )
    assert data["failed"] == 1
    assert "permission" in data["errors"][0].lower()
    post.refresh_from_db()
    assert post.rating == "s"


def test_undo_denied_lock_field_for_member(client, members, post_factory):
    _make_user("alice", level=LEVEL_PRIVILEGED)
    _make_user("member", client=client)  # plain member requester
    post = post_factory(cached_tags="a")
    log_post_history(post, None, None)
    prev = snapshot_post_history(post)
    post.is_note_locked = True
    post.save()
    row = log_post_history(post, None, prev)

    data = _json(
        client,
        client.post(
            "/history/undo/", {"id": str(row.id)}, HTTP_ACCEPT="application/json"
        ),
    )
    assert data["failed"] == 1
    post.refresh_from_db()
    assert post.is_note_locked is True


def test_mod_can_undo_anything(client, members, post_factory):
    _make_user("bob")
    _make_user("mod", level=LEVEL_MOD, client=client)
    post = post_factory(cached_tags="a", creator=None, is_rating_locked=True)
    log_post_history(post, None, None)
    prev = snapshot_post_history(post)
    post.rating = "s"
    post.save()
    row = log_post_history(post, None, prev)

    data = _json(
        client,
        client.post(
            "/history/undo/", {"id": str(row.id)}, HTTP_ACCEPT="application/json"
        ),
    )
    assert data["successful"] == 1
    post.refresh_from_db()
    assert post.rating == "q"


def test_undo_multiple_rows_requires_privileged(client, members, post_factory):
    _make_user("alice", client=client)  # plain member
    post = post_factory(cached_tags="a")
    log_post_history(post, None, None)
    p1 = snapshot_post_history(post)
    post.cached_tags = "a b"
    row1 = log_post_history(post, None, p1)
    p2 = snapshot_post_history(post)
    post.cached_tags = "a b c"
    row2 = log_post_history(post, None, p2)

    resp = client.post(
        "/history/undo/",
        {"id": f"{row1.id},{row2.id}"},
        HTTP_ACCEPT="application/json",
    )
    assert resp.status_code == 403
    assert "privileged" in json.loads(resp.content)["reason"]

    _make_user("priv", level=LEVEL_PRIVILEGED, client=client)
    resp2 = client.post(
        "/history/undo/",
        {"id": f"{row1.id},{row2.id}"},
        HTTP_ACCEPT="application/json",
    )
    assert resp2.status_code == 200


def test_undo_parent_restores_invariant(client, members, post_factory):
    _make_user("alice", client=client)
    parent = post_factory()
    child = post_factory()
    client.post(
        f"/post/{child.id}/update/",
        {"post[tags]": "", "post[parent_id]": str(parent.id),
         "post[is_shown_in_index]": "on"},
    )
    row = PostHistory.objects.filter(post=child).latest("id")
    parent.refresh_from_db()
    assert parent.has_children

    data = _json(
        client,
        client.post(
            "/history/undo/", {"id": str(row.id)}, HTTP_ACCEPT="application/json"
        ),
    )
    # spec §3.2 step 3: the empty tag string became "tagme", so the save
    # touched both tags and parent → undo restores two fields.
    assert data["successful"] == 2
    child.refresh_from_db()
    assert child.parent_id is None
    assert child.tag_array == []
    parent.refresh_from_db()
    assert not parent.has_children


def test_undo_nonexistent_row_is_noop(client, members, post_factory):
    _make_user("alice", client=client)
    data = _json(
        client,
        client.post(
            "/history/undo/", {"id": "999999"}, HTTP_ACCEPT="application/json"
        ),
    )
    assert data["successful"] == 0
    assert data["failed"] == 0


# ---------------------------------------------------------------------------
# post page integration
# ---------------------------------------------------------------------------


def test_post_page_links_to_filtered_history(client, post_factory):
    post = post_factory()
    html = client.get(f"/post/{post.id}/").content.decode()
    assert f"/history/?search=post%3A{post.id}" in html
