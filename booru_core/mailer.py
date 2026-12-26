"""
Outgoing e-mail — Moebooru's ``UserMailer`` ported onto Django's mail
framework (the "common email infra" behind password reset and any future
mailer).

Moebooru builds each message with an explicit from/subject/to and renders a
``.html.erb`` + ``.text.erb`` pair. Here the same two bodies are produced
in-process and sent as a multipart/alternative ``EmailMultiAlternatives``
message: plain text is the primary body (what non-multipart clients see)
with the HTML version attached as the alternative. Delivery is whatever
``settings.EMAIL_BACKEND`` is — console by default, SMTP in production,
locmem under the test runner (assert against ``django.core.mail.outbox``).
"""
from __future__ import annotations

import hashlib
import hmac
import html
import time

from django.conf import settings
from django.core.mail import EmailMultiAlternatives

CONFIRMATION_MAX_AGE_SECONDS = 86400  # 24 hours


def _app_name() -> str:
    # Single source of truth lives with the layout context processor.
    from booru_ui.context_processors import APP_NAME

    return APP_NAME


def site_url(request, path: str) -> str:
    """Build an absolute URL preferring ``settings.SITE_HOST`` when set so
    permissive ``ALLOWED_HOSTS`` cannot be abused via Host header poisoning."""
    base = (getattr(settings, "SITE_HOST", "") or "").strip().rstrip("/")
    norm_path = path if path.startswith("/") else f"/{path}"
    if base:
        return f"{base}{norm_path}"
    if request is not None:
        return request.build_absolute_uri(norm_path)
    return norm_path


def _login_url(login_url: str = "") -> str:
    """Login URL for e-mail bodies (Moebooru's
    ``url_for(:controller => 'user', :action => 'login', :host => ...)``).
    Prefer SITE_HOST when configured; otherwise use explicit ``login_url``."""
    base = (getattr(settings, "SITE_HOST", "") or "").strip().rstrip("/")
    if base:
        return f"{base}/login/"
    if login_url:
        return login_url
    return "/login/"


def _recipient(user) -> str:
    """Moebooru ``UserMailer.normalize_address`` — IDN-fold the domain so
    non-ASCII (punycode-able) addresses reach the SMTP server intact."""
    addr = (user.email or "").strip()
    if "@" not in addr:
        return addr
    mailbox, domain = addr.rsplit("@", 1)
    try:
        domain = domain.encode("idna").decode("ascii")
    except (UnicodeError, UnicodeDecodeError):
        pass  # already ASCII or unencodable — send as-is
    return f"{mailbox}@{domain}"


def send_password_reset(user, password: str, *, login_url: str = ""):
    """Moebooru ``UserMailer.new_password``: tell the user their password
    was reset and where to log in with it.

    Built as a multipart/alternative message (Moebooru renders a
    ``.text.erb`` + ``.html.erb`` pair): the plain-text body is primary —
    what non-multipart clients see — with the HTML version attached as the
    alternative.

    Returns the (sent) message so callers/tests can inspect it. Delivery
    failures surface as ``smtplib.SMTP*`` errors (with the SMTP backend) —
    the caller decides whether that means "your e-mail was invalid".
    """
    name = user.get_full_name() or user.username
    url = _login_url(login_url)
    text = (
        f"Hello, {name}. Your password has been reset to:\n"
        f"\n"
        f"   {password}\n"
        f"\n"
        f"You can login to {url} and change your password to something else.\n"
    )
    # The HTML body interpolates user-controlled data (a profile name can
    # carry markup; a permissive ALLOWED_HOSTS lets a spoofed Host header
    # shape the login URL) — escape everything that is not our own tags.
    html_body = (
        f"<p>Hello, {html.escape(name, quote=True)}. Your password has been "
        f"reset to <code>{html.escape(password, quote=True)}</code>.</p>\n"
        f"\n"
        f"<p>You can login to <a href=\"{html.escape(url, quote=True)}\">"
        f"{html.escape(_app_name(), quote=True)}</a> and change "
        f"your password to something else.</p>\n"
    )
    msg = EmailMultiAlternatives(
        subject=f"{_app_name()} - Password Reset",
        body=text,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[_recipient(user)],
    )
    msg.attach_alternative(html_body, "text/html")
    msg.send()
    return msg


def _confirmation_sig(user, ts_hex: str) -> str:
    pw_tag = hashlib.sha256((user.password or "").encode("utf-8")).hexdigest()[:16]
    payload = (
        f"activate:{user.id}:{user.username}:"
        f"{(user.email or '').strip().lower()}:{pw_tag}:{ts_hex}"
    ).encode("utf-8")
    key = (settings.SECRET_KEY or "youjo").encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def confirmation_hash(user, *, now: int | None = None) -> str:
    """Signed, expiring activation token for ``user/activate_user``.

    Format: ``<uid_hex>-<ts_hex>-<hmac_sha256_hex>``.
    Encodes the user id for O(1) lookup, expires after
    ``CONFIRMATION_MAX_AGE_SECONDS`` (24h), and binds to
    ``(user.id, user.username, user.email, user.password)`` so email or
    password changes invalidate older links without an extra DB column.
    """
    ts = int(time.time()) if now is None else int(now)
    ts_hex = format(ts, "x")
    uid_hex = format(int(user.id), "x")
    sig = _confirmation_sig(user, ts_hex)
    return f"{uid_hex}-{ts_hex}-{sig}"


def parse_confirmation_uid(token: str) -> int | None:
    """Extract the user id from a confirmation token for O(1) DB lookup."""
    if not token or not isinstance(token, str):
        return None
    parts = token.strip().split("-")
    if len(parts) != 3:
        return None
    uid_hex, ts_hex, sig = parts
    if not (
        uid_hex
        and ts_hex
        and len(sig) == 64
        and len(uid_hex) <= 16
        and len(ts_hex) <= 16
    ):
        return None
    try:
        uid = int(uid_hex, 16)
        int(ts_hex, 16)
    except ValueError:
        return None
    return uid if 0 < uid <= (1 << 63) - 1 else None


def verify_confirmation_hash(
    user, token: str, *, max_age: int = CONFIRMATION_MAX_AGE_SECONDS, now: int | None = None
) -> bool:
    if not token or not isinstance(token, str):
        return False
    parts = token.strip().split("-")
    if len(parts) != 3:
        return False
    uid_hex, ts_hex, sig = parts
    try:
        uid = int(uid_hex, 16)
        ts = int(ts_hex, 16)
    except ValueError:
        return False
    if uid != user.id:
        return False
    cur = int(time.time()) if now is None else int(now)
    if ts > cur + 60 or (cur - ts) > max_age:
        return False
    return hmac.compare_digest(_confirmation_sig(user, ts_hex), sig)


def send_confirmation_email(user, *, activate_url: str = ""):
    """Moebooru ``UserMailer.confirmation_email``: send account activation link."""
    token = confirmation_hash(user)
    base = (getattr(settings, "SITE_HOST", "") or "").strip().rstrip("/")
    if base:
        activate_url = f"{base}/user/activate_user/?hash={token}"
    elif not activate_url:
        activate_url = f"/user/activate_user/?hash={token}"
    app = _app_name()
    name = user.username
    text = (
        f"Hello, {name}.\n\n"
        f"Please activate your {app} account by visiting:\n\n"
        f"   {activate_url}\n"
    )
    html_body = (
        f"<p>Hello, {html.escape(name, quote=True)}.</p>\n"
        f"<p>Please activate your {html.escape(app, quote=True)} account by "
        f"visiting <a href=\"{html.escape(activate_url, quote=True)}\">"
        f"{html.escape(activate_url, quote=True)}</a>.</p>\n"
    )
    msg = EmailMultiAlternatives(
        subject=f"{app} - Account Activation",
        body=text,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[_recipient(user)],
    )
    msg.attach_alternative(html_body, "text/html")
    msg.send()
    return msg


def send_dmail_notification(dmail, *, dmail_url: str = ""):
    """Moebooru ``UserMailer.dmail_notice``: notify recipient by email when
    ``profile.receive_dmails`` is enabled and the user has an email address."""
    recipient = dmail.to
    if not recipient or not (recipient.email or "").strip():
        return None
    base = (getattr(settings, "SITE_HOST", "") or "").strip().rstrip("/")
    if base:
        dmail_url = f"{base}/dmail/{dmail.id}/"
    elif not dmail_url:
        dmail_url = f"/dmail/{dmail.id}/"
    app = _app_name()
    sender_name = dmail.sender.username if dmail.sender else "System"
    title = dmail.display_title
    text = (
        f"{sender_name} sent you a message on {app}:\n\n"
        f"Subject: {title}\n\n"
        f"{dmail.body}\n\n"
        f"View and reply at: {dmail_url}\n"
    )
    html_body = (
        f"<p><strong>{html.escape(sender_name, quote=True)}</strong> sent you "
        f"a message on {html.escape(app, quote=True)}:</p>\n"
        f"<p><strong>{html.escape(title, quote=True)}</strong></p>\n"
        f"<blockquote>{html.escape(dmail.body, quote=True).replace(chr(10), '<br>')}</blockquote>\n"
        f"<p><a href=\"{html.escape(dmail_url, quote=True)}\">View and reply</a></p>\n"
    )
    msg = EmailMultiAlternatives(
        subject=f"{app} - Message received from {sender_name}",
        body=text,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[_recipient(recipient)],
    )
    msg.attach_alternative(html_body, "text/html")
    msg.send()
    return msg
