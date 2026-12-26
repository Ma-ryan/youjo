"""
Tests for the /report pages (Moebooru ``ReportController`` + lib/report.rb
ports): the four shared "common" reports (tag / note / wiki updates, post
uploads) and the votes report.

Covers anonymous access, the date/limit/level form (defaults, echoes,
fallbacks, clamping), the date window (Moebooru BETWEEN-midnight bounds),
the top-N + "Other" rows, percentages, the tag-uploads subtraction (and
Moebooru's unadjusted-sum quirk), per-report change links and the
subnavbar, plus the votes star breakdown and its links.
"""
from __future__ import annotations

import re
import uuid
from datetime import date, datetime, time, timedelta, timezone as dt_timezone

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_MEMBER,
    LEVEL_MOD,
    Note,
    NoteVersion,
    Post,
    PostHistory,
    PostVote,
    UserProfile,
    WikiPage,
    WikiPageVersion,
)

User = get_user_model()

COMMON_PAGES = {
    "/report/tag_updates/": "Tag Updates",
    "/report/note_updates/": "Note Updates",
    "/report/wiki_updates/": "Wiki Updates",
    "/report/post_uploads/": "Post Uploads",
}

TODAY = date.today()
DEFAULT_START = TODAY - timedelta(days=3)
DEFAULT_END = TODAY + timedelta(days=1)


@pytest.fixture
def client(db):
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER) -> User:
    user = User.objects.create_user(username=username, password="pw12345!")
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _post(user, status: str = Post.STATUS_ACTIVE) -> Post:
    return Post.objects.create(
        file_size=1024,
        width=100,
        height=100,
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        status=status,
        creator=user,
    )


def _at(day: date, hour: int = 12) -> datetime:
    """A tz-aware UTC timestamp on ``day`` at ``hour`` (midnight = 0)."""
    return datetime(day.year, day.month, day.day, hour, 0, 0, tzinfo=dt_timezone.utc)


def _tag_row(user, post=None, day: date | None = None, tags: str = "a b",
             tags_previous: str | None = "c", hour: int = 12) -> PostHistory:
    if post is None:
        post = _post(user)
    row = PostHistory.objects.create(
        post=post, user=user, tags=tags, tags_previous=tags_previous
    )
    if day is not None:
        PostHistory.objects.filter(pk=row.pk).update(created_at=_at(day, hour))
    return row


def _note_row(user, day: date | None = None, hour: int = 12) -> NoteVersion:
    post = _post(user)
    note = Note.objects.create(post=post, author=user, body="nb")
    row = NoteVersion.objects.create(note=note, post=post, author=user, version=1)
    if day is not None:
        NoteVersion.objects.filter(pk=row.pk).update(created_at=_at(day, hour))
    return row


def _wiki_row(user, day: date | None = None, hour: int = 12) -> WikiPageVersion:
    page = WikiPage.objects.create(title=f"page-{uuid.uuid4().hex[:8]}")
    row = WikiPageVersion.objects.create(
        wiki_page=page, user=user, title=page.title, body="b", version=1
    )
    if day is not None:
        WikiPageVersion.objects.filter(pk=row.pk).update(created_at=_at(day, hour))
    return row


def _upload(user, day: date | None = None, hour: int = 12,
            status: str = Post.STATUS_ACTIVE) -> Post:
    post = _post(user, status=status)
    if day is not None:
        Post.objects.filter(pk=post.pk).update(created_at=_at(day, hour))
    return post


def _vote(user, score: int, day: date | None = None, hour: int = 12) -> PostVote:
    vote = PostVote.objects.create(post=_post(user), user=user, score=score)
    if day is not None:
        PostVote.objects.filter(pk=vote.pk).update(updated_at=_at(day, hour))
    return vote


def _data_rows(body: str) -> list[str]:
    """The report table's data rows (the cycle even/odd <tr> blocks)."""
    return re.findall(r'<tr class="(?:even|odd)">.*?</tr>', body, re.S)


def _cells(row: str) -> list[str]:
    return re.findall(r'<td>(.*?)</td>', row, re.S)


def _row_usernames(body: str) -> list[str]:
    out = []
    for row in _data_rows(body):
        first = _cells(row)[0]
        m = re.search(r'<a href="/user/(\w+)/">(\w+)</a>', first)
        out.append(m.group(2) if m else first)
    return out


def _change_counts(body: str) -> list[str]:
    """The Changes column values in row order (the 2nd <td> of each row)."""
    return [
        re.sub(r"<[^>]+>", "", _cells(row)[1]) for row in _data_rows(body)
    ]


def _percentages(body: str) -> list[str]:
    return [_cells(row)[2] for row in _data_rows(body)]


# ---------------------------------------------------------------------------
# Rendering / form
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path,title", sorted(COMMON_PAGES.items()))
def test_common_pages_render_anonymous(client, path, title):
    resp = client.get(path)
    assert resp.status_code == 200
    body = resp.content.decode()
    assert f"<h4>Report {title}</h4>" in body
    # the form defaults: 3 days ago .. tomorrow, limit 29
    assert f'value="{DEFAULT_START.isoformat()}"' in body
    assert f'value="{DEFAULT_END.isoformat()}"' in body
    assert 'name="limit" id="limit" size="5" value="29"' in body
    # the level select: Any + every Moebooru level
    assert "<option value=\"\" selected>Any</option>" in body
    for level, label in [
        (0, "Unactivated"), (10, "Blocked"), (20, "Member"), (30, "Privileged"),
        (33, "Contributor"), (35, "Janitor"), (40, "Mod"), (50, "Admin"),
    ]:
        assert f'<option value="{level}">{label} ({level})</option>' in body
    # the empty table still has the Other row and the Total tfoot
    assert ">Other<" in body
    assert "<td>Total</td>" in body
    # the subnavbar: all four reports anchored at the dates
    for other in COMMON_PAGES:
        assert (
            f'href="{other}?start_date={DEFAULT_START.isoformat()}'
            f"&amp;end_date={DEFAULT_END.isoformat()}"
        ) in body, f"{other} missing from subnavbar"


def test_common_form_echoes_params(client):
    _make_user("rEcho")
    body = client.get(
        "/report/note_updates/?"
        "start_date=2026-11-01&end_date=2026-11-15&limit=7&level=35"
    ).content.decode()
    assert 'name="start_date" id="start_date" size="10" value="2026-11-01"' in body
    assert 'name="end_date" id="end_date" size="10" value="2026-11-15"' in body
    assert 'name="limit" id="limit" size="5" value="7"' in body
    assert '<option value="35" selected>Janitor (35)</option>' in body
    assert '<option value="" selected>Any</option>' not in body


def test_common_form_invalid_params_fall_back(client):
    body = client.get(
        "/report/tag_updates/?start_date=garbage&end_date=2026-13-45&limit=abc&level=xyz"
    ).content.decode()
    # unparseable dates -> defaults
    assert f'value="{DEFAULT_START.isoformat()}"' in body
    assert f'value="{DEFAULT_END.isoformat()}"' in body
    # Moebooru String#to_i: "abc".to_i == 0 -> 0.clamp(1, 100) == 1
    assert 'name="limit" id="limit" size="5" value="1"' in body
    # unparseable level -> Any
    assert "<option value=\"\" selected>Any</option>" in body


def test_limit_clamp(client):
    a = _make_user("rClampA")
    b = _make_user("rClampB")
    c = _make_user("rClampC")
    d = _make_user("rClampD")
    for _ in range(4):
        _tag_row(a)
    for _ in range(3):
        _tag_row(b)
    for _ in range(2):
        _tag_row(c)
    _tag_row(d)

    body = client.get("/report/tag_updates/?limit=2").content.decode()
    assert _row_usernames(body) == ["rClampA", "rClampB", "Other"]

    body = client.get("/report/tag_updates/?limit=0").content.decode()
    assert _row_usernames(body) == ["rClampA", "Other"]

    body = client.get("/report/tag_updates/?limit=999").content.decode()
    assert _row_usernames(body) == ["rClampA", "rClampB", "rClampC", "rClampD", "Other"]


# ---------------------------------------------------------------------------
# tag_updates
# ---------------------------------------------------------------------------


def test_tag_updates_subtracts_uploads_and_uses_unadjusted_sum(client):
    # Each user: one upload (whose creation writes the post's first
    # tag-history row) plus some tag edit rows on that post.
    a = _make_user("rTagA")
    pa = _post(a)
    _tag_row(a, pa, tags_previous=None)  # the upload's initial row
    for _ in range(3):
        _tag_row(a, pa)
    b = _make_user("rTagB")
    pb = _post(b)
    _tag_row(b, pb, tags_previous=None)
    for _ in range(2):
        _tag_row(b, pb)
    e = _make_user("rTagE")
    pe = _post(e)
    _tag_row(e, pe, tags_previous=None)
    _tag_row(e, pe)
    d = _make_user("rTagD")  # upload only: 1 raw row, fully subtracted
    _tag_row(d, _post(d), tags_previous=None)

    body = client.get("/report/tag_updates/?limit=3").content.decode()
    # raw counts: A=4, B=3, E=2, D=1 -> top 3 A,B,E; D is Other.
    # adjusted (raw - uploads): A=3, B=2, E=1; Other stays 1.
    assert _row_usernames(body) == ["rTagA", "rTagB", "rTagE", "Other"]
    assert _change_counts(body) == ["3", "2", "1", "1"]
    # the sum stays on the UNADJUSTED total (Moebooru parity quirk):
    # 4 + 3 + 2 + 1 = 10, so percentages are 30/20/10/10.
    assert _percentages(body) == ["30.0%", "20.0%", "10.0%", "10.0%"]
    assert re.search(r"<td>Total</td>\s*<td>10</td>", body)
    # change links point at the history filtered to the user's post saves
    assert (
        f'href="/history/?search=type%3Aposts%20user%3ArTagA"'
    ) in body
    assert f'href="/user/rTagA/"' in body
    # the Other row has no links
    other_row = body.split(">Other<")[1].split("</tr>")[0]
    assert "<a " not in other_row


def test_tag_updates_counts_initial_rows_not_noop_rows(client):
    g = _make_user("rTagG")
    pg = _post(g)
    _tag_row(g, pg, tags="a b", tags_previous=None)  # g's upload row
    f = _make_user("rTagF")
    _tag_row(f, pg, tags="c d", tags_previous="a b")  # f's tag edit
    # a rating-only save by f: tags NULL -> not counted
    PostHistory.objects.create(post=pg, user=f, rating="q", rating_previous="s")

    body = client.get("/report/tag_updates/").content.decode()
    # f's edit counts (1); g's single row is its upload, so 0.
    assert _row_usernames(body) == ["rTagF", "rTagG", "Other"]
    assert _change_counts(body) == ["1", "0", "0"]
    # the raw total includes g's initial row: 2
    assert re.search(r"<td>Total</td>\s*<td>2</td>", body)


def test_date_window_boundaries(client):
    g = _make_user("rWinG")  # 5 days before start -> out
    h = _make_user("rWinH")  # 2 days after end -> out
    i = _make_user("rWinI")  # exactly the end boundary (midnight) -> in
    j = _make_user("rWinJ")  # end date at noon -> out
    k = _make_user("rWinK")  # inside the window -> in
    _note_row(g, day=TODAY - timedelta(days=5))
    _note_row(h, day=DEFAULT_END + timedelta(days=1))
    _note_row(i, day=DEFAULT_END, hour=0)
    _note_row(j, day=DEFAULT_END, hour=12)
    _note_row(k, day=DEFAULT_START, hour=12)

    body = client.get("/report/note_updates/").content.decode()
    assert _row_usernames(body) == ["rWinI", "rWinK", "Other"]
    assert "rWinG" not in body
    assert "rWinH" not in body
    assert "rWinJ" not in body


def test_level_filter(client):
    l = _make_user("rLvlL", LEVEL_MEMBER)
    pl = _post(l)
    _tag_row(l, pl, tags_previous=None)
    for _ in range(2):
        _tag_row(l, pl)  # raw 3 - 1 upload = 2
    m = _make_user("rLvlM", LEVEL_MOD)
    pm = _post(m)
    _tag_row(m, pm, tags_previous=None)
    for _ in range(3):
        _tag_row(m, pm)  # raw 4 - 1 upload = 3

    body = client.get("/report/tag_updates/?level=20").content.decode()
    assert _row_usernames(body) == ["rLvlL", "Other"]
    assert "rLvlM" not in body
    assert _change_counts(body) == ["2", "0"]

    body = client.get("/report/tag_updates/?level=40").content.decode()
    assert _row_usernames(body) == ["rLvlM", "Other"]
    assert "rLvlL" not in body
    assert _change_counts(body) == ["3", "0"]

    body = client.get("/report/tag_updates/?level=0").content.decode()
    assert _row_usernames(body) == ["rLvlM", "rLvlL", "Other"]
    assert _change_counts(body) == ["3", "2", "0"]


def test_subnavbar_follows_query_dates(client):
    _make_user("rSub")
    body = client.get(
        "/report/tag_updates/?start_date=2026-11-01&end_date=2026-11-15"
    ).content.decode()
    for other in COMMON_PAGES:
        assert (
            f'href="{other}?start_date=2026-11-01&amp;end_date=2026-11-15"'
        ) in body


# ---------------------------------------------------------------------------
# The other three common reports: data + change links
# ---------------------------------------------------------------------------


def test_note_updates_links(client):
    n = _make_user("rNote")
    _note_row(n)
    body = client.get("/report/note_updates/").content.decode()
    assert "<h4>Report Note Updates</h4>" in body
    assert f'href="/note/history/?user_id={n.id}"' in body


def test_wiki_updates_links(client):
    w = _make_user("rWiki")
    _wiki_row(w)
    body = client.get("/report/wiki_updates/").content.decode()
    assert "<h4>Report Wiki Updates</h4>" in body
    assert f'href="/wiki/recent_changes/?user_id={w.id}"' in body


def test_post_uploads_counts_all_statuses_and_links(client):
    u = _make_user("rUp")
    _upload(u)
    _upload(u, status=Post.STATUS_DELETED)
    _upload(u, status=Post.STATUS_PENDING)
    body = client.get("/report/post_uploads/").content.decode()
    assert "<h4>Report Post Uploads</h4>" in body
    assert _change_counts(body) == ["3", "0"]
    assert 'href="/?tags=user%3ArUp"' in body


# ---------------------------------------------------------------------------
# votes
# ---------------------------------------------------------------------------


def test_votes_star_breakdown_and_links(client):
    v1 = _make_user("rVote1")
    v2 = _make_user("rVote2")
    _vote(v1, 1)
    _vote(v1, 2)
    _vote(v1, 3)
    _vote(v2, 1)
    _vote(v2, 1)

    body = client.get("/report/votes/").content.decode()
    assert "<h4>Report: User Votes</h4>" in body
    assert "The following report shows user votes over the past three days." in body
    # no date/limit form on the votes page
    assert 'name="start_date"' not in body
    assert _row_usernames(body) == ["rVote1", "rVote2", "Other"]
    # totals
    assert f'href="/?tags=vote%3A%3E%3D1%3ArVote1%20order%3Avote">3</a>' in body
    assert f'href="/?tags=vote%3A%3E%3D1%3ArVote2%20order%3Avote">2</a>' in body
    # star breakdown: v1 has one of each, v2 has two 1-stars
    assert (
        'href="/?tags=vote%3A%3E%3D2%3ArVote1%20order%3Avote"'
        ' class="star" data-star="2">1 ' in body
    )
    assert (
        'href="/?tags=vote%3A%3E%3D3%3ArVote1%20order%3Avote"'
        ' class="star" data-star="3">1 ' in body
    )
    assert (
        'href="/?tags=vote%3A%3E%3D1%3ArVote2%20order%3Avote"'
        ' class="star" data-star="1">2 ' in body
    )
    # v2 has no 2/3-star votes: those cells render 0
    stars = re.findall(r'data-star="\d">(\d+)', body)
    assert stars == ["1", "1", "1", "2", "0", "0", "0", "0", "0"]
    # the Other row: plain text, no links
    other_row = body.split(">Other<")[1].split("</tr>")[0]
    assert "<a " not in other_row


def test_votes_other_row_excludes_top_users(client):
    big = _make_user("rVoteBig")
    for _ in range(3):
        _vote(big, 1)
    small = [_make_user(f"rVoteS{i:02d}") for i in range(29)]
    for s in small:
        _vote(s, 2)

    body = client.get("/report/votes/").content.decode()
    # 30 users voted; the top 29 take the list, the 30th is Other
    names = _row_usernames(body)
    assert names[0] == "rVoteBig"
    assert names[-1] == "Other"
    assert len(names) == 30
    other_row = body.split(">Other<")[1].split("</tr>")[0]
    assert "<a " not in other_row
    # Other's one vote is a 2-star
    assert 'data-star="2">1' in other_row


def test_votes_window_uses_updated_at(client):
    v = _make_user("rVoteW")
    _vote(v, 1, day=TODAY + timedelta(days=2))  # outside the window
    _vote(v, 3, day=TODAY)                      # inside

    body = client.get("/report/votes/").content.decode()
    assert _row_usernames(body) == ["rVoteW", "Other"]
    assert 'vote%3A%3E%3D1%3ArVoteW%20order%3Avote">1</a>' in body
    stars = re.findall(r'data-star="\d">(\d+)', body)
    assert stars == ["0", "0", "1", "0", "0", "0"]


def test_votes_empty_period(client):
    _make_user("rVoteE")
    _vote(_make_user("rVoteE2"), 1, day=TODAY - timedelta(days=9))
    body = client.get("/report/votes/").content.decode()
    assert _row_usernames(body) == ["Other"]
    assert _change_counts(body) == ["0"]


# ---------------------------------------------------------------------------
# /report/set_dates/ — Moebooru's dead route (ported as such)
# ---------------------------------------------------------------------------


def test_set_dates_get_404s(client):
    # Moebooru's route dispatches to the controller's *private*
    # set_dates (the before_action) → AbstractController::ActionNotFound
    # → 404
    assert client.get("/report/set_dates/").status_code == 404


def test_set_dates_post_404s(client):
    # the route matches POST too (via: [:post, :get]) — still a 404
    assert client.post("/report/set_dates/").status_code == 404


def test_set_dates_other_methods_404(client):
    # in Moebooru the other methods don't match the route at all → 404
    assert client.put("/report/set_dates/").status_code == 404
    assert client.delete("/report/set_dates/").status_code == 404


def test_set_dates_does_not_shadow_report_routes(client):
    # the literal route sits among the working report routes — they
    # still render (and the date params still flow through them, not
    # through set_dates)
    for path, title in sorted(COMMON_PAGES.items()):
        body = client.get(path).content.decode()
        assert title in body
    assert client.get("/report/votes/").status_code == 200
    body = client.get(
        f"/report/tag_updates/?start_date={TODAY}&end_date={TODAY}&limit=5"
    ).content.decode()
    assert f'value="{TODAY.isoformat()}"' in body
    assert 'value="5"' in body
