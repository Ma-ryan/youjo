"""Minimal stdlib HTTP client for calling a ``youjo-tagger serve`` instance."""
from __future__ import annotations

import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from booru_core.site_settings import TaggerPolicy


class TaggerClientError(RuntimeError):
    """Error raised when the upstream ``youjo-tagger`` service rejects or fails a request."""

    def __init__(self, message: str, *, status: int = 503) -> None:
        super().__init__(message)
        self.status = status


def _encode_multipart(
    *,
    file_bytes: bytes,
    filename: str,
    content_type: str,
    fields: dict[str, str],
) -> tuple[bytes, str]:
    boundary = f"----youjoTagger{secrets.token_hex(16)}"
    safe_name = (filename or "image.jpg").replace('"', "").replace("\r", "").replace("\n", "")
    safe_ct = (content_type or "application/octet-stream").replace("\r", "").replace("\n", "")

    parts: list[bytes] = []
    for key, val in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        f"Content-Type: {safe_ct}\r\n\r\n".encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def evaluate_image(
    image_bytes: bytes,
    *,
    policy: TaggerPolicy,
    filename: str = "image.jpg",
    content_type: str = "application/octet-stream",
    threshold: float | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """POST ``image_bytes`` to ``{policy.url}/evaluate`` and return parsed JSON."""
    if not policy.url:
        raise TaggerClientError("Auto-tagger service is not configured.", status=503)

    parsed_url = urllib.parse.urlsplit(policy.url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname:
        raise TaggerClientError("Auto-tagger service URL is invalid.", status=503)

    fields: dict[str, str] = {}
    if threshold is not None:
        fields["threshold"] = str(threshold)
    if limit is not None:
        fields["limit"] = str(limit)

    body, ct_header = _encode_multipart(
        file_bytes=image_bytes,
        filename=filename,
        content_type=content_type,
        fields=fields,
    )
    headers = {
        "Content-Type": ct_header,
        "Accept": "application/json",
        "User-Agent": "youjo-tagger-proxy/1.0",
    }
    if policy.token:
        headers["Authorization"] = f"Bearer {policy.token}"

    req = urllib.request.Request(
        f"{policy.url}/evaluate",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=policy.timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            raise TaggerClientError("Invalid or unsupported image.", status=400) from None
        if exc.code == 413:
            raise TaggerClientError("Image is too large for auto-tagging.", status=413) from None
        if exc.code in (401, 403):
            raise TaggerClientError("Auto-tagger authentication failed.", status=502) from None
        if exc.code == 422:
            raise TaggerClientError("Invalid auto-tagger parameters.", status=400) from None
        raise TaggerClientError("Auto-tagger service returned an error.", status=503) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise TaggerClientError(
            "Auto-tagger service is currently unavailable.", status=503
        ) from None

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise TaggerClientError("Invalid response from auto-tagger service.", status=502) from None

    if not isinstance(payload, dict) or not isinstance(payload.get("tags"), dict):
        raise TaggerClientError("Malformed response from auto-tagger service.", status=502)

    return payload
