"""
Pagination without ``SELECT COUNT(*)``.

The JSON API never runs a full table count. Totals used by the HTML pager
come from cheap sources instead:

* ``pg_class.reltuples`` (catalog estimate) for empty queries,
* ``Tag.post_count`` (counter cache) for single-tag queries,
* an exact count only as a fallback in the HTML UI path.

Keyset pagination (``page=b<id>``) is supported for the default id ordering,
which lets deep scrapers page without offset scans.
"""
from __future__ import annotations

from typing import Sequence

from django.db import connection

from booru_core.models import Tag
from booru_core.search import SearchQuery

MAX_PAGE_SIZE = 100
#: Cap exact HTML fallback COUNT(*) scans so broad non-estimate queries
#: (e.g. `-loli`, `rating:s`, 2+ popular tags) stop scanning after 10,000 rows.
COUNT_SCAN_CAP = 10000


def bounded_count(qs, cap: int = COUNT_SCAN_CAP) -> int:
    """Exact count up to ``cap``; stops PostgreSQL after ``cap`` matching rows."""
    return qs.order_by().values("pk")[:cap].count()


def estimated_total_posts() -> int:
    """Row estimate from the PostgreSQL catalog (no table scan)."""
    with connection.cursor() as cur:
        cur.execute(
            "SELECT reltuples::bigint FROM pg_class WHERE oid = 'post'::regclass"
        )
        row = cur.fetchone()
    if not row:
        return 0
    n = int(row[0])
    return n if n > 0 else 0


def search_total_estimate(sq: SearchQuery) -> int | None:
    """Cheap total for broad queries; ``None`` when an exact count is needed."""
    if not sq.is_broad:
        return None
    if len(sq.required) == 1:
        count = (
            Tag.objects.filter(name=sq.required[0])
            .values_list("post_count", flat=True)
            .first()
        )
        return int(count) if count is not None else 0
    return estimated_total_posts()


def apply_pagination(qs, limit: int, page: int = 1, before_id: int | None = None,
                     keyset_ok: bool = True, cap: int = MAX_PAGE_SIZE):
    """Slice an already-ordered queryset.

    ``before_id`` wins over ``page`` when keyset pagination is applicable
    (default id ordering). Returns the sliced queryset (LIMIT is preserved
    through subsequent ``.values()`` calls). ``cap`` overrides the page-size
    clamp (the ``limit:`` metatag allows up to 1000).
    """
    limit = max(1, min(int(limit), int(cap)))
    if before_id is not None and keyset_ok:
        return qs.filter(id__lt=before_id)[:limit]
    offset = (max(1, int(page)) - 1) * limit
    return qs[offset:offset + limit]


def page_items(qs, limit: int, page: int = 1, before_id: int | None = None,
               keyset_ok: bool = True) -> tuple[Sequence, bool]:
    """Materialised page for the HTML UI: (items, has_more).

    Fetches ``limit + 1`` rows and drops the spare: ``has_more`` is true
    only when the spare exists (a full page used to read as "end of
    results" — a dead Next link whenever the total was an exact multiple
    of the page size).
    """
    limit = max(1, int(limit))
    if before_id is not None and keyset_ok:
        items = list(qs.filter(id__lt=before_id)[:limit + 1])
    else:
        offset = (max(1, int(page)) - 1) * limit
        items = list(qs[offset:offset + limit + 1])
    return items[:limit], len(items) == limit + 1
