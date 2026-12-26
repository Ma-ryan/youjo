"""
Tests for the /tag/cloud page (Moebooru ``tag#cloud`` port): the top 100
tags by post count, shown alphabetically as a size-weighted cloud
(font size ``ln(post_count) / 6``, floored at 0.8em), the "N posts"
tooltips, and the empty state.
"""
from __future__ import annotations

import re

import pytest
from django.test import Client

from booru_core.models import Tag

pytestmark = pytest.mark.django_db


@pytest.fixture
def client(db):
    return Client()


def _tag(name: str, count: int) -> Tag:
    return Tag.objects.create(name=name, post_count=count)


def _tag_list_html(body: str) -> str:
    """Just the #tag-list div's inner HTML (the footer's own /?tags=
    links must not leak into the assertions)."""
    m = re.search(r'<div id="tag-list">(.*?)</div>', body, re.S)
    return m.group(1) if m else ""


def _cloud_links(body: str) -> list[str]:
    return re.findall(r'href="/\?tags=([^"]+)"', _tag_list_html(body))


def _font_sizes(body: str) -> list[tuple[str, str]]:
    """(tag name, font-size) pairs in page order."""
    return re.findall(
        r'href="/\?tags=([^"]+)" style="font-size: ([\d.]+)em"',
        _tag_list_html(body),
    )


def test_cloud_renders_with_weighted_links(client):
    _tag("solo", 1)
    _tag("big", 1000)
    body = client.get("/tag/cloud/").content.decode()
    sizes = _font_sizes(body)
    # alphabetical (Moebooru sorts the top-N by name after the count cut)
    assert sizes == [("big", "1.2"), ("solo", "0.8")]
    # tooltips: "N posts" (Moebooru does not pluralize: "1 posts")
    assert 'title="1000 posts"' in body
    assert 'title="1 posts"' in body


def test_cloud_font_size_steps(client):
    _tag("one", 1)        # ln(1)/6 = 0 -> floor 0.8
    _tag("hundred", 100)  # 0.768 -> 0.8
    _tag("thousand", 1000)   # 1.151 -> 1.2
    _tag("tenk", 10000)      # 1.535 -> 1.5
    _tag("hundredk", 100000)  # 1.919 -> 1.9
    sizes = dict(_font_sizes(client.get("/tag/cloud/").content.decode()))
    assert sizes == {
        "hundred": "0.8",
        "hundredk": "1.9",
        "one": "0.8",
        "tenk": "1.5",
        "thousand": "1.2",
    }


def test_cloud_top_100_by_count(client):
    for i in range(1, 106):
        _tag(f"t{i:04d}", i)
    body = client.get("/tag/cloud/").content.decode()
    names = _cloud_links(body)
    assert len(names) == 100
    # counts 1..5 fall out of the top 100
    for i in range(1, 6):
        assert f"t{i:04d}" not in names
    assert "t0006" in names
    assert "t0105" in names
    # shown alphabetically
    assert names == sorted(names)


def test_cloud_excludes_zero_count_tags(client):
    _tag("used", 3)
    _tag("unused", 0)
    names = _cloud_links(client.get("/tag/cloud/").content.decode())
    assert names == ["used"]


def test_cloud_empty_state(client):
    body = client.get("/tag/cloud/").content.decode()
    assert "<h4>There are no tags.</h4>" in body
    assert _cloud_links(body) == []


def test_cloud_urlencodes_tag_names(client):
    _tag("a b", 5)
    body = client.get("/tag/cloud/").content.decode()
    assert 'href="/?tags=a%20b"' in body
    assert ">a b</a>" in body
