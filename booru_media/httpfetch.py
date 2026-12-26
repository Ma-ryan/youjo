"""
SSRF-safe fetching of user-supplied URLs.

Both the similar-image search (``/post/similar/?url=...`` and
BatchUpload) and inline images fetch user-supplied URLs from the
server. A plain ``urllib.request.urlopen`` would happily connect to
loopback, RFC 1918 LAN hosts, link-local cloud-metadata endpoints
(169.254.169.254) and other non-global addresses — a classic SSRF.

:func:`fetch_url` closes the hole:

* only ``http``/``https`` schemes (and a resolvable host) are admitted;
* the hostname is resolved first and **every** address the resolver
  returns must be ``ipaddress.is_global`` — loopback, private (RFC
  1918/ULA), link-local, CGNAT, reserved, unspecified and multicast are
  all rejected, and Python's ``is_global`` also rejects IPv4-mapped
  IPv6 such as ``::ffff:10.0.0.1``; a split answer (one public + one
  internal address) fails closed;
* the connection is then *pinned* to the validated address (original
  hostname kept as the ``Host`` header and TLS ``server_hostname``), so
  a DNS-rebinding answer between validation and connect cannot swap in
  a different address;
* every redirect hop is re-resolved and re-validated identically
  (urllib's transparent redirect following is deliberately not used),
  capped at :data:`MAX_REDIRECTS` hops.

Errors: :class:`ValueError` for policy violations (bad scheme,
disallowed/unresolvable address), :class:`urllib.error.URLError` (and
its :class:`~urllib.error.HTTPError` subclass for 4xx/5xx) for
network-level failures — the same shapes ``urlopen`` produces.
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import shutil
import socket
import ssl
import time
import urllib.error
import urllib.parse

#: Moebooru's download follows redirects through Faraday (default 5)
MAX_REDIRECTS = 5

#: Wall-clock ceiling for a whole fetch (default). The per-read socket
#: timeout (``timeout``) only bounds a single read — a server that drips
#: one byte just under it every read pins the calling thread forever.
#: The total deadline stops that: 10 minutes is generous for a
#: MAX_IMAGE_SIZE (256 MiB) body at modest bandwidth and short enough
#: that a slow-drip attack releases the worker thread.
DEFAULT_TOTAL_TIMEOUT = 600.0

_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection pinned to a validated IP address.

    The constructor host is the validated address to connect to; the TLS
    handshake (SNI + certificate verification) targets
    ``sni_hostname`` — the original URL host — so vhosts behind shared
    certificates work. ``connect()`` mirrors the stock implementation,
    only the SNI name differs.
    """

    def __init__(self, host, port=None, *, sni_hostname=None, **kwargs):
        super().__init__(host, port, **kwargs)
        self._sni_hostname = sni_hostname or host

    def connect(self):
        http.client.HTTPConnection.connect(self)  # TCP to the pinned IP
        server_hostname = self._tunnel_host or self._sni_hostname
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=server_hostname)


_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")


def _is_allowed(ip: ipaddress._BaseAddress) -> bool:
    """True only for globally-routable unicast addresses. Single seam so
    tests can relax it (e.g. admit loopback to reach a local test server)."""
    if not (ip.is_global and not ip.is_multicast):
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        # RFC 6052 / RFC 8215 NAT64 prefixes report is_global=True in Python's
        # stdlib yet can translate to loopback / RFC 1918 / link-local IPv4.
        if ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL:
            return False
        for embedded in (
            ip.ipv4_mapped,
            ip.sixtofour,
            ip.teredo[1] if ip.teredo else None,
        ):
            if embedded is not None and not _is_allowed(embedded):
                return False
    return True


def resolve_pinned_host(host: str, port: int, *,
                        allow_private: bool = False) -> tuple:
    """Validate ``host`` and return ``(family, sockaddr)`` to connect to.

    IP literals take the same path as names (``getaddrinfo`` resolves
    them without DNS). Every resolved address is checked with
    :func:`_is_allowed`; the first is what the caller connects to, so
    validation and connection cannot disagree.

    ``allow_private=True`` skips the :func:`_is_allowed` gate (the
    empty-answer check still applies) — used by the source-URL upload
    path, whose ``SOURCE_DOWNLOAD_ALLOW_PRIVATE`` setting stands the
    guard down for test suites and self-hosted pipelines.

    Raises :class:`ValueError` when the host does not resolve or any
    resolved address is not allowed.
    """
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError(f"could not resolve {host!r}: {exc}") from exc
    if not infos:
        raise ValueError(f"could not resolve {host!r}")
    if not allow_private:
        for info in infos:
            addr = ipaddress.ip_address(info[4][0])
            if not _is_allowed(addr):
                raise ValueError(f"address not allowed: {info[4][0]}")
    return infos[0][0], infos[0][4]


def _validated_get(url: str, timeout: float, user_agent: str,
                   max_redirects: int, *,
                   referer: str | None = None,
                   ssl_context: ssl.SSLContext | None = None,
                   allow_private: bool = False,
                   redirect_rewrite=None,
                   deadline: float | None = None
                   ) -> tuple[http.client.HTTPResponse, http.client.HTTPConnection, str]:
    """Validate + connect + GET ``url``; returns ``(response, conn,
    final_url)``.

    The caller owns both the response AND the connection: close the
    response, then the connection, in a ``finally``. (``resp.close()``
    alone does not release the socket — under HTTP/1.1 keep-alive the
    connection object holds it until garbage-collected, which leaked fds
    under load. The request also sends ``Connection: close`` so the
    server drops its side too.)

    Every hop — including redirects — is resolved and validated before
    connecting.

    ``referer``, when given, is sent on every hop. ``ssl_context``
    overrides the default (verified) TLS context — the source-URL
    upload path passes an unverified one for Moebooru's VERIFY_NONE
    parity. ``allow_private`` stands the :func:`_is_allowed` gate down
    (see :func:`resolve_pinned_host`). ``redirect_rewrite``, when
    given, is applied to the target after each redirect before the
    next hop is validated (Moebooru's per-hop pixiv ``_m`` rewrite).
    """
    current = url
    for _ in range(max_redirects + 1):
        _check_deadline(deadline, "connect")
        parsed = urllib.parse.urlparse(current)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"unsupported URL: {current!r}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        hop_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("connect exceeded the total fetch deadline")
            hop_timeout = min(timeout, remaining)
        _, sockaddr = resolve_pinned_host(
            parsed.hostname, port, allow_private=allow_private)
        if parsed.scheme == "https":
            context = (ssl_context
                       if ssl_context is not None
                       else ssl.create_default_context())
            conn = _PinnedHTTPSConnection(
                sockaddr[0], port, timeout=hop_timeout,
                sni_hostname=parsed.hostname, context=context)
        else:
            conn = http.client.HTTPConnection(sockaddr[0], port, timeout=hop_timeout)
        try:
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            # RFC 7230: Host carries the port when it is non-standard;
            # an IPv6 literal must be bracketed, with or without port
            # (``Host: ::1:8080`` is not parseable)
            default_port = 443 if parsed.scheme == "https" else 80
            host_header = parsed.hostname
            if ":" in host_header:
                host_header = f"[{host_header}]"
            if port != default_port:
                host_header = f"{host_header}:{port}"
            headers = {
                "Host": host_header,
                "User-Agent": user_agent,
                "Accept": "*/*",
                # release the socket as soon as the response is read —
                # see the docstring (fd leak under keep-alive)
                "Connection": "close",
            }
            if referer is not None:
                headers["Referer"] = referer
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            if resp.status in _REDIRECT_STATUSES:
                location = resp.getheader("Location")
                if not location:
                    raise urllib.error.URLError(
                        f"redirect ({resp.status}) without Location")
                resp.close()
                conn.close()
                current = urllib.parse.urljoin(current, location)
                if redirect_rewrite is not None:
                    current = redirect_rewrite(current)
                continue
            if not (200 <= resp.status < 300):
                # http.client reports 4xx/5xx like a success — surface it
                # as HTTPError (the urlopen shape callers expect)
                raise urllib.error.HTTPError(
                    current, resp.status, resp.reason, resp.msg, resp)
            return resp, conn, current
        except BaseException:
            conn.close()
            raise
    raise urllib.error.URLError(f"too many redirects (>{max_redirects})")


_CHUNK = 1 << 20  # 1 MiB read chunk for size-capped downloads


def _declared_content_length(resp: http.client.HTTPResponse) -> int | None:
    """The declared body size (Content-Length), or ``None`` when
    chunked/unknown/malformed — the streaming cap still applies."""
    declared = resp.getheader("Content-Length")
    if declared is None:
        return None
    try:
        return int(declared)
    except ValueError:
        return None


def _reject_oversized(resp: http.client.HTTPResponse,
                      max_size: int | None) -> None:
    """Early reject when the declared Content-Length already exceeds
    ``max_size`` (saves streaming the body only to hit the cap). The
    offending size is in the message so callers can surface the
    Moebooru-parity ``File is too large (N bytes)`` error."""
    if max_size is None:
        return
    declared = _declared_content_length(resp)
    if declared is not None and declared > max_size:
        raise ValueError(f"response exceeds {declared} bytes")


def _check_deadline(deadline: float | None, what: str) -> None:
    """Wall-clock guard for the read loops (see :data:`DEFAULT_TOTAL_
    TIMEOUT`): a per-read socket timeout alone cannot stop a server that
    drips one byte just under it, forever."""
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError(f"{what} exceeded the total fetch deadline")


def _close(resp: http.client.HTTPResponse,
           conn: http.client.HTTPConnection) -> None:
    try:
        resp.close()
    finally:
        # the connection holds the keep-alive socket; resp.close() alone
        # leaves it open until GC (fd leak under load)
        conn.close()


def fetch_url(url: str, timeout: float = 30.0,
              user_agent: str = "youjo",
              max_redirects: int = MAX_REDIRECTS,
              max_size: int | None = None,
              total_timeout: float | None = DEFAULT_TOTAL_TIMEOUT,
              *, referer: str | None = None,
              ssl_context: ssl.SSLContext | None = None,
              allow_private: bool = False,
              redirect_rewrite=None) -> bytes:
    """GET ``url`` with the SSRF guards above; returns the body.

    ``max_size`` bounds the response body: a body larger than it raises
    :class:`ValueError` naming the offending size (the caller supplies
    Moebooru's ``max_image_size`` so a user-supplied URL cannot OOM the
    process by pointing at a multi-gigabyte stream). A declared
    Content-Length over the cap is rejected before any body is read.

    ``total_timeout`` is a wall-clock deadline for the whole transfer
    (per-read ``timeout`` cannot stop a slow-drip server); expiry raises
    :class:`TimeoutError`. ``referer`` / ``ssl_context`` /
    ``allow_private`` / ``redirect_rewrite`` see :func:`_validated_get`
    (the source-URL upload path uses all four for Moebooru parity)."""
    deadline = (time.monotonic() + total_timeout) if total_timeout else None
    resp, conn, _final = _validated_get(
        url, timeout, user_agent, max_redirects,
        referer=referer, ssl_context=ssl_context,
        allow_private=allow_private, redirect_rewrite=redirect_rewrite,
        deadline=deadline)
    try:
        _reject_oversized(resp, max_size)
        chunks: list[bytes] = []
        total = 0
        while True:
            _check_deadline(deadline, "read")
            chunk = resp.read(_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if max_size is not None and total > max_size:
                raise ValueError(f"response exceeds {total} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        _close(resp, conn)


def fetch_url_to_file(url: str, dest_path: str, timeout: float = 30.0,
                      user_agent: str = "youjo",
                      max_redirects: int = MAX_REDIRECTS,
                      max_size: int | None = None,
                      total_timeout: float | None = DEFAULT_TOTAL_TIMEOUT,
                      *, referer: str | None = None,
                      ssl_context: ssl.SSLContext | None = None,
                      allow_private: bool = False,
                      redirect_rewrite=None) -> None:
    """GET ``url`` and stream it to ``dest_path`` (no full-body copy in
    RAM — Moebooru's inline fetch streams likewise).

    ``max_size`` bounds the streamed body (same rationale as
    :func:`fetch_url`); on overflow the partial file is removed and
    :class:`ValueError` is raised naming the offending size. A declared
    Content-Length over the cap is rejected up front;
    ``total_timeout`` bounds the whole transfer (see :func:`fetch_url`).
    ``referer`` / ``ssl_context`` / ``allow_private`` /
    ``redirect_rewrite`` see :func:`_validated_get` (the source-URL
    upload path uses all four for Moebooru parity)."""
    deadline = (time.monotonic() + total_timeout) if total_timeout else None
    resp, conn, _final = _validated_get(
        url, timeout, user_agent, max_redirects,
        referer=referer, ssl_context=ssl_context,
        allow_private=allow_private, redirect_rewrite=redirect_rewrite,
        deadline=deadline)
    try:
        _reject_oversized(resp, max_size)
        with open(dest_path, "wb") as out:
            total = 0
            while True:
                _check_deadline(deadline, "write")
                chunk = resp.read(_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if max_size is not None and total > max_size:
                    raise ValueError(
                        f"response exceeds {total} bytes")
                out.write(chunk)
    except BaseException:
        # don't leave a partial file behind on any failure
        try:
            os.unlink(dest_path)
        except OSError:
            pass
        raise
    finally:
        _close(resp, conn)
