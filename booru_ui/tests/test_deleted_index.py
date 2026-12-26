"""
Tests for the deleted-posts table + new-deletions badge (Moebooru
``post#deleted_index`` / ``post#acknowledge_new_deleted_posts`` port):
the ``Flag.new_deleted_posts`` count (self/system deletions excluded,
seen-at semantics), the deleted index page (scoping, ordering, the mod
"By" column, pagination, own-list acknowledgment), the acknowledge
endpoint (JSON/HTML negotiation, anonymous no-op), and the upload-page
notice.
"""
from __future__ import annotations

import re

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from datetime import timedelta
from urllib.parse import unquote

from booru_core.models import (
    LEVEL_MEMBER,
    LEVEL_MOD,
    Flag,
    Post,
    UserProfile,
)

User = get_user_model()

pytestmark = pytest.mark.django_db


@pytest.fixture
def client():
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER) -> User:
    user = User.objects.create_user(username=username, password="pw12345!")
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _deleted_post(post_factory, owner, deleter, reason="rule 9",
                  when=None, status=Post.STATUS_DELETED) -> Post:
    """A post of ``owner`` in ``status`` with a flag row by ``deleter``
    (None = system deletion)."""
    post = post_factory(creator=owner, status=status,
                        cached_tags="fox red")
    Flag.objects.create(post=post, user=deleter, reason=reason,
                        created_at=when or timezone.now())
    return post


# ---------------------------------------------------------------------------
# Flag.new_deleted_posts — the badge count
# ---------------------------------------------------------------------------


class TestNewDeletedPosts:
    def test_anonymous_returns_zero(self, post_factory):
        assert Flag.new_deleted_posts(None) == 0

    def test_new_account_counts_all_deletions(
        self, post_factory
    ):
        # seen-at defaults to 1960 (Moebooru schema default)
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod)
        assert Flag.new_deleted_posts(owner) == 1

    def test_self_deletion_not_counted(self, post_factory):
        owner = _make_user("owner")
        _deleted_post(post_factory, owner, owner)
        assert Flag.new_deleted_posts(owner) == 0

    def test_system_deletion_not_counted(self, post_factory):
        # Moebooru ``fpd.user_id <> ?``: NULL never compares true
        owner = _make_user("owner")
        _deleted_post(post_factory, owner, None)
        assert Flag.new_deleted_posts(owner) == 0

    def test_only_own_posts_counted(self, post_factory):
        owner = _make_user("owner")
        other = _make_user("other")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, other, mod)
        assert Flag.new_deleted_posts(owner) == 0

    def test_non_deleted_status_not_counted(self, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod,
                      status=Post.STATUS_ACTIVE)
        assert Flag.new_deleted_posts(owner) == 0

    def test_deletions_before_seen_at_not_counted(self, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod,
                      when=timezone.now() - timedelta(days=2))
        owner.profile.last_deleted_post_seen_at = timezone.now() - timedelta(
            days=1)
        owner.profile.save()
        assert Flag.new_deleted_posts(owner) == 0

    def test_deletions_after_seen_at_counted(self, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod,
                      when=timezone.now() - timedelta(days=2))
        owner.profile.last_deleted_post_seen_at = timezone.now() - timedelta(
            days=1)
        owner.profile.save()
        _deleted_post(post_factory, owner, mod)
        assert Flag.new_deleted_posts(owner) == 1

    def test_undeleted_post_not_counted(self, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        post = _deleted_post(post_factory, owner, mod)
        post.status = Post.STATUS_ACTIVE  # undeleted
        post.save()
        assert Flag.new_deleted_posts(owner) == 0


# ---------------------------------------------------------------------------
# /post/deleted_index/ — the page
# ---------------------------------------------------------------------------


class TestDeletedIndexPage:
    def test_anonymous_sees_list(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        post = _deleted_post(post_factory, owner, mod, reason="test reason")
        body = client.get("/post/deleted_index/").content.decode()
        assert f'/post/{post.id}/" rel="nofollow">{post.id}' in body
        assert "test reason" in body
        assert "fox red" in body
        assert "/user/owner/" in body
        # no "By" column for non-mods
        assert ">By</th>" not in body

    def test_mod_sees_by_column(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod)
        client.login(username="mod", password="pw12345!")
        body = client.get("/post/deleted_index/").content.decode()
        assert ">By</th>" in body
        assert "/user/mod/" in body

    def test_system_deletion_shows_system(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, None)
        client.login(username="mod", password="pw12345!")
        body = re.sub(r"\s+", " ",
                      client.get("/post/deleted_index/").content.decode())
        assert "> system </td>" in body

    def test_user_id_filter(self, client, post_factory):
        owner = _make_user("owner")
        other = _make_user("other")
        mod = _make_user("mod", LEVEL_MOD)
        p1 = _deleted_post(post_factory, owner, mod, reason="owner post")
        p2 = _deleted_post(post_factory, other, mod, reason="other post")
        body = client.get(
            f"/post/deleted_index/?user_id={owner.id}").content.decode()
        assert f'/post/{p1.id}/"' in body
        assert f'/post/{p2.id}/"' not in body
        assert "owner post" in body
        assert "other post" not in body

    def test_viewing_own_list_stamps_seen_at(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod)
        client.login(username="owner", password="pw12345!")
        before = owner.profile.last_deleted_post_seen_at
        client.get(f"/post/deleted_index/?user_id={owner.id}")
        owner.profile.refresh_from_db()
        assert owner.profile.last_deleted_post_seen_at > before
        # the badge is now clear
        assert Flag.new_deleted_posts(owner) == 0

    def test_viewing_others_list_does_not_stamp(
        self, client, post_factory
    ):
        owner = _make_user("owner")
        other = _make_user("other")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, other, mod)
        client.login(username="owner", password="pw12345!")
        before = owner.profile.last_deleted_post_seen_at
        client.get(f"/post/deleted_index/?user_id={other.id}")
        owner.profile.refresh_from_db()
        assert owner.profile.last_deleted_post_seen_at == before

    def test_invalid_user_id_ignored(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        post = _deleted_post(post_factory, owner, mod)
        client.login(username="owner", password="pw12345!")
        before = owner.profile.last_deleted_post_seen_at
        resp = client.get("/post/deleted_index/?user_id=notanumber")
        assert resp.status_code == 200
        assert str(post.id) in resp.content.decode()  # unfiltered list
        owner.profile.refresh_from_db()
        assert owner.profile.last_deleted_post_seen_at == before

    def test_order_newest_deletion_first(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        now = timezone.now()
        old = _deleted_post(post_factory, owner, mod,
                            when=now - timedelta(hours=2))
        new = _deleted_post(post_factory, owner, mod, when=now)
        body = client.get("/post/deleted_index/").content.decode()
        assert body.index(f'/post/{new.id}/"') < body.index(
            f'/post/{old.id}/"')

    def test_pagination_25_per_page(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        now = timezone.now()
        for i in range(27):
            _deleted_post(post_factory, owner, mod,
                          when=now - timedelta(minutes=i))
        page1 = client.get("/post/deleted_index/").content.decode()
        assert page1.count('<tr class="') == 25
        assert 'class="current" aria-label="Page 1" aria-current="page">1</em>' in page1
        assert "next_page" in page1
        page2 = client.get("/post/deleted_index/?page=2").content.decode()
        assert page2.count('<tr class="') == 2
        assert 'class="current" aria-label="Page 2" aria-current="page">2</em>' in page2
        assert "previous_page" in page2

    def test_page_links_keep_user_id(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        for i in range(26):
            _deleted_post(post_factory, owner, mod,
                          when=timezone.now() - timedelta(minutes=i))
        body = client.get(
            f"/post/deleted_index/?user_id={owner.id}").content.decode()
        # & is HTML-escaped in the href
        assert (f"/post/deleted_index/?page=2&amp;user_id={owner.id}"
                in body)

    def test_deleted_post_without_flag_not_listed(
        self, client, post_factory
    ):
        # INNER JOIN parity: no flag row, no row in the table
        owner = _make_user("owner")
        post_factory(creator=owner, status=Post.STATUS_DELETED,
                     cached_tags="orphan")
        body = client.get("/post/deleted_index/").content.decode()
        assert "orphan" not in body

    def test_empty_list(self, client):
        resp = client.get("/post/deleted_index/")
        assert resp.status_code == 200
        assert "No deleted posts." in resp.content.decode()


# ---------------------------------------------------------------------------
# /post/acknowledge_new_deleted_posts/
# ---------------------------------------------------------------------------


class TestAcknowledge:
    def test_get_rejected_with_405(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod)
        client.login(username="owner", password="pw12345!")
        assert client.get("/post/acknowledge_new_deleted_posts/").status_code == 405
        assert client.get("/post/acknowledge_new_deleted_posts.json").status_code == 405
        owner.profile.refresh_from_db()
        assert Flag.new_deleted_posts(owner) == 1

    def test_json_path(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod)
        client.login(username="owner", password="pw12345!")
        resp = client.post("/post/acknowledge_new_deleted_posts.json")
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "message": "Success"}
        owner.profile.refresh_from_db()
        assert Flag.new_deleted_posts(owner) == 0

    def test_post_method(self, client, post_factory):
        owner = _make_user("owner")
        client.login(username="owner", password="pw12345!")
        resp = client.post("/post/acknowledge_new_deleted_posts.json")
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_accept_header_negotiation(self, client, post_factory):
        owner = _make_user("owner")
        client.login(username="owner", password="pw12345!")
        resp = client.post(
            "/post/acknowledge_new_deleted_posts/",
            HTTP_ACCEPT="application/json",
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_html_redirects_to_upload(self, client, post_factory):
        owner = _make_user("owner")
        client.login(username="owner", password="pw12345!")
        resp = client.post("/post/acknowledge_new_deleted_posts/")
        assert resp.status_code == 302
        assert unquote(resp.url) == "/upload/"

    def test_anonymous_is_a_noop(self, client):
        resp = client.post("/post/acknowledge_new_deleted_posts.json")
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "message": "Success"}

    def test_stamp_makes_new_deletions_count_again(
        self, client, post_factory
    ):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod)
        client.login(username="owner", password="pw12345!")
        assert Flag.new_deleted_posts(owner) == 1
        client.post("/post/acknowledge_new_deleted_posts.json")
        owner.profile.refresh_from_db()
        assert Flag.new_deleted_posts(owner) == 0
        _deleted_post(post_factory, owner, mod)
        assert Flag.new_deleted_posts(owner) == 1


# ---------------------------------------------------------------------------
# the upload-page notice
# ---------------------------------------------------------------------------


class TestUploadNotice:
    def _upload_body(self, client, username) -> str:
        client.login(username=username, password="pw12345!")
        return client.get("/upload/").content.decode()

    def test_no_notice_without_deletions(self, client, post_factory):
        owner = _make_user("owner")
        body = self._upload_body(client, "owner")
        assert "posts-deleted-notice" not in body

    def test_singular_notice(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod)
        body = self._upload_body(client, "owner")
        assert "One of your posts was" in body
        assert (f'/post/deleted_index/?user_id={owner.id}'
                '">recently deleted</a>' in body)
        assert "/post/acknowledge_new_deleted_posts/" in body

    def test_plural_notice(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod)
        _deleted_post(post_factory, owner, mod)
        body = self._upload_body(client, "owner")
        assert "Some of your posts were" in body
        assert "One of your posts was" not in body

    def test_self_deletion_no_notice(self, client, post_factory):
        owner = _make_user("owner")
        _deleted_post(post_factory, owner, owner)
        body = self._upload_body(client, "owner")
        assert "posts-deleted-notice" not in body

    def test_system_deletion_no_notice(self, client, post_factory):
        owner = _make_user("owner")
        _deleted_post(post_factory, owner, None)
        body = self._upload_body(client, "owner")
        assert "posts-deleted-notice" not in body

    def test_dismiss_clears_notice(self, client, post_factory):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod)
        assert "posts-deleted-notice" in self._upload_body(client, "owner")
        client.post("/post/acknowledge_new_deleted_posts/")
        assert "posts-deleted-notice" not in self._upload_body(
            client, "owner")

    def test_viewing_own_deleted_list_clears_notice(
        self, client, post_factory
    ):
        owner = _make_user("owner")
        mod = _make_user("mod", LEVEL_MOD)
        _deleted_post(post_factory, owner, mod)
        assert "posts-deleted-notice" in self._upload_body(client, "owner")
        client.get(f"/post/deleted_index/?user_id={owner.id}")
        assert "posts-deleted-notice" not in self._upload_body(
            client, "owner")
