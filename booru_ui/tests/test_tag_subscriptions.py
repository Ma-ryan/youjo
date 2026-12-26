"""
Tag subscription UI tests: the profile listing (Moebooru
tag_subscription_helper parity), the per-subscription profile strips, and
the /tag_subscription/ management page (create / update / delete, member
gating, ownership, max-5 cap).
"""
from __future__ import annotations

import uuid
from urllib.parse import unquote

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_BLOCKED,
    LEVEL_MEMBER,
    Post,
    TagSubscription,
)

User = get_user_model()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER, client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    profile = user.profile
    profile.level = level
    profile.save(update_fields=["level"])
    user.profile = profile
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


def _post(tags: list[str] | None = None) -> Post:
    return Post.objects.create(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=1024,
        width=100,
        height=100,
        status=Post.STATUS_ACTIVE,
        cached_tags=" ".join(sorted(tags or [])),
        tag_array=sorted(tags or []),
    )


# ---------------------------------------------------------------------------
# profile listing (Moebooru user#show parity)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_profile_subscription_row(client):
    """The info table lists visible subs: name links to the sub: search,
    each query token links to its own search (sorted, Moebooru helper)."""
    owner = _make_user("sub_row")
    TagSubscription.objects.create(
        user=owner, name="miku", tag_query="hatsune_miku rating:s"
    )
    html = client.get(f"/user/{owner.username}/").content.decode()
    assert f'<strong><a href="/?tags=sub:{owner.username}:miku">miku</a></strong>:' in html
    # tokens are sorted: hatsune_miku before rating:s
    row = html.index("sub_row:miku")
    seg = html[row:row + 400]
    assert seg.index('/?tags=hatsune_miku') < seg.index('/?tags=rating%3As')


@pytest.mark.django_db
def test_profile_hidden_sub_not_shown(client):
    owner = _make_user("sub_hidden")
    TagSubscription.objects.create(
        user=owner, name="secret", tag_query="secret_tag",
        is_visible_on_profile=False,
    )
    html = client.get(f"/user/{owner.username}/").content.decode()
    assert "sub_hidden:secret" not in html
    assert "Subscribed to" not in html


@pytest.mark.django_db
def test_profile_no_subscriptions_shows_none(client):
    owner = _make_user("sub_none")
    html = client.get(f"/user/{owner.username}/").content.decode()
    row = html[html.index("Subscriptions</strong>"):html.index("</tr>", html.index("Subscriptions</strong>"))]
    assert "None" in row
    assert "sub_none:" not in row


@pytest.mark.django_db
def test_profile_edit_link_own_only(client):
    owner = _make_user("sub_editlink")
    other = _make_user("sub_editlink_viewer", client=client)  # logged in as other
    # someone else's profile: no Edit link
    html = client.get(f"/user/{owner.username}/").content.decode()
    assert '<a href="/tag_subscription/">Edit</a>' not in html
    # owner's own profile: Edit link present
    assert client.login(username="sub_editlink", password="testpass123")
    html = client.get(f"/user/{owner.username}/").content.decode()
    assert '<a href="/tag_subscription/">Edit</a>' in html


@pytest.mark.django_db
def test_profile_subscription_strip_posts(client):
    """Each visible sub gets a 5-post strip compiled from its query."""
    owner = _make_user("sub_strip")
    TagSubscription.objects.create(user=owner, name="miku", tag_query="hatsune_miku")
    posts = [_post(["hatsune_miku", "solo"]) for _ in range(6)]
    p_other = _post(["landscape"])  # must not appear

    html = client.get(f"/user/{owner.username}/").content.decode()
    assert f'<a href="/?tags=sub:{owner.username}:miku">Tag Subscription: miku &raquo;</a>' in html
    strip = html[html.index("Tag Subscription: miku"):]
    shown = [p for p in posts if f'id="p{p.id}"' in strip]
    # capped at 5, most recent (highest id) first
    assert len(shown) == 5
    top5 = {p.id for p in posts} - {min(p.id for p in posts)}
    assert {p.id for p in shown} == top5
    assert f'id="p{p_other.id}"' not in strip
    positions = [strip.index(f'id="p{p.id}"') for p in shown]
    assert positions == sorted(positions, reverse=True)


# ---------------------------------------------------------------------------
# /tag_subscription/ management page
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_edit_page_requires_login(client):
    resp = client.get("/tag_subscription/")
    assert resp.status_code == 302
    assert resp["Location"].startswith("/login/?url=")


@pytest.mark.django_db
def test_edit_page_non_member_denied(client):
    _make_user("sub_lowly", level=LEVEL_BLOCKED, client=client)
    assert client.get("/tag_subscription/").status_code == 403


@pytest.mark.django_db
def test_edit_page_renders_rows_and_add_form(client):
    owner = _make_user("sub_manage", client=client)
    TagSubscription.objects.create(
        user=owner, name="miku", tag_query="hatsune_miku",
        is_visible_on_profile=False,
    )
    html = client.get("/tag_subscription/").content.decode()
    assert 'name="name" value="miku"' in html
    assert 'name="tag_query" value="hatsune_miku"' in html
    # hidden sub shows the Hidden option selected
    assert '<option value="0" selected>Hidden</option>' in html
    assert 'action="/tag_subscription/create/"' in html


@pytest.mark.django_db
def test_edit_page_hides_add_form_at_limit(client):
    owner = _make_user("sub_limit", client=client)
    for i in range(5):
        TagSubscription.objects.create(user=owner, name=f"s{i}", tag_query=f"tag{i}")
    html = client.get("/tag_subscription/").content.decode()
    assert 'action="/tag_subscription/create/"' not in html


@pytest.mark.django_db
def test_create_subscription(client):
    _make_user("sub_creator", client=client)
    resp = client.post("/tag_subscription/create/", {
        "name": "miku",
        "tag_query": "hatsune_miku rating:s",
        "is_visible_on_profile": "1",
    })
    assert resp.status_code == 302
    assert "notice=Tag subscription created" in unquote(resp["Location"])
    sub = TagSubscription.objects.get(user__username="sub_creator", name="miku")
    assert sub.tag_query == "hatsune_miku rating:s"
    assert sub.is_visible_on_profile is True


@pytest.mark.django_db
def test_create_requires_name(client):
    _make_user("sub_noname", client=client)
    resp = client.post("/tag_subscription/create/", {
        "name": "  ", "tag_query": "hatsune_miku",
    })
    assert resp.status_code == 200  # re-rendered with error
    assert "Subscription name is required" in resp.content.decode()
    assert not TagSubscription.objects.filter(user__username="sub_noname").exists()


@pytest.mark.django_db
def test_create_requires_query(client):
    _make_user("sub_noquery", client=client)
    resp = client.post("/tag_subscription/create/", {
        "name": "miku", "tag_query": "",
    })
    assert resp.status_code == 200
    assert "Tag query is required" in resp.content.decode()
    assert not TagSubscription.objects.filter(user__username="sub_noquery").exists()


@pytest.mark.django_db
def test_create_limit_enforced(client):
    owner = _make_user("sub_maxed", client=client)
    for i in range(5):
        TagSubscription.objects.create(user=owner, name=f"s{i}", tag_query=f"tag{i}")
    resp = client.post("/tag_subscription/create/", {"name": "s5", "tag_query": "tag5"})
    assert resp.status_code == 200
    assert "at most 5" in resp.content.decode()
    assert TagSubscription.objects.filter(user=owner).count() == 5


@pytest.mark.django_db
def test_create_duplicate_name_rejected(client):
    owner = _make_user("sub_dup", client=client)
    TagSubscription.objects.create(user=owner, name="miku", tag_query="a")
    resp = client.post("/tag_subscription/create/", {"name": "miku", "tag_query": "b"})
    assert resp.status_code == 200
    assert "already exists" in resp.content.decode()
    assert TagSubscription.objects.filter(user=owner).count() == 1


# ---------------------------------------------------------------------------
# update / delete (ownership enforced)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_update_subscription(client):
    owner = _make_user("sub_updater", client=client)
    sub = TagSubscription.objects.create(
        user=owner, name="miku", tag_query="hatsune_miku",
        is_visible_on_profile=True,
    )
    resp = client.post(f"/tag_subscription/{sub.id}/update/", {
        "name": "miku_safe",
        "tag_query": "hatsune_miku rating:s -solo",
        "is_visible_on_profile": "0",
    })
    assert resp.status_code == 302
    assert "notice=Tag subscription updated" in unquote(resp["Location"])
    sub.refresh_from_db()
    assert sub.name == "miku_safe"
    assert sub.tag_query == "hatsune_miku rating:s -solo"
    assert sub.is_visible_on_profile is False


@pytest.mark.django_db
def test_update_rejects_duplicate_name(client):
    owner = _make_user("sub_upd_dup", client=client)
    TagSubscription.objects.create(user=owner, name="a", tag_query="tag_a")
    b = TagSubscription.objects.create(user=owner, name="b", tag_query="tag_b")
    resp = client.post(f"/tag_subscription/{b.id}/update/", {
        "name": "a", "tag_query": "tag_b",
    })
    assert resp.status_code == 200
    assert "already exists" in resp.content.decode()
    b.refresh_from_db()
    assert b.name == "b"


@pytest.mark.django_db
def test_update_other_users_subscription_404(client):
    other = _make_user("sub_owner2")
    _make_user("sub_intruder", client=client)
    sub = TagSubscription.objects.create(user=other, name="x", tag_query="y")
    assert client.post(
        f"/tag_subscription/{sub.id}/update/", {"name": "zz", "tag_query": "y"}
    ).status_code == 404


@pytest.mark.django_db
def test_delete_subscription(client):
    owner = _make_user("sub_deleter", client=client)
    sub = TagSubscription.objects.create(user=owner, name="x", tag_query="y")
    resp = client.post(f"/tag_subscription/{sub.id}/delete/")
    assert resp.status_code == 302
    assert "notice=Tag subscription deleted" in unquote(resp["Location"])
    assert not TagSubscription.objects.filter(id=sub.id).exists()


@pytest.mark.django_db
def test_delete_other_users_subscription_404(client):
    other = _make_user("sub_owner3")
    _make_user("sub_intruder2", client=client)
    sub = TagSubscription.objects.create(user=other, name="x", tag_query="y")
    assert client.post(f"/tag_subscription/{sub.id}/delete/").status_code == 404


@pytest.mark.django_db
def test_mutation_views_redirect_on_get(client):
    owner = _make_user("sub_getter", client=client)
    sub = TagSubscription.objects.create(user=owner, name="x", tag_query="y")
    assert client.get("/tag_subscription/create/").status_code == 302
    assert client.get(f"/tag_subscription/{sub.id}/update/").status_code == 302
    assert client.get(f"/tag_subscription/{sub.id}/delete/").status_code == 302
