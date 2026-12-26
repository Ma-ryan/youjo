"""Upload from URL (Moebooru ``Post#download_source`` — the file-less
"source upload"): a submission without a file streams the ``source`` URL
to the upload tempfile server-side (booru_media/download.py, a port of
``Danbooru.http_get_streaming``), then the normal ingestion pipeline
runs. The upload page pre-fills from ``?url=`` (preview + source) /
``?ref=`` (source only) / ``?tags=`` / ``?parent=`` / ``?rating=``.
"""
from __future__ import annotations

import os
import re
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import LEVEL_MEMBER, MEMBER_POST_LIMIT, Post, UserProfile

from booru_media import download as _download
from conftest import make_jpeg_bytes

User = get_user_model()


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def members(client):
    def _make(username: str = "member", level: int = LEVEL_MEMBER):
        user = User.objects.create_user(username=username, password="testpass123")
        profile = UserProfile.objects.get(user=user)
        profile.level = level
        profile.save(update_fields=["level"])
        if not client.login(username=username, password="testpass123"):
            raise AssertionError(f"login failed for {username}")
        return user

    return _make


@pytest.fixture
def media(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


# ---------------------------------------------------------------------------
# Local image server (no external network in tests)
# ---------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/img.jpg":
            data = make_jpeg_bytes(300, 200)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/redirect.jpg":
            self.send_response(302)
            self.send_header("Location", "/img.jpg")
            self.end_headers()
        elif self.path == "/loop":
            self.send_response(302)
            self.send_header("Location", "/loop")
            self.end_headers()
        elif self.path == "/big.jpg":
            # Declared length beyond the 256 MiB max (Moebooru checks the
            # header before reading the body).
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(1024 * 1024 * 257))
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *args):  # silence
        pass


@pytest.fixture(autouse=True)
def _allow_private_destinations(settings):
    """This suite's image server runs on 127.0.0.1, so the SSRF guard
    (booru_media/download.py) must be stood down; the guard's own tests
    below flip it back off."""
    settings.SOURCE_DOWNLOAD_ALLOW_PRIVATE = True


@pytest.fixture
def url_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _post_url(client, url, **extra):
    data = {"source": url, "tags": "urltest", "rating": "q"}
    data.update(extra)
    return client.post("/upload/", data)


def _flash(resp) -> str:
    """The error flash, HTML-unescaped (Django renders ’ as &#x27;)."""
    from html import unescape

    m = re.search(r'flash-error">(.*?)</div>', resp.content.decode())
    return unescape(m.group(1)) if m else ""


# ---------------------------------------------------------------------------
# Upload page pre-filling (?url= / ?ref= / ?tags= / ?parent= / ?rating=)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_upload_page_url_prefills_source_and_preview(members, client, url_server):
    members("uploader")
    url = f"{url_server}/img.jpg"
    body = client.get(
        "/upload/", {"url": url, "tags": "abc", "parent": "77", "rating": "e"}
    ).content.decode()
    # ?url= pre-fills the source field AND renders the preview image
    assert f'value="{url}"' in body
    assert f'<img id="image" src="{url}"' in body
    # ?tags=/?parent=/?rating= pre-fill the form
    assert ">abc</textarea>" in body
    assert 'value="77"' in body
    assert 'id="rating-e" checked' in body


@pytest.mark.django_db
def test_upload_page_ref_prefills_source_without_preview(members, client, url_server):
    members("uploader")
    url = f"{url_server}/img.jpg"
    body = client.get("/upload/", {"ref": url}).content.decode()
    # ?ref= pre-fills the source (Moebooru: params["url"] || params["ref"])
    # but the preview renders only for ?url=
    assert f'value="{url}"' in body
    assert '<img id="image"' not in body


@pytest.mark.django_db
def test_upload_page_url_takes_precedence_over_ref(members, client, url_server):
    members("uploader")
    url, ref = f"{url_server}/img.jpg", f"{url_server}/redirect.jpg"
    body = client.get("/upload/", {"url": url, "ref": ref}).content.decode()
    assert f'value="{url}"' in body
    assert f'value="{ref}"' not in body


# ---------------------------------------------------------------------------
# The source upload itself (POST without a file)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_upload_from_url_creates_post(members, client, media, url_server):
    members("uploader")
    resp = _post_url(client, f"{url_server}/img.jpg")
    assert resp.status_code == 302, resp.content.decode()[:300]
    post = Post.objects.filter(creator__username="uploader").first()
    assert post is not None
    # Moebooru download_source clears the source after a successful
    # download (non-pixiv URL)
    assert post.source == ""
    assert post.cached_tags == "urltest"
    assert post.rating == "q"
    assert post.file_ext == "jpg"
    assert post.width == 300 and post.height == 200
    # the file made it into the media root
    from django.conf import settings

    media_root = Path(settings.MEDIA_ROOT)
    stored = media_root / f"image/{post.md5[:2]}/{post.md5}.{post.file_ext}"
    assert stored.exists()


@pytest.mark.django_db
def test_upload_from_url_follows_redirect(members, client, media, url_server):
    members("uploader")
    resp = _post_url(client, f"{url_server}/redirect.jpg")
    assert resp.status_code == 302, resp.content.decode()[:300]
    assert Post.objects.filter(creator__username="uploader").count() == 1


@pytest.mark.django_db
def test_upload_from_url_duplicate_reuses_post(members, client, media, url_server):
    members("uploader")
    resp1 = _post_url(client, f"{url_server}/img.jpg", tags="first")
    assert resp1.status_code == 302
    first = Post.objects.get(creator__username="uploader")
    resp2 = _post_url(client, f"{url_server}/img.jpg", tags="second")
    # Moebooru handle_duplicate: redirect to the existing post
    assert resp2.status_code == 302
    assert f"/post/{first.id}/?duplicate=1" in resp2["Location"]
    assert Post.objects.filter(creator__username="uploader").count() == 1


@pytest.mark.django_db
def test_upload_from_url_404_reports_source_error(members, client, media, url_server):
    members("uploader")
    resp = _post_url(client, f"{url_server}/missing.jpg")
    assert resp.status_code == 400
    # Moebooru: errors.add("source", "couldn't be opened: HTTP error
    # code: 404 Not Found")
    assert "Source couldn't be opened: HTTP error code: 404" in _flash(resp)
    assert Post.objects.count() == 0
    # the typed values are preserved for a retry
    body = resp.content.decode()
    assert 'value="%s/missing.jpg"' % url_server in body


@pytest.mark.django_db
def test_upload_from_url_too_large(members, client, media, url_server):
    members("uploader")
    resp = _post_url(client, f"{url_server}/big.jpg")
    assert resp.status_code == 400
    flash = _flash(resp)
    # Moebooru checks the declared Content-Length before reading the body
    assert "Source couldn't be opened: File is too large (269484032 bytes)" in flash
    assert Post.objects.count() == 0


@pytest.mark.django_db
def test_upload_from_url_too_many_redirects(members, client, media, url_server):
    members("uploader")
    resp = _post_url(client, f"{url_server}/loop")
    assert resp.status_code == 400
    assert "Source couldn't be opened: Too many redirects" in _flash(resp)
    assert Post.objects.count() == 0


@pytest.mark.django_db
def test_upload_from_url_non_url_source(members, client, media):
    members("uploader")
    resp = _post_url(client, "art by someone")
    assert resp.status_code == 400
    # Moebooru ensure_tempfile_exists
    assert "File not found, try uploading again." in resp.content.decode()
    assert Post.objects.count() == 0


@pytest.mark.django_db
def test_upload_from_url_quota_checked_before_download(
    members, client, media, monkeypatch, url_server
):
    user = members("limited")
    for i in range(MEMBER_POST_LIMIT):
        Post.objects.create(
            md5=f"ab{i:030d}", file_ext="jpg", file_size=1000,
            width=100, height=100, sample_width=100, sample_height=100,
            sample_file_size=0, preview_width=150, preview_height=150,
            actual_preview_width=150, actual_preview_height=150,
            rating="s", source="", creator=user,
            status=Post.STATUS_PENDING, cached_tags="", tag_array=[],
        )

    called = {}

    def _boom(url):
        called["url"] = url
        raise AssertionError("download must not run over quota")

    monkeypatch.setattr("booru_ui.views.download_to_tempfile", _boom)
    resp = _post_url(client, f"{url_server}/img.jpg")
    assert resp.status_code == 421
    assert "Daily limit exceeded" in resp.content.decode()
    assert "url" not in called


@pytest.mark.django_db
def test_upload_from_url_keeps_pixiv_source(members, client, media, monkeypatch):
    """Moebooru download_source keeps the source for pixiv.net/pximg.net
    URLs (cleared to "" for everything else)."""
    members("uploader")
    path = _materialize_jpeg()
    try:
        monkeypatch.setattr("booru_ui.views.download_to_tempfile", lambda url: path)
        source = "https://i.pximg.net/img/2026/01/01/01/02/03/123456789_m.jpg"
        resp = _post_url(client, source)
        assert resp.status_code == 302, resp.content.decode()[:300]
        post = Post.objects.get(creator__username="uploader")
        assert post.source == source
    finally:
        if os.path.exists(path):
            os.unlink(path)


def _materialize_jpeg() -> str:
    import tempfile

    fd, path = tempfile.mkstemp(prefix="youjo_test_source_", suffix=".jpg")
    with os.fdopen(fd, "wb") as out:
        out.write(make_jpeg_bytes(310, 210))
    return path


@pytest.mark.django_db
def test_upload_from_url_source_meta_tag_wins(members, client, media, monkeypatch):
    """A ``source:`` metatag overrides the download-clearing (Moebooru
    commit_metatags runs after download_source)."""
    members("uploader")
    path = _materialize_jpeg()
    try:
        monkeypatch.setattr("booru_ui.views.download_to_tempfile", lambda url: path)
        resp = client.post("/upload/", {
            "source": "https://i.pximg.net/img/1/2_m.jpg",
            "tags": "urltest source:https://real.example/page",
            "rating": "q",
        })
        assert resp.status_code == 302, resp.content.decode()[:300]
        post = Post.objects.get(creator__username="uploader")
        assert post.source == "https://real.example/page"
    finally:
        if os.path.exists(path):
            os.unlink(path)


@pytest.mark.django_db
def test_upload_file_still_works(members, client, media):
    """The file path is untouched by the source-upload changes."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    members("uploader")
    resp = client.post("/upload/", {
        "file": SimpleUploadedFile("m.jpg", make_jpeg_bytes(305, 205)),
        "tags": "filetest",
        "rating": "s",
        "source": "https://example.com/page",
    })
    assert resp.status_code == 302
    post = Post.objects.get(creator__username="uploader")
    assert post.source == "https://example.com/page"
    assert post.cached_tags == "filetest"


# ---------------------------------------------------------------------------
# SSRF guard (youjo hardening — Moebooru's http_get_streaming has none)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_source_url_to_loopback_blocked(members, client, media, settings, url_server):
    """The production default: fetching the local interface is refused,
    and the Moebooru error surfaces in the flash."""
    settings.SOURCE_DOWNLOAD_ALLOW_PRIVATE = False
    members("uploader")
    resp = _post_url(client, f"{url_server}/img.jpg")
    assert resp.status_code == 400
    assert "Source couldn't be opened: URL points at a private or reserved address" in _flash(resp)
    assert Post.objects.count() == 0


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9999/img.jpg",      # IPv4 loopback
    "http://localhost:9999/img.jpg",      # hostname → 127.0.0.1
    "http://169.254.169.254/latest/meta-data/",  # cloud metadata
    "http://10.1.2.3/img.jpg",            # RFC 1918
    "http://192.168.1.10/img.jpg",        # RFC 1918
    "http://100.64.0.10/img.jpg",         # CGNAT (is_private False, is_global False)
    "http://[::1]:9999/img.jpg",          # IPv6 loopback
    "http://[::ffff:127.0.0.1]:9999/img.jpg",  # IPv4-mapped IPv6
])
def test_validate_destination_blocks_private(settings, url):
    settings.SOURCE_DOWNLOAD_ALLOW_PRIVATE = False
    with pytest.raises(_download.SourceDownloadError, match="private or reserved"):
        _download._stream_to_file(url, "/nonexistent/dest")


def test_validate_destination_escape_hatch(settings):
    settings.SOURCE_DOWNLOAD_ALLOW_PRIVATE = True
    # must not raise
    _download._validate_destination("http://127.0.0.1:9999/img.jpg")
    _download._validate_destination("http://169.254.169.254/latest/meta-data/")


def test_validate_destination_empty_answer_blocked(settings, monkeypatch):
    """An empty getaddrinfo answer is blocked, not passed through (a
    flag loop over zero addresses would silently admit it)."""
    import socket as _socket

    settings.SOURCE_DOWNLOAD_ALLOW_PRIVATE = False
    monkeypatch.setattr(_socket, "getaddrinfo", lambda *a, **k: [])
    with pytest.raises(
        _download.SourceDownloadError, match="could not resolve"
    ):
        _download._stream_to_file("http://noanswer.example/img.jpg",
                                  "/nonexistent/dest")


# ---------------------------------------------------------------------------
# TLS verification (policy: security over Moebooru's VERIFY_NONE parity)
# ---------------------------------------------------------------------------


def test_source_download_tls_verified_by_default(settings, tmp_path,
                                                 monkeypatch):
    """The source URL is user input — an unverified TLS download (Moebooru
    shipped OpenSSL VERIFY_NONE for exactly this path) is a man-in-the-
    middle vector over every source upload. Default: a self-signed
    certificate is refused; SOURCE_TLS_VERIFY=0 restores the old
    behaviour for operators who know their upstream fleet serves broken
    chains."""
    import ssl
    import subprocess

    settings.SOURCE_DOWNLOAD_ALLOW_PRIVATE = True  # the host is 127.0.0.1

    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048",
         "-keyout", str(key), "-out", str(cert),
         "-days", "1", "-nodes",
         "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True,
    )

    class _TLSServer(ThreadingHTTPServer):
        def __init__(self, addr, handler, ctx):
            super().__init__(addr, handler)
            self._tls_ctx = ctx

        def get_request(self):  # accept + wrap the client socket
            conn, addr = self.socket.accept()
            try:
                return self._tls_ctx.wrap_socket(conn, server_side=True), addr
            except Exception:
                conn.close()
                raise

    tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_ctx.load_cert_chain(str(cert), str(key))
    server = _TLSServer(("127.0.0.1", 0), _Handler, tls_ctx)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"https://127.0.0.1:{port}/img.jpg"
        # default: the untrusted certificate is refused
        with pytest.raises(_download.SourceDownloadError):
            _download.download_to_tempfile(url)
        # escape hatch: verification off, same server works
        monkeypatch.setenv("SOURCE_TLS_VERIFY", "0")
        monkeypatch.setattr(_download, "_SOURCE_SSL_CONTEXT",
                            _download._source_ssl_context())
        assert _download._source_ssl_context().verify_mode \
            == ssl.CERT_NONE
        path = _download.download_to_tempfile(url)
        try:
            assert os.path.getsize(path) > 0
        finally:
            os.unlink(path)
    finally:
        server.shutdown()
        server.server_close()


def test_source_ssl_context_policy(monkeypatch):
    import ssl

    monkeypatch.delenv("SOURCE_TLS_VERIFY", raising=False)
    ctx = _download._source_ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    monkeypatch.setenv("SOURCE_TLS_VERIFY", "0")
    assert _download._source_ssl_context().verify_mode == ssl.CERT_NONE


def test_url_with_control_chars_rejected(settings):
    """Control characters in a submitted URL would raise an uncaught
    ValueError in the HTTP header layer (the raw Referer — Moebooru has
    the same exposure via Net::HTTP); surface a form error instead.
    Checked before resolution, so no DNS is needed."""
    settings.SOURCE_DOWNLOAD_ALLOW_PRIVATE = False
    for url in ("http://example.com/img\x01.jpg",
                "http://example.com/img\r\nX-Injected: 1"):
        with pytest.raises(
            _download.SourceDownloadError, match="invalid characters"
        ):
            _download._stream_to_file(url, "/nonexistent/dest")


class _RedirectingHandler(BaseHTTPRequestHandler):
    """302-redirects /go to a fixed class-level target (never fetched —
    the re-validation raises first)."""

    target = "http://169.254.169.254/latest/meta-data/"

    def do_GET(self):  # noqa: N802
        self.send_response(302)
        self.send_header("Location", self.target)
        self.end_headers()

    def log_message(self, *args):  # silence
        pass


@contextmanager
def _redirect_server(settings, monkeypatch, target):
    """Yield the URL of a local server that 302s /go to ``target``.
    The local test server is admitted through the httpfetch
    ``_is_allowed`` seam (loopback except 127.0.0.2) so the FIRST hop
    passes the guard; the redirect target is not admitted."""
    from booru_media import httpfetch

    settings.SOURCE_DOWNLOAD_ALLOW_PRIVATE = False
    monkeypatch.setattr(
        httpfetch, "_is_allowed",
        lambda ip: ip.is_loopback and ip.compressed != "127.0.0.2")
    _RedirectingHandler.target = target
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/go"
    finally:
        server.shutdown()
        server.server_close()


def test_redirect_to_private_is_revalidated(settings, monkeypatch):
    """A host that passes the SSRF guard may not hand the fetch back to
    the local network: every redirect target is re-resolved and
    re-validated by the pinned fetch (httpfetch), with the Moebooru
    message preserved."""
    for target in (
        "http://127.0.0.2:9999/steal",               # loopback
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata
        "http://100.64.0.10/steal",                  # CGNAT
    ):
        with _redirect_server(settings, monkeypatch, target) as url:
            with pytest.raises(
                _download.SourceDownloadError, match="private or reserved"
            ):
                _download._stream_to_file(url, "/nonexistent/dest")


def test_redirect_scheme_gate_still_applies(settings, monkeypatch):
    """A redirect to a non-http(s) scheme is refused with the Moebooru
    message (httpfetch 'unsupported URL' → 'URL must be HTTP or
    HTTPS') — the existing gate is unaffected."""
    with _redirect_server(settings, monkeypatch, "file:///etc/passwd") as url:
        with pytest.raises(
            _download.SourceDownloadError, match="HTTP or HTTPS"
        ):
            _download._stream_to_file(url, "/nonexistent/dest")


class _DripHandler(BaseHTTPRequestHandler):
    """Serves ~100 000 bytes at 100 per 2 ms (≈50 kB/s): a single
    64 KiB read takes ~1.3 s, so the socket's 10 s read timeout never
    fires — only the overall TOTAL_TIMEOUT can cut the transfer off."""

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", "100000")
        self.end_headers()
        try:
            for _ in range(1000):
                self.wfile.write(b"a" * 100)
                time.sleep(0.002)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def log_message(self, *args):
        pass


@pytest.mark.django_db
def test_source_url_total_timeout(members, client, media, monkeypatch):
    """A slow-drip body is cut off by the overall deadline (the 10 s
    per-read timeout alone would never fire on a server that keeps
    dribbling bytes)."""
    monkeypatch.setattr(_download, "TOTAL_TIMEOUT", 0.5)
    members("uploader")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _DripHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        resp = _post_url(client, f"http://127.0.0.1:{server.server_address[1]}/slow")
    finally:
        server.shutdown()
        server.server_close()
    assert resp.status_code == 400
    assert "Source couldn't be opened: Read timed out" in _flash(resp)
    assert Post.objects.count() == 0


# ---------------------------------------------------------------------------
# JSON API upload from URL (POST /post/create.json without post[file])
# ---------------------------------------------------------------------------


def _api_auth_headers(user) -> dict[str, str]:
    import base64

    profile = user.profile
    profile.ensure_api_key()
    profile.save(update_fields=["api_key"])
    token = base64.b64encode(f"{user.username}:{profile.api_key}".encode()).decode()
    return {"HTTP_AUTHORIZATION": f"Basic {token}"}


@pytest.mark.django_db
def test_api_post_create_from_url_succeeds_and_dedups(members, client, media, url_server):
    user = members("api_url_user")
    client.logout()
    hdrs = _api_auth_headers(user)

    resp = client.post(
        "/post/create.json",
        {
            "post[source]": f"{url_server}/img.jpg",
            "post[tags]": "api_url_tag",
            "post[rating]": "s",
        },
        **hdrs,
    )
    assert resp.status_code == 200, resp.content
    data = resp.json()
    assert data["success"] is True
    post = Post.objects.get(id=data["post_id"])
    assert post.source == ""  # non-pixiv source cleared after download
    assert post.cached_tags == "api_url_tag"
    assert post.rating == "s"
    assert (media / post.file_path).is_file()

    # Duplicate upload via URL returns 409 with existing post_id
    resp2 = client.post(
        "/post/create.json",
        {"source": f"{url_server}/img.jpg", "tags": "other"},
        **hdrs,
    )
    assert resp2.status_code == 409
    assert resp2.json()["post_id"] == post.id


@pytest.mark.django_db
def test_api_post_create_from_url_md5_check_and_ssrf_and_errors(
    members, client, media, settings, url_server, monkeypatch
):
    import hashlib

    user = members("api_url_sec")
    client.logout()
    hdrs = _api_auth_headers(user)

    # Non-URL source with no file -> 400
    r_none = client.post("/post/create.json", {"post[source]": "not a url"}, **hdrs)
    assert r_none.status_code == 400

    # 404 from remote host -> 400 with Moebooru error message
    r_404 = client.post("/post/create.json", {"post[source]": f"{url_server}/missing.jpg"}, **hdrs)
    assert r_404.status_code == 400
    assert "Source couldn't be opened: HTTP error code: 404" in r_404.json()["reason"]

    # MD5 mismatch rejects before ingestion and leaves no Post or stray tempfile
    r_bad_md5 = client.post(
        "/post/create.json",
        {"post[source]": f"{url_server}/img.jpg", "md5": "0" * 32},
        **hdrs,
    )
    assert r_bad_md5.status_code == 400
    assert r_bad_md5.json()["reason"] == "MD5 mismatch"
    assert Post.objects.count() == 0

    # Matching MD5 succeeds
    expected = hashlib.md5(make_jpeg_bytes(300, 200)).hexdigest()
    r_ok_md5 = client.post(
        "/post/create.json",
        {"post[source]": f"HTTP://127.0.0.1:{url_server.rsplit(':', 1)[1]}/img.jpg", "md5": expected},
        **hdrs,
    )
    assert r_ok_md5.status_code == 200
    assert r_ok_md5.json()["success"] is True

    # SSRF guard blocks private destinations when disabled
    settings.SOURCE_DOWNLOAD_ALLOW_PRIVATE = False
    r_ssrf = client.post("/post/create.json", {"post[source]": f"{url_server}/img.jpg"}, **hdrs)
    assert r_ssrf.status_code == 400
    assert "private or reserved" in r_ssrf.json()["reason"]


@pytest.mark.django_db
def test_api_post_create_from_url_keeps_pixiv_and_honors_source_metatag(
    members, client, media, monkeypatch
):
    user = members("api_pixiv_user")
    client.logout()
    hdrs = _api_auth_headers(user)

    p1 = _materialize_jpeg()
    try:
        monkeypatch.setattr("booru_media.download.download_to_tempfile", lambda url: p1)
        src = "https://i.pximg.net/img/2026/01/01/12345_m.jpg"
        r = client.post("/post/create.json", {"post[source]": src, "post[tags]": "pix"}, **hdrs)
        assert r.status_code == 200
        assert Post.objects.get(id=r.json()["post_id"]).source == src
    finally:
        if os.path.exists(p1):
            os.unlink(p1)

    p2 = _materialize_jpeg()
    try:
        # Distinct dimensions so it doesn't collide on MD5 with p1
        with open(p2, "wb") as fh:
            fh.write(make_jpeg_bytes(320, 220))
        monkeypatch.setattr("booru_media.download.download_to_tempfile", lambda url: p2)
        r2 = client.post(
            "/post/create.json",
            {
                "post[source]": "https://example.com/raw.jpg",
                "post[tags]": "pix2 source:https://artist.example/work/1",
            },
            **hdrs,
        )
        assert r2.status_code == 200
        assert Post.objects.get(id=r2.json()["post_id"]).source == "https://artist.example/work/1"
    finally:
        if os.path.exists(p2):
            os.unlink(p2)

