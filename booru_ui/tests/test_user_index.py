"""
Tests for the /user listing page (Moebooru ``user#index`` port).

Covers anonymous access, the stats table (posts/deleted/pos/neg/notes/
level/joined), the name/level/id filters, all four orderings, pagination
(20/page) and the Pos/Neg percentage threshold (> 100 posts).
"""
from __future__ import annotations

import re
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_MEMBER,
    LEVEL_MOD,
    Note,
    NoteVersion,
    Post,
    UserProfile,
)

User = get_user_model()


@pytest.fixture
def client(db):
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER):
    user = User.objects.create_user(username=username, password="pw12345!")
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _post(user, status: str = Post.STATUS_ACTIVE, score: int = 0) -> Post:
    return Post.objects.create(
        file_size=1024,
        width=100,
        height=100,
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        status=status,
        creator=user,
        score=score,
    )


def _note(user) -> NoteVersion:
    post = _post(user)
    note = Note.objects.create(post=post, author=user, body="nb")
    return NoteVersion.objects.create(
        note=note, post=post, author=user, version=1, body="nb"
    )


# ---------------------------------------------------------------------------
# Basic rendering
# ---------------------------------------------------------------------------


def test_index_renders_anonymous(client):
    _make_user("uiAl")
    resp = client.get("/user/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "<h2>Users</h2>" in body
    assert "uiAl" in body
    assert 'href="/user/uiAl/"' in body
    # subnavbar
    assert 'href="/user/">Users' in body
    # search form controls
    assert 'name="name"' in body
    assert 'name="level"' in body
    assert 'name="order"' in body


def test_index_lists_users_with_stats(client):
    bob = _make_user("uiBob", LEVEL_MOD)
    for _ in range(3):
        _post(bob)
    _post(bob, status=Post.STATUS_DELETED)
    _note(bob)

    resp = client.get("/user/")
    body = resp.content.decode()
    assert 'href="/user/uiBob/"' in body
    # posts count links to the user: search
    assert f'href="/?tags=user:uiBob"' in body
    # notes count links to the note history
    assert f'/note/history/?user_id={bob.id}' in body
    # level name + joined timeago
    assert ">Mod</td>" in body
    assert "ago" in body
    # deleted count (3 active + 1 deleted + 1 note post = 5 total, 1 deleted)
    row = body.split('id="user-%d"' % bob.id)[1].split("</tr>")[0]
    assert "<td>1</td>" in row


def test_index_empty_db(client):
    resp = client.get("/user/")
    assert resp.status_code == 200
    assert "No users found" in resp.content.decode()


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


def test_name_filter(client):
    _make_user("zeta_one")
    _make_user("zeta_two")
    _make_user("alpha_one")

    body = client.get("/user/", {"name": "zeta"}).content.decode()
    assert "zeta_one" in body and "zeta_two" in body
    assert "alpha_one" not in body

    # case-insensitive substring (Moebooru ILIKE parity)
    body = client.get("/user/", {"name": "ALPHA"}).content.decode()
    assert "alpha_one" in body
    assert "zeta_one" not in body

    body = client.get("/user/", {"name": "no_such_user_xyz"}).content.decode()
    assert "No users found" in body


def test_level_filter(client):
    _make_user("lvlMem", LEVEL_MEMBER)
    _make_user("lvlMod", LEVEL_MOD)
    _make_user("lvlAdmin", LEVEL_ADMIN)

    body = client.get("/user/", {"level": str(LEVEL_MOD)}).content.decode()
    assert "lvlMod" in body
    assert "lvlMem" not in body
    assert "lvlAdmin" not in body

    body = client.get("/user/", {"level": "any"}).content.decode()
    assert "lvlMem" in body and "lvlMod" in body and "lvlAdmin" in body

    # garbage level → filter ignored (page still renders, all users listed)
    body = client.get("/user/", {"level": "garbage"}).content.decode()
    assert "lvlMem" in body and "lvlMod" in body


def test_id_filter(client):
    bob = _make_user("idBob")
    _make_user("idCarol")
    body = client.get("/user/", {"id": str(bob.id)}).content.decode()
    assert "idBob" in body
    assert "idCarol" not in body


# ---------------------------------------------------------------------------
# Ordering
# ---------------------------------------------------------------------------


def test_order_by_name(client):
    _make_user("ordC")
    _make_user("ordA")
    _make_user("ordB")
    body = client.get("/user/", {"order": "name"}).content.decode()
    assert body.index("ordA") < body.index("ordB") < body.index("ordC")


def test_order_by_posts(client):
    a = _make_user("ordP1")
    b = _make_user("ordP2")
    c = _make_user("ordP3")
    for _ in range(1):
        _post(a)
    for _ in range(3):
        _post(b)
    for _ in range(2):
        _post(c)
    body = client.get("/user/", {"order": "posts"}).content.decode()
    assert body.index("ordP2") < body.index("ordP3") < body.index("ordP1")


def test_order_by_notes(client):
    a = _make_user("ordN1")
    b = _make_user("ordN2")
    _note(b)
    _note(b)
    _note(a)
    body = client.get("/user/", {"order": "notes"}).content.decode()
    assert body.index("ordN2") < body.index("ordN1")


def test_order_by_date_default(client):
    first = _make_user("ordD1")
    _make_user("ordD2")
    last = _make_user("ordD3")
    body = client.get("/user/").content.decode()
    # newest id first
    assert body.index("ordD3") < body.index("ordD2") < body.index("ordD1")
    assert first.id < last.id


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------


def test_pos_neg_percentages_only_above_100_posts(client):
    big = _make_user("pctBig")
    # 101 posts total: 40 with score>1, 20 with score<-1, 41 with score 0
    for _ in range(40):
        _post(big, score=2)
    for _ in range(20):
        _post(big, score=-2)
    for _ in range(41):
        _post(big, score=0)
    small = _make_user("pctSmall")
    _post(small, score=10)

    body = client.get("/user/").content.decode()
    row_big = body.split('id="user-%d"' % big.id)[1].split("</tr>")[0]
    assert "40%" in row_big  # round(100 * 40 / 101) = 40
    assert "20%" in row_big  # round(100 * 20 / 101) = 20
    row_small = body.split('id="user-%d"' % small.id)[1].split("</tr>")[0]
    assert "%" not in row_small


def test_pending_posts_do_not_count_toward_pos(client):
    u = _make_user("pctPending")
    for _ in range(101):
        _post(u, status=Post.STATUS_PENDING, score=5)
    body = client.get("/user/").content.decode()
    row = body.split('id="user-%d"' % u.id)[1].split("</tr>")[0]
    # 101 posts (> 100) but none active with score > 1
    assert "0%" in row


def test_deleted_and_total_counts(client):
    u = _make_user("cntUser")
    for _ in range(4):
        _post(u)
    for _ in range(3):
        _post(u, status=Post.STATUS_DELETED)
    body = client.get("/user/").content.decode()
    row = body.split('id="user-%d"' % u.id)[1].split("</tr>")[0]
    # total post count 7 (in the user: link), deleted 3 (plain cell)
    assert f'href="/?tags=user:cntUser">7</a></td>' in row
    assert "<td>3</td>" in row


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------


def test_pagination_20_per_page(client):
    for i in range(21):
        _make_user(f"pg{i:02d}")

    body1 = client.get("/user/").content.decode()
    rows = len(re.findall(r'id="user-\d+"', body1))
    assert rows == 20
    assert "Next &#8594;" in body1

    body2 = client.get("/user/", {"page": 2}).content.decode()
    rows2 = len(re.findall(r'id="user-\d+"', body2))
    assert rows2 == 1
    assert 'class="next_page" ' not in body2

    # the pager preserves the active filters (needs > 20 matching rows)
    for i in range(25):
        _make_user(f"pgA{i:02d}")
    body3 = client.get(
        "/user/", {"name": "pgA", "order": "name"}
    ).content.decode()
    assert "name=pgA" in body3
    assert "order=name" in body3


def test_pagination_exact_multiple_has_no_newer_link(client):
    """Exactly 20 users (one full page) is NOT the end of the list — but
    it IS the end of the data: the full-page read (limit + 1 spare row)
    must report no spare, so no dead Newer link (page_items parity)."""
    for i in range(20):
        _make_user(f"exUser{i:02d}")
    body = client.get("/user/").content.decode()
    rows = len(re.findall(r'id="user-\d+"', body))
    assert rows == 20
    assert 'id="paginator"' not in body

    # one user past the multiple: the spare row reappears
    _make_user("exUserExtra")
    body = client.get("/user/").content.decode()
    assert "Next &#8594;" in body


# ---------------------------------------------------------------------------
# ?page= cap (views._page_param / MAX_PAGE)
# ---------------------------------------------------------------------------

def test_page_param_is_capped(client, db):
    """?page= is clamped to [1, MAX_PAGE]: the old inline parse clamped
    only the low side, so ?page=999999999 on this raw-slice (no keyset)
    view forced an OFFSET scan of 999999999*20 rows per request."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from booru_ui import views as ui_views
    from booru_ui.views import MAX_PAGE

    _make_user("someone")
    with CaptureQueriesContext(connection) as ctx:
        resp = client.get("/user/", {"page": "999999999"})
    assert resp.status_code == 200
    offsets = [
        int(m.group(1))
        for q in ctx.captured_queries
        for m in [re.search(r"OFFSET (\d+)", q["sql"])]
        if m
    ]
    assert offsets, "no paginated query captured"
    assert max(offsets) <= MAX_PAGE * ui_views.USERS_PER_PAGE


def test_page_param_non_numeric_is_page_one(client, db):
    _make_user("someone")
    assert client.get("/user/", {"page": "abc"}).status_code == 200
    assert client.get("/user/", {"page": "-5"}).status_code == 200
    # -5 clamps to page 1 (the first user is shown, not an error)
    assert "someone" in client.get("/user/", {"page": "-5"}).content.decode()
