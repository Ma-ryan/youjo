"""Wiki tests (Moebooru WikiController port).

Covers: title normalization/lookup, versioned saves (create/update/no-op/
revert), the Changes-column labels, the DText-body diff renderer, and all
HTML endpoints (index/show/new/edit/history/diff/recent_changes/preview/
rename/lock/unlock/delete) with their permission gates.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_MOD,
    Post,
    Tag,
    UserProfile,
    WikiPage,
    WikiPageVersion,
)
from booru_core.services import (
    find_wiki_page,
    normalize_wiki_title,
    revert_wiki_page,
    save_wiki_page,
    wiki_page_change,
    WikiPageError,
)
from booru_core.wiki_diff import wiki_diff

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


def _make_page(title: str = "test page", body: str = "Hello world",
               user=None, **kw) -> WikiPage:
    page = WikiPage(title=title, body=body, user=user, **kw)
    save_wiki_page(page)
    return page


def _versions(page: WikiPage) -> list[WikiPageVersion]:
    return list(page.versions.order_by("-version"))


# ---------------------------------------------------------------------------
# services
# ---------------------------------------------------------------------------

def test_normalize_wiki_title():
    assert normalize_wiki_title("My Page") == "my_page"
    assert normalize_wiki_title("  SORA No Uta  ") == "sora_no_uta"
    assert normalize_wiki_title("already_norm") == "already_norm"
    assert normalize_wiki_title("") == ""
    assert normalize_wiki_title(None) == ""


def test_find_wiki_page_case_and_space_insensitive(db):
    page = _make_page("sora no uta")
    assert find_wiki_page("Sora no Uta") == page
    assert find_wiki_page("sora_no_uta") == page
    assert find_wiki_page("SORA NO UTA") == page
    assert find_wiki_page("  Sora No Uta  ") == page
    assert find_wiki_page("missing") is None
    assert find_wiki_page("") is None
    assert find_wiki_page(None) is None


def test_save_wiki_page_versioning(db):
    page = _make_page()
    assert page.version == 1
    assert len(_versions(page)) == 1

    page.body = "Changed body"
    assert save_wiki_page(page) is not None
    assert page.version == 2
    assert len(_versions(page)) == 2

    # no-op save writes no version row (Moebooru ensure_changed)
    assert save_wiki_page(page) is None
    assert page.version == 2
    assert len(_versions(page)) == 2

    # lock is a versioned change (youjo: shows in history)
    page.is_locked = True
    assert save_wiki_page(page) is not None
    assert page.version == 3
    assert _versions(page)[0].is_locked is True


def test_revert_wiki_page(db):
    page = _make_page(body="v1 body")
    page.body = "v2 body"
    save_wiki_page(page)
    assert page.version == 2

    user = _make_user("reverter")
    page.user = user
    snapshot = revert_wiki_page(page, 1)
    assert snapshot is not None
    assert snapshot.version == 3
    assert page.body == "v1 body"
    assert _versions(page)[0].user_id == user.id


# ---------------------------------------------------------------------------
# change labels (Moebooru WikiHelper#page_change)
# ---------------------------------------------------------------------------

def _two_versions(db):
    page = _make_page(body="one")
    page.body = "two"
    save_wiki_page(page)
    return page


def test_wiki_page_change_labels(db):
    page = _two_versions(db)
    newest, oldest = _versions(page)

    # oldest row: compared against nothing → first version
    assert wiki_page_change(oldest, None) == "first version"
    # newest row: body changed
    assert wiki_page_change(newest, oldest) == "content update"
    # no difference
    assert wiki_page_change(oldest, oldest) == "no change"

    # rename (compared against the immediately previous version, which has
    # the same body)
    page.title = "other name"
    save_wiki_page(page)
    versions = _versions(page)
    renamed, prev = versions[0], versions[1]
    assert wiki_page_change(renamed, prev) == "page rename (other name ← test page)"

    # lock / unlock
    page.is_locked = True
    save_wiki_page(page)
    versions = _versions(page)
    locked, prev = versions[0], versions[1]
    assert wiki_page_change(locked, prev) == "page lock"

    page.is_locked = False
    save_wiki_page(page)
    versions = _versions(page)
    unlocked, prev = versions[0], versions[1]
    assert wiki_page_change(unlocked, prev) == "page unlock"


# ---------------------------------------------------------------------------
# diff renderer (Moebooru Danbooru.diff)
# ---------------------------------------------------------------------------

def test_wiki_diff_insert():
    out = wiki_diff("hello world", "hello brave world")
    assert out == "hello <ins>brave </ins>world"


def test_wiki_diff_delete():
    out = wiki_diff("hello brave world", "hello world")
    assert out == "hello <del>brave </del>world"


def test_wiki_diff_newlines():
    out = wiki_diff("a\nb", "a\nc\nb")
    assert out == "a↲<br><ins>c</ins>↲<br>b"


def test_wiki_diff_escapes_html():
    out = wiki_diff("a <b> & c", "a <b> & d")
    assert "&amp;" in out
    assert "&lt;b&gt;" in out
    assert "<ins>d</ins>" in out
    assert "<del>c</del>" in out


def test_wiki_diff_equal():
    assert wiki_diff("same", "same") == "same"


def test_wiki_diff_tag_alternative_is_line_bounded():
    """ReDoS guard: a line full of ``<`` with no closing ``>`` must
    tokenize in O(line) (each ``<`` falls through to the single-char
    token). The old ``<.+?>`` tag alternative backtracked O(n^2) per
    line — the same class of bug as the dtext ReDoS."""
    out = wiki_diff("<" * 20000, "<" * 20000 + "x")
    assert out == "&lt;" * 20000 + "<ins>x</ins>"


def test_wiki_diff_oversized_bodies_diff_by_line(monkeypatch):
    """Size cap: bodies whose combined size exceeds _MAX_DIFF_CHARS stop
    the token-level LCS (O(N*M) on large revisions) and fall back to
    line-level diffing (whole lines marked, git-diff style)."""
    from booru_core import wiki_diff as wd

    monkeypatch.setattr(wd, "_MAX_DIFF_CHARS", 6)  # "a b\n" + "a c\n" is 8
    assert wd.wiki_diff("a b\n", "a c\n") == (
        "<del>a b</del>↲<br><ins>a c</ins>↲<br>"
    )
    # under the cap the token-level renderer marks only the changed token
    monkeypatch.setattr(wd, "_MAX_DIFF_CHARS", 10_000)
    assert wd.wiki_diff("a b\n", "a c\n") == "a <del>b</del><ins>c</ins>↲<br>"


# ---------------------------------------------------------------------------
# index + show
# ---------------------------------------------------------------------------

def test_wiki_index_empty(client):
    resp = client.get("/wiki/")
    assert resp.status_code == 200
    assert "No wiki pages yet." in resp.content.decode()


def test_wiki_index_listing(client):
    _make_page("sora no uta", body="A song about the sky")
    _make_page("kaze no uta", body="A song about the wind")
    html = client.get("/wiki/").content.decode()
    assert '<a href="/wiki/show/?title=sora_no_uta">sora no uta</a>' in html
    assert '<a href="/wiki/show/?title=kaze_no_uta">kaze no uta</a>' in html
    # the index table itself is alphabetical by default (the sidebar list
    # is ordered by last edit, so test the table markup specifically)
    table = _wiki_index_table(html)
    assert table.index("kaze_no_uta") < table.index("sora_no_uta")


def test_wiki_index_byline_format(client):
    """Moebooru wiki/index.html.erb: 'mm/dd hh:MM by <author>' — plain
    text author, 12-hour clock."""
    user = _make_user("byliner")
    page = _make_page("dated page", body="b", user=user)
    from datetime import datetime

    from django.utils import timezone

    WikiPage.objects.filter(id=page.id).update(
        updated_at=timezone.make_aware(datetime(2026, 11, 21, 17, 5))
    )
    html = client.get("/wiki/").content.decode()
    assert "11/21 05:05 by byliner" in html
    assert f"/user/{user.username}/" not in html


def _wiki_index_table(html: str) -> str:
    # the wiki index table (scoped — the layout's floating-notice
    # container is a <table> too, as is everything after the index one)
    return html.split('<table width="70%" class="highlightable"', 1)[1].split("</table>", 1)[0]


def test_wiki_index_title_search(client):
    _make_page("sora no uta")
    _make_page("kaze no uta")
    html = client.get("/wiki/?query=title:kaze").content.decode()
    table = _wiki_index_table(html)
    assert "kaze_no_uta" in table
    assert "sora_no_uta" not in table


def test_wiki_index_full_text_search(client):
    _make_page("page one", body="about zebraquatch adventures")
    _make_page("page two", body="about ordinary things")
    html = client.get("/wiki/?query=zebraquatch").content.decode()
    table = _wiki_index_table(html)
    assert "page_one" in table
    assert "page_two" not in table


def test_wiki_index_order_date(client):
    a = _make_page("aaa", body="first")
    b = _make_page("zzz", body="second")
    # touch b so it is the most recently updated
    b.body = "second updated"
    save_wiki_page(b)
    html = client.get("/wiki/?order=date").content.decode()
    table = _wiki_index_table(html)
    assert table.index("zzz") < table.index("aaa")


def test_wiki_title_param_dispatches_to_show(client):
    _make_page("konami code", body="the famous cheat code")
    html = client.get("/wiki/?title=konami%20code").content.decode()
    assert "the famous cheat code" in html
    assert 'id="wiki-show"' in html


def test_wiki_show_no_page(client):
    resp = client.get("/wiki/show/?title=nope")
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "No page currently exists." in html
    assert '/wiki/new/?title=nope' in html


def test_wiki_show_renders_dtext(client):
    _make_page("markup", body="h4. Header\n\n* one\n* two")
    html = client.get("/wiki/show/?title=markup").content.decode()
    assert "<h4>Header</h4>" in html
    assert "<li>one</li>" in html
    assert "<li>two</li>" in html


def test_wiki_show_byline_and_footer(client):
    user = _make_user("editor")
    _make_page("byline page", body="body", user=user)
    _make_user("viewer", client=client)
    html = client.get("/wiki/show/?title=byline_page").content.decode()
    assert "Updated by" in html
    assert f"/user/{user.username}/" in html
    assert '/wiki/history/?title=byline_page' in html
    assert '/wiki/edit/?title=byline_page&version=1' in html
    assert "/?tags=byline_page" in html
    # first version: no << link
    assert "&laquo;&laquo;" not in html
    # member sees Edit + Revert, but not the mod actions
    assert "Revert" in html
    assert "Lock" not in html
    assert "/wiki/delete/" not in html
    assert "Rename" not in html


def test_wiki_show_footer_mod_actions(client):
    _make_page("mod page", body="x")
    _make_user("mod9", level=LEVEL_MOD, client=client)
    html = client.get("/wiki/show/?title=mod_page").content.decode()
    assert "Revert" in html
    assert "/wiki/delete/" in html
    assert "/wiki/lock/" in html
    assert "/wiki/rename/" in html


def test_wiki_show_version_navigation(client):
    page = _make_page("nav page", body="v1 body")
    page.body = "v2 body"
    save_wiki_page(page)
    page.body = "v3 body"
    save_wiki_page(page)

    html = client.get("/wiki/show/?title=nav_page&version=1").content.decode()
    assert "(Version 1)" in html
    assert "v1 body" in html
    assert "v2 body" not in html
    # << hidden (first), >> to version 2
    assert "&laquo;&laquo;" not in html
    assert "&version=2" in html

    html = client.get("/wiki/show/?title=nav_page&version=2").content.decode()
    assert "v2 body" in html
    assert "&version=1" in html  # <<
    assert "&version=3" in html  # >>

    # current version: no version badge, no >>
    html = client.get("/wiki/show/?title=nav_page").content.decode()
    assert "v3 body" in html
    assert "(Version" not in html
    assert "&version=4" not in html


def test_wiki_show_tag_prefix_and_posts(client, post_factory):
    _make_page("sora", body="about the character")
    Tag.objects.create(name="sora", tag_type=Tag.TYPE_CHARACTER)
    post = post_factory(md5="a" * 32)
    post.tag_array = ["sora", "test"]
    post.cached_tags = "sora test"
    post.save()
    html = client.get("/wiki/show/?title=sora").content.decode()
    assert "Character:" in html
    # the tagged post appears in the post list
    assert f"/post/{post.id}/" in html
    assert f'href="{post.file_url}"' in html


def test_wiki_show_anonymous_has_no_edit_actions(client):
    _make_page("anon page", body="x")
    html = client.get("/wiki/show/?title=anon_page").content.decode()
    assert "No page" not in html
    assert "Revert" not in html
    assert "Lock" not in html
    assert "Delete" not in html
    assert "Rename" not in html
    assert 'id="wiki-show"' in html


# ---------------------------------------------------------------------------
# create (new)
# ---------------------------------------------------------------------------

def test_wiki_new_anonymous(client):
    resp = client.get("/wiki/new/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


def test_wiki_new_get_prefills_title(client):
    user = _make_user("newbie", client=client)
    html = client.get("/wiki/new/?title=hello%20world").content.decode()
    assert 'value="hello world"' in html
    assert 'name="wiki_page[body]"' in html
    assert 'id="wiki-view"' in html


def test_wiki_new_create(client):
    _make_user("creator", client=client)
    resp = client.post("/wiki/new/", {
        "wiki_page[title]": "My New Page",
        "wiki_page[body]": "created body",
    })
    assert resp.status_code == 302
    assert resp["Location"] == "/wiki/show/?title=my_new_page"
    page = WikiPage.objects.get(title="my_new_page")
    assert page.body == "created body"
    assert page.version == 1
    assert page.versions.count() == 1


def test_wiki_new_blank_title(client):
    _make_user("creator2", client=client)
    resp = client.post("/wiki/new/", {"wiki_page[title]": "", "wiki_page[body]": "x"})
    assert "Title can&#x27;t be blank" in resp.content.decode()
    assert WikiPage.objects.count() == 0


def test_wiki_new_blank_body(client):
    _make_user("creator3", client=client)
    resp = client.post("/wiki/new/", {"wiki_page[title]": "t", "wiki_page[body]": "   "})
    assert "Body can&#x27;t be blank" in resp.content.decode()
    assert WikiPage.objects.count() == 0


def test_wiki_new_duplicate_title(client):
    _make_page("taken")
    _make_user("creator4", client=client)
    resp = client.post("/wiki/new/", {"wiki_page[title]": "Taken", "wiki_page[body]": "x"})
    assert "Title has already been taken" in resp.content.decode()
    assert WikiPage.objects.count() == 1


# ---------------------------------------------------------------------------
# edit / update
# ---------------------------------------------------------------------------

def test_wiki_edit_anonymous(client):
    _make_page("edit me")
    resp = client.get("/wiki/edit/?title=edit_me")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


def test_wiki_edit_missing_redirects_to_new(client):
    _make_user("ed1", client=client)
    resp = client.get("/wiki/edit/?title=ghost")
    assert resp.status_code == 302
    assert resp["Location"] == "/wiki/new/?title=ghost"


def test_wiki_edit_get_shows_reference_and_recent(client):
    _make_page("recent ref", body="x")
    _make_page("edit target", body="body")
    _make_user("ed4", client=client)
    html = client.get("/wiki/edit/?title=edit_target").content.decode()
    assert "DText reference" in html
    assert "wiki link" in html  # reference box (verbatim)
    assert "[b]bold[/b]" in html  # reference documents [b]/[i], not Markdown
    # sidebar's recent-changes list shows the other page
    assert "recent ref" in html
    assert 'id="wiki_page_body"' in html
    assert "edit_target" in html  # hidden title field


def test_wiki_edit_update(client):
    _make_page("edit me", body="old")
    _make_user("ed2", client=client)
    resp = client.post("/wiki/edit/?title=edit_me", {
        "wiki_page[title]": "edit_me",
        "wiki_page[body]": "new body",
    })
    assert resp.status_code == 302
    page = WikiPage.objects.get(title="edit_me")
    assert page.body == "new body"
    assert page.version == 2
    assert page.versions.count() == 2


def test_wiki_edit_no_change(client):
    _make_page("nochange", body="same")
    _make_user("ed3", client=client)
    resp = client.post("/wiki/edit/?title=nochange", {
        "wiki_page[title]": "nochange",
        "wiki_page[body]": "same",
    })
    assert resp.status_code == 400
    assert "No change" in resp.content.decode()
    assert WikiPage.objects.get(title="nochange").version == 1


def test_wiki_edit_locked_refused(client):
    page = _make_page("locked page", body="x")
    page.is_locked = True
    save_wiki_page(page)
    mod = _make_user("mod1", level=LEVEL_MOD, client=client)

    resp = client.get("/wiki/edit/?title=locked_page")
    assert resp.status_code == 403
    assert "Page is locked" in resp.content.decode()

    resp = client.post("/wiki/edit/?title=locked_page", {
        "wiki_page[title]": "locked_page",
        "wiki_page[body]": "hack",
    })
    assert resp.status_code == 403
    assert WikiPage.objects.get(title="locked_page").body == "x"


# ---------------------------------------------------------------------------
# revert
# ---------------------------------------------------------------------------

def test_wiki_revert(client):
    page = _make_page("revert me", body="v1")
    page.body = "v2"
    save_wiki_page(page)
    _make_user("rev1", client=client)

    resp = client.post("/wiki/revert/", {"title": "revert me", "version": "1"})
    assert resp.status_code == 302
    page.refresh_from_db()
    assert page.body == "v1"
    assert page.version == 3
    assert page.versions.count() == 3


def test_wiki_revert_gates(client):
    page = _make_page("revert gated", body="v1")
    page.body = "v2"
    save_wiki_page(page)

    # anonymous
    resp = client.post("/wiki/revert/", {"title": "revert gated", "version": "1"})
    assert resp.status_code == 302

    _make_user("rev2", client=client)
    resp = client.post("/wiki/revert/", {"title": "revert gated", "version": "99"})
    assert resp.status_code == 404

    page.is_locked = True
    save_wiki_page(page)
    resp = client.post("/wiki/revert/", {"title": "revert gated", "version": "1"})
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# lock / unlock (mod)
# ---------------------------------------------------------------------------

def test_wiki_lock_unlock(client):
    page = _make_page("lock me", body="x")

    # member (non-mod) is refused
    _make_user("member1", client=client)
    resp = client.post("/wiki/lock/", {"title": "lock me"})
    assert resp.status_code == 403
    page.refresh_from_db()
    assert page.is_locked is False

    _make_user("mod2", level=LEVEL_MOD, client=client)
    resp = client.post("/wiki/lock/", {"title": "lock me"})
    assert resp.status_code == 302
    page.refresh_from_db()
    assert page.is_locked is True
    assert page.versions.count() == 2
    newest = page.versions.order_by("-version").first()
    assert wiki_page_change(newest, page.versions.order_by("version").first()) == "page lock"

    resp = client.post("/wiki/unlock/", {"title": "lock me"})
    assert resp.status_code == 302
    page.refresh_from_db()
    assert page.is_locked is False


def test_wiki_lock_anonymous(client):
    _make_page("lock anon", body="x")
    resp = client.post("/wiki/lock/", {"title": "lock anon"})
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


def test_wiki_show_locked_footer(client):
    page = _make_page("locked show", body="x")
    page.is_locked = True
    save_wiki_page(page)
    _make_user("mod3", level=LEVEL_MOD, client=client)
    html = client.get("/wiki/show/?title=locked_show").content.decode()
    # locked page: mods only get Unlock (Moebooru shows Delete/Lock/Rename
    # on the unlocked branch only)
    assert "/wiki/unlock/" in html
    assert "/wiki/lock/" not in html
    assert "/wiki/delete/" not in html
    assert "/wiki/rename/" not in html
    assert 'id="wiki-show"' in html


def test_wiki_show_locked_anonymous(client):
    page = _make_page("locked anon show", body="x")
    page.is_locked = True
    save_wiki_page(page)
    html = client.get("/wiki/show/?title=locked_anon_show").content.decode()
    assert "/wiki/unlock/" not in html
    assert "/wiki/delete/" not in html


# ---------------------------------------------------------------------------
# delete (mod)
# ---------------------------------------------------------------------------

def test_wiki_delete(client):
    page = _make_page("doomed", body="x")
    _make_user("member2", client=client)
    resp = client.post("/wiki/delete/", {"title": "doomed"})
    assert resp.status_code == 403
    assert WikiPage.objects.filter(title="doomed").exists()

    _make_user("mod4", level=LEVEL_MOD, client=client)
    resp = client.post("/wiki/delete/", {"title": "doomed"})
    assert resp.status_code == 302
    assert not WikiPage.objects.filter(title="doomed").exists()
    assert not WikiPageVersion.objects.exists()

    # show falls back to the no-page state
    html = client.get("/wiki/show/?title=doomed").content.decode()
    assert "No page currently exists." in html


# ---------------------------------------------------------------------------
# rename (mod)
# ---------------------------------------------------------------------------

def test_wiki_rename(client):
    _make_page("old name", body="x")
    _make_user("member3", client=client)
    resp = client.get("/wiki/rename/?title=old_name")
    assert resp.status_code == 403

    _make_user("mod5", level=LEVEL_MOD, client=client)
    html = client.get("/wiki/rename/?title=old_name").content.decode()
    assert 'value="old name"' in html

    resp = client.post("/wiki/rename/?title=old_name",
                       {"wiki_page[title]": "brand new name"})
    assert resp.status_code == 302
    assert resp["Location"] == "/wiki/show/?title=brand_new_name"
    assert WikiPage.objects.filter(title="brand_new_name").exists()
    assert not WikiPage.objects.filter(title="old_name").exists()
    page = WikiPage.objects.get(title="brand_new_name")
    newest = page.versions.order_by("-version").first()
    older = page.versions.order_by("version").first()
    assert "page rename" in wiki_page_change(newest, older)


def test_wiki_rename_duplicate(client):
    _make_page("dup one", body="a")
    _make_page("dup two", body="b")
    _make_user("mod6", level=LEVEL_MOD, client=client)
    resp = client.post("/wiki/rename/?title=dup_one",
                       {"wiki_page[title]": "dup two"})
    assert "Title has already been taken" in resp.content.decode()


# ---------------------------------------------------------------------------
# history
# ---------------------------------------------------------------------------

def test_wiki_history(client):
    page = _make_page("hist", body="one")
    user2 = _make_user("hist2")
    page.body = "two"
    page.user = user2
    save_wiki_page(page)

    html = client.get("/wiki/history/?title=hist").content.decode()
    assert "History of hist" in html
    assert "first version" in html
    assert "content update" in html
    assert 'name="from"' in html
    assert 'name="to"' in html
    assert "/wiki/show/?title=hist&amp;version=2" in html
    assert "/wiki/show/?title=hist&amp;version=1" in html
    assert f"/user/{user2.username}/" in html
    assert '/wiki/diff/' in html


def test_wiki_history_by_id(client):
    page = _make_page("hist by id", body="one")
    html = client.get(f"/wiki/history/?id={page.id}").content.decode()
    assert "History of hist by id" in html
    assert "first version" in html


def test_wiki_history_empty(client):
    html = client.get("/wiki/history/?title=ghost").content.decode()
    assert "No history." in html


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------

def test_wiki_diff_view(client):
    page = _make_page("diffy", body="hello world")
    page.body = "hello brave world"
    save_wiki_page(page)
    html = client.get("/wiki/diff/?title=diffy&from=1&to=2").content.decode()
    assert "Comparing versions" in html
    assert "<ins>brave </ins>" in html
    assert "<del>" not in html.replace("<del>old text</del>", "")
    assert "&amp;version=1" in html
    assert "&amp;version=2" in html


def test_wiki_diff_invalid_range(client):
    page = _make_page("diffy bad", body="one")
    page.body = "two"
    save_wiki_page(page)
    resp = client.get("/wiki/diff/?title=diffy_bad&from=2&to=1")
    assert resp.status_code == 302
    assert resp["Location"] == "/wiki/history/?title=diffy_bad"

    resp = client.get("/wiki/diff/?title=diffy_bad&from=1&to=1")
    assert resp.status_code == 302

    resp = client.get("/wiki/diff/?title=nope&from=1&to=2")
    assert resp.status_code == 302
    assert "notice=" in resp["Location"]


# ---------------------------------------------------------------------------
# recent changes
# ---------------------------------------------------------------------------

def test_wiki_recent_changes(client):
    a = _make_page("rc one", body="a", user=_make_user("rc1"))
    b = _make_page("rc two", body="b", user=_make_user("rc2"))
    # most recent first
    b.body = "b2"
    save_wiki_page(b)

    html = client.get("/wiki/recent_changes/").content.decode()
    assert "rc one" in html
    assert "rc two" in html
    assert html.index("rc two") < html.index("rc one")

    html = client.get(f"/wiki/recent_changes/?user_id={a.user_id}").content.decode()
    assert "rc one" in html
    # the filtered table lists only the user's page; "rc_two" appears at
    # most in the unfiltered sidebar list
    table = html.split('<table width="100%"', 1)[1].split("</table>", 1)[0]
    assert "rc_one" in table
    assert "rc_two" not in table


# ---------------------------------------------------------------------------
# preview
# ---------------------------------------------------------------------------

def test_wiki_preview(client):
    resp = client.post("/wiki/preview/", {"body": "h4. Hi\n\n* one"})
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("text/html")
    body = resp.content.decode()
    assert "<h4>Hi</h4>" in body
    assert "<li>one</li>" in body


def test_wiki_preview_get(client):
    resp = client.get("/wiki/preview/?body=plain%20text")
    assert resp.status_code == 200
    assert "plain text" in resp.content.decode()


# ---------------------------------------------------------------------------
# integration points
# ---------------------------------------------------------------------------

def test_user_profile_wiki_edits(client):
    user = _make_user("wikiuser")
    _make_page("profile page", body="x", user=user)
    _make_page("profile page 2", body="y")
    html = client.get(f"/user/{user.username}/").content.decode()
    assert "Wiki Edits" in html
    assert f"/wiki/recent_changes/?user_id={user.id}" in html


def test_dtext_wiki_link_target_shows_page(client):
    """DText [[links]] point at /wiki/?title=… which must render the page."""
    _make_page("cheat code", body="up up down down")
    from booru_core.dtext import dtext_parse
    href = dtext_parse("[[cheat code]]")
    assert '/wiki/?title=cheat_code' in href
    html = client.get("/wiki/?title=cheat_code").content.decode()
    assert "up up down down" in html


# ---------------------------------------------------------------------------
# Locked-page TOCTOU (the lock is re-checked under the row lock)
# ---------------------------------------------------------------------------

def test_save_wiki_page_rechecks_lock_under_row_lock(db):
    """A mod locking the page between the caller's read and the save's
    row lock must win: a stale unlocked instance's content update is
    refused under the lock, and no version row is written for it."""
    mod = _make_user("mod", LEVEL_MOD)
    member = _make_user("member")
    _make_page("race page", body="v1", user=member)
    stale = find_wiki_page("race page")          # the member's pre-lock read

    fresh = find_wiki_page("race page")          # the mod locks in between
    fresh.is_locked = True
    fresh.user = mod
    save_wiki_page(fresh, allow_locked=True)

    stale.body = "v2 sneak"
    stale.user = member
    with pytest.raises(WikiPageError):
        save_wiki_page(stale)

    saved = find_wiki_page("race page")
    assert saved.body == "v1"
    assert saved.is_locked is True
    assert saved.version == 2                    # only the lock bump


def test_wiki_edit_race_refused_when_locked_before_save(client, monkeypatch):
    """View level: the pre-lock is_locked check passes (stale read) but
    the page is locked by the time the save takes its row lock — the
    view must surface the refusal, not write the body."""
    from booru_ui import views

    member = _make_user("member", client=client)
    page = _make_page("race page", body="v1", user=member)
    stale = find_wiki_page("race page")

    mod = _make_user("mod", LEVEL_MOD)
    page.is_locked = True
    page.user = mod
    save_wiki_page(page, allow_locked=True)      # locked in the DB now

    monkeypatch.setattr(views, "find_wiki_page", lambda title: stale)
    resp = client.post(
        "/wiki/edit/?title=race_page",
        {"wiki_page[title]": "race page", "wiki_page[body]": "sneak"},
    )
    assert resp.status_code == 403
    assert "Page is locked" in resp.content.decode()
    assert WikiPage.objects.get(title="race_page").body == "v1"


def test_wiki_rename_locked_page_allowed_for_mod(client):
    """Moebooru's rename is mod-only and works on locked pages — the
    under-lock recheck must not break it."""
    mod = _make_user("mod", LEVEL_MOD, client=client)
    _make_page("old title", body="x", user=_make_user("member"))
    page = find_wiki_page("old_title")
    page.is_locked = True
    page.user = mod
    save_wiki_page(page, allow_locked=True)

    resp = client.post(
        "/wiki/rename/?title=old_title",
        {"wiki_page[title]": "new title"},
    )
    assert resp.status_code == 302
    renamed = find_wiki_page("new_title")
    assert renamed is not None
    assert renamed.is_locked is True
    assert find_wiki_page("old_title") is None
