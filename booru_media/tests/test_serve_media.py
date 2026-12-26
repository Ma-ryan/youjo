"""
Tests for media delivery (``booru_media.views.serve_media``).

Covers the X-Accel-Redirect production path (headers only, zero body —
nginx streams the bytes and serves byte ranges itself) and the
development ``FileResponse`` fallback, including the RFC 7233
byte-range support that lets HTML5 video seek without a reverse proxy.
"""
from __future__ import annotations

import pytest
from django.test import Client

REL = "image/ab/test.bin"
DATA = bytes(range(256)) * 4  # 1024 deterministic bytes


@pytest.fixture
def media_root(settings, tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    target = root / REL
    target.parent.mkdir(parents=True)
    target.write_bytes(DATA)
    settings.MEDIA_ROOT = str(root)
    settings.X_ACCEL_PREFIX = ""
    return root


@pytest.fixture
def client(db):
    return Client()


def _body(resp) -> bytes:
    """The response payload (streaming or not)."""
    if resp.streaming_content is not None:
        return b"".join(resp.streaming_content)
    return resp.content


def _get(client, **headers):
    return client.get(f"/data/{REL}", **headers)


# ---------------------------------------------------------------------------
# Development fallback (FileResponse)
# ---------------------------------------------------------------------------


def test_full_file_without_range(client, media_root):
    resp = _get(client)
    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/octet-stream"
    assert resp["Content-Length"] == str(len(DATA))
    assert resp["X-Content-Type-Options"] == "nosniff"
    assert _body(resp) == DATA


def test_range_open_ended(client, media_root):
    resp = _get(client, HTTP_RANGE="bytes=100-")
    assert resp.status_code == 206
    assert resp["Content-Range"] == f"bytes 100-{len(DATA) - 1}/{len(DATA)}"
    assert resp["Content-Length"] == str(len(DATA) - 100)
    assert _body(resp) == DATA[100:]


def test_range_bounded(client, media_root):
    resp = _get(client, HTTP_RANGE="bytes=100-199")
    assert resp.status_code == 206
    assert resp["Content-Range"] == f"bytes 100-199/{len(DATA)}"
    assert resp["Content-Length"] == "100"
    assert _body(resp) == DATA[100:200]


def test_range_suffix_length(client, media_root):
    resp = _get(client, HTTP_RANGE="bytes=-50")
    assert resp.status_code == 206
    assert resp["Content-Range"] == (
        f"bytes {len(DATA) - 50}-{len(DATA) - 1}/{len(DATA)}"
    )
    assert _body(resp) == DATA[-50:]


def test_range_suffix_longer_than_file(client, media_root):
    resp = _get(client, HTTP_RANGE=f"bytes=-{len(DATA) + 500}")
    assert resp.status_code == 206
    assert resp["Content-Range"] == f"bytes 0-{len(DATA) - 1}/{len(DATA)}"
    assert _body(resp) == DATA


def test_range_end_clamped_to_size(client, media_root):
    resp = _get(client, HTTP_RANGE=f"bytes=100-{len(DATA) + 999}")
    assert resp.status_code == 206
    assert resp["Content-Range"] == f"bytes 100-{len(DATA) - 1}/{len(DATA)}"
    assert _body(resp) == DATA[100:]


def test_range_first_byte(client, media_root):
    resp = _get(client, HTTP_RANGE="bytes=0-0")
    assert resp.status_code == 206
    assert resp["Content-Range"] == f"bytes 0-0/{len(DATA)}"
    assert _body(resp) == DATA[:1]


def test_range_unsatisfiable_start_beyond_size(client, media_root):
    resp = _get(client, HTTP_RANGE=f"bytes={len(DATA)}-")
    assert resp.status_code == 416
    assert resp["Content-Range"] == f"bytes */{len(DATA)}"


def test_range_unsatisfiable_suffix_zero(client, media_root):
    resp = _get(client, HTTP_RANGE="bytes=-0")
    assert resp.status_code == 416
    assert resp["Content-Range"] == f"bytes */{len(DATA)}"


def test_range_unsatisfiable_reversed(client, media_root):
    resp = _get(client, HTTP_RANGE="bytes=200-100")
    assert resp.status_code == 416


def test_range_malformed_spec(client, media_root):
    resp = _get(client, HTTP_RANGE="bytes=abc")
    assert resp.status_code == 416


def test_range_multiple_specs_uses_first(client, media_root):
    # a server MAY ignore range-specs after the first (RFC 7233 §3.1)
    resp = _get(client, HTTP_RANGE="bytes=10-19,500-599")
    assert resp.status_code == 206
    assert resp["Content-Range"] == f"bytes 10-19/{len(DATA)}"
    assert _body(resp) == DATA[10:20]


def test_range_non_bytes_unit_ignored(client, media_root):
    resp = _get(client, HTTP_RANGE="items=0-4")
    assert resp.status_code == 200
    assert _body(resp) == DATA


def test_missing_file_404(client, media_root):
    resp = client.get("/data/image/ab/nope.bin")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# X-Accel-Redirect production path
# ---------------------------------------------------------------------------


def test_xaccel_headers_only(client, media_root, settings):
    settings.X_ACCEL_PREFIX = "/internal-media/"
    # a Range header is present (browsers send it) but irrelevant here —
    # nginx handles ranges on the internal serve
    resp = _get(client, HTTP_RANGE="bytes=0-99")
    assert resp.status_code == 200
    assert resp["X-Accel-Redirect"] == f"/internal-media/{REL}"
    assert resp["Content-Type"] == "application/octet-stream"
    assert resp["X-Content-Type-Options"] == "nosniff"
    assert resp["Cache-Control"] == "public, max-age=31536000, immutable"
    # Django never streams the bytes in this path
    assert resp.content == b""


def test_xaccel_ignores_range_in_body(client, media_root, settings):
    settings.X_ACCEL_PREFIX = "/internal-media/"
    resp = _get(client)
    assert resp.status_code == 200
    assert "Content-Range" not in resp
    assert resp.content == b""


def test_response_close_releases_file_handle(client, media_root, monkeypatch):
    """The handle opened for a served file must be closed once the
    response completes — the Range branch's reader used to rely on a
    ``resp._chained`` attribute that nothing ever invoked (an fd leak
    per HTML5 video seek). Django's FileResponse resource-closer owns
    the close in both branches (bare handle, or _BoundedReader.close)."""
    import builtins

    opened: list = []
    real_open = builtins.open

    def spy_open(file, mode="r", *args, **kwargs):
        fh = real_open(file, mode, *args, **kwargs)
        if "rb" in mode:
            opened.append(fh)
        return fh

    monkeypatch.setattr(builtins, "open", spy_open)

    assert _body(_get(client)) == DATA            # full-file response
    assert opened and all(fh.closed for fh in opened)
    del opened[:]
    assert _body(_get(client, HTTP_RANGE="bytes=0-99")) == DATA[:100]
    assert opened and all(fh.closed for fh in opened)


def test_jxl_served_with_jxl_mime(client, media_root):
    """JXL originals are served with image/jxl (the _MIME table)."""
    from conftest import make_jxl_bytes

    rel = "image/ab/pic.jxl"
    (media_root / rel).parent.mkdir(parents=True, exist_ok=True)
    (media_root / rel).write_bytes(make_jxl_bytes(16, 16))
    resp = client.get(f"/data/{rel}")
    assert resp.status_code == 200
    assert resp["Content-Type"] == "image/jxl"
