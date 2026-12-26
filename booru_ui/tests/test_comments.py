"""
Comment contract tests (Moebooru CommentController).

Covers:
* comment#index — digest of most recently commented posts (10/page, last 6
  comments each, "Hidden N" link, deleted posts hidden from non-mods)
* comment#create — login required, member hourly quota (421),
  COMMENT_THRESHOLD bump cutoff
* comment#show / edit / update / destroy — author-or-mod permission rule
* comment#mark_as_spam — "Flag for deletion" (open, even anonymous)
* comment#search — AND full-text over the tsvector index + user: filter
* comment#moderate — janitor-only bulk approve/delete
* last_commented_at re-derivation (refresh_last_commented_at)
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from booru_core.models import (
    COMMENT_THRESHOLD,
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    MEMBER_COMMENT_LIMIT,
    Comment,
    Post,
    UserProfile,
)

User = get_user_model()


@pytest.fixture
def client():
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER, client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    profile = UserProfile.objects.get(user=user)
    profile.level = level
    profile.save(update_fields=["level"])
    if client is not None and not client.login(username=username, password="testpass123"):
        raise AssertionError(f"login failed for {username}")
    return user


@pytest.fixture
def members(client):
    """Factory: create + log in a user at a level; returns the user."""
    return lambda username="member", level=LEVEL_MEMBER: _make_user(
        username, level, client
    )


def _active_posts(n: int = 3):
    return list(Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("id")[:n])


def _post_comment(client: Client, post: Post, body: str):
    return client.post("/comment/create/", {
        "comment[post_id]": str(post.id),
        "comment[body]": body,
    })


# ---------------------------------------------------------------------------
# comment#index — digest
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_index_empty(client, seed_posts):
    html = client.get("/comment/").content.decode()
    assert "No comments." in html


@pytest.mark.django_db
def test_index_digest_shows_commented_post(client, members, seed_posts):
    user = members("patty", LEVEL_PRIVILEGED)
    posts = _active_posts(2)
    _post_comment(client, posts[0], "digest hello world")
    html = client.get("/comment/").content.decode()
    # the commented post's block is present with its comment
    assert f'id="comments-for-p{posts[0].id}"' in html
    assert "digest hello world" in html
    # the never-commented post is not in the digest
    assert f'id="comments-for-p{posts[1].id}"' not in html


def test_index_shows_inline_reply_form(client, members, seed_posts):
    """Moebooru allows replying directly on the comment index."""
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "digest hello world")
    html = client.get("/comment/").content.decode()
    # toggle link with the post's id
    assert f'id="respond-link-{post.id}"' in html
    assert (
        f'class="js-comment--show-reply-form" data-comment-post-id="{post.id}"'
        in html
    )
    # hidden inline form targeting the post
    assert f'id="reply-{post.id}"' in html
    assert f'name="comment[post_id]" value="{post.id}"' in html
    assert 'name="comment[body]"' in html
    assert 'name="comment[return_to]" value="index"' in html
    # no longer links out to the post page to reply
    assert f'href="/post/{post.id}/#comments">Reply' not in html


@pytest.mark.django_db
def test_create_from_index_redirects_to_index(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    resp = client.post("/comment/create/", {
        "comment[post_id]": str(post.id),
        "comment[body]": "replied from the index",
        "comment[return_to]": "index",
    })
    assert resp.status_code == 302
    assert resp["Location"] == "/comment/"
    c = Comment.objects.get(post=post, body="replied from the index")
    # the new comment is visible on the index
    html = client.get("/comment/").content.decode()
    assert "replied from the index" in html
    assert f'id="c{c.id}"' in html


@pytest.mark.django_db
def test_index_orders_by_last_commented_at(client, seed_posts):
    p1, p2 = _active_posts(2)
    now = timezone.now()
    Post.objects.filter(id=p1.id).update(last_commented_at=now - timedelta(days=2))
    Post.objects.filter(id=p2.id).update(last_commented_at=now - timedelta(days=1))
    Comment.objects.create(post=p1, body="older post comment")
    Comment.objects.create(post=p2, body="newer post comment")
    html = client.get("/comment/").content.decode()
    assert html.index(f'comments-for-p{p2.id}') < html.index(f'comments-for-p{p1.id}')


@pytest.mark.django_db
def test_index_hidden_count_when_more_than_six(client, seed_posts):
    post = _active_posts(1)[0]
    now = timezone.now()
    Post.objects.filter(id=post.id).update(last_commented_at=now)
    for i in range(7):
        Comment.objects.create(post=post, body=f"hidden probe {i}")
    html = client.get("/comment/").content.decode()
    assert f"Hidden</strong> <a href=\"/post/{post.id}/\">1</a>" in html
    # only the last 6 render: the oldest is omitted
    assert "hidden probe 6" in html
    assert "hidden probe 0" not in html


@pytest.mark.django_db
def test_index_deleted_post_visibility(client, members, seed_posts):
    post = _active_posts(1)[0]
    post.status = Post.STATUS_DELETED
    post.save(update_fields=["status"])
    now = timezone.now()
    Post.objects.filter(id=post.id).update(last_commented_at=now)
    Comment.objects.create(post=post, body="comment on a deleted post")

    members("member", LEVEL_MEMBER)
    html = client.get("/comment/").content.decode()
    assert f'id="comments-for-p{post.id}"' not in html

    mod_client = Client()
    _make_user("mod", LEVEL_MOD, mod_client)
    html = mod_client.get("/comment/").content.decode()
    assert f'id="comments-for-p{post.id}"' in html


@pytest.mark.django_db
def test_index_paginates_ten_posts(client, seed_posts):
    posts = _active_posts(11)
    now = timezone.now()
    for i, p in enumerate(posts):
        Comment.objects.create(post=p, body=f"page probe {i}")
        Post.objects.filter(id=p.id).update(
            last_commented_at=now - timedelta(minutes=i)
        )
    html1 = client.get("/comment/").content.decode()
    assert html1.count('id="comments-for-p') == 10
    assert 'href="/comment/?page=2"' in html1
    html2 = client.get("/comment/?page=2").content.decode()
    assert html2.count('id="comments-for-p') == 1
    assert 'href="/comment/?page=1"' in html2


@pytest.mark.django_db
def test_index_layout_matches_moebooru(client, seed_posts):
    """Moebooru comment/index.html.erb: no left sidebar, no page heading,
    threads inside #comment-list, each post a card (col2) beside its
    preview, boxed paginator below."""
    posts = _active_posts(11)  # 11 commented posts → 2 pages
    now = timezone.now()
    for i, p in enumerate(posts):
        Comment.objects.create(post=p, body=f"layout probe {i}")
        Post.objects.filter(id=p.id).update(last_commented_at=now - timedelta(minutes=i))
    html = client.get("/comment/").content.decode()
    assert 'id="comment-list"' in html
    # no sidebar (search box / tag list) and no "Comments" heading
    assert 'class="sidebar"' not in html
    assert 'id="tag-sidebar"' not in html
    assert "<h3>Comments</h3>" not in html
    # Moebooru card header info spans (posts[0] got last_commented_at=now
    # → the most recently commented → guaranteed on page 1)
    assert "<strong>Date</strong>" in html
    assert "<strong>Rating</strong>" in html
    assert f'id="post-score-{posts[0].id}"' in html
    # boxed paginator: current page as em.current
    assert '<em class="current" aria-label="Page 1" aria-current="page">1</em>' in html


@pytest.mark.django_db
def test_index_header_tags_are_type_coloured(client, members, seed_posts):
    """Moebooru wraps each header tag in a tag-type-<type> span whose link
    carries the type colour (application.less .tag-type-* rules)."""
    from booru_core.models import Tag

    members("patty", LEVEL_PRIVILEGED)
    Tag.objects.get_or_create(name="artist_someone", defaults={"tag_type": Tag.TYPE_ARTIST})
    Tag.objects.get_or_create(name="character_hero", defaults={"tag_type": Tag.TYPE_CHARACTER})
    Tag.objects.get_or_create(name="angel", defaults={"tag_type": Tag.TYPE_GENERAL})
    post = _active_posts(1)[0]
    post.cached_tags = "artist_someone character_hero angel"
    post.save(update_fields=["cached_tags"])
    _post_comment(client, post, "typed tags probe")
    html = client.get("/comment/").content.decode()
    assert (
        '<span class="tag-type-artist"><a href="/?tags=artist_someone">'
        "artist someone</a></span>" in html
    )
    assert (
        '<span class="tag-type-character"><a href="/?tags=character_hero">'
        "character hero</a></span>" in html
    )
    assert (
        '<span class="tag-type-general"><a href="/?tags=angel">'
        "angel</a></span>" in html
    )


@pytest.mark.django_db
def test_index_paginator_window_and_gap(client, seed_posts):
    """yande.re will_paginate window: first two, current ±2, last two,
    '…' gaps, plus previous_page/next_page arrows."""
    posts = _active_posts(100)  # 10 pages of 10
    now = timezone.now()
    for i, p in enumerate(posts):
        Comment.objects.create(post=p, body=f"win probe {i}")
        Post.objects.filter(id=p.id).update(last_commented_at=now - timedelta(minutes=i))
    html = client.get("/comment/?page=4").content.decode()
    assert '<em class="current" aria-label="Page 4" aria-current="page">4</em>' in html
    # first two + current ±2 + last two
    assert 'href="/comment/?page=1"' in html
    assert 'href="/comment/?page=2"' in html
    assert 'href="/comment/?page=6"' in html
    assert 'href="/comment/?page=9"' in html
    assert "href=\"/comment/?page=10\"" in html
    assert '<span class="gap" aria-hidden="true">&hellip;</span>' in html
    # pages 7 and 8 are not in the window → not linked at all
    assert html.count('href="/comment/?page=7"') == 0
    assert html.count('href="/comment/?page=8"') == 0
    # pages 3 and 5 are both in the window AND the prev/next arrows
    assert html.count('href="/comment/?page=3"') == 2
    assert 'rel="prev" href="/comment/?page=3">&#8592; Previous' in html
    assert html.count('href="/comment/?page=5"') == 2
    assert 'rel="next" href="/comment/?page=5">Next &#8594;' in html


@pytest.mark.django_db
def test_index_footer_shows_moderate_for_janitor_only(client, members, seed_posts):
    members("member", LEVEL_MEMBER)
    html = client.get("/comment/").content.decode()
    assert '/comment/moderate/' not in html

    janitor_client = Client()
    _make_user("jan", LEVEL_JANITOR, janitor_client)
    html = janitor_client.get("/comment/").content.decode()
    assert '/comment/moderate/' in html


# ---------------------------------------------------------------------------
# comment#show
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_show_page(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "show me this comment")
    c = Comment.objects.get(post=post, body="show me this comment")
    html = client.get(f"/comment/{c.id}/").content.decode()
    assert "show me this comment" in html
    assert "Return to post" in html
    assert f"/post/{post.id}/" in html


@pytest.mark.django_db
def test_show_unknown_and_deleted_are_404(client, members, seed_posts):
    assert client.get("/comment/999999/").status_code == 404
    user = members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "to be deleted")
    c = Comment.objects.get(post=post, body="to be deleted")
    c.deleted = True
    c.save(update_fields=["deleted"])
    assert client.get(f"/comment/{c.id}/").status_code == 404


# ---------------------------------------------------------------------------
# comment#create
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_create_requires_login(client, seed_posts):
    post = _active_posts(1)[0]
    resp = client.post("/comment/create/", {
        "comment[post_id]": str(post.id),
        "comment[body]": "anon?",
    })
    assert resp.status_code == 302
    assert resp["Location"].startswith("/login/?url=")
    assert Comment.objects.filter(body="anon?").count() == 0


@pytest.mark.django_db
def test_create_success_bumps_post(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    assert post.last_commented_at is None
    resp = _post_comment(client, post, "hello from a test")
    assert resp.status_code == 302
    c = Comment.objects.get(post=post, body="hello from a test")
    assert c.author_id == user.id
    assert resp["Location"] == f"/post/{post.id}/#c{c.id}"
    post.refresh_from_db()
    assert post.last_commented_at is not None
    html = client.get(f"/post/{post.id}/").content.decode()
    assert "hello from a test" in html
    assert f'id="c{c.id}"' in html


@pytest.mark.django_db
def test_create_empty_body_is_rejected(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    resp = _post_comment(client, post, "   ")
    assert resp.status_code == 302
    assert resp["Location"] == f"/post/{post.id}/#comments"
    assert Comment.objects.filter(post=post).count() == 0


@pytest.mark.django_db
def test_create_member_hourly_limit(client, members, seed_posts):
    members("patty")
    posts = _active_posts(MEMBER_COMMENT_LIMIT + 1)
    for i, post in enumerate(posts[:MEMBER_COMMENT_LIMIT]):
        resp = _post_comment(client, post, f"limit probe {i}")
        assert resp.status_code == 302, resp.content
    resp = _post_comment(client, posts[MEMBER_COMMENT_LIMIT], "one too many")
    assert resp.status_code == 421
    assert "Hourly limit exceeded" in resp.content.decode()


@pytest.mark.django_db
def test_create_privileged_exempt_from_limit(client, members, seed_posts):
    members("patty", LEVEL_PRIVILEGED)
    posts = _active_posts(MEMBER_COMMENT_LIMIT + 1)
    for i, post in enumerate(posts):
        resp = _post_comment(client, post, f"privileged {i}")
        assert resp.status_code == 302, resp.content
    assert Comment.objects.filter(author__username="patty").count() == len(posts)


@pytest.mark.django_db
def test_create_past_threshold_stops_bumping(client, members, seed_posts):
    posts = _active_posts(2)
    full, fresh = posts
    old = timezone.now() - timedelta(days=1)

    for i in range(COMMENT_THRESHOLD):
        Comment.objects.create(post=full, body=f"seed {i}")
    Post.objects.filter(id=full.id).update(last_commented_at=old)

    members("patty")
    resp = _post_comment(client, full, "the forty-first")
    assert resp.status_code == 302
    full.refresh_from_db()
    assert full.last_commented_at == old, "past-threshold post must not bump"

    resp = _post_comment(client, fresh, "fresh post comment")
    assert resp.status_code == 302
    fresh.refresh_from_db()
    assert fresh.last_commented_at is not None


# ---------------------------------------------------------------------------
# comment#edit / update
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_edit_form_renders(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "original body")
    c = Comment.objects.get(post=post, body="original body")
    html = client.get(f"/comment/{c.id}/edit/").content.decode()
    assert "Edit Comment" in html
    assert "original body" in html
    assert f"/comment/{c.id}/update/" in html


@pytest.mark.django_db
def test_update_author(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "original body")
    c = Comment.objects.get(post=post, body="original body")
    resp = client.post(f"/comment/{c.id}/update/", {"comment[body]": "edited body"})
    assert resp.status_code == 302
    assert resp["Location"] == "/comment/"
    c.refresh_from_db()
    assert c.body == "edited body"


@pytest.mark.django_db
def test_update_nonauthor_denied(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "original body")
    c = Comment.objects.get(post=post, body="original body")

    other = Client()
    _make_user("stranger", client=other)
    resp = other.post(f"/comment/{c.id}/update/", {"comment[body]": "hax"})
    assert resp.status_code == 403
    c.refresh_from_db()
    assert c.body == "original body"


@pytest.mark.django_db
def test_update_mod_allowed(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "original body")
    c = Comment.objects.get(post=post, body="original body")

    mod_client = Client()
    _make_user("mod", LEVEL_MOD, mod_client)
    resp = mod_client.post(f"/comment/{c.id}/update/", {"comment[body]": "mod edit"})
    assert resp.status_code == 302
    c.refresh_from_db()
    assert c.body == "mod edit"


@pytest.mark.django_db
def test_update_empty_body_renders_error(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "original body")
    c = Comment.objects.get(post=post, body="original body")
    resp = client.post(f"/comment/{c.id}/update/", {"comment[body]": "   "})
    assert resp.status_code == 200
    assert "Comment has no content." in resp.content.decode()
    c.refresh_from_db()
    assert c.body == "original body"


# ---------------------------------------------------------------------------
# comment#destroy (soft delete)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_delete_author(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "doom")
    c = Comment.objects.get(post=post, body="doom")
    resp = client.post(f"/comment/{c.id}/delete/")
    assert resp.status_code == 302
    assert resp["Location"] == f"/post/{post.id}/"
    c.refresh_from_db()
    assert c.deleted is True
    html = client.get(f"/post/{post.id}/").content.decode()
    assert "doom" not in html


@pytest.mark.django_db
def test_delete_nonauthor_denied(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "doom")
    c = Comment.objects.get(post=post, body="doom")

    other = Client()
    _make_user("stranger", client=other)
    resp = other.post(f"/comment/{c.id}/delete/")
    assert resp.status_code == 403
    c.refresh_from_db()
    assert c.deleted is False


@pytest.mark.django_db
def test_delete_mod_allowed_and_rederives(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    now = timezone.now()
    older = Comment.objects.create(post=post, body="older one", created_at=now - timedelta(hours=2))
    newer = Comment.objects.create(post=post, body="newer one", created_at=now - timedelta(hours=1))
    Post.objects.filter(id=post.id).update(last_commented_at=now - timedelta(hours=1))

    mod_client = Client()
    _make_user("mod", LEVEL_MOD, mod_client)
    resp = mod_client.post(f"/comment/{newer.id}/delete/")
    assert resp.status_code == 302
    post.refresh_from_db()
    assert post.last_commented_at == older.created_at


@pytest.mark.django_db
def test_delete_last_comment_clears_last_commented_at(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "only comment")
    c = Comment.objects.get(post=post, body="only comment")
    post.refresh_from_db()
    assert post.last_commented_at is not None
    client.post(f"/comment/{c.id}/delete/")
    post.refresh_from_db()
    assert post.last_commented_at is None


# ---------------------------------------------------------------------------
# comment#mark_as_spam ("Flag for deletion")
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_flag_marks_spam(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "sus comment")
    c = Comment.objects.get(post=post, body="sus comment")

    anon = Client()
    resp = anon.post(f"/comment/{c.id}/flag/")
    assert resp.status_code == 302
    assert resp["Location"] == "/comment/"
    c.refresh_from_db()
    assert c.is_spam is True


# ---------------------------------------------------------------------------
# comment#search
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_search_requires_query(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "some searchable words")
    html = client.get("/comment/search/").content.decode()
    assert "No matching comments." in html


@pytest.mark.django_db
def test_search_fulltext_and_semantics(client, members, seed_posts):
    user = members("patty")
    posts = _active_posts(2)
    Comment.objects.create(post=posts[0], author=user, body="kitten by the window")
    Comment.objects.create(post=posts[1], author=user, body="kitten in the garden")

    html = client.get("/comment/search/?query=kitten+window").content.decode()
    assert "kitten by the window" in html
    assert "kitten in the garden" not in html


@pytest.mark.django_db
def test_search_user_filter(client, members, seed_posts):
    posts = _active_posts(2)
    a = _make_user("alice_c")
    b = _make_user("bob_c")
    Comment.objects.create(post=posts[0], author=a, body="alice kitten note")
    Comment.objects.create(post=posts[1], author=b, body="bob kitten note")

    html = client.get("/comment/search/?query=user:alice_c+kitten").content.decode()
    assert "alice kitten note" in html
    assert "bob kitten note" not in html


@pytest.mark.django_db
def test_search_unknown_user_no_results(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    Comment.objects.create(post=post, author=user, body="kitten somewhere")
    html = client.get("/comment/search/?query=user:ghost_user+kitten").content.decode()
    assert "No matching comments." in html


@pytest.mark.django_db
def test_search_excludes_deleted(client, members, seed_posts):
    user = members("patty")
    post = _active_posts(1)[0]
    c = Comment.objects.create(post=post, author=user, body="deleted kitten probe")
    c.deleted = True
    c.save(update_fields=["deleted"])
    html = client.get("/comment/search/?query=deleted+kitten+probe").content.decode()
    assert "No matching comments." in html


# ---------------------------------------------------------------------------
# comment#moderate
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_moderate_requires_janitor(client, members, seed_posts):
    members("patty")
    resp = client.get("/comment/moderate/")
    assert resp.status_code == 403
    assert "Access denied." in resp.content.decode()


@pytest.mark.django_db
def test_moderate_lists_flagged(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "flagged spam probe")
    c = Comment.objects.get(post=post, body="flagged spam probe")
    c.is_spam = True
    c.save(update_fields=["is_spam"])

    janitor_client = Client()
    _make_user("jan", LEVEL_JANITOR, janitor_client)
    html = janitor_client.get("/comment/moderate/").content.decode()
    assert "Moderate Comments" in html
    assert "flagged spam probe" in html
    assert f'name="c[{c.id}]"' in html


@pytest.mark.django_db
def test_moderate_approve_clears_spam(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "approve me")
    c = Comment.objects.get(post=post, body="approve me")
    c.is_spam = True
    c.save(update_fields=["is_spam"])

    janitor_client = Client()
    _make_user("jan", LEVEL_JANITOR, janitor_client)
    resp = janitor_client.post("/comment/moderate/", {
        "c[{}]".format(c.id): "1",
        "commit": "Approve",
    })
    assert resp.status_code == 302
    c.refresh_from_db()
    assert c.is_spam is False
    assert c.deleted is False


@pytest.mark.django_db
def test_markup_renders_on_pages(client, members, seed_posts):
    """DText markup in a comment body renders on the post + comment pages."""
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "[b]bold[/b] and [i]italic[/i] and http://yande.re\n"
                                "[quote]\nquoted line\n[/quote]")
    c = Comment.objects.get(post=post)
    html = client.get(f"/post/{post.id}/").content.decode()
    assert "<strong>bold</strong>" in html
    assert "<em>italic</em>" in html
    assert '<a href="http://yande.re" rel="nofollow noopener noreferrer">http://yande.re</a>' in html
    assert "<blockquote><div>quoted line</div></blockquote>" in html
    # raw markup source never leaks into the rendered page
    assert "[b]bold[/b]" not in html
    html = client.get(f"/comment/{c.id}/").content.decode()
    assert "<strong>bold</strong>" in html


@pytest.mark.django_db
def test_markup_xss_is_escaped(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "<script>alert(1)</script> [b]<img src=x onerror=alert(1)>[/b]")
    html = client.get(f"/post/{post.id}/").content.decode()
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    assert "<img src=x" not in html


@pytest.mark.django_db
def test_moderate_delete_soft_deletes(client, members, seed_posts):
    members("patty")
    post = _active_posts(1)[0]
    _post_comment(client, post, "delete me spam")
    c = Comment.objects.get(post=post, body="delete me spam")
    c.is_spam = True
    c.save(update_fields=["is_spam"])
    post.refresh_from_db()
    assert post.last_commented_at is not None

    janitor_client = Client()
    _make_user("jan", LEVEL_JANITOR, janitor_client)
    resp = janitor_client.post("/comment/moderate/", {
        "c[{}]".format(c.id): "1",
        "commit": "Delete",
    })
    assert resp.status_code == 302
    c.refresh_from_db()
    assert c.deleted is True
    post.refresh_from_db()
    assert post.last_commented_at is None


@pytest.mark.django_db
def test_legacy_comments_url_redirects_to_singular(client, db):
    # Moebooru serves the comment index at /comment (bots scrape the
    # singular); the legacy /comments/ 302s with the query string preserved.
    resp = client.get("/comments/?page=2")
    assert resp.status_code == 302
    assert resp["Location"] == "/comment/?page=2"
    resp = client.get("/comments/")
    assert resp.status_code == 302
    assert resp["Location"] == "/comment/"


# ---------------------------------------------------------------------------
# comment#index — bounded per-post comment load
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_index_bounded_comment_load(client, seed_posts, monkeypatch):
    """A post with many comments must not drag them all into the index
    page: the per-post fetch is server-side LIMIT-ed to
    COMMENT_RECENT_SHOWN rows (the old code loaded every comment of every
    listed post in one unbounded query)."""
    from booru_ui import views as ui_views

    post = _active_posts(1)[0]
    Post.objects.filter(id=post.id).update(last_commented_at=timezone.now())
    for i in range(15):
        Comment.objects.create(post=post, body=f"cap probe {i}")

    rows_fetched: list[int] = []
    real_manager = Comment.objects

    class _QSProxy:
        def __init__(self, qs):
            self._qs = qs

        def select_related(self, *a, **k):
            return _QSProxy(self._qs.select_related(*a, **k))

        def order_by(self, *a, **k):
            return _QSProxy(self._qs.order_by(*a, **k))

        def values(self, *a, **k):
            return _QSProxy(self._qs.values(*a, **k))

        def annotate(self, *a, **k):
            return _QSProxy(self._qs.annotate(*a, **k))

        def values_list(self, *a, **k):
            return list(self._qs.values_list(*a, **k))

        def __getitem__(self, sl):
            rows = list(self._qs[sl])
            rows_fetched.append(len(rows))
            return rows

        def __iter__(self):
            rows = list(self._qs)
            rows_fetched.append(len(rows))
            return iter(rows)

        def count(self):
            return self._qs.count()

    class _ManagerProxy:
        def filter(self, *a, **k):
            return _QSProxy(real_manager.filter(*a, **k))

    monkeypatch.setattr(ui_views.Comment, "objects", _ManagerProxy())
    html = client.get("/comment/").content.decode()
    # newest 6 shown, oldest hidden
    assert "cap probe 14" in html
    assert "cap probe 0" not in html
    # no comment fetch ever returned more than the per-post cap
    assert rows_fetched, "the index never fetched comments"
    assert max(rows_fetched) <= 6
