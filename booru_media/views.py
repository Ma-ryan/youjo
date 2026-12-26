"""
Media delivery.

Production (behind nginx): when ``settings.X_ACCEL_PREFIX`` is set the view
responds with an ``X-Accel-Redirect`` header and **zero body** — nginx
streams the bytes from MEDIA_ROOT (see deploy/nginx.conf.example). Django
never touches the image payload.

Development: falls back to a ``FileResponse`` so the site is usable without
a reverse proxy.
"""
from __future__ import annotations

import os
from pathlib import Path

from django.conf import settings
from django.http import FileResponse, HttpResponse, Http404
from django.views.decorators.http import require_GET

_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".png": "image/png", ".gif": "image/gif",
    ".webp": "image/webp", ".bmp": "image/bmp",
    ".tif": "image/tiff", ".tiff": "image/tiff",
    ".avif": "image/avif", ".jxl": "image/jxl",
    ".mp4": "video/mp4", ".webm": "video/webm",
}


_ALLOWED_SUBDIRS = frozenset({
    "image", "sample", "jpeg", "preview",
    "frame", "frame-preview", "inline", "search",
})


def _resolve_media_path(relpath: str) -> Path:
    parts = Path(relpath).parts
    if (
        len(parts) < 2
        or parts[0] not in _ALLOWED_SUBDIRS
        or any(p.startswith(".") or p in ("..", "") for p in parts)
    ):
        raise Http404("not found")
    base = Path(settings.MEDIA_ROOT).resolve()
    target = (base / relpath).resolve()
    if target != base and base not in target.parents:
        raise Http404("not found")
    if not target.is_file():
        raise Http404("not found")
    return target


def _parse_byte_range(range_header: str | None, size: int) -> tuple[int, int] | None:
    """Parse an RFC 7233 ``Range`` header (``bytes`` unit only).

    Returns the inclusive ``(start, end)`` window, or ``None`` when the
    header is absent or uses a unit this server does not support (the
    caller then sends the whole file). Only the first range-spec of a
    multi-spec header is honoured — a server MAY ignore the rest (RFC
    7233 §3.1), and browsers send a single spec when seeking video.

    Raises ``ValueError`` for a syntactically valid but unsatisfiable
    spec (the caller answers 416).
    """
    if not range_header:
        return None
    unit, sep, spec = range_header.partition("=")
    if not sep or unit.strip() != "bytes":
        return None
    first = spec.split(",")[0].strip()
    if not first:
        return None
    if first.startswith("-"):
        rest = first[1:]
        if not (rest and rest.isascii() and rest.isdigit()):
            raise ValueError("unsatisfiable range")
        suffix_len = int(rest)
        if size == 0 or suffix_len <= 0:
            raise ValueError("unsatisfiable range")
        return (max(0, size - suffix_len), size - 1)
    start_s, dash, end_s = first.partition("-")
    if not (start_s and start_s.isascii() and start_s.isdigit()):
        raise ValueError("unsatisfiable range")
    if dash and end_s and not (end_s.isascii() and end_s.isdigit()):
        raise ValueError("unsatisfiable range")
    start = int(start_s)
    end = int(end_s) if (dash and end_s) else size - 1
    if size == 0 or start < 0 or start >= size or start > end:
        raise ValueError("unsatisfiable range")
    if end >= size:
        end = size - 1
    return (start, end)


class _BoundedReader:
    """File-like object reading at most ``length`` bytes from the
    (already-seeked) underlying handle.

    ``FileResponse``'s native iterator reads to EOF, which would
    overshoot a bounded ``Range`` window (the server would emit more
    bytes than ``Content-Length``); this reader stops at the window end.
    It deliberately exposes no ``seek``/``tell``/``name`` so
    ``FileResponse.set_headers`` leaves ``Content-Length`` to the caller.
    """

    def __init__(self, fh, length: int):
        self._fh = fh
        self._remaining = length

    def read(self, size: int | None = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        if size is None or size < 0 or size > self._remaining:
            size = self._remaining
        data = self._fh.read(size)
        self._remaining -= len(data)
        return data

    def close(self):
        self._fh.close()


@require_GET
def serve_media(request, relpath: str) -> HttpResponse | FileResponse:
    target = _resolve_media_path(relpath)
    mime = _MIME.get(target.suffix.lower(), "application/octet-stream")

    prefix = getattr(settings, "X_ACCEL_PREFIX", "")
    if prefix:
        # X-Accel-Redirect: nginx serves the file internally; no body here.
        # Byte ranges (video seeking) are handled by nginx itself — its
        # static module + range filter see the client's original Range
        # header and answer 206 for the internal serve.
        rel = target.relative_to(Path(settings.MEDIA_ROOT).resolve()).as_posix()
        resp = HttpResponse(status=200)
        resp["X-Accel-Redirect"] = f"{prefix}{rel}"
        resp["Content-Type"] = mime
        # never let the client re-sniff a served media file into another
        # MIME type (e.g. a crafted image parsed as HTML)
        resp["X-Content-Type-Options"] = "nosniff"
        resp["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    # Development fallback only (no nginx). Range requests are honoured
    # here too so HTML5 video can seek without a reverse proxy.
    size = target.stat().st_size
    try:
        window = _parse_byte_range(request.headers.get("Range"), size)
    except ValueError:
        resp = HttpResponse(status=416)
        resp["Content-Range"] = f"bytes */{size}"
        return resp

    fh = open(target, "rb")
    if window is None:
        resp = FileResponse(fh, content_type=mime)
    else:
        start, end = window
        length = end - start + 1
        fh.seek(start)
        resp = FileResponse(_BoundedReader(fh, length), content_type=mime)
        resp["Content-Length"] = length
        resp.status_code = 206
        resp["Content-Range"] = f"bytes {start}-{end}/{size}"
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Cache-Control"] = "public, max-age=31536000, immutable"
    # fh closes via FileResponse's resource-closer mechanism (both
    # branches: the bare handle, or _BoundedReader.close → handle)
    return resp
