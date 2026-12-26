"""
Notes / "Translations" contract tests (Moebooru NoteController).

Covers:
* Note model — blank_body, formatted_body (<tn> markup, XSS escaping),
  api_attributes
* save_note versioning (note_versions snapshots) + last_noted_at sync
* note#index — posts by last_noted_at (16/page, 100/page with post_id),
  JSON = flat array of note API objects
* note#search — plainto_tsquery full-text, 25/page, id order
* note#history — version snapshots with (id/post_id/user_id) filters
* note#update — the single create/edit endpoint (negative id + note[post_id]
  for creates; is_active=0 soft remove; 422 "Post is locked"; blank body
  becomes "(empty)")
* note#revert — restore a version as the next version
* post show page — note boxes in full-size px, formatted body, inactive
  notes hidden, note-count link, "Add notes" gating
"""
from __future__ import annotations

import json

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_MEMBER,
    Note,
    NoteVersion,
    Post,
    UserProfile,
)
from booru_core.services import revert_note, save_note

User = get_user_model()


@pytest.fixture
def client():
    return Client()


def _make_user(username: str, client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    UserProfile.objects.get(user=user)
    if client is not None and not client.login(username=username, password="testpass123"):
        raise AssertionError(f"login failed for {username}")
    return user


@pytest.fixture
def members(client):
    return lambda username="member": _make_user(username, client)


def _active_posts(n: int = 3):
    return list(Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("id")[:n])


def _create_note(
    client: Client,
    post: Post,
    body: str = "hello note",
    x: int = 10,
    y: int = 10,
    w: int = 100,
    h: int = 50,
    note_id: int = -1,
):
    return client.post(
        "/note/update/",
        {
            "id": str(note_id),
            "note[post_id]": str(post.id),
            "note[x]": str(x),
            "note[y]": str(y),
            "note[width]": str(w),
            "note[height]": str(h),
            "note[body]": body,
        },
        HTTP_ACCEPT="application/json",
    )


def _edit_note(client: Client, note: Note, **fields):
    payload = {"id": str(note.id)}
    payload.update(fields)
    return client.post("/note/update/", payload, HTTP_ACCEPT="application/json")


def _orm_note(post: Post, body: str = "orm note", x=5, y=5, w=50, h=20, author=None):
    note = Note(post=post, body=body, x=x, y=y, width=w, height=h, author=author)
    save_note(note)
    return note


# ---------------------------------------------------------------------------
# Model layer
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_blank_body_becomes_empty(post_factory):
    note = Note(post=post_factory(), body="   ")
    note.blank_body()
    assert note.body == "(empty)"


@pytest.mark.django_db
def test_formatted_body_tn_markup():
    note = Note(body="line one\ntext <tn>translated line</tn> end")
    out = note.formatted_body
    assert '<br><p class="tn">translated line</p>' in out
    assert "line one<br>" in out
    assert "<tn>" not in out


@pytest.mark.django_db
def test_formatted_body_escapes_html():
    note = Note(body="<script>alert(1)</script> and <b>x</b>")
    out = note.formatted_body
    assert "<script>" not in out
    assert "&lt;script&gt;" in out
    assert "<b>" not in out
    assert "&lt;b&gt;" in out


@pytest.mark.django_db
def test_api_attributes_shape(post_factory):
    note = _orm_note(post_factory(), body="api body")
    data = note.api_attributes
    for key in (
        "id", "created_at", "updated_at", "creator_id", "x", "y",
        "width", "height", "is_active", "post_id", "body", "version",
    ):
        assert key in data, key
    assert data["version"] == 1
    assert data["body"] == "api body"
    assert data["is_active"] is True


@pytest.mark.django_db
def test_save_note_create_writes_version_row(post_factory):
    note = _orm_note(post_factory(), body="first")
    assert note.version == 1
    assert note.versions.count() == 1
    v = note.versions.get(version=1)
    assert v.body == "first"
    assert v.post_id == note.post_id
    assert v.is_active is True


@pytest.mark.django_db
def test_save_note_update_bumps_version_only_when_changed(post_factory):
    post = post_factory()
    note = _orm_note(post, body="first")
    note.body = "second"
    save_note(note)
    assert note.version == 2
    assert note.versions.count() == 2
    assert note.versions.get(version=2).body == "second"
    # no-op save writes no version row
    save_note(note)
    assert note.version == 2
    assert note.versions.count() == 2


@pytest.mark.django_db
def test_last_noted_at_set_and_cleared(post_factory):
    post = post_factory()
    note = _orm_note(post, body="a")
    post.refresh_from_db()
    assert post.last_noted_at is not None
    note.is_active = False
    save_note(note)
    post.refresh_from_db()
    assert post.last_noted_at is None


@pytest.mark.django_db
def test_revert_restores_snapshot(post_factory):
    post = post_factory()
    note = _orm_note(post, body="original", x=1, y=2)
    note.body = "changed"
    save_note(note)
    assert note.body == "changed"
    revert_note(note, 1)
    note.refresh_from_db()
    assert note.body == "original"
    assert note.version == 3
    assert note.versions.count() == 3
    assert note.versions.get(version=3).body == "original"


# ---------------------------------------------------------------------------
# note#index
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_index_empty(client, seed_posts):
    html = client.get("/note/").content.decode()
    # Moebooru: no empty-state message — just the (empty) list
    ul = html.index('<ul id="post-list-posts">')
    between = html[ul : html.index("</ul>", ul)]
    assert "<li" not in between
    # no sidebar on the note pages (Moebooru layout: none here)
    assert 'class="sidebar"' not in html


@pytest.mark.django_db
def test_index_lists_noted_posts(client, members, seed_posts):
    user = members("patty")
    p1, p2 = _active_posts(2)
    _orm_note(p1, body="note one", author=user)
    _orm_note(p2, body="note two", author=user)
    html = client.get("/note/").content.decode()
    assert f'href="/post/{p1.id}/"' in html
    assert f'href="/post/{p2.id}/"' in html
    # a post without notes is absent
    p3 = _active_posts(3)[2]
    assert f'href="/post/{p3.id}/"' not in html


@pytest.mark.django_db
def test_index_orders_by_last_noted_at(client, seed_posts):
    p1, p2 = _active_posts(2)
    _orm_note(p1, body="older")
    _orm_note(p2, body="newer")
    html = client.get("/note/").content.decode()
    assert html.index(f'/post/{p2.id}/') < html.index(f'/post/{p1.id}/')


@pytest.mark.django_db
def test_index_post_id_filter(client, seed_posts):
    p1, p2 = _active_posts(2)
    _orm_note(p1, body="a")
    _orm_note(p2, body="b")
    html = client.get(f"/note/?post_id={p1.id}").content.decode()
    assert f'href="/post/{p1.id}/"' in html
    assert f'href="/post/{p2.id}/"' not in html


@pytest.mark.django_db
def test_index_json_flat_note_array(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    _orm_note(post, body="json note one", author=user)
    _orm_note(post, body="json note two", author=user)
    r = client.get("/note/", HTTP_ACCEPT="application/json")
    assert r.status_code == 200
    data = json.loads(r.content)
    assert len(data) == 2
    # Moebooru: per post, notes in id DESC order
    assert data[0]["body"] == "json note two"
    assert data[1]["body"] == "json note one"
    assert data[0]["post_id"] == post.id
    assert data[0]["version"] == 1


# ---------------------------------------------------------------------------
# note#search
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_search_requires_query_param(client, seed_posts):
    html = client.get("/note/search/").content.decode()
    assert "No matching notes." not in html
    # Moebooru note/search.html.erb: h4 heading, no sidebar
    assert "<h4>Search Notes</h4>" in html
    assert 'class="sidebar"' not in html


@pytest.mark.django_db
def test_search_full_text(client, members, seed_posts):
    user = members("patty")
    p1, p2 = _active_posts(2)
    _orm_note(p1, body="kitten window scene", author=user)
    _orm_note(p2, body="a different topic", author=user)
    html = client.get("/note/search/?query=window").content.decode()
    assert "kitten window scene" in html
    assert "a different topic" not in html


@pytest.mark.django_db
def test_search_result_markup(client, members, seed_posts):
    """Moebooru note/search.html.erb: a 200px preview column + the
    formatted body and nothing else (no note meta / deep links)."""
    user = members("patty")
    post = _active_posts(1)[0]
    note = _orm_note(post, body="markup search body", author=user)
    html = client.get("/note/search/?query=markup").content.decode()
    assert "markup search body" in html
    assert '<div style="float: left; width: 200px;">' in html
    assert f'href="/post/{post.id}/"' in html
    # youjo-only meta lines are gone (parity with the live page)
    assert "note-meta" not in html
    assert "view on image" not in html
    assert f"history/?id={note.id}" not in html


@pytest.mark.django_db
def test_search_no_match(client, seed_posts):
    html = client.get("/note/search/?query=zzznotthere").content.decode()
    # Moebooru: no results message, and no result rows
    assert "zzznotthere" in html  # the query is echoed in the form
    assert 'style="float: left; clear: both' not in html


# ---------------------------------------------------------------------------
# note#history
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_history_lists_versions(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    note = _orm_note(post, body="original text", author=user)
    note.body = "edited text"
    save_note(note)
    html = client.get("/note/history/").content.decode()
    assert "original text" in html
    assert "edited text" in html
    assert f'/note/history/?id={note.id}' in html


@pytest.mark.django_db
def test_history_shows_deleted_marker(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    note = _orm_note(post, body="doomed note", author=user)
    note.is_active = False
    save_note(note)
    html = client.get(f"/note/history/?id={note.id}").content.decode()
    assert "(deleted)" in html


@pytest.mark.django_db
def test_history_filters(client, members, seed_posts):
    user = members("patty")
    p1, p2 = _active_posts(2)
    n1 = _orm_note(p1, body="filter alpha", author=user)
    n2 = _orm_note(p2, body="filter beta", author=user)
    # post filter
    html = client.get(f"/note/history/?post_id={p1.id}").content.decode()
    assert "filter alpha" in html
    assert "filter beta" not in html
    # user filter
    html = client.get(f"/note/history/?user_id={user.id}").content.decode()
    assert "filter alpha" in html and "filter beta" in html
    # note filter
    html = client.get(f"/note/history/?id={n2.id}").content.decode()
    assert "filter beta" in html
    assert "filter alpha" not in html


@pytest.mark.django_db
def test_history_page_markup(client, members, seed_posts):
    """Moebooru note/history.html.erb + live yande.re: bare table (no
    sidebar, no heading), Moebooru th widths, %D dates, and the Rails-UJS
    data-method Revert anchor with its confirm text."""
    user = members("patty")
    post = _active_posts(1)[0]
    note = _orm_note(post, body="markup note", author=user)
    html = client.get(f"/note/history/?id={note.id}").content.decode()
    # the table is the content: no sidebar, no heading
    assert 'class="sidebar"' not in html
    assert "<h4>Note History</h4>" not in html
    assert '<table width="100%" class="row-highlight">' in html
    for th in ('<th width="5%">Post</th>', '<th width="5%">Note</th>',
               '<th width="60%">Body</th>', '<th width="10%">Edited By</th>',
               '<th width="10%">Date</th>', '<th width="10%">Options</th>'):
        assert th in html, th
    # %D date (MM/DD/YY)
    d = note.versions.first().updated_at
    assert f"<td>{d.strftime('%m/%d/%y')}</td>" in html
    # the Revert anchor (data-method post + confirm)
    for frag in (
        f'href="/note/revert/?id={note.id}&amp;version=1"',
        'data-method="post"',
        'confirm="Do you really wish to revert to this note?"',
        ">Revert</a>",
    ):
        assert frag in html, frag
    # subnavbar: the Help link goes to the notes help topic
    # (help topics are no-slash routes, Moebooru: /help/notes)
    assert '<a href="/help/notes">Help</a>' in html


@pytest.mark.django_db
def test_revert_via_query_string(client, members, seed_posts):
    """The data-method anchor POSTs to the URL's query string (Django puts
    those in request.GET, not request.POST)."""
    user = members("patty")
    post = _active_posts(1)[0]
    r = _create_note(client, post, body="original", x=7, y=8)
    note = Note.objects.get(id=json.loads(r.content)["new_id"])
    _edit_note(client, note, **{"note[body]": "mutated"})
    # the one-off form's body carries the CSRF token only — id/version
    # must be picked up from the URL's query string
    r = client.post(
        f"/note/revert/?id={note.id}&version=1",
        {"csrfmiddlewaretoken": "x"},
    )
    assert r.status_code == 302
    assert r["Location"] == f"/note/history/?id={note.id}"
    note.refresh_from_db()
    assert note.body == "original"
    assert note.version == 3


# ---------------------------------------------------------------------------
# note#update
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_update_requires_login(client, seed_posts):
    post = _active_posts(1)[0]
    r = client.post("/note/update/", {
        "id": "-1",
        "note[post_id]": str(post.id),
        "note[body]": "anon note",
    }, HTTP_ACCEPT="application/json")
    assert r.status_code == 302
    assert "/login/" in r["Location"]
    assert Note.objects.count() == 0


@pytest.mark.django_db
def test_update_create(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    r = _create_note(client, post, body="brand new", x=11, y=22, w=33, h=44)
    assert r.status_code == 200
    data = json.loads(r.content)
    assert data["reason"] == "Note updated"
    assert data["old_id"] == -1
    assert data["new_id"] > 0
    note = Note.objects.get(id=data["new_id"])
    assert (note.x, note.y, note.width, note.height) == (11, 22, 33, 44)
    assert note.body == "brand new"
    assert note.author_id == user.id
    assert note.version == 1
    post.refresh_from_db()
    assert post.last_noted_at is not None
    # formatted body echoes back
    assert data["formatted_body"] == "brand new"


@pytest.mark.django_db
def test_update_edit(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    r = _create_note(client, post, body="v1 body", x=1, y=1, w=10, h=10)
    note_id = json.loads(r.content)["new_id"]
    note = Note.objects.get(id=note_id)
    r = _edit_note(client, note, **{
        "note[x]": "99",
        "note[body]": "v2 body",
    })
    assert r.status_code == 200
    data = json.loads(r.content)
    assert data["old_id"] == note_id
    assert data["new_id"] == note_id
    note.refresh_from_db()
    assert note.x == 99
    assert note.y == 1  # untouched params keep their values
    assert note.body == "v2 body"
    assert note.version == 2
    assert data["formatted_body"] == "v2 body"


@pytest.mark.django_db
def test_update_blank_body_becomes_empty(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    r = _create_note(client, post, body="   ")
    note = Note.objects.get(id=json.loads(r.content)["new_id"])
    assert note.body == "(empty)"


@pytest.mark.django_db
def test_update_locked_post_422(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    post.is_note_locked = True
    post.save(update_fields=["is_note_locked"])
    r = _create_note(client, post, body="locked out")
    assert r.status_code == 422
    assert json.loads(r.content)["reason"] == "Post is locked"
    assert Note.objects.count() == 0


@pytest.mark.django_db
def test_update_missing_note_404(client, members, seed_posts):
    user = members("patty")
    r = _edit_note(client, Note(id=999999), **{"note[body]": "x"})
    assert r.status_code == 404


@pytest.mark.django_db
def test_update_deactivates(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    r = _create_note(client, post, body="to be removed")
    note = Note.objects.get(id=json.loads(r.content)["new_id"])
    r = client.post(
        "/note/update/",
        {"id": str(note.id), "note[is_active]": "0"},
        HTTP_ACCEPT="application/json",
    )
    assert r.status_code == 200
    note.refresh_from_db()
    assert note.is_active is False
    # geometry/body untouched by the soft remove
    assert note.body == "to be removed"
    post.refresh_from_db()
    assert post.last_noted_at is None
    # the version row records the deactivation
    assert note.versions.get(version=2).is_active is False


# ---------------------------------------------------------------------------
# note#revert
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_revert_requires_login(client, seed_posts):
    r = client.post("/note/revert/", {"id": "1", "version": "1"})
    assert r.status_code == 302
    assert "/login/" in r["Location"]


@pytest.mark.django_db
def test_revert_restores_and_redirects(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    r = _create_note(client, post, body="original", x=7, y=8)
    note = Note.objects.get(id=json.loads(r.content)["new_id"])
    _edit_note(client, note, **{"note[body]": "mutated", "note[x]": "50"})
    r = client.post("/note/revert/", {"id": str(note.id), "version": "1"})
    assert r.status_code == 302
    assert r["Location"] == f"/note/history/?id={note.id}"
    note.refresh_from_db()
    assert note.body == "original"
    assert note.x == 7
    assert note.version == 3


@pytest.mark.django_db
def test_revert_locked_post_422(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    post.is_note_locked = True
    post.save(update_fields=["is_note_locked"])
    r = _create_note(client, post)
    # creation itself was refused; create via ORM for the revert test
    note = _orm_note(post, body="x")
    r = client.post("/note/revert/", {"id": str(note.id), "version": "1"})
    assert r.status_code == 422


@pytest.mark.django_db
def test_revert_unknown_version_404(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    r = _create_note(client, post, body="solo")
    note = Note.objects.get(id=json.loads(r.content)["new_id"])
    r = client.post("/note/revert/", {"id": str(note.id), "version": "99"})
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# post show page rendering
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_post_page_renders_note_boxes(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    _orm_note(post, body="face name <tn>translated face</tn>", x=12, y=34, w=56, h=78, author=user)
    html = client.get(f"/post/{post.id}/").content.decode()
    # Moebooru note/_note.html.erb: full-size px, width/height/top/left order
    note = Note.objects.first()
    assert f'id="note-box-{note.id}"' in html
    assert (
        'style="width: 56px; height: 78px; top: 34px; left: 12px;"' in html
    )
    # <tn> markup rendered
    assert '<p class="tn">translated face</p>' in html
    # Moebooru: bare large_width/large_height on #image (NotesManager.ratio)
    assert f'large_width="{post.width}"' in html
    assert f'large_height="{post.height}"' in html
    # the count is filled by updateNoteCount() — empty in the server HTML
    assert '<p id="note-count"></p>' in html
    # the "Add translation" action (Moebooru label)
    assert 'class="js-notes-manager--create"' in html
    assert "Add translation" in html
    assert f'data-post-id="{post.id}"' in html
    assert 'data-level="member"' in html


@pytest.mark.django_db
def test_post_page_hides_inactive_notes(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    note = _orm_note(post, body="hidden away", author=user)
    note.is_active = False
    save_note(note)
    html = client.get(f"/post/{post.id}/").content.decode()
    assert f'id="note-box-{note.id}"' not in html
    assert "hidden away" not in html
    assert 'id="note-count">' in html


@pytest.mark.django_db
def test_post_page_anonymous_sees_add_translation(client, seed_posts):
    """Moebooru shows the item to anonymous users too; the client-side
    level gate (data-level="member") redirects to login on click."""
    post = _active_posts(1)[0]
    html = client.get(f"/post/{post.id}/").content.decode()
    assert 'class="js-notes-manager--create"' in html
    assert "Add translation" in html
    assert 'data-logged-in="0"' in html
    # the overlay still renders for anonymous viewers
    assert 'id="note-container"' in html


@pytest.mark.django_db
def test_post_page_locked_post_has_no_add_notes(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    post.is_note_locked = True
    post.save(update_fields=["is_note_locked"])
    html = client.get(f"/post/{post.id}/").content.decode()
    assert 'class="js-notes-manager--create"' not in html
