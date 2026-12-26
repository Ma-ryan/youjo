"""
Index guardrail: EXPLAIN (ANALYZE, BUFFERS) must show index scans and
**zero sequential scans** on the representative queries:

* empty query (ORDER BY id DESC LIMIT 16),
* two-tag containment query (tag1 tag2),
* negative query (-tag3).
"""
from __future__ import annotations

import pytest
from django.db import connection

from booru_core.models import Post


def explain_analyze(qs) -> str:
    sql, params = qs.query.get_compiler(connection.alias).as_sql()
    with connection.cursor() as cur:
        cur.execute(f"EXPLAIN (ANALYZE, BUFFERS) {sql}", tuple(params))
        return "\n".join(row[0] for row in cur.fetchall())


@pytest.mark.django_db
def test_empty_query_no_seq_scan(seed_posts):
    qs = Post.objects.exclude(status=Post.STATUS_DELETED).order_by("-id")[:16]
    plan = explain_analyze(qs)
    assert "Seq Scan" not in plan, plan
    assert "Index" in plan, plan


@pytest.mark.django_db
def test_two_tag_query_no_seq_scan(seed_posts):
    # a selective pair → the pure array_ops GIN index is the cheapest path
    qs = (
        Post.objects.filter(tag_array__contains=["artist_epsilon", "watermark"])
        .order_by("-id")[:16]
    )
    plan = explain_analyze(qs)
    assert "Seq Scan" not in plan, plan
    assert "post_tag_array_gin" in plan, plan


@pytest.mark.django_db
def test_two_tag_query_common_tags_no_seq_scan(seed_posts):
    # a broad, common pair — planner may pick the id-desc index scan
    # with filter instead of the GIN, but must not seq-scan.
    qs = (
        Post.objects.filter(tag_array__contains=["1girl", "smile"])
        .order_by("-id")[:16]
    )
    plan = explain_analyze(qs)
    assert "Seq Scan" not in plan, plan
    assert "Index" in plan, plan


@pytest.mark.django_db
def test_negative_query_no_seq_scan(seed_posts):
    qs = (
        Post.objects.exclude(tag_array__overlap=["1girl"])
        .order_by("-id")[:16]
    )
    plan = explain_analyze(qs)
    assert "Seq Scan" not in plan, plan
    assert "Index" in plan, plan


@pytest.mark.django_db
def test_wildcard_query_no_seq_scan(seed_posts):
    # wildcard resolves to concrete tag names → same GIN overlap path
    from booru_core.search import SearchQuery

    qs = SearchQuery.parse("artist_epsilon*").apply(
        Post.objects.exclude(status=Post.STATUS_DELETED)
    )[:16]
    plan = explain_analyze(qs)
    assert "Seq Scan" not in plan, plan


@pytest.mark.django_db
def test_rating_filter_no_seq_scan(seed_posts):
    qs = (
        Post.objects.filter(rating="s")
        .order_by("-id")[:16]
    )
    plan = explain_analyze(qs)
    assert "Seq Scan" not in plan, plan
