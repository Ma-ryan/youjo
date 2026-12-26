"""
Tests for /tag/popular_by_day, /tag/popular_by_week, /tag/popular_by_month
(Moebooru ``tag#popular_by_*`` port).

Each page shows the top 50 tags by post count for the period as a
size-weighted cloud (``ln(count) / divisor`` em, 0.8 floor; divisors
1.5/3/4), with «/» period navigation. Posts are counted by
``created_at`` window, any status (Moebooru joins unscored ``_posts``).
"""
from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta, timezone as dt_timezone

import pytest
from django.test import Client
from django.utils import timezone

from booru_core.models import Post, Tag

pytestmark = pytest.mark.django_db

# Fixed past dates (2026-11-01 is a Sunday):
DAY = date(2026, 11, 5)          # a Thursday
WEEK_START = date(2026, 11, 1)   # Sunday
WEEK_END = date(2026, 11, 7)     # Saturday
MONTH = date(2026, 11, 1)


@pytest.fixture
def client(db):
    from django.test import Client

    return Client()


def _utc(day: date, hour: int = 12, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute,
                    tzinfo=dt_timezone.utc)


def _tag(name: str) -> Tag:
    return Tag.objects.create(name=name)


def _post(tags: list[str], when: datetime, status=Post.STATUS_ACTIVE) -> Post:
    post = Post.objects.create(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=1024,
        width=800,
        height=600,
        status=status,
        cached_tags=" ".join(tags),
        tag_array=list(tags),
    )
    Post.objects.filter(pk=post.pk).update(created_at=when)
    post.refresh_from_db()
    return post


def _cloud_links(body: str) -> list[tuple[str, str, int]]:
    """(name, size, count) per anchor in the #tag-list div, page order."""
    match = re.search(r'<div id="tag-list">(.*?)</div>', body, re.S)
    assert match, "no #tag-list div found"
    return [
        (name, size, int(count))
        for size, count, name in re.findall(
            r'<a href="/\?tags=[^"]+" style="font-size: ([\d.]+)em" '
            r'title="(\d+) posts">([^<]+)</a>',
            match.group(1),
        )
    ]


def _get(client, path: str, **params) -> str:
    query = "&".join(f"{k}={v}" for k, v in params.items())
    url = f"{path}?" + query if query else path
    resp = client.get(url)
    assert resp.status_code == 200, (url, resp.status_code)
    return resp.content.decode()


# ---------------------------------------------------------------------------
# Day page
# ---------------------------------------------------------------------------


def test_day_window(client):
    _tag("in"); _tag("before"); _tag("after")
    _post(["in"], _utc(DAY, 12))
    _post(["before"], _utc(DAY - timedelta(days=1), 23, 59))
    _post(["after"], _utc(DAY + timedelta(days=1), 0, 0))

    body = _get(client, "/tag/popular_by_day/", year=2026, month=11, day=5)
    names = [name for name, _, _ in _cloud_links(body)]
    assert names == ["in"]
    assert "November 05, 2026" in body


def test_day_nav_links(client):
    body = _get(client, "/tag/popular_by_day/", year=2026, month=11, day=5)
    assert (
        'href="/tag/popular_by_day/?year=2026&amp;month=11&amp;day=4">'
        "&laquo;"
    ) in body
    assert (
        'href="/tag/popular_by_day/?year=2026&amp;month=11&amp;day=6">'
        "&raquo;"
    ) in body


def test_day_future_has_no_next_link(client):
    body = _get(client, "/tag/popular_by_day/", year=2027, month=1, day=1)
    # scope to the date-arrow h3: the navbar's "More »" item carries a »
    # of its own on every page (Moebooru menu label)
    i = body.find('id="tag-popular"')
    j = body.find("<h3>", i)
    nav = body[j:body.find("</h3>", j)]
    assert "&laquo;" in nav
    assert "&raquo;" not in nav


def test_day_bad_date_400(client):
    assert client.get(
        "/tag/popular_by_day/?year=2026&month=13"
    ).status_code == 400


def test_day_default_is_today(client):
    today = timezone.localdate()
    _tag("now")
    _post(["now"], timezone.now())
    body = client.get("/tag/popular_by_day/").content.decode()
    assert today.strftime("%B %d, %Y") in body
    names = [name for name, _, _ in _cloud_links(body)]
    assert "now" in names


# ---------------------------------------------------------------------------
# Week page (Sunday start)
# ---------------------------------------------------------------------------


def test_week_window_sunday_start(client):
    for name in ("in_sun", "prev_sat", "next_sat", "next_sun"):
        _tag(name)
    _post(["in_sun"], _utc(WEEK_START, 0, 0))
    _post(["prev_sat"], _utc(WEEK_START - timedelta(days=1), 23, 59))
    _post(["next_sat"], _utc(WEEK_END, 23, 59))
    _post(["next_sun"], _utc(WEEK_END + timedelta(days=1), 0, 0))

    # anchor mid-week: any day of the week selects the same period
    body = _get(client, "/tag/popular_by_week/", year=2026, month=11, day=4)
    names = [name for name, _, _ in _cloud_links(body)]
    assert names == ["in_sun", "next_sat"]
    assert "November 01, 2026 - November 07, 2026" in body


def test_week_nav_links(client):
    body = _get(client, "/tag/popular_by_week/", year=2026, month=11, day=4)
    # week is Nov 1-7, so prev Sunday is Oct 25 and next is Nov 8
    assert (
        'href="/tag/popular_by_week/?year=2026&amp;month=10&amp;day=25">'
        "&laquo;"
    ) in body
    assert (
        'href="/tag/popular_by_week/?year=2026&amp;month=11&amp;day=8">'
        "&raquo;"
    ) in body


def test_week_bad_date_400(client):
    assert client.get(
        "/tag/popular_by_week/?year=2026&month=11&day=40"
    ).status_code == 400


# ---------------------------------------------------------------------------
# Month page
# ---------------------------------------------------------------------------


def test_month_window(client):
    _tag("in"); _tag("prev"); _tag("next")
    _post(["in"], _utc(MONTH.replace(day=30), 23, 59))
    _post(["prev"], _utc(MONTH.replace(month=10, day=31), 23, 59))
    _post(["next"], _utc(MONTH.replace(month=12, day=1), 0, 0))

    body = _get(client, "/tag/popular_by_month/", year=2026, month=11)
    names = [name for name, _, _ in _cloud_links(body)]
    assert names == ["in"]
    assert "November 2026" in body


def test_month_nav_links(client):
    body = _get(client, "/tag/popular_by_month/", year=2026, month=11)
    assert 'href="/tag/popular_by_month/?year=2026&amp;month=10">&laquo;' in body
    assert 'href="/tag/popular_by_month/?year=2026&amp;month=12">&raquo;' in body


def test_month_year_rollover(client):
    body = _get(client, "/tag/popular_by_month/", year=2026, month=1)
    assert 'href="/tag/popular_by_month/?year=2025&amp;month=12">&laquo;' in body
    assert 'href="/tag/popular_by_month/?year=2026&amp;month=2">&raquo;' in body


# ---------------------------------------------------------------------------
# Count semantics
# ---------------------------------------------------------------------------


def test_top_50_cut_alphabetical(client):
    for i in range(1, 56):
        _tag(f"t{i:04d}")
    for i in range(1, 56):
        _post([f"t{i:04d}"], _utc(DAY, 10))

    body = _get(client, "/tag/popular_by_day/", year=2026, month=11, day=5)
    links = _cloud_links(body)
    assert len(links) == 50
    names = [name for name, _, _ in links]
    # alphabetical page order, and the 55th tag made the cut (ties on count)
    assert names == sorted(names)
    assert names[0] == "t0001"
    assert names[-1] == "t0050"
    assert "t0055" not in names


def test_deleted_posts_counted(client):
    _tag("del")
    _post(["del"], _utc(DAY, 9), status=Post.STATUS_DELETED)
    body = _get(client, "/tag/popular_by_day/", year=2026, month=11, day=5)
    names = [name for name, _, _ in _cloud_links(body)]
    assert names == ["del"]


def test_ghost_tags_excluded(client):
    _tag("real")  # "ghost" has no Tag row
    _post(["ghost", "real"], _utc(DAY, 9))
    body = _get(client, "/tag/popular_by_day/", year=2026, month=11, day=5)
    names = [name for name, _, _ in _cloud_links(body)]
    assert names == ["real"]


def test_counts_reflect_post_counts(client):
    _tag("a"); _tag("b")
    _post(["a"], _utc(DAY, 8))
    _post(["a"], _utc(DAY, 9))
    _post(["a", "b"], _utc(DAY, 10))
    body = _get(client, "/tag/popular_by_day/", year=2026, month=11, day=5)
    counts = {name: count for name, _, count in _cloud_links(body)}
    assert counts == {"a": 3, "b": 1}


# ---------------------------------------------------------------------------
# Font sizes (divisors 1.5 / 3 / 4)
# ---------------------------------------------------------------------------


@pytest.fixture
def big_day(client):
    _tag("small")
    _tag("big")
    _post(["small"], _utc(DAY, 8))
    for i in range(100):
        _post(["big"], _utc(DAY, 9))
    return client


def test_day_font_sizes(big_day):
    body = _get(big_day, "/tag/popular_by_day/", year=2026, month=11, day=5)
    sizes = {name: size for name, size, _ in _cloud_links(body)}
    assert sizes["small"] == "0.8"   # ln(1)/1.5 = 0 → floor
    assert sizes["big"] == "3.1"     # ln(100)/1.5 = 3.07


def test_week_font_sizes(big_day):
    body = _get(big_day, "/tag/popular_by_week/", year=2026, month=11, day=5)
    sizes = {name: size for name, size, _ in _cloud_links(body)}
    assert sizes["small"] == "0.8"
    assert sizes["big"] == "1.5"     # ln(100)/3 = 1.535


def test_month_font_sizes(big_day):
    body = _get(big_day, "/tag/popular_by_month/", year=2026, month=11)
    sizes = {name: size for name, size, _ in _cloud_links(body)}
    assert sizes["small"] == "0.8"
    assert sizes["big"] == "1.2"     # ln(100)/4 = 1.151


# ---------------------------------------------------------------------------
# Navigation & access
# ---------------------------------------------------------------------------


def test_subnavbar_links(client):
    body = _get(client, "/tag/popular_by_day/", year=2026, month=11, day=5)
    assert (
        'href="/tag/popular_by_day/?year=2026&amp;month=11&amp;day=5">'
        "Popular (by day)</a>"
    ) in body
    assert (
        'href="/tag/popular_by_week/?year=2026&amp;month=11&amp;day=5">'
        "Popular (by week)</a>"
    ) in body
    assert (
        'href="/tag/popular_by_month/?year=2026&amp;month=11">'
        "Popular (by month)</a>"
    ) in body


def test_top_menu_tags_popular_link(client):
    body = client.get("/").content.decode()
    assert '<a href="/tag/popular_by_day/">Popular</a>' in body


def test_tag_alias_subnav_has_popular(client):
    body = client.get("/tag/alias/").content.decode()
    assert '<a href="/tag/popular_by_day/">Popular</a>' in body


def test_pages_are_public(client):
    for path in ("/tag/popular_by_day/", "/tag/popular_by_week/",
                 "/tag/popular_by_month/"):
        assert client.get(path).status_code == 200, path
