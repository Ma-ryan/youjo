"""
Tests for bulk post updates (Moebooru ``post#update_batch`` port) and the
pool metadata transfer page (``pool#transfer_metadata`` — the endpoint's
HTML consumer): payload parsing, the per-field permission rules (parity
with post#update), parent tracking in the response set, the HTML
redirect / JSON negotiation, and the transfer preview (pairing, computed
tag strings, truncation) plus the form round-trip.
"""
from __future__ import annotations

import json
import re
from urllib.parse import unquote

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_CONTRIBUTOR,
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    Pool,
    PoolPost,
    Post,
    UserProfile,
)

User = get_user_model()


@pytest.fixture
def client(db):
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER) -> User:
    user = User.objects.create_user(username=username, password="pw12345!")
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _post(**kw) -> Post:
    defaults = dict(
        file_size=1024,
        width=100,
        height=100,
        file_ext="jpg",
        status=Post.STATUS_ACTIVE,
    )
    defaults.update(kw)
    if "tags" in defaults:
        tags = defaults.pop("tags")
        defaults["tag_array"] = tags
        defaults["cached_tags"] = " ".join(tags)
    if "md5" not in defaults:
        import uuid

        defaults["md5"] = uuid.uuid4().hex
    return Post.objects.create(**defaults)


def _pool(name: str, posts: list[Post], creator=None) -> Pool:
    if creator is None:
        creator = _make_user(f"poolowner_{name}")
    pool = Pool.objects.create(name=name, creator=creator)
    for i, p in enumerate(posts):
        PoolPost.objects.create(pool=pool, post=p, sequence=str(i))
    return pool


def _batch_post(client, post_id: int, **fields):
    data = {}
    for field, value in fields.items():
        data[f"post[{post_id}][{field}]"] = value
    return client.post("/post/update_batch/", data)


# ---------------------------------------------------------------------------
# Permissions (Moebooru: update_batch is member_only; transfer_metadata
# is contributor_only)
# ---------------------------------------------------------------------------


class TestPermissions:
    def test_anonymous_redirected(self, client, db):
        resp = client.post("/post/update_batch/")
        assert resp.status_code == 302
        assert resp.url.startswith("/login/")

    def test_member_can_update(self, client, db):
        _make_user("m")
        p = _post(tags=["a"])
        assert client.login(username="m", password="pw12345!")
        resp = _batch_post(client, p.id, tags="b c")
        assert resp.status_code == 302
        p.refresh_from_db()
        assert p.tag_list == ["b", "c"]

    def test_transfer_metadata_levels(self, client, db):
        _make_user("m")
        _make_user("c", LEVEL_CONTRIBUTOR)
        pool = _pool("p1", [_post()])

        assert client.get(f"/pool/transfer_metadata/?to={pool.id}").status_code == 302
        assert client.login(username="m", password="pw12345!")
        assert client.get(f"/pool/transfer_metadata/?to={pool.id}").status_code == 403
        assert client.login(username="c", password="pw12345!")
        assert client.get(f"/pool/transfer_metadata/?to={pool.id}").status_code == 200

    def test_pool_page_shows_transfer_link_for_contributor(self, client, db):
        _make_user("m")
        _make_user("c", LEVEL_CONTRIBUTOR)
        pool = _pool("p1", [_post()])
        assert client.login(username="m", password="pw12345!")
        assert "Transfer" not in client.get(f"/pool/{pool.id}/").content.decode()
        assert client.login(username="c", password="pw12345!")
        body = client.get(f"/pool/{pool.id}/").content.decode()
        assert f'href="/pool/transfer_metadata/?to={pool.id}"' in body


# ---------------------------------------------------------------------------
# post#update_batch — field application (post#update permission parity)
# ---------------------------------------------------------------------------


class TestFields:
    def test_tags_replaced(self, client, db):
        _make_user("m")
        p = _post(tags=["a", "b"])
        assert client.login(username="m", password="pw12345!")
        # note: bare "e" would be a rating metatag, not a tag
        resp = _batch_post(client, p.id, tags="c d fox")
        assert resp.status_code == 302
        assert "notice=Posts" in unquote(resp.url)
        p.refresh_from_db()
        assert p.tag_list == ["c", "d", "fox"]

    def test_empty_tags_become_tagme(self, client, db):
        _make_user("m")
        p = _post(tags=["a"])
        assert client.login(username="m", password="pw12345!")
        _batch_post(client, p.id, tags="")
        p.refresh_from_db()
        assert p.tag_list == ["tagme"]

    def test_rating_change_and_lock_rules(self, client, db):
        _make_user("m")
        creator = _make_user("creator")
        _make_user("mod", LEVEL_MOD)
        p = _post(tags=["a"], rating="q", is_rating_locked=True, creator=creator)
        assert client.login(username="m", password="pw12345!")
        _batch_post(client, p.id, rating="e")
        p.refresh_from_db()
        assert p.rating == "q"  # locked: plain member ignored

        assert client.login(username="creator", password="pw12345!")
        _batch_post(client, p.id, rating="e")
        p.refresh_from_db()
        assert p.rating == "e"  # creator allowed

        p.rating = "s"
        p.save(update_fields=["rating"])
        assert client.login(username="mod", password="pw12345!")
        _batch_post(client, p.id, rating="q")
        p.refresh_from_db()
        assert p.rating == "q"  # mod allowed

    def test_invalid_rating_ignored(self, client, db):
        _make_user("m")
        p = _post(rating="q")
        assert client.login(username="m", password="pw12345!")
        _batch_post(client, p.id, rating="x")
        p.refresh_from_db()
        assert p.rating == "q"

    def test_deleted_post_locked_for_non_mods(self, client, db):
        _make_user("m")
        _make_user("mod", LEVEL_MOD)
        p = _post(tags=["a"], status=Post.STATUS_DELETED)
        assert client.login(username="m", password="pw12345!")
        _batch_post(client, p.id, tags="b", rating="e", source="x")
        p.refresh_from_db()
        assert p.tag_list == ["a"] and p.rating == "q" and p.source == ""

        assert client.login(username="mod", password="pw12345!")
        _batch_post(client, p.id, tags="b")
        p.refresh_from_db()
        assert p.tag_list == ["b"]

    def test_is_held_janitor_only(self, client, db):
        _make_user("m")
        janitor = _make_user("jan", LEVEL_JANITOR)
        p = _post()
        assert client.login(username="m", password="pw12345!")
        _batch_post(client, p.id, is_held="true")
        p.refresh_from_db()
        assert p.is_held is False  # non-creator member: skipped

        assert client.login(username="jan", password="pw12345!")
        _batch_post(client, p.id, is_held="true")
        p.refresh_from_db()
        assert p.is_held is True

        _batch_post(client, p.id, is_held="false")
        p.refresh_from_db()
        assert p.is_held is False

    def test_lock_flags_privileged_only(self, client, db):
        _make_user("m")
        priv = _make_user("priv", LEVEL_PRIVILEGED)
        p = _post()
        assert client.login(username="m", password="pw12345!")
        _batch_post(client, p.id, is_note_locked="on", is_rating_locked="on")
        p.refresh_from_db()
        assert p.is_note_locked is False and p.is_rating_locked is False

        assert client.login(username="priv", password="pw12345!")
        _batch_post(client, p.id, is_note_locked="on", is_rating_locked="on")
        p.refresh_from_db()
        assert p.is_note_locked is True and p.is_rating_locked is True

    def test_source_and_shown(self, client, db):
        _make_user("m")
        p = _post(is_shown_in_index=True)
        assert client.login(username="m", password="pw12345!")
        _batch_post(client, p.id, source="http://origin.example/9",
                    is_shown_in_index="off")
        p.refresh_from_db()
        assert p.source == "http://origin.example/9"
        assert p.is_shown_in_index is False

    def test_parent_id(self, client, db):
        _make_user("m")
        parent = _post()
        child = _post()
        other = _post(status=Post.STATUS_DELETED)
        assert client.login(username="m", password="pw12345!")
        _batch_post(client, child.id, parent_id=str(parent.id))
        child.refresh_from_db()
        assert child.parent_id == parent.id
        # deleted posts cannot become parents
        _batch_post(client, child.id, parent_id=str(other.id))
        child.refresh_from_db()
        assert child.parent_id is None

    def test_unknown_id_and_field_ignored(self, client, db):
        _make_user("m")
        p = _post(tags=["a"])
        assert client.login(username="m", password="pw12345!")
        data = {
            "post[999999][tags]": "ghost",
            f"post[{p.id}][bogus_field]": "x",
            f"post[{p.id}][tags]": "b",
        }
        resp = client.post("/post/update_batch/", data)
        assert resp.status_code == 302
        p.refresh_from_db()
        assert p.tag_list == ["b"]

    def test_old_tags_accepted_but_ignored(self, client, db):
        # the transfer form posts old_tags hidden fields (Moebooru form
        # parity) — like post#update they do not change behaviour
        _make_user("m")
        p = _post(tags=["a", "b"])
        assert client.login(username="m", password="pw12345!")
        resp = _batch_post(client, p.id, tags="c", old_tags="a b")
        assert resp.status_code == 302
        p.refresh_from_db()
        assert p.tag_list == ["c"]


# ---------------------------------------------------------------------------
# Metatags inside batch tag strings + parent tracking in the response
# ---------------------------------------------------------------------------


class TestMetatagsAndResponse:
    def test_child_metatag_links_parent(self, client, db):
        _make_user("m")
        to = _post(tags=["a"])
        src = _post(tags=["b"])
        assert client.login(username="m", password="pw12345!")
        resp = _batch_post(client, to.id, tags=f"a b child:{src.id}")
        assert resp.status_code == 302
        src.refresh_from_db()
        to.refresh_from_db()
        assert src.parent_id == to.id
        assert "child" not in to.tag_list  # metatag, not a stored tag

    def test_rating_metatag_in_tags(self, client, db):
        _make_user("m")
        p = _post(tags=["a"], rating="q")
        assert client.login(username="m", password="pw12345!")
        _batch_post(client, p.id, tags="a rating:e")
        p.refresh_from_db()
        assert p.rating == "e"

    def test_json_response_shape(self, client, db):
        _make_user("m")
        p = _post(tags=["a"])
        assert client.login(username="m", password="pw12345!")
        resp = client.post(
            "/post/update_batch.json",
            {f"post[{p.id}][tags]": "b"},
            HTTP_ACCEPT="application/json",
        )
        assert resp.status_code == 200
        body = json.loads(resp.content)
        assert body["success"] is True
        assert body["message"] == "Posts updated"
        posts = body["posts"]
        assert [x["id"] for x in posts] == [p.id]
        assert posts[0]["tags"] == "b"

    def test_html_json_negotiation(self, client, db):
        _make_user("m")
        p = _post(tags=["a"])
        assert client.login(username="m", password="pw12345!")
        # Accept header on the plain path
        resp = client.post(
            "/post/update_batch/",
            {f"post[{p.id}][tags]": "b"},
            HTTP_ACCEPT="application/json",
        )
        assert resp.status_code == 200
        assert json.loads(resp.content)["success"] is True
        # default (no Accept): redirect
        p.refresh_from_db()
        resp = _batch_post(client, p.id, tags="c")
        assert resp.status_code == 302

    def test_parent_change_adds_parents_to_response(self, client, db):
        _make_user("m")
        parent_a = _post()
        parent_b = _post()
        child = _post(parent=parent_a)
        assert client.login(username="m", password="pw12345!")
        resp = client.post(
            "/post/update_batch.json",
            {f"post[{child.id}][parent_id]": str(parent_b.id)},
            HTTP_ACCEPT="application/json",
        )
        body = json.loads(resp.content)
        ids = sorted(x["id"] for x in body["posts"])
        assert ids == sorted([child.id, parent_a.id, parent_b.id])
        child.refresh_from_db()
        assert child.parent_id == parent_b.id


# ---------------------------------------------------------------------------
# The url redirect param (HTML consumers)
# ---------------------------------------------------------------------------


class TestRedirectUrl:
    def test_redirects_to_url_with_notice(self, client, db):
        _make_user("m")
        p = _post()
        assert client.login(username="m", password="pw12345!")
        data = {
            f"post[{p.id}][tags]": "x",
            "url": "/pool/7/?page=2",
        }
        resp = client.post("/post/update_batch/", data)
        assert resp.status_code == 302
        assert unquote(resp.url) == "/pool/7/?page=2&notice=Posts updated"

    def test_default_redirect_is_index(self, client, db):
        _make_user("m")
        p = _post()
        assert client.login(username="m", password="pw12345!")
        resp = _batch_post(client, p.id, tags="x")
        assert unquote(resp.url) == "/?notice=Posts updated"

    def test_absolute_url_rejected(self, client, db):
        _make_user("m")
        p = _post()
        assert client.login(username="m", password="pw12345!")
        data = {f"post[{p.id}][tags]": "x", "url": "https://evil.example/"}
        resp = client.post("/post/update_batch/", data)
        assert unquote(resp.url) == "/?notice=Posts updated"

    def test_no_entries_still_succeeds(self, client, db):
        _make_user("m")
        assert client.login(username="m", password="pw12345!")
        resp = client.post("/post/update_batch/", {"unrelated": "1"})
        assert resp.status_code == 302


# ---------------------------------------------------------------------------
# pool#transfer_metadata — the preview page
# ---------------------------------------------------------------------------


class TestTransferPage:
    def test_from_form_without_from(self, client, db):
        _make_user("c", LEVEL_CONTRIBUTOR)
        pool = _pool("target", [_post()])
        assert client.login(username="c", password="pw12345!")
        body = client.get(
            f"/pool/transfer_metadata/?to={pool.id}"
        ).content.decode()
        assert 'name="from"' in body
        assert f'name="to" value="{pool.id}"' in body
        assert "Transfer from pool number:" in body
        assert 'name="files[]"' not in body

    def test_unknown_to_is_404(self, client, db):
        _make_user("c", LEVEL_CONTRIBUTOR)
        assert client.login(username="c", password="pw12345!")
        assert client.get("/pool/transfer_metadata/?to=99999").status_code == 404

    def test_unknown_from_is_404(self, client, db):
        _make_user("c", LEVEL_CONTRIBUTOR)
        pool = _pool("target", [_post()])
        assert client.login(username="c", password="pw12345!")
        assert client.get(
            f"/pool/transfer_metadata/?to={pool.id}&from=99999"
        ).status_code == 404

    def _two_pools(self):
        # from pool: a1, a2 ; to pool: b1, b2 (same order)
        a1 = _post(tags=["alpha"], rating="q", is_shown_in_index=True)
        a2 = _post(tags=["beta"], rating="s", is_shown_in_index=False)
        b1 = _post(tags=["old1"], rating="s", is_shown_in_index=False)
        b2 = _post(tags=["old2"], rating="q", is_shown_in_index=True)
        from_pool = _pool("src", [a1, a2])
        to_pool = _pool("dst", [b1, b2])
        return a1, a2, b1, b2, from_pool, to_pool

    def test_preview_pairs_and_computed_tags(self, client, db):
        _make_user("c", LEVEL_CONTRIBUTOR)
        a1, a2, b1, b2, from_pool, to_pool = self._two_pools()
        assert client.login(username="c", password="pw12345!")
        body = client.get(
            f"/pool/transfer_metadata/?to={to_pool.id}&from={from_pool.id}"
        ).content.decode()
        # info + reverse
        assert "Tags and ratings will be transferred" in body
        assert (
            f'/pool/transfer_metadata/?from={to_pool.id}&to={from_pool.id}'
            in body
        )
        # row 1: a1 (q, shown) -> b1 (s, hidden): a1.rating q != b1.rating
        # s → rating:q (source's rating transferred); a1 shown, b1 hidden → "show"; child link.
        m = re.search(
            re.escape(f'name="post[{b1.id}][tags]" value="') + r'([^"]*)"',
            body,
        )
        assert m.group(1) == f"alpha rating:q show child:{a1.id}"
        # row 2: a2 (s, hidden) -> b2 (q, shown): rating:s, hide, child
        m = re.search(
            re.escape(f'name="post[{b2.id}][tags]" value="') + r'([^"]*)"',
            body,
        )
        assert m.group(1) == f"beta rating:s hide child:{a2.id}"
        # old_tags hidden field carries the to post's current tags
        assert f'name="post[{b1.id}][old_tags]" value="old1"' in body
        # hidden url → back to the target pool page
        assert f'name="url" value="/pool/{to_pool.id}/"' in body
        # no truncation notice for equal-sized pools
        assert "don't have the same number of posts" not in body

    def test_truncation_notice_and_min_pairing(self, client, db):
        _make_user("c", LEVEL_CONTRIBUTOR)
        a1 = _post(tags=["alpha"])
        a2 = _post(tags=["beta"])
        b1 = _post(tags=["old1"])
        from_pool = _pool("src", [a1, a2])
        to_pool = _pool("dst", [b1])
        assert client.login(username="c", password="pw12345!")
        body = client.get(
            f"/pool/transfer_metadata/?to={to_pool.id}&from={from_pool.id}"
        ).content.decode()
        assert "don't have the same number of posts" in body
        # only the first pair is rendered
        assert f'name="post[{b1.id}][tags]"' in body
        assert f'name="post[{a2.id}]' not in body

    def test_no_common_posts(self, client, db):
        _make_user("c", LEVEL_CONTRIBUTOR)
        from_pool = _pool("src", [_post()])
        to_pool = _pool("dst", [])
        assert client.login(username="c", password="pw12345!")
        body = client.get(
            f"/pool/transfer_metadata/?to={to_pool.id}&from={from_pool.id}"
        ).content.decode()
        assert "no posts to pair" in body

    def test_form_round_trip_updates_posts(self, client, db):
        _make_user("c", LEVEL_CONTRIBUTOR)
        a1, a2, b1, b2, from_pool, to_pool = self._two_pools()
        assert client.login(username="c", password="pw12345!")
        # fetch the preview, then submit its form values
        resp = client.get(
            f"/pool/transfer_metadata/?to={to_pool.id}&from={from_pool.id}"
        )
        assert resp.status_code == 200
        resp = client.post("/post/update_batch/", {
            "url": f"/pool/{to_pool.id}/",
            f"post[{b1.id}][old_tags]": "old1",
            f"post[{b1.id}][tags]": "alpha rating:s show child:%d" % a1.id,
            f"post[{b2.id}][old_tags]": "old2",
            f"post[{b2.id}][tags]": "beta rating:q hide child:%d" % a2.id,
        })
        assert resp.status_code == 302
        assert unquote(resp.url) == f"/pool/{to_pool.id}/?notice=Posts updated"
        for src, dst, expected in (
            (a1, b1, "alpha"),
            (a2, b2, "beta"),
        ):
            src.refresh_from_db()
            dst.refresh_from_db()
            assert expected in dst.tag_list
            # the old post is parented to the new one
            assert src.parent_id == dst.id
        b1.refresh_from_db()
        b2.refresh_from_db()
        assert b1.rating == "s" and b1.is_shown_in_index is True
        assert b2.rating == "q" and b2.is_shown_in_index is False
