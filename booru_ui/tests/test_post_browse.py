"""
Tests for the fullscreen post browser (Moebooru ``post#browse`` port):
the route (GET only; canonical ``/post/browse/`` plus the ``/browse/``
alias), the ``Cache-Control: max-age=300`` header, the standalone page
structure (no site chrome), the viewer blob (login state, level, tag
blacklist lines), and the exact ``/post.json`` query the JS module
issues.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import LEVEL_ADMIN, LEVEL_MEMBER, LEVEL_MOD, UserProfile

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


def _viewer_blob(html: str) -> dict:
    m = html.find("window.BROWSE_VIEWER = ")
    assert m != -1, "viewer blob missing"
    start = html.index("{", m)
    # the blob is a JSON object literal; find its end via a decoder
    return json.JSONDecoder().raw_decode(html[start:])[0]


class TestBrowseRoute:
    def test_get_post_browse(self, client):
        resp = client.get("/post/browse/")
        assert resp.status_code == 200
        # Moebooru: response.headers["Cache-Control"] = "max-age=300"
        assert resp["Cache-Control"] == "max-age=300"

    def test_browse_alias(self, client):
        resp = client.get("/browse/")
        assert resp.status_code == 200
        assert resp["Cache-Control"] == "max-age=300"

    def test_post_is_404(self, client):
        # Moebooru route: get "post/browse" — no other methods
        assert client.post("/post/browse/").status_code == 404
        assert client.post("/browse/").status_code == 404

    def test_put_is_404(self, client):
        assert client.put("/post/browse/").status_code == 404

    def test_delete_is_404(self, client):
        assert client.delete("/post/browse/").status_code == 404


class TestBrowsePage:
    def test_structure(self, client):
        html = client.get("/post/browse/").content.decode()
        for marker in (
            'id="post-browser"',
            'class="post-browser-posts"',
            'class="post-browser-no-results"',
            'class="browser-bottom-bar"',
            'class="post-browser-tags-form"',
            'id="post-content"',
            'class="image-container"',
            'class="image-box"',
            'class="blacklisted-message disable-selection"',
            'class="post-info"',
            "No search results.",
            "Image Hidden",
            'class="vote-widget"',
            'class="post-tags-box"',
        ):
            assert marker in html, marker

    def test_no_site_chrome(self, client):
        # the page is standalone (Moebooru's "bare" layout) — none of
        # the normal base.html chrome is present
        html = client.get("/post/browse/").content.decode()
        assert 'id="subnavbar"' not in html
        assert "site-tagline" not in html
        assert "style.css" not in html

    def test_script_and_viewer_blob(self, client):
        html = client.get("/post/browse/").content.decode()
        # browse.js, possibly under its manifest-hashed name
        assert re.search(r"/static/booru_ui/js/browse(?:\.[0-9a-f]+)?\.js", html)
        blob = _viewer_blob(html)
        assert blob == {
            "user_id": None,
            "level": None,
            "is_member": False,
            "is_privileged": False,
            "is_janitor": False,
            "is_mod": False,
            "show_advanced_editing": False,
            "blacklisted_tags": [],
        }

    def test_js_file_exists(self):
        path = Path("booru_ui/static/booru_ui/js/browse.js")
        assert path.is_file()
        assert "BROWSE_VIEWER" in path.read_text()

    def test_drag_wires_mouse_and_touch(self):
        # Moebooru's SwipeHandler / WindowDragElement both sit on a
        # DragElement that tracks mouse AND touch — so a mouse drag must
        # swipe too, not just a touch.
        js = Path("booru_ui/static/booru_ui/js/browse.js").read_text()
        for ev in ("mousedown", "mousemove", "mouseup",
                   "touchstart", "touchmove", "touchend", "touchcancel"):
            assert f'"{ev}"' in js, f"{ev} handler missing"
        # both input types funnel into the same drag state machine
        for fn in ("dragStart", "dragMove", "dragEnd"):
            assert fn in js, f"{fn} missing"
        assert "nextPost(aX > 0)" in js

    def test_drag_move_behavior(self):
        """Exercise the real dragMove (shared by mouse + touch) under node:
        a fitted image swipes to the neighbour post; the larger (zoomed)
        image pans instead, clamped so it cannot be dragged off screen."""
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not available")
        js = Path("booru_ui/static/booru_ui/js/browse.js").read_text()
        clamp_src = re.search(r"  function clampNum.*?\n", js, re.S)
        move_src = re.search(r"  function dragMove\(x, y\) \{.*?\n  \}", js, re.S)
        assert clamp_src and move_src, "clampNum/dragMove not found in browse.js"
        script = (
            "var nextPostCalls = [];\n"
            "function nextPost(p){ nextPostCalls.push(p); }\n"
            "var SWIPE_THRESHOLD = 100;\n"
            "var dragState = null;\n"
            "var imageBox = { style: { left: '0px', top: '0px' }, offsetWidth: 800, offsetHeight: 600 };\n"
            "function imageWindow(){ return { w: 1024, h: 768 }; }\n"
            + clamp_src.group(0)
            + move_src.group(0)
            + """
function fresh(zoomed, left, top){
  imageBox.style.left = left + "px";
  imageBox.style.top = top + "px";
  dragState = { x: 500, y: 400, left: left, top: top, zoomed: zoomed,
                swipedH: false, swipedV: false, touchId: null };
  nextPostCalls.length = 0;
}
var out = {};
fresh(false, 0, 0); dragMove(650, 400);          out.rightSwipe = nextPostCalls.slice();
fresh(false, 0, 0); dragMove(350, 400);          out.leftSwipe = nextPostCalls.slice();
fresh(false, 0, 0); dragMove(500, 550);          out.vertical = nextPostCalls.slice();
fresh(false, 0, 0); dragMove(550, 400);          out.small = nextPostCalls.slice();
fresh(false, 0, 0); dragMove(650, 400); dragMove(800, 400);  out.noRetrigger = nextPostCalls.slice();
fresh(true, 100, 50); dragMove(600, 400);
out.zoomPan = { nav: nextPostCalls.slice(), left: imageBox.style.left, top: imageBox.style.top };
fresh(true, 0, 0); dragMove(5000, 400);          out.clampRight = imageBox.style.left;
fresh(true, 0, 0); dragMove(-5000, 400);         out.clampLeft = imageBox.style.left;
console.log(JSON.stringify(out));
"""
        )
        r = subprocess.run([node, "-e", script], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout)
        # right swipe -> previous post (Moebooru: prev = aX > 0)
        assert out["rightSwipe"] == [True]
        assert out["leftSwipe"] == [False]
        # vertical / sub-threshold drags do not navigate
        assert out["vertical"] == []
        assert out["small"] == []
        # one direction per drag
        assert out["noRetrigger"] == [True]
        # zoomed: pan, no navigation
        assert out["zoomPan"]["nav"] == []
        assert out["zoomPan"]["left"] == "200px"
        assert out["zoomPan"]["top"] == "50px"
        # zoomed pan is clamped to the window
        assert out["clampRight"] == "924px"
        assert out["clampLeft"] == "-700px"

    def test_thumb_strip_drag_and_wheel(self):
        # Moebooru ThumbnailView: the bottom strip is scrolled by dragging
        # (DragElement on #post-browser) and by the document-level mousewheel
        # handler (steps one thumb when the bar is shown, navigates the main
        # image when it is hidden).
        js = Path("booru_ui/static/booru_ui/js/browse.js").read_text()
        # drag-to-scroll on the scroller, 1:1 with the cursor
        assert 'scrollerEl.addEventListener("mousedown"' in js
        assert "scrollerEl.scrollLeft = thumbDrag.scroll - dx" in js
        assert "justDragged" in js  # a drag must not also select a post
        # wheel handler: non-passive (so preventDefault works), consumes the
        # event, and branches on whether the thumb bar is shown
        assert 'window.addEventListener("wheel"' in js
        assert "{ passive: false }" in js
        assert "scrollThumbs(" in js
        assert "centeredIdx" in js  # kept in sync so fast wheeling is stable

    def test_hover_overlay_in_page(self, client):
        # Moebooru .browser-thumb-hover-overlay: the large preview that pops
        # up over a hovered thumbnail.
        html = client.get("/post/browse/").content.decode()
        assert 'class="browser-thumb-hover-overlay"' in html
        assert ".browser-thumb-hover-overlay" in html  # the CSS rules too

    def test_hover_overlay_js(self):
        js = Path("booru_ui/static/booru_ui/js/browse.js").read_text()
        assert "expandPost" in js
        assert "hideHoverOverlay" in js
        # shown on thumbnail mouseover, hidden when the mouse leaves the bar
        assert 'postsUl.addEventListener("mouseover"' in js
        assert 'browserEl.addEventListener("mouseleave"' in js
        # centred on the hovered thumb at the preview's real width
        assert "actual_preview_width" in js
        assert "getBoundingClientRect" in js


class TestHoverReexpand:
    """Moebooru center_on_post_for_scroll: after the strip moves (wheel,
    drag, arrows, resize, bar re-shown, post change) the hover preview is
    re-resolved via elementFromPoint, because browsers fire no mouseover
    when content scrolls under a stationary pointer. Without it the
    floating preview sticks on the old thumbnail while scrolling."""

    def test_reexpand_wiring(self):
        js = Path("booru_ui/static/booru_ui/js/browse.js").read_text()
        # cursor position is tracked over the bottom bar (Moebooru
        # container_mousemove_event) and hit-tested with elementFromPoint
        assert "lastMouseX" in js and "lastMouseY" in js
        assert 'browserEl.addEventListener("mousemove"' in js
        assert "function reexpandUnderCursor()" in js
        assert "document.elementFromPoint(lastMouseX, lastMouseY)" in js
        # re-resolve at every place the strip moves (Moebooru call sites of
        # center_on_post_for_scroll): wheel step, strip drag, bar re-shown,
        # post change, window resize
        m = re.search(r"  function scrollThumbs\(dir\) \{.*?\n  \}", js, re.S)
        assert m and "reexpandUnderCursor()" in m.group(0), \
            "wheel step must re-resolve the hover preview"
        assert js.count("reexpandUnderCursor()") >= 6, \
            "expected call sites: wheel, drag-move, drag-end, show-bar, " \
            "setPost, resize"
        # arrow keys step one thumbnail (Moebooru KEY_LEFT/KEY_RIGHT fire
        # viewer:scroll), not a free 160 px smooth scroll
        assert "scrollThumbs(-1)" in js and "scrollThumbs(1)" in js
        assert "scrollBy({ left: -160" not in js
        # re-centering is an instant jump (Moebooru has no transition on the
        # scroller), so the hit-test right after sees the final position
        m = re.search(r"  function centerThumbs\(idx\) \{.*?\n  \}", js, re.S)
        assert m and "behavior: \"smooth\"" not in m.group(0)
        assert "scrollerEl.scrollLeft = Math.max(0, target)" in m.group(0)

    def test_reexpand_behavior(self):
        """Exercise the real reexpandUnderCursor under node: it hides the
        overlay first (so elementFromPoint can't hit it), hit-tests the last
        cursor position, and re-expands the thumbnail under it — or stays
        hidden when the cursor is not over the strip."""
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not available")
        js = Path("booru_ui/static/booru_ui/js/browse.js").read_text()
        src = re.search(r"  function reexpandUnderCursor\(\) \{.*?\n  \}",
                        js, re.S)
        assert src, "reexpandUnderCursor not found in browse.js"
        script = (
            "var calls = [];\n"
            "var thumbBarShown = true;\n"
            "var lastMouseX = 100, lastMouseY = 200;\n"
            "var fakeLi = { dataset: { idx: '7' } };\n"
            "var postsUl = { contains: function (el) { return el === fakeLi; } };\n"
            "function hideHoverOverlay() { calls.push('hide'); }\n"
            "function expandPost(i) { calls.push('expand:' + i); }\n"
            "var document = { elementFromPoint: function (x, y) {\n"
            "  calls.push('hit:' + x + ',' + y); return hit; } };\n"
            + src.group(0)
            + """
var out = {};
var hit = { closest: function (sel) {
  return sel === "li[data-idx]" ? fakeLi : null; } };
out.li = (calls.length = 0, reexpandUnderCursor(), calls.slice());
hit = { closest: function () { return null; } };   // e.g. the main image
out.image = (calls.length = 0, reexpandUnderCursor(), calls.slice());
lastMouseX = null; lastMouseY = null;
out.noCursor = (calls.length = 0, reexpandUnderCursor(), calls.slice());
thumbBarShown = false; lastMouseX = 100;
out.hidden = (calls.length = 0, reexpandUnderCursor(), calls.slice());
console.log(JSON.stringify(out));
"""
        )
        r = subprocess.run([node, "-e", script], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout)
        # hide first, hit-test the last cursor position, expand that thumb
        assert out["li"] == ["hide", "hit:100,200", "expand:7"]
        # cursor over the main image: overlay just stays hidden
        assert out["image"] == ["hide", "hit:100,200"]
        # no cursor tracked yet: hide only
        assert out["noCursor"] == ["hide"]
        # bar hidden: no-op
        assert out["hidden"] == []


class TestInfiniteStrip:
    """Moebooru extends the search 100 -> 1000 posts (same query, once per
    search) when scrolling past three-quarters of the loaded results —
    from center_on_post, so wheeling/dragging/arrows the strip near the
    end keeps going until the last post in the index."""

    def test_extend_trigger_wiring(self):
        js = Path("booru_ui/static/booru_ui/js/browse.js").read_text()
        # the extension is guarded: only when extendable, not already
        # running, and at most once per search (Moebooru
        # PostLoader.need_more_post_data)
        m = re.search(r"  function needMorePosts\(\) \{.*?\n  \}", js, re.S)
        assert m, "needMorePosts not found in browse.js"
        for guard in ("canExtend", "extending", "extendedThisSearch",
                      "!posts.length"):
            assert guard in m.group(0), f"guard {guard} missing"
        assert 'search(tags, { extending: true, mode: "center-on-current" })' \
            in m.group(0)
        # the trigger sits in centerThumbs (Moebooru center_on_post), past
        # the 75% mark, before the hidden-bar early return
        m = re.search(r"  function centerThumbs\(idx\) \{.*?\n  \}", js, re.S)
        assert m, "centerThumbs not found in browse.js"
        body = m.group(0)
        assert "idx > posts.length * 3 / 4" in body
        assert body.index("needMorePosts()") < body.index(
            "if (!thumbBarShown) return;"), \
            "trigger must run even when the bar is hidden"
        # a strip drag that rests near the end extends too (Moebooru
        # ondrag -> center_on_post)
        m = re.search(r'document.addEventListener\("mouseup".*?\n  \}\);',
                      js, re.S)
        assert m and "needMorePosts()" in m.group(0)
        # an async extension re-centres where the user was scrolling, not
        # back on the displayed post (Moebooru loaded_posts: find the old
        # centered post in the new results)
        assert "centerThumbs(centeredIdx)" in js
        # the old displayed-post-only trigger is gone
        assert "extendIfNearEnd" not in js

    def test_need_more_behavior(self):
        """Exercise the real needMorePosts under node: the guards block the
        extra fetch, and a qualifying state issues the extending search."""
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not available")
        js = Path("booru_ui/static/booru_ui/js/browse.js").read_text()
        src = re.search(r"  function needMorePosts\(\) \{.*?\n  \}", js, re.S)
        assert src, "needMorePosts not found in browse.js"
        script = (
            "var searchCalls = [];\n"
            "function search(t, o) { searchCalls.push([t, o.extending, o.mode]); }\n"
            "var canExtend = true, extending = false, extendedThisSearch = false;\n"
            "var posts = [{ id: 1 }], tags = 'angel';\n"
            + src.group(0)
            + """
var out = {};
needMorePosts();  out.ok = searchCalls.slice();
extending = true; needMorePosts();  out.whileExtending = searchCalls.slice();
extending = false; extendedThisSearch = true; needMorePosts();
out.alreadyExtended = searchCalls.slice();
extendedThisSearch = false; canExtend = false; needMorePosts();
out.notExtendable = searchCalls.slice();
console.log(JSON.stringify(out));
"""
        )
        r = subprocess.run([node, "-e", script], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout)
        assert out["ok"] == [["angel", True, "center-on-current"]]
        # all guarded states issue no further fetch
        assert out["whileExtending"] == out["ok"]
        assert out["alreadyExtended"] == out["ok"]
        assert out["notExtendable"] == out["ok"]

    def test_center_thumbs_threshold(self):
        """Exercise the real centerThumbs under node: re-centering exactly
        at three-quarters of the loaded results does not extend; one
        thumbnail past does."""
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not available")
        js = Path("booru_ui/static/booru_ui/js/browse.js").read_text()
        src = re.search(r"  function centerThumbs\(idx\) \{.*?\n  \}", js, re.S)
        assert src, "centerThumbs not found in browse.js"
        script = (
            "var lis = [];\n"
            "for (var i = 0; i < 100; i++) {\n"
            "  lis.push({ offsetLeft: i * 160, clientWidth: 150 }); }\n"
            "var $$ = function (sel) { return lis; };\n"
            "var scrollerEl = { scrollLeft: 0, clientWidth: 800 };\n"
            "var thumbBarShown = true;\n"
            "var posts = lis.map(function (_, i) { return { id: i }; });\n"
            "var extendCalls = 0;\n"
            "function needMorePosts() { extendCalls++; }\n"
            "var centeredIdx = 0;\n"
            + src.group(0)
            + """
var out = {};
centerThumbs(75);  out.at75 = extendCalls;
centerThumbs(76);  out.at76 = extendCalls;
centerThumbs(0);   out.scrollAt0 = scrollerEl.scrollLeft;
out.centered = centeredIdx;
console.log(JSON.stringify(out));
"""
        )
        r = subprocess.run([node, "-e", script], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout)
        # 75 > 75 is false: no extension exactly at the mark
        assert out["at75"] == 0
        # one thumbnail past the mark: extend
        assert out["at76"] == 1
        # still an instant jump to the centre
        assert out["scrollAt0"] == 0
        assert out["centered"] == 0


class TestBrowseLink:
    """Moebooru post/_footer.html.erb: the post pages' Browse link
    carries the current search into the browser hash —
    #<post id>/<tags>, e.g. /post/browse#/angel after a tag search."""

    def test_index_browse_link_with_tags(self, client):
        html = client.get("/?tags=angel").content.decode()
        assert 'href="/post/browse/#/angel"' in html

    def test_index_browse_link_multitag_encoded(self, client):
        html = client.get("/?tags=fox blue").content.decode()
        assert 'href="/post/browse/#/fox%20blue"' in html

    def test_index_browse_link_no_tags(self, client):
        html = client.get("/").content.decode()
        assert 'href="/post/browse/#/"' in html

    def test_post_detail_browse_link(self, client, post_factory):
        post = post_factory(tag_array=["fox"], cached_tags="fox")
        html = client.get(f"/post/{post.id}/").content.decode()
        assert f'href="/post/browse/#{post.id}/"' in html

    def test_post_detail_browse_link_with_tags(self, client, post_factory):
        post = post_factory(tag_array=["angel"], cached_tags="angel")
        html = client.get(f"/post/{post.id}/?tags=angel").content.decode()
        assert f'href="/post/browse/#{post.id}/angel"' in html

    def test_post_detail_browse_link_metatags_encoded(self, client, post_factory):
        post = post_factory(tag_array=["fox"], cached_tags="fox")
        html = client.get(f"/post/{post.id}/?tags=rating%3Aq%20fox").content.decode()
        assert f'href="/post/browse/#{post.id}/rating%3Aq%20fox"' in html

    def test_non_post_page_plain_browse_link(self, client):
        # pages that use the default subnavbar but pass no browse_href
        # (e.g. the static More page) fall back to the plain browse link
        html = client.get("/static/more/").content.decode()
        assert 'href="/browse/"' in html
        assert "/post/browse/#" not in html

    def test_upload_browse_link_bare(self, client):
        # Moebooru renders post/_footer.html.erb on the upload page too —
        # no post id or search, so the hash is bare
        user = _make_user("lc_browse_link")
        client.force_login(user)
        html = client.get("/upload/").content.decode()
        assert 'href="/post/browse/#/"' in html

    def test_moderate_browse_link_bare(self, client):
        # Moebooru renders post/_footer.html.erb on the moderate queue too
        user = _make_user("lc_browse_mod", level=LEVEL_MOD)
        client.force_login(user)
        html = client.get("/post/moderate/").content.decode()
        assert 'href="/post/browse/#/"' in html

    def test_help_page_has_no_browse_link(self, client):
        # Moebooru help pages use their own footer (help/_footer), no Browse
        html = client.get("/help/").content.decode()
        assert "Browse" not in html


class TestParseHash:
    """Moebooru ``normalize_hash`` semantics, exercised against the real
    browse.js function (extracted and run under node): the hash may be a
    bare post id (``#123``), a search-only tag path (``#/angel`` — what
    the post pages' Browse link produces after a tag search), or
    ``#<id>/<tags>``. Tags must parse even when there is no post id."""

    @staticmethod
    def _parse(hash_str: str) -> dict:
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not available")
        js = Path("booru_ui/static/booru_ui/js/browse.js").read_text()
        m = re.search(r"function parseHash\(\) \{.*?\n  \}", js, re.S)
        assert m, "parseHash not found in browse.js"
        script = (
            m.group(0)
            + "\nlocation = { hash: " + json.dumps(hash_str) + " };"
            + "\nconsole.log(JSON.stringify(parseHash()));"
        )
        r = subprocess.run([node, "-e", script], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    def test_search_only_hash(self):
        # the user-facing behaviour: /post/browse#/angel
        assert self._parse("#/angel") == {"id": None, "frame": None, "tags": "angel"}

    def test_encoded_search_only_hash(self):
        assert self._parse("#/fox%20blue") == {"id": None, "frame": None, "tags": "fox blue"}

    def test_bare_id_hash(self):
        assert self._parse("#123") == {"id": 123, "frame": None, "tags": None}

    def test_id_with_tags_hash(self):
        assert self._parse("#123/angel") == {"id": 123, "frame": None, "tags": "angel"}

    def test_frame_hash(self):
        assert self._parse("#123-F") == {"id": 123, "frame": -1, "tags": None}

    def test_empty_hash(self):
        assert self._parse("") == {"id": None, "frame": None, "tags": None}


class TestViewerBlob:
    def test_logged_in_member(self, client):
        user = _make_user("browser1", LEVEL_MEMBER)
        client.login(username="browser1", password="pw12345!")
        blob = _viewer_blob(client.get("/post/browse/").content.decode())
        assert blob["user_id"] == user.id
        assert blob["level"] == LEVEL_MEMBER
        assert blob["is_member"] is True
        assert blob["is_mod"] is False

    def test_mod(self, client):
        _make_user("browsermod", LEVEL_ADMIN)
        client.login(username="browsermod", password="pw12345!")
        blob = _viewer_blob(client.get("/post/browse/").content.decode())
        assert blob["is_member"] is True
        assert blob["is_mod"] is True

    def test_blacklisted_tags_lines(self, client):
        user = _make_user("browserbl")
        user.profile.blacklisted_tags = "loli\n-artist:foo\n\nrating:q"
        user.profile.save()
        client.login(username="browserbl", password="pw12345!")
        blob = _viewer_blob(client.get("/post/browse/").content.decode())
        # one query per line, blank lines dropped, verbatim for the JS
        assert blob["blacklisted_tags"] == ["loli", "-artist:foo", "rating:q"]


class TestBrowseDataContract:
    def test_default_search_query(self, client):
        # exactly what browse.js issues for the no-hash startup
        resp = client.get(
            "/post.json?tags=" + "holds%3Afalse%20%20limit%3A100"
            + "&api_version=2&filter=1&include_tags=1&include_votes=1&include_pools=1"
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert isinstance(payload["posts"], list)
        assert len(payload["posts"]) <= 100
        assert "tags" in payload and "votes" in payload and "pools" in payload

    def test_id_lookup_query(self, client, post_factory):
        post = post_factory(tag_array=["fox"], cached_tags="fox")
        resp = client.get(
            "/post.json?tags=" + "id%3A" + str(post.id) + "&api_version=2"
        )
        assert resp.status_code == 200
        posts = resp.json()["posts"]
        assert [p["id"] for p in posts] == [post.id]
        # the fields browse.js renders
        p = posts[0]
        for field in (
            "tags", "created_at", "creator_id", "author", "source", "score",
            "file_url", "sample_url", "sample_width", "sample_height",
            "jpeg_url", "width", "height", "rating", "has_children",
            "parent_id", "status", "is_held", "preview_url",
        ):
            assert field in p, field
