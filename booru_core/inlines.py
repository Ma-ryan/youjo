"""
Inline image rendering (Moebooru ``format_inline`` / ``format_inlines``).

DText bodies may reference an inline group as ``image #<id>``; the
forum/wiki/comment renderers turn the mention into an expandable image
block plus an ``InlineImage.register(...)`` script (main.js).
"""
from __future__ import annotations

import json
import re

from booru_core.models import Inline

#: Moebooru: ``/image #\d+/i``
INLINE_TAG_RE = re.compile(r"image #(\d+)", re.IGNORECASE)

#: PostgreSQL BIGINT ceiling. Python ints are unbounded, so an
#: ``image #99999999999999999999`` mention in a stored comment/wiki body
#: would reach the id lookup as an out-of-range bigint and raise
#: ``DataError`` (HTTP 500) on every page render — stored DoS.
_BIGINT_MAX = (1 << 63) - 1


def inline_api_attributes(inline: Inline) -> dict:
    """Moebooru ``Inline#api_attributes`` — the payload the viewer JS
    consumes (``images[]`` in sequence order)."""
    return {
        "id": inline.id,
        "description": inline.description,
        "user_id": inline.user_id,
        "images": [
            {
                "id": image.id,
                "sequence": image.sequence,
                "md5": image.md5,
                "width": image.width,
                "height": image.height,
                "sample_width": image.sample_width,
                "sample_height": image.sample_height,
                "description": image.description,
                "file_url": image.file_url,
                "sample_url": image.sample_url or image.file_url,
                "preview_url": image.preview_url,
            }
            for image in inline.inline_images.all()
        ],
    }


def _script_json(obj) -> str:
    """JSON that can never break out of its ``<script>`` block.

    Moebooru only escapes ``/`` (``to_json.gsub("/", "\\/")``), which
    already blocks a literal ``</script`` terminator — but ``<``, ``>``
    and ``&`` stay raw, so ``<!--`` / ``-->`` state tricks in the HTML
    parser's script-data states are left to that single escape. Escape
    the full set (plus the line/paragraph separators as belt-and-braces
    if ``ensure_ascii`` is ever switched off).
    """
    return (
        json.dumps(obj, ensure_ascii=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("/", "\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def format_inlines(html: str, owner_id: int | str) -> str:
    """Moebooru ``format_inlines``: substitute ``image #<id>`` mentions in
    already-rendered DText with expandable blocks and append one
    ``InlineImage.register`` script per mention.

    Moebooru parity: an unknown id stays literal; an existing inline with
    no images disappears (its mention is replaced with "").

    youjo difference (documented): the scripts are wrapped in a
    DOMContentLoaded listener because main.js — which defines
    ``window.InlineImage`` — loads at the end of the body, after the
    in-body inline scripts would otherwise run.
    """
    # One query for every mentioned id in the body (Moebooru does the
    # same via a per-request cache) instead of one per unique id. Ids
    # outside the BIGINT range are dropped: they can never exist, keep
    # the literal text (the unknown-id parity), and must not reach
    # PostgreSQL (DataError → 500 on every render).
    mentioned: set[int] = set()
    for m in INLINE_TAG_RE.findall(html):
        stripped = m.lstrip("0") or "0"
        if len(stripped) <= 19:
            val = int(stripped)
            if 0 < val <= _BIGINT_MAX:
                mentioned.add(val)
    if not mentioned:
        return html
    cache = {
        inline.id: inline
        for inline in Inline.objects.filter(id__in=mentioned)
        .prefetch_related("inline_images")
        .order_by("id")
    }
    scripts: list[str] = []
    num = 0

    def _sub(match: re.Match) -> str:
        nonlocal num
        raw = match.group(1).lstrip("0") or "0"
        if len(raw) > 19:
            return match.group(0)
        inline = cache.get(int(raw))
        if inline is None:
            return match.group(0)
        images = list(inline.inline_images.all())
        if not images:
            return ""
        block_id = f"inline-{owner_id}-{num}"
        num += 1
        first = images[0]
        block = (
            f'<div class="inline-image" id="{block_id}">'
            f'<div class="inline-thumb" style="display: inline;">'
            f'<img src="{first.preview_url}">'
            f"</div>"
            f'<div class="expanded-image" style="display: none;">'
            '<div class="expanded-image-ui"></div>'
            '<span class="main-inline-image"></span>'
            f"</div>"
            f"</div>"
        )
        # Moebooru: inline.to_json.gsub("/", '\/') — _script_json keeps
        # the payload from ever containing a "</script" sequence (and
        # escapes the full <, >, &, U+2028/29 set on top of that).
        data = _script_json(inline_api_attributes(inline))
        scripts.append(f'InlineImage.register("{block_id}", {data});')
        return block

    # Only substitute inline#N in HTML text nodes outside tags (<...>) and
    # outside <a>...</a> so an inline mention inside an href attribute or link
    # label can never break out of an attribute or nest a <div> inside an <a>.
    parts = re.split(r"(<[^>]*>)", html)
    anchor_depth = 0
    out_parts: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            low = part.lower()
            if low.startswith("<a ") or low == "<a>":
                anchor_depth += 1
            elif low.startswith("</a"):
                anchor_depth = max(0, anchor_depth - 1)
            out_parts.append(part)
        elif anchor_depth == 0:
            out_parts.append(INLINE_TAG_RE.sub(_sub, part))
        else:
            out_parts.append(part)
    out = "".join(out_parts)
    if scripts:
        out += (
            '<script language="javascript">'
            "document.addEventListener('DOMContentLoaded', function () {\n"
            + "\n".join(scripts)
            + "\n});</script>"
        )
    return out
