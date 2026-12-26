"""
Tests for the user tag blacklist (Moebooru ``user#modify_blacklist``
port): the add/remove-lines endpoint (methods, JSON/HTML negotiation,
dedupe/order semantics) and the client-side rendering contract the
ported post.js (main.js) applies: Moebooru post#index has NO server-
side blacklist filter — every cell renders with the .javascript-hide
class plus the post's match tags (tags + rating: + status: metas),
the layout carries the user's blacklist lines as JSON, and the JS
un-hides the non-matching posts (the sidebar count then works).
"""
from __future__ import annotations

import json
import re
from urllib.parse import unquote

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import LEVEL_MEMBER, Post, UserProfile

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


def _login(client, username: str) -> None:
    client.login(username=username, password="pw12345!")


def _post(post_factory, tags, rating="q", status=Post.STATUS_ACTIVE) -> Post:
    return post_factory(
        tag_array=list(tags), cached_tags=" ".join(tags),
        rating=rating, status=status,
    )


# ---------------------------------------------------------------------------
# /user/modify_blacklist/ — the endpoint
# ---------------------------------------------------------------------------


class TestModifyBlacklistEndpoint:
    def test_anonymous_redirected(self, client):
        resp = client.post(
            "/user/modify_blacklist/", {"add": ["loli"]})
        assert resp.status_code == 302
        assert resp["Location"].startswith("/login/?url=")

    def test_get_is_404(self, client):
        # Moebooru route: match ..., via: [:post, :put] — no GET route
        _make_user("u1")
        _login(client, "u1")
        assert client.get("/user/modify_blacklist/").status_code == 404

    def test_put_method_accepted(self, client):
        # the real Moebooru wire format (jQuery array serialization):
        # add[]=loli
        u = _make_user("u1")
        _login(client, "u1")
        resp = client.put(
            "/user/modify_blacklist.json", "add%5B%5D=loli",
            content_type="application/x-www-form-urlencoded",
        )
        assert resp.status_code == 200
        u.profile.refresh_from_db()
        assert u.profile.blacklisted_tags == "loli"

    def test_add_appends_line(self, client):
        u = _make_user("u1")
        _login(client, "u1")
        resp = client.post("/user/modify_blacklist.json", {"add": ["loli"]})
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["message"] == "Tag blacklist updated"
        assert data["result"] == ["loli"]
        u.profile.refresh_from_db()
        assert u.profile.blacklisted_tags == "loli"

    def test_add_dedupes(self, client):
        u = _make_user("u1")
        _login(client, "u1")
        resp = client.post(
            "/user/modify_blacklist.json", {"add": ["loli", "loli"]})
        assert resp.json()["result"] == ["loli"]
        # adding an existing line again is a no-op
        resp = client.post(
            "/user/modify_blacklist.json", {"add": ["loli"]})
        assert resp.json()["result"] == ["loli"]

    def test_add_preserves_order_and_appends(self, client):
        u = _make_user("u1")
        _login(client, "u1")
        client.post("/user/modify_blacklist.json", {"add": ["aaa"]})
        resp = client.post(
            "/user/modify_blacklist.json", {"add": ["ccc", "bbb"]})
        assert resp.json()["result"] == ["aaa", "ccc", "bbb"]

    def test_remove_removes_line(self, client):
        u = _make_user("u1")
        _login(client, "u1")
        u.profile.blacklisted_tags = "aaa\nbbb\nccc"
        u.profile.save()
        resp = client.post(
            "/user/modify_blacklist.json", {"remove": ["bbb"]})
        assert resp.json()["result"] == ["aaa", "ccc"]
        u.profile.refresh_from_db()
        assert u.profile.blacklisted_tags == "aaa\nccc"

    def test_remove_unknown_is_noop(self, client):
        u = _make_user("u1")
        _login(client, "u1")
        u.profile.blacklisted_tags = "aaa"
        u.profile.save()
        resp = client.post(
            "/user/modify_blacklist.json", {"remove": ["zzz"]})
        assert resp.json()["result"] == ["aaa"]

    def test_add_and_remove_in_one_call(self, client):
        u = _make_user("u1")
        _login(client, "u1")
        u.profile.blacklisted_tags = "old"
        u.profile.save()
        resp = client.post("/user/modify_blacklist.json", {
            "add": ["new"],
            "remove": ["old"],
        })
        assert resp.json()["result"] == ["new"]

    def test_rails_array_wire_format(self, client):
        # Moebooru's jQuery sends add[]=/remove[]= (Rails array
        # serialization) — the format the live endpoint must speak
        u = _make_user("u1")
        _login(client, "u1")
        u.profile.blacklisted_tags = "old"
        u.profile.save()
        resp = client.post(
            "/user/modify_blacklist.json",
            "add%5B%5D=new&remove%5B%5D=old",
            content_type="application/x-www-form-urlencoded",
        )
        assert resp.json()["result"] == ["new"]

    def test_blank_entries_skipped(self, client):
        u = _make_user("u1")
        _login(client, "u1")
        resp = client.post("/user/modify_blacklist.json", {
            "add": ["", "   ", "loli"],
        })
        assert resp.json()["result"] == ["loli"]

    def test_no_params_is_noop(self, client):
        u = _make_user("u1")
        _login(client, "u1")
        resp = client.post("/user/modify_blacklist.json", {})
        assert resp.status_code == 200
        assert resp.json()["result"] == []

    def test_html_request_redirects_to_settings(self, client):
        # Moebooru respond_to_success HTML branch: redirect home
        # (youjo: the settings page, where the blacklist lives)
        _make_user("u1")
        _login(client, "u1")
        resp = client.post("/user/modify_blacklist/", {"add": ["loli"]})
        assert resp.status_code == 302
        assert unquote(resp.url) == (
            "/user/settings/?notice=Tag blacklist updated")

    def test_accept_header_negotiation(self, client):
        _make_user("u1")
        _login(client, "u1")
        resp = client.post(
            "/user/modify_blacklist/", {"add": ["loli"]},
            HTTP_ACCEPT="application/json",
        )
        assert resp.status_code == 200
        assert resp.json()["result"] == ["loli"]

    def test_query_lines_round_trip(self, client):
        # a whole line (with a rating meta and an exclude token) is
        # stored verbatim
        _make_user("u1")
        _login(client, "u1")
        resp = client.post(
            "/user/modify_blacklist.json", {"add": ["rating:e -watermark"]})
        assert resp.json()["result"] == ["rating:e -watermark"]


# ---------------------------------------------------------------------------
# the post index — client-side blacklist rendering contract
# ---------------------------------------------------------------------------


def _blacklist(user, text: str) -> None:
    user.profile.blacklisted_tags = text
    user.profile.save()


class TestIndexRendering:
    """Moebooru post#index applies no blacklist filter: matching posts
    stay in the HTML, each cell starts .javascript-hide and carries
    its match tags for the JS matcher."""

    def test_all_posts_rendered_despite_blacklist(self, client, post_factory):
        u = _make_user("u1")
        _blacklist(u, "loli")
        _login(client, "u1")
        blacklisted = _post(post_factory, ["loli"])
        shown = _post(post_factory, ["fox"])
        body = client.get("/").content.decode()
        assert f'id="p{blacklisted.id}"' in body
        assert f'id="p{shown.id}"' in body

    def test_cell_carries_match_tags_and_starts_hidden(
        self, client, post_factory
    ):
        # Moebooru post.js register: match_tags = tags + rating:<r> +
        # status:<s>; the cell exposes the same set in data-tags.
        p = _post(post_factory, ["loli"], rating="e")
        body = client.get("/").content.decode()
        cell = body.split(f'id="p{p.id}"', 1)[1].split("</li>", 1)[0]
        assert "javascript-hide" in cell
        assert f'data-tags="loli rating:e status:{p.status}"' in cell

    def test_non_index_grids_not_blacklisted(self, client, post_factory):
        # Moebooru passes :blacklisting only from the shared _posts
        # partial (post index + image search); the popular grid cells
        # render plain.
        p = _post(post_factory, ["loli"])
        body = client.get("/post/popular_recent/").content.decode()
        cell = body.split(f'id="p{p.id}"', 1)[1].split("</li>", 1)[0]
        assert "javascript-hide" not in cell
        assert "data-tags" not in cell


class TestBlacklistLayout:
    """Layout injections from Moebooru application.html.erb: the
    user-blacklisted-tags JSON, the .javascript-hide rule (runtime-
    injected, so JS-disabled users see all posts), and the floating
    notice container (layouts/_notice.html.erb)."""

    def test_user_blacklisted_tags_json(self, client):
        u = _make_user("u1")
        u.profile.blacklisted_tags = "loli\ncat dog\n"
        u.profile.save()
        _login(client, "u1")
        body = client.get("/").content.decode()
        m = re.search(
            r'<script id="user-blacklisted-tags" type="application/json">'
            r"(.*?)</script>",
            body, re.S)
        assert m, "missing user-blacklisted-tags JSON script"
        assert json.loads(m.group(1)) == ["loli", "cat dog"]

    def test_anonymous_blacklist_json_empty(self, client):
        body = client.get("/").content.decode()
        m = re.search(
            r'<script id="user-blacklisted-tags" type="application/json">'
            r"(.*?)</script>",
            body, re.S)
        assert m
        assert json.loads(m.group(1)) == []

    def test_javascript_hide_style_injected_in_head(self, client):
        body = client.get("/").content.decode()
        head = body.split("</head>")[0]
        assert ".javascript-hide { display: none !important; }" in head

    def test_notice_container_in_body(self, client):
        body = client.get("/").content.decode()
        assert 'id="notice-container"' in body
        assert 'id="notice"' in body


class TestBlacklistSidebar:
    """The 'Hidden Posts' box (Moebooru post/_blacklists.html.erb):
    rendered on the post index and the image-search page, above the
    tags block; the add form is login-gated for anonymous users."""

    @staticmethod
    def _body(client, url="/"):
        return client.get(url).content.decode()

    def test_sidebar_above_tags_on_index(self, client, post_factory):
        _post(post_factory, ["fox"])
        body = self._body(client)
        i_side = body.find('id="blacklisted-sidebar"')
        i_tags = body.find('id="tag-sidebar"')
        assert 0 <= i_side < i_tags, "sidebar must render above tags"
        assert 'id="blacklisted-sidebar" style="display: none;"' in body

    def test_sidebar_structure(self, client):
        body = self._body(client)
        for frag in (
            ">Hidden Posts</a>",
            'id="blacklist-count" class="post-count"',
            'id="blacklisted-list-box" style="display: none; margin-bottom: 1em;"',
            'id="blacklisted-list" style="margin-bottom: 0em;"',
            'id="blacklisted-tag-add"',
            'name="add-blacklist" id="add-blacklist" size="20"',
            'value="Add" style="display: none;"',
            # en.yml post.blacklists.info — "Seperate" sic
            "Posts containing all tags will be hidden. Seperate tags "
            "with spaces.",
        ):
            assert frag in body, f"missing {frag!r}"

    def test_add_link_gates_anonymous_to_login(self, client):
        # Moebooru wraps the Add in User.run_login (login popup); youjo
        # renders a plain /login/ link instead (no login popup).
        body = self._body(client)
        m = re.search(r'href="(/login/[^"]*)"[^>]*class="text-button"', body)
        assert m, "anonymous Add link should point at /login/"
        assert "url=" in m.group(1)

    def test_add_link_logged_in_invokes_commit(self, client):
        u = _make_user("u1")
        _login(client, "u1")
        body = self._body(client)
        assert 'onclick="blacklistAddCommit(); return false;">Add</a>' in body

    def test_similar_page_sidebar(self, client):
        body = self._body(client, "/post/similar/")
        assert 'id="blacklisted-sidebar"' in body


