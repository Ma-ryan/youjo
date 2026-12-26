"""
Tests for the popular pages (Moebooru ``post#popular_recent`` /
``#popular_by_day`` / ``#popular_by_week`` / ``#popular_by_month`` port).

Covers the scoring + windowing (top 40 by score inside the period), the
1d/1w/1m/1y periods, deleted-excluded/pending-included visibility, the
day/week(Sunday)/month query params with prev/next navigation, the 400s
on bad dates, and the shared subnavbar links.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

import pytest
from django.test import Client
from django.utils import timezone

from booru_core.models import Post
from booru_ui.views import POPULAR_POSTS_LIMIT

# 2026-11-08 is a Sunday (used for the week-boundary tests).
SUN = date(2026, 11, 8)


@pytest.fixture
def client(db):
    return Client()


def _post(post_factory, when, score: int = 0, status: str = Post.STATUS_ACTIVE):
    return post_factory(created_at=when, score=score, status=status)


def _utc(day: date, hour: int = 12):
    """A UTC datetime on ``day`` at noon (safely inside the day)."""
    from datetime import datetime as dt, timezone as dt_tz

    return dt(day.year, day.month, day.day, hour, 0, tzinfo=dt_tz.utc)


def _get(client: Client, url: str) -> str:
    """GET ``url`` and return the HTML with &amp; normalised to & so href
    assertions can use plain query strings."""
    return client.get(url).content.decode().replace("&amp;", "&")


def _ids_in(body: str) -> list[int]:
    return [int(m) for m in re.findall(r'id="p(\d+)"', body)]


def _q(day: date) -> str:
    return f"?year={day.year}&month={day.month}&day={day.day}"


# ---------------------------------------------------------------------------
# popular_recent
# ---------------------------------------------------------------------------


def test_recent_default_window_and_ordering(client, post_factory):
    now = timezone.now()
    a = _post(post_factory, now - timedelta(hours=2), score=50)
    b = _post(post_factory, now - timedelta(hours=5), score=100)
    c = _post(post_factory, now - timedelta(hours=1), score=10)
    d = _post(post_factory, now - timedelta(days=2), score=999)

    body = _get(client, "/post/popular_recent/")
    assert "Last 24 hours" in body  # active period shown as text
    for tab in ("1w", "1m", "1y"):
        assert f'href="/post/popular_recent/?period={tab}"' in body
    ids = _ids_in(body)
    assert ids == [b.id, a.id, c.id]  # score desc, d outside the window


def test_recent_periods(client, post_factory):
    now = timezone.now()
    p2d = _post(post_factory, now - timedelta(days=2), score=1)
    p10d = _post(post_factory, now - timedelta(days=10), score=2)
    p60d = _post(post_factory, now - timedelta(days=60), score=3)
    p400d = _post(post_factory, now - timedelta(days=400), score=4)

    def ids(period: str) -> list[int]:
        return _ids_in(_get(client, f"/post/popular_recent/?period={period}"))

    assert ids("1d") == []
    assert ids("1w") == [p2d.id]
    assert ids("1m") == [p10d.id, p2d.id]
    assert ids("1y") == [p60d.id, p10d.id, p2d.id]
    assert p400d.id not in ids("1y")

    # unknown period falls back to 1d (Moebooru sets params[:period] = "1d")
    body = _get(client, "/post/popular_recent/?period=garbage")
    assert "Last 24 hours" in body
    assert _ids_in(body) == []
    assert "Last week" in _get(client, "/post/popular_recent/?period=1w")


def test_recent_excludes_deleted_includes_pending(client, post_factory):
    now = timezone.now()
    active = _post(post_factory, now - timedelta(hours=3), score=5)
    pending = _post(post_factory, now - timedelta(hours=3), score=9,
                    status=Post.STATUS_PENDING)
    deleted = _post(post_factory, now - timedelta(hours=3), score=99,
                    status=Post.STATUS_DELETED)

    ids = _ids_in(_get(client, "/post/popular_recent/"))
    assert ids == [pending.id, active.id]
    assert deleted.id not in ids


def test_recent_limit_40(client, post_factory):
    now = timezone.now()
    for score in range(1, 46):
        _post(post_factory, now - timedelta(hours=1), score=score)

    ids = _ids_in(_get(client, "/post/popular_recent/"))
    assert len(ids) == POPULAR_POSTS_LIMIT == 40


# ---------------------------------------------------------------------------
# popular_by_day
# ---------------------------------------------------------------------------


def test_by_day_default_today_and_filtering(client, post_factory):
    today = timezone.localdate()
    today_post = _post(post_factory, _utc(today), score=10)
    yest = today - timedelta(days=1)
    yest_post = _post(post_factory, _utc(yest), score=999)

    body = _get(client, "/post/popular_by_day/")
    assert today.strftime("%B %d, %Y") in body
    assert _ids_in(body) == [today_post.id]

    body = _get(client, f"/post/popular_by_day/{_q(yest)}")
    assert _ids_in(body) == [yest_post.id]


def _day_nav(html: str) -> str:
    """The date-arrow h3 inside #post-popular. Presence/absence of the
    arrows is scoped to this block because the navbar's "More »" item
    (Moebooru label) carries a » of its own on every page."""
    i = html.find('id="post-popular"')
    j = html.find("<h3>", i)
    return html[j:html.find("</h3>", j)]


def test_by_day_next_link(client, post_factory):
    today = timezone.localdate()
    _post(post_factory, _utc(today), score=1)

    # Moebooru shows » on the current day (midnight < now), never on future
    # days; « is always present.
    nav = _day_nav(_get(client, "/post/popular_by_day/"))
    assert "&raquo;" in nav
    assert "&laquo;" in nav

    tomorrow = today + timedelta(days=1)
    nav = _day_nav(_get(client, f"/post/popular_by_day/{_q(tomorrow)}"))
    assert "&raquo;" not in nav
    assert "&laquo;" in nav


def test_by_day_invalid_dates_400(client, post_factory):
    assert client.get("/post/popular_by_day/?year=abc").status_code == 400
    assert client.get("/post/popular_by_day/?year=2026&month=13").status_code == 400
    assert client.get("/post/popular_by_day/?year=2026&month=2&day=30").status_code == 400
    assert client.get("/post/popular_by_day/?year=2026&month=4").status_code == 200


# ---------------------------------------------------------------------------
# popular_by_week
# ---------------------------------------------------------------------------


def test_by_week_sunday_boundaries(client, post_factory):
    # week of 2026-11-08 (Sun) .. 2026-11-14 (Sat)
    sun = _post(post_factory, _utc(SUN), score=10)
    sat = _post(post_factory, _utc(SUN + timedelta(days=6)), score=20)
    next_sun = _post(post_factory, _utc(SUN + timedelta(days=7)), score=30)
    prev_sun = _post(post_factory, _utc(SUN - timedelta(days=7)), score=40)

    # querying any day of the week (here the Monday) selects the whole
    # Sunday..Saturday week
    body = _get(client, f"/post/popular_by_week/?year=2026&month=11&day=9")
    assert _ids_in(body) == [sat.id, sun.id]
    assert next_sun.id not in _ids_in(body)
    assert prev_sun.id not in _ids_in(body)
    # header shows the Sunday..Saturday range
    assert (SUN.strftime("%B %d, %Y") + " - "
            + (SUN + timedelta(days=6)).strftime("%B %d, %Y")) in body

    # the following week
    body = _get(client, f"/post/popular_by_week/?year=2026&month=11&day=15")
    assert _ids_in(body) == [next_sun.id]


def test_by_week_navigation(client, post_factory):
    today = timezone.localdate()
    week_start = today - timedelta(days=(today.weekday() + 1) % 7)
    _post(post_factory, _utc(week_start), score=1)

    body = _get(client, f"/post/popular_by_week/{_q(week_start)}")
    # « points to the previous Sunday
    prev = week_start - timedelta(days=7)
    assert f"/post/popular_by_week/{_q(prev)}" in body
    # » points to the next Sunday (the current week is not in the future)
    nxt = week_start + timedelta(days=7)
    assert f"/post/popular_by_week/{_q(nxt)}" in body


def test_by_week_invalid_dates_400(client, post_factory):
    assert client.get("/post/popular_by_week/?year=2026&month=2&day=31").status_code == 400


# ---------------------------------------------------------------------------
# popular_by_month
# ---------------------------------------------------------------------------


def test_by_month_filtering(client, post_factory):
    oct_post = _post(post_factory, _utc(date(2026, 10, 15)), score=10)
    nov_a = _post(post_factory, _utc(date(2026, 11, 1)), score=20)
    nov_b = _post(post_factory, _utc(date(2026, 11, 30)), score=30)
    dec_post = _post(post_factory, _utc(date(2026, 12, 1)), score=999)

    body = _get(client, "/post/popular_by_month/?year=2026&month=11")
    assert _ids_in(body) == [nov_b.id, nov_a.id]
    assert oct_post.id not in _ids_in(body)
    assert dec_post.id not in _ids_in(body)
    assert "November 2026" in body

    body = _get(client, "/post/popular_by_month/?year=2026&month=12")
    assert _ids_in(body) == [dec_post.id]


def test_by_month_navigation(client, post_factory):
    today = timezone.localdate()
    month_start = today.replace(day=1)
    _post(post_factory, _utc(month_start), score=1)

    body = _get(
        client, f"/post/popular_by_month/?year={month_start.year}&month={month_start.month}"
    )
    # « previous month (crosses the year boundary in January)
    if month_start.month == 1:
        prev = f"/post/popular_by_month/?year={month_start.year - 1}&month=12"
    else:
        prev = f"/post/popular_by_month/?year={month_start.year}&month={month_start.month - 1}"
    assert prev in body
    # » next month (the current month is not in the future)
    if month_start.month == 12:
        nxt = f"/post/popular_by_month/?year={month_start.year + 1}&month=1"
    else:
        nxt = f"/post/popular_by_month/?year={month_start.year}&month={month_start.month + 1}"
    assert nxt in body

    # January's « always crosses to the previous year's December
    body = _get(client, "/post/popular_by_month/?year=2027&month=1")
    assert "/post/popular_by_month/?year=2026&month=12" in body


def test_by_month_invalid_dates_400(client, post_factory):
    assert client.get("/post/popular_by_month/?year=2026&month=0").status_code == 400
    # month without year defaults to today (Moebooru set_query_date)
    assert client.get("/post/popular_by_month/?month=11").status_code == 200


# ---------------------------------------------------------------------------
# shared subnavbar
# ---------------------------------------------------------------------------


def test_subnavbar_on_all_pages(client, post_factory):
    today = timezone.localdate()
    yest = today - timedelta(days=1)

    def check(body: str, d: date):
        assert f"/post/popular_by_day/{_q(d)}" in body
        assert f"/post/popular_by_week/{_q(d)}" in body
        assert f"/post/popular_by_month/?year={d.year}&month={d.month}" in body

    # recent (1d): anchored at the window start (yesterday)
    check(_get(client, "/post/popular_recent/"), yest)
    # day: anchored at the queried day
    check(_get(client, "/post/popular_by_day/"), today)
    # week: anchored at the Sunday containing the queried day
    check(_get(client, "/post/popular_by_week/?year=2026&month=11&day=9"), SUN)
    # month: anchored at the 1st of the queried month
    check(_get(client, "/post/popular_by_month/?year=2026&month=11"),
          date(2026, 11, 1))
