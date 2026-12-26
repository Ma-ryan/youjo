"""Forum tests (Moebooru ForumController port — flat topics/replies table).

Covers: the service layer (topic/reply create, counters, lock rejection,
delete bookkeeping), all HTML endpoints with their permission gates
(member create/edit/destroy, mod stick/lock, creator-or-mod rules), the
read marker (last_forum_topic_read_at), FTS search, preview, mark-all-read,
and the header menu's latest-topics/unread data.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    FORUM_REPLIES_PER_PAGE,
    ForumPost,
    UserProfile,
)
from booru_core.services import (
    ForumError,
    create_forum_post,
    delete_forum_post,
)

User = get_user_model()


@pytest.fixture
def client(db):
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


def _make_topic(creator, title="test topic", body="topic body", **kw) -> ForumPost:
    return create_forum_post(creator=creator, title=title, body=body, parent_id=None, **kw)


def _make_reply(creator, topic: ForumPost, body="a reply") -> ForumPost:
    return create_forum_post(creator=creator, body=body, parent_id=topic.id)


# ---------------------------------------------------------------------------
# services
# ---------------------------------------------------------------------------

def test_create_topic(db):
    user = _make_user("t1")
    topic = _make_topic(user, title="My Topic", body="hello")
    assert topic.is_parent
    assert topic.response_count == 0
    assert topic.last_updated_by_id == user.id
    assert topic.pages == 1


def test_create_topic_requires_title(db):
    user = _make_user("t2")
    with pytest.raises(ForumError, match="Title is missing"):
        create_forum_post(creator=user, title="   ", body="x")


def test_create_requires_body(db):
    user = _make_user("t3")
    with pytest.raises(ForumError, match="body"):
        create_forum_post(creator=user, title="t", body="  ")
    with pytest.raises(ForumError, match="body"):
        create_forum_post(creator=user, body="  ", parent_id=None)


def test_reply_updates_topic_counters(db):
    alice = _make_user("a1")
    bob = _make_user("b1")
    topic = _make_topic(alice)
    before = topic.updated_at

    reply = _make_reply(bob, topic, body="first reply")
    assert not reply.is_parent
    assert reply.title == ""
    assert reply.parent_id == topic.id

    topic.refresh_from_db()
    assert topic.response_count == 1
    assert topic.last_updated_by_id == bob.id
    assert topic.updated_at >= before
    assert topic.pages == 1

    for i in range(FORUM_REPLIES_PER_PAGE):
        _make_reply(alice, topic, body=f"reply {i}")
    topic.refresh_from_db()
    assert topic.response_count == FORUM_REPLIES_PER_PAGE + 1
    assert topic.pages == 2


def test_reply_to_locked_topic_refused(db):
    alice = _make_user("a2")
    bob = _make_user("b2")
    topic = _make_topic(alice)
    ForumPost.objects.filter(id=topic.id).update(is_locked=True)
    with pytest.raises(ForumError, match="Thread is locked"):
        _make_reply(bob, topic)


def test_reply_to_missing_topic(db):
    user = _make_user("b3")
    with pytest.raises(ForumError, match="Topic not found"):
        create_forum_post(creator=user, body="x", parent_id=99999)


def test_delete_reply_decrements(db):
    alice = _make_user("a3")
    bob = _make_user("b4")
    topic = _make_topic(alice)
    r1 = _make_reply(bob, topic)
    r2 = _make_reply(bob, topic, body="another")
    topic.refresh_from_db()
    assert topic.response_count == 2

    assert delete_forum_post(r1) == topic.id
    topic.refresh_from_db()
    assert topic.response_count == 1

    # deleting the topic returns 0 (redirect to the index)
    _make_reply(bob, topic, body="third")
    assert delete_forum_post(topic) == 0
    assert not ForumPost.objects.exists()


# ---------------------------------------------------------------------------
# index
# ---------------------------------------------------------------------------

def test_forum_index_empty(client):
    resp = client.get("/forum/")
    assert resp.status_code == 200
    assert "No forum topics yet." in resp.content.decode()


def test_forum_index_listing(client):
    alice = _make_user("ia")
    bob = _make_user("ib")
    _make_topic(alice, title="first topic", body="b1")
    _make_topic(bob, title="second topic", body="b2")
    html = client.get("/forum/").content.decode()
    assert "first topic" in html
    assert "second topic" in html
    # Moebooru forum/index.html.erb: plain-text user columns, no sidebar
    assert alice.username in html
    assert f'/user/{alice.username}/' not in html
    assert 'class="sidebar"' not in html
    # Moebooru: search box above the table
    assert 'action="/forum/search/"' in html
    # newest (by updated_at) first
    assert html.index("second topic") < html.index("first topic")


def test_forum_index_sticky_first(client):
    alice = _make_user("is")
    t1 = _make_topic(alice, title="normal topic")
    _make_topic(alice, title="newer normal")
    ForumPost.objects.filter(id=t1.id).update(is_sticky=True)
    html = client.get("/forum/").content.decode()
    # scope to the index table (the header menu lists latest topics too)
    table = html.split('<table class="nowrap highlightable"')[1]
    assert table.index("normal topic") < table.index("newer normal")
    assert "Sticky: " in table


def test_forum_index_unread_and_locked_badges(client):
    alice = _make_user("iu")
    topic = _make_topic(alice, title="badge topic")
    viewer = _make_user("iv", client=client)

    # viewer has never read anything → unread rows in the index table;
    # the menu badge is client-side (main.js mmSyncForumMenu reads the
    # forum JSON scripts: epoch read marker for a fresh viewer)
    html = client.get("/forum/").content.decode()
    assert "unread-topic" in html
    assert 'id="forum-posts-latest"' in html
    assert 'id="forum-post-last-read-at"' in html
    assert "1970-01-01" in html.split('id="forum-post-last-read-at"')[1]

    # viewing the topic marks it read
    client.get(f"/forum/{topic.id}/")
    html = client.get("/forum/").content.decode()
    assert "unread-topic" not in html
    profile = UserProfile.objects.get(user=viewer)
    assert profile.last_forum_topic_read_at is not None

    # a new reply makes it unread again
    _make_reply(alice, topic, body="fresh reply")
    html = client.get("/forum/").content.decode()
    assert "unread-topic" in html

    # locked badge (Moebooru locale: "(locked)")
    ForumPost.objects.filter(id=topic.id).update(is_locked=True)
    html = client.get("/forum/").content.decode()
    assert "(locked)" in html


def test_forum_index_last_page_link(client):
    alice = _make_user("il")
    topic = _make_topic(alice, title="long topic")
    for i in range(FORUM_REPLIES_PER_PAGE + 1):
        _make_reply(alice, topic, body=f"r{i}")
    html = client.get("/forum/").content.decode()
    assert f'/forum/{topic.id}/?page=2' in html
    assert "last" in html


def test_forum_index_yande_paginator_and_zebra(client):
    """yande.re forum index: zebra starts at even (Moebooru
    cycle('even','odd')) and multi-page lists get yande.re's will_paginate
    markup (.pagination wrapper, em.current, previous_page/next_page)."""
    alice = _make_user("ifz")
    for i in range(31):  # 2 pages of 30
        _make_topic(alice, title=f"zt{i:02d}")
    html = client.get("/forum/").content.decode()
    # scope to the forum topic table (the layout's floating-notice
    # container is a <table> too, with its own tbody)
    tbody = html.split('<table class="nowrap highlightable"')[1].split("<tbody>")[1].split("</tbody>")[0]
    assert '<tr class="even"' in tbody
    assert tbody.index('<tr class="even"') < tbody.index('<tr class="odd"')
    # yande.re paginator markup
    assert 'class="pagination"' in html
    assert '<em class="current" aria-label="Page 1" aria-current="page">1</em>' in html
    assert 'href="/forum/?page=2"' in html
    assert '<span class="previous_page disabled"' in html
    assert 'class="next_page"' in html
    assert "Next &#8594;" in html


def test_forum_index_sticky_prefix_is_plain_text(client):
    """Moebooru renders 'Sticky: ' as plain text inside span.forum-topic —
    no nested span, no special colour."""
    alice = _make_user("ifs")
    t = _make_topic(alice, title="sticky plain")
    ForumPost.objects.filter(id=t.id).update(is_sticky=True)
    html = client.get("/forum/").content.decode()
    table = html.split('<table class="nowrap highlightable"')[1]
    assert "sticky-topic" not in table
    assert "Sticky: <a href=" in table


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------

def test_forum_show(client, db):
    alice = _make_user("sa")
    bob = _make_user("sb")
    topic = _make_topic(alice, title="show topic", body="h4. Big topic")
    _make_reply(bob, topic, body="a nice reply")
    html = client.get(f"/forum/{topic.id}/").content.decode()
    assert "show topic" in html
    assert "<h4>Big topic</h4>" in html
    assert "a nice reply" in html
    assert f"/user/{alice.username}/" in html
    assert f"/user/{bob.username}/" in html
    # footer links for an anonymous viewer: none (quote needs a reply box)
    assert "Quote" not in html
    assert "/forum/%d/edit/" % topic.id not in html
    assert "/forum/%d/lock/" % topic.id not in html


def test_forum_show_locked(client):
    alice = _make_user("sl")
    topic = _make_topic(alice, title="locked topic")
    ForumPost.objects.filter(id=topic.id).update(is_locked=True)
    html = client.get(f"/forum/{topic.id}/").content.decode()
    assert "This thread is locked." in html
    # no reply box
    assert "forum_post[parent_id]" not in html
    assert "Quote" not in html


def test_forum_show_quote_for_member(client):
    alice = _make_user("sq")
    topic = _make_topic(alice, title="quote topic")
    bob = _make_user("sb2")
    _make_reply(bob, topic, body="quote me")
    c = Client()
    assert c.login(username="sq", password="testpass123")
    html = c.get(f"/forum/{topic.id}/").content.decode()
    assert 'class="js-forum-quote"' in html
    first_reply = ForumPost.objects.filter(parent_id=topic.id).first()
    assert f'data-post="{first_reply.id}"' in html
    # reply box present but hidden
    assert 'id="reply"' in html
    assert "forum_post[parent_id]" in html
    alice = _make_user("sp")
    topic = _make_topic(alice, title="paged topic")
    for i in range(FORUM_REPLIES_PER_PAGE + 5):
        _make_reply(alice, topic, body=f"reply number {i}")
    html1 = client.get(f"/forum/{topic.id}/").content.decode()
    assert "reply number 0" in html1
    assert "reply number 30" not in html1
    assert "?page=2" in html1
    html2 = client.get(f"/forum/{topic.id}/?page=2").content.decode()
    # page 2 does not repeat the topic
    assert "paged topic</h6>" not in html2
    assert "reply number 30" in html2
    assert "reply number 34" in html2
    assert "Previous" in html2


def test_forum_show_json(client):
    alice = _make_user("sj")
    topic = _make_topic(alice, title="json topic", body="json body")
    resp = client.get(f"/forum/{topic.id}/", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == topic.id
    assert data["title"] == "json topic"
    assert data["body"] == "json body"
    assert data["creator"] == alice.username
    assert data["parent_id"] is None


def test_forum_show_reply_redirects_to_topic(client):
    alice = _make_user("sr")
    topic = _make_topic(alice, title="root topic")
    reply = _make_reply(alice, topic, body="child")
    resp = client.get(f"/forum/{reply.id}/")
    assert resp.status_code == 302
    # deep link: land on the topic page containing the reply, with the
    # post's unique fragment so the browser lands on the post itself
    assert (
        resp["Location"]
        == f"/forum/{topic.id}/?page=1#forum-post-{reply.id}"
    )


def test_forum_show_reply_redirects_to_correct_page(client, db):
    alice = _make_user("srp")
    topic = _make_topic(alice, title="paged topic")
    # 31 replies → the 31st is on page 2
    for i in range(31):
        _make_reply(alice, topic, body=f"reply {i}")
    last = topic.children.order_by("id").last()
    resp = client.get(f"/forum/{last.id}/")
    assert resp.status_code == 302
    assert (
        resp["Location"]
        == f"/forum/{topic.id}/?page=2#forum-post-{last.id}"
    )


def test_forum_show_reply_json_returns_reply(client):
    alice = _make_user("srj")
    topic = _make_topic(alice, title="root topic", body="topic body")
    reply = _make_reply(alice, topic, body="child body")
    resp = client.get(f"/forum/{reply.id}/",
                      HTTP_X_REQUESTED_WITH="XMLHttpRequest")
    assert resp.status_code == 200
    data = resp.json()
    # quoting a reply must quote the reply, not the topic
    assert data["id"] == reply.id
    assert data["body"] == "child body"
    assert data["parent_id"] == topic.id
    assert data["title"] == ""


def test_forum_show_timestamp_links_deep_link(client):
    alice = _make_user("srt")
    topic = _make_topic(alice, title="ts topic")
    reply = _make_reply(alice, topic, body="ts reply")
    html = client.get(f"/forum/{topic.id}/").content.decode()
    # every post links its timestamp to its own unique div id
    assert f'/forum/{topic.id}/#forum-post-{topic.id}' in html
    assert f'/forum/{reply.id}/#forum-post-{reply.id}' in html
    assert f'id="forum-post-{topic.id}"' in html
    assert f'id="forum-post-{reply.id}"' in html
    # Django 5.2's template lexer does not strip multi-line {# #} comments —
    # keep template comments single-line or they leak into the HTML.
    assert "{#" not in html


# ---------------------------------------------------------------------------
# new / create
# ---------------------------------------------------------------------------

def test_forum_new_anonymous(client):
    resp = client.get("/forum/new/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


def test_forum_new_get(client):
    _make_user("na", client=client)
    html = client.get("/forum/new/").content.decode()
    assert 'name="forum_post[title]"' in html
    assert 'name="forum_post[body]"' in html
    assert "New Topic" in html
    # DText reference box documents [b]/[i] so users don't try Markdown **bold**
    assert "DText reference" in html
    assert "[b]bold[/b]" in html


def test_forum_edit_shows_dtext_reference(client):
    user = _make_user("refu", client=client)
    topic = _make_topic(creator=user, title="ref topic", body="body")
    html = client.get(f"/forum/{topic.id}/edit/").content.decode()
    assert "DText reference" in html
    assert "[b]bold[/b]" in html


def test_forum_new_prefills(client):
    _make_user("nb", client=client)
    html = client.get("/forum/new/?type=alias").content.decode()
    assert 'value="Tag Alias: "' in html
    assert "Aliasing ___ to ___" in html
    html = client.get("/forum/new/?type=impl").content.decode()
    assert 'value="Tag Implication: "' in html


def test_forum_new_create_topic(client):
    _make_user("nc", client=client)
    resp = client.post("/forum/new/", {
        "forum_post[title]": "Brand New Topic",
        "forum_post[body]": "the body",
    })
    assert resp.status_code == 302
    topic = ForumPost.objects.get(title="Brand New Topic")
    assert resp["Location"] == f"/forum/{topic.id}/"


def test_forum_new_validation_errors(client):
    _make_user("nd", client=client)
    resp = client.post("/forum/new/", {"forum_post[title]": "", "forum_post[body]": "x"})
    assert resp.status_code == 200
    assert "Title is missing" in resp.content.decode()
    resp = client.post("/forum/new/", {"forum_post[title]": "t", "forum_post[body]": "  "})
    assert "You need to enter a body" in resp.content.decode()


def test_forum_create_reply(client):
    alice = _make_user("ca")
    topic = _make_topic(alice, title="reply target")
    _make_user("cb", client=client)
    resp = client.post("/forum/create/", {
        "forum_post[parent_id]": str(topic.id),
        "forum_post[title]": "",
        "forum_post[body]": "a new reply",
    })
    assert resp.status_code == 302
    assert resp["Location"] == f"/forum/{topic.id}/?page=1"
    topic.refresh_from_db()
    assert topic.response_count == 1
    assert ForumPost.objects.get(body="a new reply").parent_id == topic.id


def test_forum_create_reply_lands_on_last_page(client):
    alice = _make_user("cc")
    topic = _make_topic(alice, title="deep topic")
    for i in range(FORUM_REPLIES_PER_PAGE):
        _make_reply(alice, topic, body=f"filler {i}")
    _make_user("cd", client=client)
    resp = client.post("/forum/create/", {
        "forum_post[parent_id]": str(topic.id),
        "forum_post[title]": "",
        "forum_post[body]": "the last one",
    })
    assert resp["Location"] == f"/forum/{topic.id}/?page=2"


def test_forum_create_locked_topic(client):
    alice = _make_user("ce")
    topic = _make_topic(alice, title="sealed")
    ForumPost.objects.filter(id=topic.id).update(is_locked=True)
    _make_user("cf", client=client)
    resp = client.post("/forum/create/", {
        "forum_post[parent_id]": str(topic.id),
        "forum_post[title]": "",
        "forum_post[body]": "sneaky",
    })
    assert resp.status_code == 400
    assert "Thread is locked" in resp.content.decode()


# ---------------------------------------------------------------------------
# edit / update
# ---------------------------------------------------------------------------

def test_forum_edit_permissions(client):
    alice = _make_user("ea")
    topic = _make_topic(alice, title="edit me")

    # anonymous → login
    resp = client.get(f"/forum/{topic.id}/edit/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]

    # stranger → 403
    _make_user("eb", client=client)
    resp = client.get(f"/forum/{topic.id}/edit/")
    assert resp.status_code == 403

    # creator → 200 with the post's values
    creator_client = Client()
    assert creator_client.login(username="ea", password="testpass123")
    html = creator_client.get(f"/forum/{topic.id}/edit/").content.decode()
    assert 'name="forum_post[title]"' in html
    assert "edit me" in html


def test_forum_update_by_creator(client):
    alice = _make_user("ua")
    topic = _make_topic(alice, title="update me", body="old body")
    assert client.login(username="ua", password="testpass123")
    resp = client.post("/forum/update/", {
        "id": str(topic.id),
        "forum_post[title]": "Updated Title",
        "forum_post[body]": "new body",
    })
    assert resp.status_code == 302
    topic.refresh_from_db()
    assert topic.title == "Updated Title"
    assert topic.body == "new body"


def test_forum_update_denied_for_stranger(client):
    alice = _make_user("ub")
    topic = _make_topic(alice, title="hands off")
    _make_user("uc", client=client)
    resp = client.post("/forum/update/", {
        "id": str(topic.id),
        "forum_post[title]": "hacked",
        "forum_post[body]": "x",
    })
    assert resp.status_code == 403
    topic.refresh_from_db()
    assert topic.title == "hands off"


def test_forum_update_locked_thread_denied(client):
    alice = _make_user("ud")
    topic = _make_topic(alice, title="locked edit")
    ForumPost.objects.filter(id=topic.id).update(is_locked=True)
    assert client.login(username="ud", password="testpass123")
    resp = client.post("/forum/update/", {
        "id": str(topic.id),
        "forum_post[title]": "t",
        "forum_post[body]": "changed",
    })
    assert resp.status_code == 400
    assert "Thread is locked" in resp.content.decode()


# ---------------------------------------------------------------------------
# destroy
# ---------------------------------------------------------------------------

def test_forum_destroy(client):
    alice = _make_user("da")
    bob = _make_user("db")
    topic = _make_topic(alice, title="doomed topic")
    reply = _make_reply(bob, topic, body="doomed reply")

    # stranger cannot delete bob's reply
    _make_user("dc", client=client)
    resp = client.post(f"/forum/{reply.id}/delete/")
    assert resp.status_code == 403
    assert ForumPost.objects.filter(id=reply.id).exists()

    # bob can
    c_bob = Client()
    assert c_bob.login(username="db", password="testpass123")
    resp = c_bob.post(f"/forum/{reply.id}/delete/")
    assert resp.status_code == 302
    assert resp["Location"] == f"/forum/{topic.id}/"
    topic.refresh_from_db()
    assert topic.response_count == 0

    # deleting a topic lands on the index
    c_alice = Client()
    assert c_alice.login(username="da", password="testpass123")
    resp = c_alice.post(f"/forum/{topic.id}/delete/")
    assert resp.status_code == 302
    assert resp["Location"] == "/forum/"
    assert not ForumPost.objects.exists()


def test_forum_destroy_mod_can_delete_anyone(client):
    alice = _make_user("dd")
    mod = _make_user("de", level=40)
    topic = _make_topic(alice, title="mod delete")
    c = Client()
    assert c.login(username="de", password="testpass123")
    resp = c.post(f"/forum/{topic.id}/delete/")
    assert resp.status_code == 302
    assert not ForumPost.objects.filter(id=topic.id).exists()


# ---------------------------------------------------------------------------
# stick / lock (mod only, topics only)
# ---------------------------------------------------------------------------

def test_forum_stick_lock_permissions(client):
    alice = _make_user("la")
    topic = _make_topic(alice, title="sticky candidate")

    # anonymous → login
    resp = client.post(f"/forum/{topic.id}/stick/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]

    # member → 403
    _make_user("lb", client=client)
    resp = client.post(f"/forum/{topic.id}/stick/")
    assert resp.status_code == 403

    # mod → ok, and it shows on the index
    _make_user("lc", level=40, client=client)
    resp = client.post(f"/forum/{topic.id}/stick/")
    assert resp.status_code == 302
    topic.refresh_from_db()
    assert topic.is_sticky
    html = client.get("/forum/").content.decode()
    assert "Sticky: " in html

    resp = client.post(f"/forum/{topic.id}/unstick/")
    assert resp.status_code == 302
    topic.refresh_from_db()
    assert not topic.is_sticky

    resp = client.post(f"/forum/{topic.id}/lock/")
    topic.refresh_from_db()
    assert topic.is_locked
    resp = client.post(f"/forum/{topic.id}/unlock/")
    topic.refresh_from_db()
    assert not topic.is_locked


def test_forum_stick_reply_rejected(client):
    alice = _make_user("ld")
    topic = _make_topic(alice, title="no stick replies")
    reply = _make_reply(alice, topic, body="can't stick me")
    _make_user("le", level=40, client=client)
    resp = client.post(f"/forum/{reply.id}/stick/")
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# mark all read
# ---------------------------------------------------------------------------

def test_forum_mark_all_read(client):
    alice = _make_user("ma")
    _make_topic(alice, title="read me")
    viewer = _make_user("mb", client=client)

    resp = client.post("/forum/mark_all_read/")
    assert resp.status_code == 302
    profile = UserProfile.objects.get(user=viewer)
    assert profile.last_forum_topic_read_at is not None
    # everything now read (no unread badge on the tab)
    html = client.get("/forum/").content.decode()
    assert "unread-topic" not in html
    assert "forum-update" not in html.split('id="forum-link"')[1][:80]


def test_forum_mark_all_read_anonymous(client):
    resp = client.post("/forum/mark_all_read/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


# ---------------------------------------------------------------------------
# preview
# ---------------------------------------------------------------------------

def test_forum_preview(client):
    _make_user("pa", client=client)
    resp = client.post("/forum/preview/", {
        "forum_post[title]": "Preview Topic",
        "forum_post[body]": "h4. Hi\n\n* one",
    })
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Preview Topic" in body
    assert "<h4>Hi</h4>" in body
    assert "<li>one</li>" in body
    # preview has no action links
    assert 'class="js-forum-quote"' not in body


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------

def test_forum_search(client):
    alice = _make_user("qa")
    _make_topic(alice, title="zebraquatch discussion", body="about zebraquatch")
    _make_reply(alice, ForumPost.objects.get(title="zebraquatch discussion"),
                body="zebraquatch is great")
    _make_topic(alice, title="other topic", body="nothing to see")

    html = client.get("/forum/search/?query=zebraquatch").content.decode()
    # scope to the results table (the header menu lists latest topics too)
    table = html.split('<div class="content">')[1]
    assert "zebraquatch discussion" in table
    assert "zebraquatch is great" in table
    assert "other topic" not in table


def test_forum_search_no_query(client):
    html = client.get("/forum/search/").content.decode()
    assert "Enter a search term" in html


# ---------------------------------------------------------------------------
# header menu
# ---------------------------------------------------------------------------

def test_header_menu_forum_items(client):
    alice = _make_user("ha")
    topic = _make_topic(alice, title="menu topic", body="b")
    html = client.get("/").content.decode()
    # the Forums tab (no server-side badge: Moebooru computes it
    # client-side from the two JSON scripts after the menu)
    assert 'id="forum-link"' in html
    assert 'id="forum-posts-latest"' in html
    assert "menu topic" in html
    assert 'id="forum-post-last-read-at"' in html
    # anonymous: the read marker is the epoch (Moebooru Time.at(0))
    assert "1970-01-01" in html.split('id="forum-post-last-read-at"')[1]
    assert "forum-update" not in html.split('id="forum-link"')[1][:60]

    # logged in with nothing read → read marker still the epoch
    _make_user("hb", client=client)
    html = client.get("/").content.decode()
    assert "1970-01-01" in html.split('id="forum-post-last-read-at"')[1]

    # after reading the topic, the read marker moves to now
    client.get(f"/forum/{topic.id}/")
    html = client.get("/").content.decode()
    assert "1970-01-01" not in html.split('id="forum-post-last-read-at"')[1]


def test_main_menu_includes_forums(client):
    html = client.get("/").content.decode()
    # Moebooru menu labels (layouts/menu + en.yml): singular "Forum", "More »"
    assert ">Forum</a>" in html
    assert ">More &raquo;</a>" in html
