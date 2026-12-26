"""Server-side source-URL download for file-less uploads.

Moebooru ``Danbooru.http_get_streaming`` (lib/danbooru.rb), used by
``Post#download_source`` (app/models/post/file_methods.rb): a submission
to ``post#create`` without a file ("source upload" — PostUploadForm.js
falls back to a regular form submit when no file is chosen) streams the
post's ``source`` URL to the upload tempfile before validation, then the
normal pipeline (content sniffing, hash, dedup, processing) runs on it.

The transfer itself goes through :mod:`booru_media.httpfetch` — the same
pinned-connection SSRF-safe client the similar/batch/inline fetches use:
the hostname is resolved and the connection is *pinned* to a validated
address, so a DNS-rebinding answer between validation and connect cannot
swap in a different address (a plain ``urllib`` opener re-resolves on
connect and leaves that window open). This wrapper keeps the
Moebooru-parity bits ``http_get_streaming`` carries:

* ``CONFIG["max_image_size"]`` is 256 MiB in Moebooru; the declared
  Content-Length is checked up front with the exact Moebooru error
  ("File is too large (N bytes)"), and the stream is capped at the same
  limit as a belt (Moebooru relies on the header alone).
* Moebooru uses ``OpenSSL::SSL::VERIFY_NONE`` for https (lib/danbooru.rb)
  because many image hosts present broken chains. youjo deviates
  (security over parity): TLS is verified by default — the source URL is
  user input, so an unverified download is a man-in-the-middle vector —
  with a ``SOURCE_TLS_VERIFY=0`` process-level opt-out for operators
  who know their upstream fleet serves broken chains.
* Moebooru sets ``http.read_timeout = 10`` — the per-read socket
  timeout is 10 s; a wall-clock ``TOTAL_TIMEOUT`` (youjo hardening,
  Moebooru has no overall limit) cuts slow-drip bodies.
* Moebooru's redirect loop allows 4 hops ("Too many redirects"); every
  hop is re-resolved and re-validated (a public host may not hand the
  fetch back to the local network), and the pixiv ``_m`` (small) image
  URLs are rewritten to full size on every hop with
  ``Referer: http://www.pixiv.net``.
* ``Referer`` is the submitted source URL (Moebooru parity, passed to
  the HTTP layer raw — youjo hardening: ASCII control characters in the
  URL are rejected up front, because Moebooru's raw Referer would raise
  an uncaught header error there).
* data: URLs are decoded in Moebooru's http_get_streaming, but
  download_source's ``^https?://`` gate excludes them from uploads, so
  they are not supported here.
"""
from __future__ import annotations

import os
import re
import ssl
import tempfile
import urllib.error
import urllib.parse

from booru_media import httpfetch

# Moebooru CONFIG["max_image_size"] = 1024 * 1024 * 256.
MAX_IMAGE_SIZE = 1024 * 1024 * 256

# Moebooru http_get_streaming: ``limit = 4`` redirects, then
# SocketError "Too many redirects".
MAX_REDIRECTS = 4

# Moebooru: ``http.read_timeout = 10``.
READ_TIMEOUT = 10

# youjo hardening (Moebooru has no overall limit): a slow-drip server must
# not hold an upload worker for unbounded time.
TOTAL_TIMEOUT = 60

# Moebooru: ``"User-Agent" => "#{CONFIG["app_name"]}/#{CONFIG["version"]}"``.
USER_AGENT = "youjo/1.0"

# Moebooru pixiv courtesy: the Referer becomes http://www.pixiv.net and
# the "_m" (small) pixiv image URLs are requested at full size.
PIXIV_SOURCE_RE = re.compile(r"pixiv\.net|pximg\.net")
# Moebooru: /img/<dir>/<id>_m<ext> → strip "_m" so the full size is served.
_PIXIV_M_RE = re.compile(r"(/img/.+?/.+?)_m\.(.+)$")

# ASCII control characters in a submitted URL (they would reach the
# Referer header / request line) — Moebooru passes the raw string to
# Net::HTTP, which raises an uncaught error there; we surface a form
# error instead.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# TLS: verified by default. Moebooru used
# ``http.verify_mode = OpenSSL::SSL::VERIFY_NONE`` because many image
# hosts present broken chains — a decision youjo no longer inherits: the
# source URL is user input, and an unverified download is a man-in-the-
# middle vector over every source upload. Operators whose upstream
# fleet genuinely needs the old behaviour can opt out per process with
# SOURCE_TLS_VERIFY=0.
def _source_ssl_context() -> ssl.SSLContext:
    if os.environ.get("SOURCE_TLS_VERIFY", "1") == "0":
        return ssl._create_unverified_context()
    return ssl.create_default_context()


_SOURCE_SSL_CONTEXT = _source_ssl_context()


class SourceDownloadError(Exception):
    """Moebooru ``Post#download_source`` rescues
    SocketError/URI::Error/Timeout::Error/SystemCallError and reports
    ``Source couldn't be opened: <message>``; the message here is the
    Moebooru one."""


def _private_destinations_allowed() -> bool:
    """``settings.SOURCE_DOWNLOAD_ALLOW_PRIVATE`` — the escape hatch for
    test suites (local image servers) and self-hosted pipelines that
    upload from LAN image hosts. Off by default."""
    from django.conf import settings

    return bool(getattr(settings, "SOURCE_DOWNLOAD_ALLOW_PRIVATE", False))


def _pixiv_rewrite(url: str) -> str:
    """Moebooru rewrites pixiv ``_m`` URLs at the top of every redirect
    loop iteration; the rewrite only touches pixiv hosts, so applying it
    unconditionally per hop is equivalent."""
    if PIXIV_SOURCE_RE.search(url):
        return _PIXIV_M_RE.sub(r"\1.\2", url)
    return url


def _translate_fetch_error(exc: BaseException) -> str:
    """Map httpfetch's error shapes onto Moebooru's
    ``SocketError``-style messages (the flash renders them verbatim
    after ``Source couldn't be opened: ``)."""
    if isinstance(exc, urllib.error.HTTPError):
        # Moebooru: "HTTP error code: #{res.code} #{res.message}"
        return f"HTTP error code: {exc.code} {exc.reason}"
    if isinstance(exc, TimeoutError):  # socket.timeout is an alias
        return "Read timed out"
    if isinstance(exc, urllib.error.URLError):
        # str() wraps the reason in "<urlopen error ...>" — the reason
        # itself is the httpfetch message; a TimeoutError reason is a
        # stalled read (the old urllib code mapped it the same way).
        if isinstance(exc.reason, TimeoutError):
            return "Read timed out"
        msg = str(exc.reason)
    else:
        msg = str(exc)
    if msg.startswith("address not allowed: "):
        return (
            "URL points at a private or reserved address: "
            f"{msg[len('address not allowed: '):]}"
        )
    if msg.startswith("response exceeds "):
        # httpfetch names the offending size (declared Content-Length or
        # streamed total) → Moebooru "File is too large (N bytes)"
        size = msg[len("response exceeds "):]
        if size.endswith(" bytes"):
            size = size[: -len(" bytes")]
        return f"File is too large ({size} bytes)"
    if msg.startswith("too many redirects"):
        return "Too many redirects"
    if msg.startswith("unsupported URL"):
        return "URL must be HTTP or HTTPS"
    if msg.startswith("could not resolve '"):
        # "could not resolve 'host': <gaierror>" → keep the reason part
        # (Moebooru surfaces the SocketError text); the no-reason form
        # (empty answer) stays as-is.
        _, sep, reason = msg.partition(": ")
        return reason if sep and reason else msg
    return msg or exc.__class__.__name__


def _validate_destination(url: str) -> None:
    """SSRF guard (youjo hardening — Moebooru has none): refuse to fetch
    private/loopback/link-local/reserved destinations, including the
    cloud metadata address. The hostname is resolved and *every* address
    must be public (``ipaddress.is_global`` — which also covers CGNAT
    100.64.0.0/10 and IPv4-mapped IPv6) — a record set that mixes public
    and private addresses is blocked, not filtered, and an empty
    resolution is blocked too.

    The actual fetch (httpfetch) re-resolves and *pins* the address it
    connects to, so a DNS-rebinding answer between this check and the
    connect cannot swap in a different address.
    """
    if _private_destinations_allowed():
        return
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname
    if not host:
        raise SourceDownloadError("URL must be HTTP or HTTPS")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        httpfetch.resolve_pinned_host(host, port)
    except ValueError as exc:
        raise SourceDownloadError(_translate_fetch_error(exc)) from None


def download_to_tempfile(url: str) -> str:
    """Fetch ``url`` into a fresh temp file; returns the path.

    The caller owns the file (the upload pipeline moves it into the
    media root; error paths must unlink it). Raises
    :class:`SourceDownloadError` with the Moebooru message.
    """
    fd, path = tempfile.mkstemp(prefix="youjo_source_", suffix=".download")
    os.close(fd)
    try:
        _stream_to_file(url, path)
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            # httpfetch already removed the partial file when the
            # streaming itself failed (size cap / deadline)
            pass
        raise
    return path


def _stream_to_file(url: str, dest: str) -> None:
    # Moebooru: ``unless url.scheme == "http" || url.scheme == "https"
    # raise SocketError, "URL must be HTTP or HTTPS"``
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SourceDownloadError("URL must be HTTP or HTTPS")
    if _CONTROL_CHARS_RE.search(url):
        raise SourceDownloadError("URL contains invalid characters")
    _validate_destination(url)

    # Moebooru: the Referer is the submitted source URL (pixiv gets the
    # courtesy referer); pixiv "_m" URLs are rewritten to full size on
    # every redirect hop.
    referer = ("http://www.pixiv.net"
               if PIXIV_SOURCE_RE.search(url) else url)
    url = _pixiv_rewrite(url)

    try:
        httpfetch.fetch_url_to_file(
            url, dest,
            timeout=READ_TIMEOUT,
            user_agent=USER_AGENT,
            max_redirects=MAX_REDIRECTS,
            max_size=MAX_IMAGE_SIZE,
            total_timeout=TOTAL_TIMEOUT,
            referer=referer,
            redirect_rewrite=_pixiv_rewrite,
            ssl_context=_SOURCE_SSL_CONTEXT,
            allow_private=_private_destinations_allowed(),
        )
    except Exception as exc:  # noqa: BLE001 — translated, never re-raised
        raise SourceDownloadError(_translate_fetch_error(exc)) from None
