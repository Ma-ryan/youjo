"""
Regression tests for Moebooru UI parity fixes & modernisations (Phases 1–3).
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_CONTRIBUTOR,
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    Artist,
    Comment,
    Dmail,
    ForumPost,
    Inline,
    InlineImage,
    JobTask,
    Pool,
    Post,
    PostHistory,
    PostVote,
    Tag,
    UserProfile,
    UserRecord,
)

User = get_user_model()
pytestmark = pytest.mark.django_db

PASSWORD = "testpass123"


@pytest.fixture
def client(db):
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER, client: Client | None = None):
    user = User.objects.create_user(username=username, password=PASSWORD)
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    if client is not None:
        assert client.login(username=username, password=PASSWORD)
    return user


def _make_post(creator=None, tags: list[str] | None = None, **kw) -> Post:
    tags = sorted(tags or ["tag_one"])
    defaults = dict(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=4096,
        width=1600,
        height=1200,
        sample_width=1200,
        sample_height=900,
        preview_width=150,
        preview_height=112,
        status=Post.STATUS_ACTIVE,
        rating="s",
        cached_tags=" ".join(tags),
        tag_array=tags,
        creator=creator,
    )
    defaults.update(kw)
    return Post.objects.create(**defaults)


# ---------------------------------------------------------------------------
# Phase 1: Global shell, CSS, context processors
# ---------------------------------------------------------------------------


def test_action_post_show_only_on_post_detail(client):
    post = _make_post()
    detail_html = client.get(f"/post/{post.id}/").content.decode()
    assert "action-post-show" in detail_html

    for path in ("/post/similar/", "/post/popular_recent/", "/post/deleted_index/"):
        html = client.get(path).content.decode()
        assert "action-post-show" not in html, f"unexpected action-post-show on {path}"


def test_title_tags_preserves_underscores(client):
    _make_post(tags=["hatsune_miku"])
    html = client.get("/?tags=hatsune_miku").content.decode()
    assert '<a href="/?tags=hatsune_miku">hatsune miku</a>' in html


def test_global_shell_opensearch_atom_search_id_and_login_popup(client):
    html = client.get("/").content.decode()
    assert 'type="application/opensearchdescription+xml"' in html
    assert 'href="/opensearch.xml"' in html
    assert 'type="application/atom+xml"' in html
    assert 'id="tags"' in html
    assert 'id="login-container"' in html


def test_style_css_parity_rules():
    css = Path("booru_ui/static/booru_ui/css/style.css").read_text()
    assert "max-width: 500px" not in css
    assert ".is-fullsize" in css
    assert "a.original-file-changed#highres-show" in css
    assert "ul#similar-results" in css
    assert "ul.post-list-posts" in css
    assert "table tr.selected" in css
    assert "div#paginator a.arrow" not in css


# ---------------------------------------------------------------------------
# Phase 2 & 3: Posts (index, show, random, reparent, moderate, similar, JSON)
# ---------------------------------------------------------------------------


def test_index_has_mode_menu_tag_script_hover_and_quick_edit(client):
    _make_user("idx_priv", LEVEL_PRIVILEGED, client=client)
    _make_post(tags=["solo"])
    html = client.get("/").content.decode()
    assert 'id="mode"' in html
    assert 'id="tag-script"' in html
    assert 'id="index-hover-overlay"' in html
    assert 'id="quick-edit"' in html


def test_post_random_redirects_to_active_post(client):
    assert client.get("/post/random/").status_code == 302
    post = _make_post()
    resp = client.get("/post/random/")
    assert resp.status_code == 302
    assert resp["Location"] == f"/post/{post.id}/"


def test_post_reparent_updates_parent_and_returns_json(client):
    _make_user("reparent_contrib", LEVEL_CONTRIBUTOR, client=client)
    p1 = _make_post(tags=["parent_tag"])
    p2 = _make_post(tags=["child_tag"], parent=p1)
    resp = client.post(
        f"/post/{p2.id}/reparent/",
        {},
        HTTP_ACCEPT="application/json",
    )
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    p1.refresh_from_db()
    p2.refresh_from_db()
    assert p2.parent_id is None
    assert p1.parent_id == p2.id


def test_post_moderate_lists_pending_and_flagged_and_batch_approves(client):
    _make_user("mod_jan", LEVEL_JANITOR, client=client)
    pending = _make_post(status=Post.STATUS_PENDING, tags=["pend_tag"])
    flagged = _make_post(status=Post.STATUS_FLAGGED, tags=["flag_tag"])

    html = client.get("/post/moderate/").content.decode()
    assert f"#{pending.id}" in html or f"/post/{pending.id}/" in html
    assert f"#{flagged.id}" in html or f"/post/{flagged.id}/" in html

    resp = client.post(
        "/post/moderate/",
        {f"ids[{pending.id}]": "1", f"ids[{flagged.id}]": "1", "commit": "Approve"},
    )
    assert resp.status_code == 302
    pending.refresh_from_db()
    flagged.refresh_from_db()
    assert pending.status == Post.STATUS_ACTIVE
    assert flagged.status == Post.STATUS_ACTIVE


def test_post_flag_and_approve_json_responses(client):
    _make_user("json_jan", LEVEL_JANITOR, client=client)
    post = _make_post()
    r1 = client.post(
        f"/post/{post.id}/flag/",
        {"reason": "duplicate"},
        HTTP_ACCEPT="application/json",
    )
    assert r1.status_code == 200
    assert r1.json()["success"] is True
    post.refresh_from_db()
    assert post.status == Post.STATUS_FLAGGED

    r2 = client.post(
        f"/post/{post.id}/approve/",
        HTTP_ACCEPT="application/json",
    )
    assert r2.status_code == 200
    assert r2.json()["success"] is True
    post.refresh_from_db()
    assert post.status == Post.STATUS_ACTIVE


def test_post_similar_renders_grid_and_duplicate_banner(client):
    _make_user("sim_priv", LEVEL_PRIVILEGED, client=client)
    p1 = _make_post(image_hash=0x123456789ABCDEF0)
    _make_post(image_hash=0x123456789ABCDEF0)
    html = client.get(f"/post/similar/?id={p1.id}").content.decode()
    assert 'id="similar-results"' in html
    assert 'id="duplicate"' in html
    assert 'id="mode"' in html
    assert 'id="quick-edit"' in html


def test_post_detail_renders_reparent_pool_select_and_no_bump(client):
    _make_user("detail_mem", LEVEL_MEMBER, client=client)
    post = _make_post()
    html = client.get(f"/post/{post.id}/").content.decode()
    assert "js-pool-select" in html
    assert "Post without bumping" in html
    assert "/post/random/" in html


# ---------------------------------------------------------------------------
# Comments, History, Pools
# ---------------------------------------------------------------------------


def test_comment_index_and_show_parity(client):
    user = _make_user("comm_mem", LEVEL_MEMBER, client=client)
    post = _make_post(creator=user, tags=["alpha", "beta"], last_commented_at=timezone.now())
    c = Comment.objects.create(post=post, author=user, body="nice art")

    html = client.get("/comment/").content.decode()
    assert 'data-tags="alpha beta rating:s status:active"' in html
    assert "standard-vote-widget" in html
    assert f'data-comment-id="{c.id}"' in html
    assert f'data-post-id="{post.id}"' in html

    show_html = client.get(f"/comment/{c.id}/").content.decode()
    assert 'action="/comment/create/"' in show_html


def test_history_tags_filter_and_preview_attrs(client):
    user = _make_user("hist_mem", LEVEL_MEMBER, client=client)
    post = _make_post(creator=user, tags=["hist_tag"])
    PostHistory.objects.create(post=post, user=user, tags="hist_tag", tags_previous="")
    tag = Tag.objects.create(name="hist_tag", tag_type=Tag.TYPE_ARTIST)

    html = client.get("/history/").content.decode()
    assert "type%3Atags" in html
    assert "data-preview-url=" in html

    resp = client.get(f"/history/?search=tag:{tag.id}")
    assert resp.status_code == 200
    assert client.get("/history/?search=type:tags").status_code == 200


def test_pool_select_atom_and_browse_mode(client):
    user = _make_user("pool_mem", LEVEL_MEMBER, client=client)
    post = _make_post(creator=user)
    pool = Pool.objects.create(name="My_Pool", creator=user, is_public=True)

    sel = client.get(f"/pool/select/?post_id={post.id}")
    assert sel.status_code == 200
    assert "My Pool" in sel.content.decode()

    atom = client.get("/pool.atom")
    assert atom.status_code == 200
    assert "application/atom+xml" in atom["Content-Type"]
    assert "My Pool" in atom.content.decode()

    browse = client.get(f"/pool/{pool.id}/?browse_mode=1").content.decode()
    assert "pool-browse-mode" in browse


# ---------------------------------------------------------------------------
# Tags, Wiki, Forum, Notes
# ---------------------------------------------------------------------------


def test_tag_autocomplete_and_standalone_edit(client):
    _make_user("tag_mem", LEVEL_MEMBER, client=client)
    tag = Tag.objects.create(name="hatsune_miku", tag_type=Tag.TYPE_GENERAL, post_count=10)

    ac = client.get("/tag/autocomplete_name.json?term=hats")
    assert ac.status_code == 200
    assert "hatsune_miku" in ac.json()

    assert client.get("/tag/edit/").status_code == 200
    resp = client.post(
        "/tag/edit/",
        {"tag[name]": "hatsune_miku", "tag[tag_type]": str(Tag.TYPE_CHARACTER), "tag[is_ambiguous]": "1"},
    )
    assert resp.status_code == 302
    tag.refresh_from_db()
    assert tag.tag_type == Tag.TYPE_CHARACTER
    assert tag.ambiguous is True


def test_wiki_show_artist_mass_edit_and_empty_notice(client):
    _make_user("wiki_mod", LEVEL_MOD, client=client)
    Artist.objects.create(name="solo_painter", urls="https://painter.example")
    html = client.get("/wiki/show/?title=solo_painter").content.decode()
    assert "No page currently exists." not in html
    assert "/tag/mass_edit/" in html


def test_forum_search_with_reply_shows_parent_topic(client):
    user = _make_user("forum_mem", LEVEL_MEMBER, client=client)
    topic = ForumPost.objects.create(creator=user, title="Root Topic", body="opening text")
    reply = ForumPost.objects.create(
        creator=user, parent=topic, title="", body="unique_needle_reply_token"
    )
    resp = client.get("/forum/search/?query=unique_needle_reply_token")
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "Root Topic" in html
    assert f"/forum/{reply.id}/" in html


def test_note_index_empty_state_and_blacklist_hooks(client):
    html = client.get("/note/").content.decode()
    assert '<ul id="post-list-posts">' in html
    assert "Nobody here but us chickens!" in html


# ---------------------------------------------------------------------------
# Accounts, Settings, API key, My Tags, Records, Dmail, Inline, Jobs, Help
# ---------------------------------------------------------------------------


def test_settings_api_key_and_my_tags(client):
    user = _make_user("api_user", LEVEL_MEMBER, client=client)

    resp = client.get("/settings/api/")
    assert resp.status_code == 200
    body = resp.content.decode()
    user.profile.refresh_from_db()
    key1 = user.profile.api_key
    assert len(key1) >= 20
    assert key1 in body
    assert 'class="sidebar-menu__item current-menu"><a href="/settings/api/">API</a>' in body

    reset = client.post("/settings/api/")
    assert reset.status_code == 302
    user.profile.refresh_from_db()
    assert user.profile.api_key != key1

    save = client.post(
        "/user/settings/",
        {
            "user[blacklisted_tags]": "guro",
            "user[my_tags]": "solo 1girl highres",
            "user[show_samples]": "on",
        },
    )
    assert save.status_code == 200
    user.profile.refresh_from_db()
    assert user.profile.my_tags == "solo 1girl highres"
    assert save.cookies["my_tags"].value == "solo 1girl highres"


def test_user_profile_parity_links_and_no_duplicate_list_id(client):
    inviter = _make_user("prof_inviter", LEVEL_JANITOR, client=client)
    member = _make_user("prof_member", LEVEL_MEMBER)
    UserProfile.objects.filter(user=member).update(invited_by=inviter)
    invitee = _make_user("prof_invitee", LEVEL_MEMBER)
    UserProfile.objects.filter(user=invitee).update(invited_by=member)

    circle_tag = Tag.objects.create(name="fav_circle", tag_type=Tag.TYPE_CIRCLE)
    p = _make_post(tags=[circle_tag.name])
    PostVote.objects.create(post=p, user=member, score=3)

    html = client.get(f"/user/{member.username}/").content.decode()
    assert f'/post/deleted_index/?user_id={member.id}' in html
    assert f'/comment/search/?query=user:{member.username}' in html
    assert "Invited By" in html and "prof_inviter" in html
    assert "Recent Invites" in html and "prof_invitee" in html
    assert "Favorite Circles" in html and "fav circle" in html
    assert 'id="post-list-posts"' not in html
    assert 'class="post-list-posts"' in html
    assert f'/user/invites/?name={member.username}' in html


def test_user_record_pagination_url_and_row_classes(client):
    priv = _make_user("ur_priv", LEVEL_PRIVILEGED)
    target = _make_user("ur_target", LEVEL_MEMBER)
    for i in range(26):
        UserRecord.objects.create(
            user=target, record_by=priv, is_positive=(i % 2 == 0), comment=f"rec {i}"
        )
    html = client.get("/user_record/").content.decode()
    assert "/user_record/&amp;page=" not in html
    assert "/user_record/?page=2" in html
    assert "positive-record" in html
    assert "negative-record" in html


def test_dmail_mark_all_read_link_and_respond_data(client):
    sender = _make_user("dm_sender")
    recip = _make_user("dm_recip", client=client)
    dm = Dmail.objects.create(sender=sender, to=recip, title="Hello", body="Body text")

    inbox = client.get("/dmail/inbox/").content.decode()
    assert '<a href="/dmail/mark_all_read/">Mark all read</a>' in inbox

    show = client.get(f"/dmail/{dm.id}/").content.decode()
    assert 'data-dmail-name="dm_sender"' in show
    assert 'data-dmail-title="Hello"' in show
    assert 'data-dmail-body="Body text"' in show


def test_inline_edit_csrf_token_and_readonly_view(client):
    owner = _make_user("inl_owner", client=client)
    inline = Inline.objects.create(user=owner, description="Check *bold* text")
    img = InlineImage.objects.create(
        inline=inline,
        sequence=1,
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        width=200,
        height=150,
        description="first panel",
    )

    owner_html = client.get(f"/inline/{inline.id}/edit/").content.decode()
    form_chunk = owner_html.split(f'id="delete-image-{img.id}"')[1].split("</form>")[0]
    assert "csrfmiddlewaretoken" in form_chunk
    assert 'cols="40" rows="5"' in owner_html

    anon_html = Client().get(f"/inline/{inline.id}/edit/").content.decode()
    assert "first panel" in anon_html
    assert "Check" in anon_html


def test_job_task_destroy_admin_only(client):
    task = JobTask.objects.create(task_type="periodic_maintenance", data={"next_run": 0})
    _make_user("jt_mem", LEVEL_MEMBER, client=client)
    assert client.post(f"/job_task/{task.id}/destroy/").status_code == 403
    assert JobTask.objects.filter(id=task.id).exists()

    _make_user("jt_adm", LEVEL_ADMIN, client=client)
    resp = client.post(f"/job_task/{task.id}/destroy/")
    assert resp.status_code == 302
    assert not JobTask.objects.filter(id=task.id).exists()


def test_opensearch_and_literal_help_routes(client):
    os_resp = client.get("/opensearch.xml")
    assert os_resp.status_code == 200
    assert "application/opensearchdescription+xml" in os_resp["Content-Type"]
    assert "?tags={searchTerms}" in os_resp.content.decode()

    r_alias = client.get("/help/tag_aliases")
    assert r_alias.status_code == 302 and r_alias["Location"] == "/help/alias"

    r_impl = client.get("/help/tag_implications")
    assert r_impl.status_code == 302 and r_impl["Location"] == "/help/implication"

    assert client.get("/help/mass_tag_edit").status_code == 200
    assert client.get("/help/tag_scripts").status_code == 200
