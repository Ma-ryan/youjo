"""
Dmail tests (Moebooru DmailController port).

Covers compose/create (validation, rate limit, blocked-user restriction),
inbox visibility, show (participation + mark-as-read + New Mail badge),
reply threads, mark-all-read, the DText preview, and the profile/account
navigation links plus the user-record dmail notification.
"""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    Ban,
    Dmail,
)

User = get_user_model()


@pytest.fixture
def client(db):
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER, client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    user.profile.level = level
    user.profile.save(update_fields=["level"])
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


def _post_dmail(client: Client, to: str, title: str = "hi", body: str = "hello",
                parent_id: int | None = None):
    data = {
        "dmail[to_name]": to,
        "dmail[title]": title,
        "dmail[body]": body,
    }
    if parent_id is not None:
        data["dmail[parent_id]"] = str(parent_id)
    return client.post("/dmail/compose/", data)


def _notice(resp) -> str:
    """Decode the ``notice=`` query param of a redirect Location."""
    query = urlparse(resp["Location"]).query
    values = parse_qs(query).get("notice")
    return values[0] if values else ""


# ---------------------------------------------------------------------------
# Auth + compose
# ---------------------------------------------------------------------------


def test_dmail_requires_login(client):
    for url in ("/dmail/inbox/", "/dmail/compose/"):
        resp = client.get(url)
        assert resp.status_code == 302
        assert "/login/" in resp["Location"]


def test_compose_get_prefills_recipient(client):
    _make_user("dmailto")
    _make_user("dmailme", client=client)
    body = client.get("/dmail/compose/?to=dmailto").content.decode()
    assert 'name="dmail[to_name]" id="dmail_to_name" value="dmailto"' in body
    assert 'name="dmail[title]"' in body
    assert 'name="dmail[body]"' in body


def test_compose_create_happy_path(client):
    bob = _make_user("dmBob")
    alice = _make_user("dmAlice", client=client)
    resp = _post_dmail(client, "dmBob", title="hello", body="howdy")
    assert resp.status_code == 302
    assert _notice(resp) == "Message sent to dmBob"
    dmail = Dmail.objects.get()
    assert dmail.to_id == bob.id and dmail.sender_id == alice.id
    bob.profile.refresh_from_db()
    assert bob.profile.has_mail  # New Mail badge for the recipient
    alice.profile.refresh_from_db()
    assert not alice.profile.has_mail


def test_create_unknown_recipient(client):
    me = _make_user("dmme", client=client)
    resp = _post_dmail(client, "ghostuser")
    assert resp.status_code == 200
    assert "not found" in resp.content.decode()
    assert Dmail.objects.count() == 0
    me.profile.refresh_from_db()
    assert not me.profile.has_mail


def test_create_requires_title_and_body(client):
    _make_user("dmBob2")
    _make_user("dmme2", client=client)
    resp = _post_dmail(client, "dmBob2", title="", body="x")
    assert "Title is required" in resp.content.decode()
    resp = _post_dmail(client, "dmBob2", title="t", body="   ")
    assert "Body is required" in resp.content.decode()
    assert Dmail.objects.count() == 0


def test_create_rate_limit(client):
    bob = _make_user("dmBob3")
    alice = _make_user("dmAlice3", client=client)
    for i in range(10):
        assert _post_dmail(client, "dmBob3", title=f"m{i}").status_code == 302
    resp = _post_dmail(client, "dmBob3", title="one too many")
    assert resp.status_code == 200
    assert "10 dmails per hour" in resp.content.decode()
    assert Dmail.objects.count() == 10


# ---------------------------------------------------------------------------
# Inbox + show
# ---------------------------------------------------------------------------


def test_inbox_lists_own_dmails_both_directions(client):
    bob = _make_user("dmBob4")
    carol = _make_user("dmCarol")
    alice = _make_user("dmAlice4", client=client)
    Dmail.objects.create(to=bob, sender=carol, title="not mine", body="x")
    Dmail.objects.create(to=alice, sender=bob, title="received one", body="x")
    Dmail.objects.create(to=bob, sender=alice, title="sent one", body="x")
    body = client.get("/dmail/inbox/").content.decode()
    assert "received one" in body
    assert "sent one" in body
    assert "not mine" not in body
    assert 'class="sent"' in body
    assert 'class="received"' in body
    # unread received dmail is bold
    assert "<strong><a class=\"received\"" in body


def test_show_participant_marks_read(client):
    bob = _make_user("dmBob5")
    alice = _make_user("dmAlice5", client=client)
    dmail = Dmail.objects.create(to=alice, sender=bob, title="hey", body="yo")
    alice.profile.has_mail = True
    alice.profile.save(update_fields=["has_mail"])
    resp = client.get(f"/dmail/{dmail.id}/")
    assert resp.status_code == 200
    assert "Sent by" in resp.content.decode()
    dmail.refresh_from_db()
    assert dmail.has_seen
    alice.profile.refresh_from_db()
    assert not alice.profile.has_mail  # last unread read → badge cleared


def test_show_keeps_badge_while_other_unread_remain(client):
    bob = _make_user("dmBob6")
    alice = _make_user("dmAlice6", client=client)
    d1 = Dmail.objects.create(to=alice, sender=bob, title="a", body="x")
    Dmail.objects.create(to=alice, sender=bob, title="b", body="x")
    alice.profile.has_mail = True
    alice.profile.save(update_fields=["has_mail"])
    client.get(f"/dmail/{d1.id}/")
    alice.profile.refresh_from_db()
    assert alice.profile.has_mail  # one unread remains


def test_show_non_participant_denied(client):
    bob = _make_user("dmBob7")
    carol = _make_user("dmCarol7", client=client)
    dmail = Dmail.objects.create(to=bob, sender=carol, title="secret", body="x")
    stranger = _make_user("dmStranger7", client=Client())
    _ = stranger  # keep fixture balanced
    c2 = Client()
    assert c2.login(username="dmStranger7", password="testpass123")
    assert c2.get(f"/dmail/{dmail.id}/").status_code == 403


def test_show_unknown_404(client):
    _make_user("dmme8", client=client)
    assert client.get("/dmail/999999/").status_code == 404


def test_nav_new_mail_badge(client):
    bob = _make_user("dmBob9")
    alice = _make_user("dmAlice9", client=client)
    Dmail.objects.create(to=alice, sender=bob, title="hey", body="yo")
    alice.profile.has_mail = True
    alice.profile.save(update_fields=["has_mail"])
    # Moebooru: the notice link is always rendered (hidden by CSS) and the
    # server sets the has_mail cookie on each response; init.cookie.js
    # reveals #has-mail-notice when the cookie is "1".
    resp = client.get("/")
    assert 'id="has-mail-notice"' in resp.content.decode()
    assert resp.cookies["has_mail"].value == "1"
    # reading it clears the flag (and therefore the cookie)
    dmail = Dmail.objects.get(to=alice)
    client.get(f"/dmail/{dmail.id}/")
    resp = client.get("/")
    assert 'id="has-mail-notice"' in resp.content.decode()
    assert resp.cookies["has_mail"].value == "0"


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


def test_reply_thread_and_display_title(client):
    bob = _make_user("dmBob10")
    alice = _make_user("dmAlice10", client=client)
    root = Dmail.objects.create(to=alice, sender=bob, title="hello", body="yo")
    # alice replies: parent_id = thread root
    resp = _post_dmail(client, "dmBob10", title="back", body="hi back",
                       parent_id=root.id)
    assert resp.status_code == 302
    reply = Dmail.objects.get(parent_id=root.id)
    assert reply.display_title == "Re: back"
    assert root.display_title == "hello"
    # the show page renders the earlier message in the hidden thread div
    body = client.get(f"/dmail/{reply.id}/").content.decode()
    assert 'id="previous-messages"' in body
    assert "js-dmail--expand" in body
    # alice is the SENDER of the reply, so no Respond on her own message
    # (Moebooru: the Respond link only appears for the recipient)
    assert "Respond" not in body
    assert 'id="response"' not in body


def test_reply_form_shown_for_recipient(client):
    bob = _make_user("dmBob11")
    alice = _make_user("dmAlice11", client=client)
    dmail = Dmail.objects.create(to=alice, sender=bob, title="hello", body="yo")
    body = client.get(f"/dmail/{dmail.id}/").content.decode()
    assert 'id="response"' in body
    assert "js-dmail--respond" in body
    # reply form pre-filled with the sender and anchored at the thread root
    assert f'value="{dmail.id}"' in body
    assert "value=\"dmBob11\"" in body


# ---------------------------------------------------------------------------
# Mark all read / preview
# ---------------------------------------------------------------------------


def test_mark_all_read_flow(client):
    bob = _make_user("dmBob12")
    alice = _make_user("dmAlice12", client=client)
    for i in range(3):
        Dmail.objects.create(to=alice, sender=bob, title=f"m{i}", body="x")
    alice.profile.has_mail = True
    alice.profile.save(update_fields=["has_mail"])
    # GET: confirm page
    body = client.get("/dmail/mark_all_read/").content.decode()
    assert "Mark all dmails as read?" in body
    # POST No → back to inbox, still unread
    resp = client.post("/dmail/mark_all_read/", {})
    assert resp.status_code == 302 and "dmail/inbox" in resp["Location"]
    assert Dmail.objects.filter(to=alice, has_seen=False).count() == 3
    # POST Yes → all read, badge cleared, notice redirect
    resp = client.post("/dmail/mark_all_read/", {"commit": "Yes"})
    assert _notice(resp) == "All messages marked as read"
    assert Dmail.objects.filter(to=alice, has_seen=False).count() == 0
    alice.profile.refresh_from_db()
    assert not alice.profile.has_mail


def test_preview_renders_dtext_without_layout(client):
    _make_user("dmme13", client=client)
    resp = client.get("/dmail/preview/", {"body": "[spoiler]secret[/spoiler]"})
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "spoilertext" in html
    assert "<html" not in html.lower()


# ---------------------------------------------------------------------------
# Blocked users
# ---------------------------------------------------------------------------


def test_banned_user_can_only_message_mods(client):
    admin = _make_user("dmAdmin", level=LEVEL_ADMIN)
    mod = _make_user("dmMod", level=LEVEL_MOD)
    member = _make_user("dmMember14")
    banned = _make_user("dmBanned", client=client)
    Ban.objects.create(user=banned, reason="test ban")
    banned.profile.refresh_from_db()
    assert banned.profile.active_ban is not None

    resp = _post_dmail(client, "dmMember14", title="pls")
    assert "only send message to moderators" in resp.content.decode()
    assert Dmail.objects.count() == 0

    # mods are reachable even while blocked
    resp = _post_dmail(client, "dmMod", title="appeal")
    assert resp.status_code == 302
    dmail = Dmail.objects.get()
    assert dmail.to_id == mod.id
    assert admin is not None


# ---------------------------------------------------------------------------
# Links + record notification
# ---------------------------------------------------------------------------


def test_profile_has_send_message_link(client):
    bob = _make_user("dmBob15")
    _make_user("dmme15", client=client)
    body = client.get("/user/dmBob15/").content.decode()
    assert "/dmail/compose/?to=dmBob15" in body


def test_profile_anonymous_has_no_send_message_link(client):
    _make_user("dmBob16")
    body = client.get("/user/dmBob16/").content.decode()
    assert "/dmail/compose/" not in body


def test_account_page_has_my_dmail_link(client):
    _make_user("dmme17", client=client)
    body = client.get("/account/").content.decode()
    assert "/dmail/inbox/" in body
    # nav dropdown too (Moebooru en.yml: account.mail = "My Mail")
    assert "My Mail" in body


def test_user_record_creation_sends_dmail(client):
    priv = _make_user("dmPriv", level=LEVEL_PRIVILEGED, client=client)
    target = _make_user("dmTarget18")
    client.post(
        "/user_record/create/",
        {"user_id": target.id, "is_positive": "1", "comment": "nice"},
    )
    dmail = Dmail.objects.get(to=target)
    assert dmail.sender_id == priv.id
    assert dmail.title == "Your user record has been updated"
    assert "positive record" in dmail.body
    assert f"/user_record/?user_id={target.id}" in dmail.body
    target.profile.refresh_from_db()
    assert target.profile.has_mail


def test_display_title_plain_for_root():
    d = Dmail(title="hey")
    assert d.display_title == "hey"
    d.parent_id = 5
    assert d.display_title == "Re: hey"


def test_mark_as_read_noop_when_already_seen(client):
    bob = _make_user("dmBob19")
    alice = _make_user("dmAlice19", client=client)
    dmail = Dmail.objects.create(to=alice, sender=bob, title="x", body="y",
                                 has_seen=True)
    dmail.mark_as_read(alice)
    dmail.refresh_from_db()
    assert dmail.has_seen


def test_inbox_exact_multiple_has_no_newer_link(client):
    """Exactly DMAILS_PER_PAGE (25) dmails fill one full page — the
    limit + 1 spare-row read must report no spare (page_items parity), so
    no dead Newer link."""
    bob = _make_user("dmExactBob", client=client)
    carol = _make_user("dmExactCarol")
    for i in range(25):
        Dmail.objects.create(to=bob, sender=carol, title=f"m{i}", body="x")
    body = client.get("/dmail/inbox/").content.decode()
    assert 'id="paginator"' not in body

    # one dmail past the multiple: the spare row reappears
    Dmail.objects.create(to=bob, sender=carol, title="m25", body="x")
    body = client.get("/dmail/inbox/").content.decode()
    assert 'id="paginator"' in body
    assert "Next &#8594;" in body
