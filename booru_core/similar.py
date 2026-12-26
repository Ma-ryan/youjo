"""
Image search — Moebooru ``post#similar`` ported to a local board.

Moebooru fans a query image out to separate image *services* (daemons
that index the board's previews with perceptual hashes) and merges
their XML results. youjo does the same thing in-process: every post
carries the 64-bit dHash of its preview (computed at ingest —
:func:`booru_media.processor.perceptual_hash`) and a search is a
Hamming-distance ranking over that column.

Similarity is the percentage of matching hash bits (100 = identical
hash), the same ``sim`` value Moebooru's services report; the UI's
"Show more" link drops the threshold to zero, like Moebooru's.
"""
from __future__ import annotations

from booru_core.models import Post

#: bits per dHash value
HASH_BITS = 64

#: default match threshold (Moebooru's service-side default similarity)
DEFAULT_THRESHOLD = 0.5

#: result cap (Moebooru's local service caps its match list too)
MAX_RESULTS = 100

#: Moebooru ``Post#image?`` — the raster formats the local image service
#: can hash (``dupe_check_on_upload`` only applies to these; video/other
#: uploads never go to the similar page). Mirrors ``RASTER_EXTS`` in
#: ``booru_media.processor`` (minus the dot).
DUPE_CHECK_EXTS = {
    "jpg", "jpeg", "gif", "png", "webp", "bmp", "tif", "tiff", "avif", "jxl",
}


def to_stored(h: int) -> int:
    """64-bit hash → signed BIGINT (two's complement). XOR distances are
    identical under the conversion, so ranking works on the stored value."""
    return h - (1 << 64) if h >= (1 << 63) else h


def from_stored(v: int) -> int:
    """The inverse of :func:`to_stored` (unsigned 64-bit hash)."""
    return v + (1 << 64) if v < 0 else v


def hamming_distance(a: int, b: int) -> int:
    """Set bits in which the two hashes differ.

    Masked to 64 bits: the stored values are *signed* BIGINTs, and a bare
    ``(a ^ b).bit_count()`` on a negative XOR counts the absolute value
    (Python semantics), under-counting ~half of all pairs.
    """
    return ((a ^ b) & ((1 << HASH_BITS) - 1)).bit_count()


def similarity_percent(a: int, b: int) -> float:
    """Match percentage, one decimal (Moebooru prints e.g. 98.4)."""
    return round((1 - hamming_distance(a, b) / HASH_BITS) * 100, 1)


def calibrated_percent(raw_percent: float) -> float:
    """Danbooru ``IqdbClient#process_results``: raw dHash scores run high
    for weak matches — "most results in the 50%-70% range being false
    positives and results above 70% or so being potential matches" — so
    displayed scores are power-curved: raw 70% -> 50%, making >50% read
    as a potential match. Ranking/filtering stays on the raw score."""
    return round(100 * (raw_percent / 100.0) ** 2, 1)


#: Danbooru ``SimilarImagesComponent`` display tiers (on calibrated
#: scores): >= DUPLICATE_THRESHOLD is a likely duplicate,
#: >= HIGH_SIMILARITY_THRESHOLD a likely match.
HIGH_SIMILARITY_THRESHOLD = 40.0
DUPLICATE_THRESHOLD = 85.0

#: Raw-score floor mapping onto DUPLICATE_THRESHOLD (100*sqrt(85/100) ~=
#: 92.2): the initial upload dupe-check floor — below it, nothing counts
#: as a duplicate and the similar page bounces back to the post page.
DUPLICATE_RAW_THRESHOLD = 92.2


def find_similar(query_hash: int, *, threshold: float = DEFAULT_THRESHOLD,
                 exclude_ids: frozenset[int] | set[int] = frozenset(),
                 limit: int = MAX_RESULTS) -> list[tuple[int, float]]:
    """Rank non-deleted hashed posts against ``query_hash``.

    Returns ``(post_id, similarity_percent)`` pairs, best first, keeping
    matches with ``similarity >= threshold * 100`` and ``> 0`` (Moebooru
    keeps ``sim >= threshold && sim > 0`` — even "show more" excludes
    bit-exact opposites).

    Ranking runs in PostgreSQL using pgvector's ``bit(64)`` Hamming distance
    operator (``<~>``) over the stored generated ``post.image_hash_bits``
    column backed by the partial HNSW index ``post_image_hash_bits_hnsw_idx``
    (``bit_hamming_ops``). ``hnsw.iterative_scan = strict_order`` (pgvector
    0.8+) guarantees monotonic distances and full recall even when
    ``exclude_ids`` filters out top neighbours.
    """
    from django.db import connection, transaction

    if limit <= 0:
        return []
    stored = to_stored(query_hash)
    ef_search = min(1000, max(200, int(limit) * 2))
    sql = (
        "SELECT id, (image_hash_bits <~> (%s::bigint)::bit(64))::int AS dist "
        "FROM post "
        "WHERE status <> 'deleted' "
        "  AND NOT is_held "
        "  AND image_hash_bits IS NOT NULL "
    )
    params: list = [stored]
    if exclude_ids:
        sql += "  AND id <> ALL(%s::bigint[]) "
        params.append([int(x) for x in exclude_ids])
    sql += (
        "ORDER BY image_hash_bits <~> (%s::bigint)::bit(64), id "
        "LIMIT %s"
    )
    params.extend([stored, int(limit)])

    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute(f"SET LOCAL hnsw.ef_search = {int(ef_search)}")
            cur.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            cur.execute(sql, params)
            rows = cur.fetchall()

    out: list[tuple[int, float]] = []
    for pid, dist in rows:
        sim = (1 - dist / HASH_BITS) * 100
        if sim <= 0 or sim < threshold * 100:
            break  # distances only grow from here
        out.append((pid, round(sim, 1)))
    return out
