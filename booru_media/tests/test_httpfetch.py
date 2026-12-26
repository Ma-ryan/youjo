"""
SSRF-guard tests for :mod:`booru_media.httpfetch` (and the
``download_image_url`` wrapper): non-global target addresses must be
rejected on the direct request and across redirects, while normal
fetches keep working through a pinned connection with the original
hostname as Host header.

All tests are hermetic — the local HTTP server runs on loopback and is
only reachable because the tests relax the module's ``_is_allowed``
seam for loopback; every other address is checked with the real
predicate.
"""
from __future__ import annotations

import http.server
import ipaddress
import socket
import threading
import urllib.error

import pytest

from booru_media import httpfetch


@pytest.fixture
def server():
    """Loopback HTTP server; routes are set via ``server.routes``
    (path -> (status, body, extra_headers)); observed Host headers land
    in ``server.hosts_seen``."""

    class Server:
        routes: dict = {}
        hosts_seen: dict = {}
        port = 0
        base = ""
        close = None

    srv = Server()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            srv.hosts_seen[self.path] = self.headers.get("Host")
            route = srv.routes.get(self.path)
            if route is None:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"not here")
                return
            status, body, extra = route
            self.send_response(status)
            for k, v in extra.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if status >= 200 and status < 300:
                self.wfile.write(body)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.port = httpd.server_address[1]
    srv.base = f"http://127.0.0.1:{srv.port}"
    srv.close = httpd.server_close
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield srv
    httpd.server_close()


def _loopback_ok(ip: ipaddress._BaseAddress) -> bool:
    """Test-only relaxation: admit loopback (local server) in addition to
    globally-routable addresses; everything else keeps the real rule."""
    return ip.is_global or ip.is_loopback


def _fake_getaddrinfo(host, port, *args, **kwargs):
    """Names resolve to 127.0.0.1 (the local server); IP literals build
    their sockaddr directly (no real resolution, no recursion into the
    patched socket)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                 "", ("127.0.0.1", port))]
    if ip.version == 4:
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                 "", (host, port))]
    return [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
             (host, port, 0, 0))]


# ---------------------------------------------------------------------------
# policy rejections (no monkeypatching — the real predicate)
# ---------------------------------------------------------------------------

def test_scheme_rejection():
    for url in ("ftp://example.com/x", "file:///etc/passwd",
                "gopher://example.com/", "example.com/no-scheme"):
        with pytest.raises(ValueError, match="unsupported URL"):
            httpfetch.fetch_url(url)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/x",
    "http://10.0.0.1/x",
    "http://192.168.0.1/x",
    "http://172.16.5.5/x",
    "http://169.254.169.254/latest/meta-data/",  # cloud metadata
    "http://0.0.0.0/x",
    "http://100.64.0.1/x",  # CGNAT
    "http://192.0.2.1/x",  # TEST-NET-1
    "http://255.255.255.255/x",
    "http://[::1]/x",
    "http://[fc00::1]/x",  # ULA
    "http://[fe80::1]/x",  # link-local
])
def test_internal_ip_literals_rejected(url):
    with pytest.raises(ValueError, match="not allowed"):
        httpfetch.fetch_url(url)


def test_name_resolving_to_loopback_rejected(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda host, port, *a, **k: [
                            (socket.AF_INET, socket.SOCK_STREAM,
                             socket.IPPROTO_TCP, "", ("127.0.0.1", port))])
    with pytest.raises(ValueError, match="not allowed: 127.0.0.1"):
        httpfetch.fetch_url("http://internal.test/x")


def test_split_dns_answer_fails_closed(monkeypatch):
    """One public + one private address -> rejected (no address lottery)."""
    def fake(host, port, *a, **k):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
             ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
             ("10.1.2.3", port)),
        ]
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    with pytest.raises(ValueError, match="not allowed: 10.1.2.3"):
        httpfetch.fetch_url("http://split.test/x")


def test_unresolvable_name(monkeypatch):
    def fake(host, port, *a, **k):
        raise socket.gaierror("no such host")
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    with pytest.raises(ValueError, match="could not resolve"):
        httpfetch.fetch_url("http://nosuchhost.invalid/x")


# ---------------------------------------------------------------------------
# acceptance path (loopback relaxed via the _is_allowed seam)
# ---------------------------------------------------------------------------

def test_fetch_success_and_host_header(server, monkeypatch):
    monkeypatch.setattr(httpfetch, "_is_allowed", _loopback_ok)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    server.routes["/img"] = (200, b"hello-bytes", {})
    body = httpfetch.fetch_url(f"http://fake-host.test:{server.port}/img")
    assert body == b"hello-bytes"
    # the connection was pinned to the resolved 127.0.0.1, but the Host
    # header carried the original hostname (vhost + SNI parity)
    assert server.hosts_seen["/img"] == f"fake-host.test:{server.port}"


def test_redirect_followed_and_revalidated(server, monkeypatch):
    monkeypatch.setattr(httpfetch, "_is_allowed", _loopback_ok)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    server.routes["/redir"] = (
        302, b"", {"Location": f"http://127.0.0.1:{server.port}/secret"})
    server.routes["/secret"] = (200, b"secret-ok", {})
    body = httpfetch.fetch_url(
        f"http://fake-host.test:{server.port}/redir")
    assert body == b"secret-ok"


def test_redirect_to_internal_rejected(server, monkeypatch):
    """The origin (loopback, relaxed) connects fine; the redirect target
    10.0.0.1 is still checked with the real predicate and rejected —
    urllib's transparent redirect following is what this prevents."""
    monkeypatch.setattr(httpfetch, "_is_allowed", _loopback_ok)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    server.routes["/bad"] = (
        302, b"", {"Location": "http://10.0.0.1:9/internal"})
    with pytest.raises(ValueError, match="not allowed: 10.0.0.1"):
        httpfetch.fetch_url(f"http://127.0.0.1:{server.port}/bad")


def test_redirect_loop_exhausted(server, monkeypatch):
    monkeypatch.setattr(httpfetch, "_is_allowed", _loopback_ok)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    server.routes["/loop"] = (
        302, b"", {"Location": f"http://127.0.0.1:{server.port}/loop"})
    with pytest.raises(urllib.error.URLError, match="too many redirects"):
        httpfetch.fetch_url(f"http://127.0.0.1:{server.port}/loop")


def test_http_error_surfaces_as_httper(server, monkeypatch):
    monkeypatch.setattr(httpfetch, "_is_allowed", _loopback_ok)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        httpfetch.fetch_url(f"http://127.0.0.1:{server.port}/missing")
    assert excinfo.value.code == 404
    # callers catching URLError (the urlopen shape) still work
    assert isinstance(excinfo.value, urllib.error.URLError)


def test_fetch_to_file_streams(server, monkeypatch):
    import tempfile
    import os

    monkeypatch.setattr(httpfetch, "_is_allowed", _loopback_ok)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    server.routes["/big"] = (200, b"x" * 100000, {})
    with tempfile.TemporaryDirectory() as tmp:
        dest = os.path.join(tmp, "out.bin")
        httpfetch.fetch_url_to_file(
            f"http://127.0.0.1:{server.port}/big", dest)
        with open(dest, "rb") as fh:
            assert fh.read() == b"x" * 100000


def test_fetch_url_max_size_caps_body(server, monkeypatch):
    """A user-supplied URL pointing at a body larger than max_size must
    raise ValueError instead of buffering the whole thing (OOM DoS)."""
    monkeypatch.setattr(httpfetch, "_is_allowed", _loopback_ok)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    server.routes["/big"] = (200, b"x" * 100000, {})
    # under the cap: fine
    assert httpfetch.fetch_url(
        f"http://127.0.0.1:{server.port}/big", max_size=100000
    ) == b"x" * 100000
    # over the cap: ValueError, and the oversized body is never returned
    with pytest.raises(ValueError, match="exceeds"):
        httpfetch.fetch_url(
            f"http://127.0.0.1:{server.port}/big", max_size=1000)


def test_fetch_url_to_file_max_size_caps_body_and_cleans_up(server, monkeypatch,
                                                             tmp_path):
    import os

    monkeypatch.setattr(httpfetch, "_is_allowed", _loopback_ok)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    server.routes["/big"] = (200, b"x" * 100000, {})
    dest = str(tmp_path / "out.bin")
    with pytest.raises(ValueError, match="exceeds"):
        httpfetch.fetch_url_to_file(
            f"http://127.0.0.1:{server.port}/big", dest, max_size=1000)
    # the partial file is removed on overflow
    assert not os.path.exists(dest)
    # a body within the cap still lands on disk
    httpfetch.fetch_url_to_file(
        f"http://127.0.0.1:{server.port}/big", dest, max_size=100000)
    with open(dest, "rb") as fh:
        assert fh.read() == b"x" * 100000


def test_https_pinned_to_ip_but_sni_is_original_host(tmp_path, monkeypatch):
    """TLS to the pinned IP must present the original hostname as SNI and
    verify the certificate against it (a vhost behind a shared IP)."""
    import ssl as ssl_mod
    import subprocess

    key = tmp_path / "key.pem"
    cert = tmp_path / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048",
         "-keyout", str(key), "-out", str(cert), "-days", "2",
         "-nodes", "-subj", "/CN=sni.test"],
        check=True, capture_output=True)

    server_ctx = ssl_mod.SSLContext(ssl_mod.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert), str(key))

    # client side: trust the self-signed cert as a CA, keep hostname
    # checking (so a wrong SNI/host check fails the handshake)
    real_default_context = httpfetch.ssl.create_default_context

    def fake_default_context():
        ctx = real_default_context()
        ctx.load_verify_locations(str(cert))
        return ctx

    monkeypatch.setattr(httpfetch.ssl, "create_default_context",
                        fake_default_context)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    monkeypatch.setattr(httpfetch, "_is_allowed", _loopback_ok)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    with pytest.raises(ssl_mod.SSLError):
        # Negative control first (while the server is up): a different
        # hostname must fail certificate verification — the check is
        # real, not skipped.
        httpfetch.fetch_url(f"https://wrong-host.test:{port}/x")
    try:
        body = httpfetch.fetch_url(f"https://sni.test:{port}/x")
    finally:
        httpd.server_close()

    assert body == b"ok"
    # The handshake succeeded with hostname checking against the
    # self-signed cert for "sni.test": had the client presented the
    # pinned IP as the TLS host (SNI/cert check), verification would
    # have failed. (Server-side SNI readback is unavailable in CPython
    # 3.12, so the cert-check is the observable proof.)


# ---------------------------------------------------------------------------
# the download_image_url wrapper (similar search + batch upload entry)
# ---------------------------------------------------------------------------

def test_download_image_url_rejects_internal():
    from booru_media.similar_search import download_image_url

    # port 1 is closed, so no connection could happen even if the guard
    # failed — a successful fetch would mean the guard let it through
    with pytest.raises(ValueError, match="not allowed"):
        download_image_url("http://127.0.0.1:1/x.jpg")
    with pytest.raises(ValueError, match="not allowed"):
        download_image_url("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(ValueError, match="unsupported URL"):
        download_image_url("ftp://example.com/x.jpg")
