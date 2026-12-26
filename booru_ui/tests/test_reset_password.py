"""
Password-reset tests (Moebooru ``user#reset_password`` port).

The security model is "know the name AND the registered e-mail" — no reset
token. A successful request sets a fresh throwaway password and e-mails it
to the address (the common mail infra: Django's mail framework, locmem
backend under the test runner → ``django.core.mail.outbox``). A failed send
rolls the password change back.
"""
from __future__ import annotations

import pytest
import smtplib
from urllib.parse import unquote

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client

from booru_core.models import LEVEL_MEMBER, UserProfile

User = get_user_model()

OLD_PASSWORD = "oldpass123!"

#: the single generic outcome notice — every failure (unknown account,
#: no email, email mismatch, send failure) returns exactly this, so a
#: requester can never tell which case they hit (Moebooru's three
#: distinct messages were an enumeration + forced-reset oracle).
GENERIC_NOTICE = ("Error: If that account exists and has an email "
                  "address on file, a reset password has been sent.")


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def member_with_email(db):
    """A member whose account has a registered e-mail address."""
    user = User.objects.create_user(
        username="resetme", email="resetme@example.com",
        password=OLD_PASSWORD)
    profile = UserProfile.objects.get(user=user)
    profile.level = LEVEL_MEMBER
    profile.save(update_fields=["level"])
    return user


def _post(client, name="resetme", email="resetme@example.com"):
    return client.post("/user/reset_password/", {
        "user[name]": name,
        "user[email]": email,
    })


def _html_of(msg):
    """The text/html alternative of a multipart/alternative message."""
    return next(c for c, m in msg.alternatives if m == "text/html")


def _password_of(msg):
    """The throwaway password, as embedded in the HTML alternative."""
    import re

    return re.search(r"<code>([^<]+)</code>", _html_of(msg)).group(1)


# ---------------------------------------------------------------------------
# the form (GET)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_reset_password_page_renders(client, db):
    resp = client.get("/user/reset_password/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Reset Password" in body
    assert 'name="user[name]"' in body
    assert 'name="user[email]"' in body
    assert 'name="csrfmiddlewaretoken"' in body
    assert "you can have your password reset" in body
    assert "get an email containing" in body


def test_login_page_links_reset_password(client, db):
    body = client.get("/login/").content.decode()
    assert 'href="/user/reset_password/"' in body
    assert "reset your password" in body


# ---------------------------------------------------------------------------
# the redirect outcomes (Moebooru respond_to_success/error)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_unknown_user_gets_generic_notice(client, db):
    resp = _post(client, name="nobody", email="x@example.com")
    assert resp.status_code == 302
    assert unquote(resp.url) == f"/login/?notice={GENERIC_NOTICE}"
    # the notice is shown on the target page
    follow = client.get(resp.url)
    assert follow.status_code == 200
    assert "If that account exists" in follow.content.decode()


@pytest.mark.django_db
def test_user_without_email_gets_generic_notice(client, db):
    user = User.objects.create_user(
        username="noemail", email="", password=OLD_PASSWORD)
    resp = _post(client, name="noemail", email="whatever@example.com")
    assert resp.status_code == 302
    assert unquote(resp.url) == f"/login/?notice={GENERIC_NOTICE}"
    # and the password is untouched
    user.refresh_from_db()
    assert user.check_password(OLD_PASSWORD)


@pytest.mark.django_db
def test_wrong_email_gets_generic_notice(client, member_with_email):
    resp = _post(client, email="attacker@example.com")
    assert resp.status_code == 302
    assert unquote(resp.url) == f"/login/?notice={GENERIC_NOTICE}"
    # wrong email → no reset happened
    member_with_email.refresh_from_db()
    assert member_with_email.check_password(OLD_PASSWORD)
    assert mail.outbox == []


@pytest.mark.django_db
def test_email_comparison_is_exact(client, member_with_email):
    # Moebooru uses ``!=`` — a different-case address is rejected, not
    # normalised.
    resp = _post(client, email="RESETME@example.com")
    assert resp.status_code == 302
    assert unquote(resp.url) == f"/login/?notice={GENERIC_NOTICE}"
    assert mail.outbox == []


@pytest.mark.django_db
def test_failure_outcomes_are_indistinguishable(client, member_with_email,
                                                db):
    """All outcomes (unknown account, no email, wrong email, and success)
    must redirect to the exact same URL + notice to eliminate enumeration."""
    User.objects.create_user(
        username="noemail", email="", password=OLD_PASSWORD)
    unknown = _post(client, name="nobody", email="x@example.com")
    no_email = _post(client, name="noemail", email="whatever@example.com")
    wrong_email = _post(client, email="attacker@example.com")
    success = _post(client)
    assert unknown.url == no_email.url == wrong_email.url == success.url
    assert "If that account exists" in unquote(unknown.url)


# ---------------------------------------------------------------------------
# success: password rotated + e-mail delivered
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_success_rotates_password_and_emails_it(client, member_with_email):
    resp = _post(client)
    assert resp.status_code == 302
    assert unquote(resp.url) == f"/login/?notice={GENERIC_NOTICE}"

    # exactly one message, to the right address, from the site address
    assert len(mail.outbox) == 1
    msg = mail.outbox[0]
    assert msg.to == ["resetme@example.com"]
    assert msg.subject == "youjo - Password Reset"

    # the new password (in the e-mail) actually works for login, and the
    # old one no longer does. It sits in <code> in the HTML alternative and
    # on its own indented line in the text primary body.
    new_password = _password_of(msg)
    assert new_password in msg.body

    member_with_email.refresh_from_db()
    assert not member_with_email.check_password(OLD_PASSWORD)
    assert member_with_email.check_password(new_password)


@pytest.mark.django_db
def test_success_email_bodies(client, member_with_email):
    _post(client)
    msg = mail.outbox[0]
    text, html = msg.body, _html_of(msg)

    # html alternative: greeting, <code> password, login link
    assert "Hello, resetme." in html
    assert "<code>" in html
    assert '<a href="http://testserver/login/">youjo</a>' in html
    assert "change your password to something else." in html

    # text primary: same content, password on its own indented line
    assert "Hello, resetme. Your password has been reset to:" in text
    assert "You can login to http://testserver/login/" in text
    # multipart/alternative: both representations present
    assert "text/html" in [m for _, m in msg.alternatives]


@pytest.mark.django_db
def test_success_login_with_new_password(client, member_with_email):
    _post(client)
    # the fresh password (from the e-mail) signs the user in
    assert client.login(
        username="resetme", password=_password_of(mail.outbox[0])) is True


# ---------------------------------------------------------------------------
# send failure: roll the password back, report invalid e-mail
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_send_failure_rolls_back_password(client, member_with_email, monkeypatch):
    from booru_core import mailer

    def boom(*a, **kw):
        raise smtplib.SMTPException("550 5.1.1 invalid recipient")

    monkeypatch.setattr(mailer, "send_password_reset", boom)

    resp = _post(client)
    assert resp.status_code == 302
    # same generic notice as every other outcome — "invalid email" would
    # confirm the account exists
    assert unquote(resp.url) == f"/login/?notice={GENERIC_NOTICE}"

    # the password change was rolled back — old password still works
    member_with_email.refresh_from_db()
    assert member_with_email.check_password(OLD_PASSWORD)
    assert mail.outbox == []


@pytest.mark.django_db
def test_send_connect_failure_rolls_back_and_does_not_500(
        client, member_with_email, monkeypatch):
    """The SMTP backend's connect-time failures raise OSError (not
    SMTPException) — with SMTP the production-default backend, a board
    whose relay is down must get the generic notice, not a 500."""
    from booru_core import mailer

    def boom(*a, **kw):
        raise ConnectionRefusedError(
            "[Errno 111] Connect to localhost:587 refused")

    monkeypatch.setattr(mailer, "send_password_reset", boom)

    resp = _post(client)
    assert resp.status_code == 302
    assert unquote(resp.url) == f"/login/?notice={GENERIC_NOTICE}"
    member_with_email.refresh_from_db()
    assert member_with_email.check_password(OLD_PASSWORD)


# ---------------------------------------------------------------------------
# the throwaway password format (shared with admin#reset_password)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_reset_uses_consonant_vowel_password(client, member_with_email):
    _post(client)
    import re

    pw = _password_of(mail.outbox[0])
    # 6 consonant-vowel pairs + 4 digits (cryptographically generated via secrets)
    assert re.fullmatch(r"([bcdfghjklmnpqrstvwxyz][aeiou]){6}\d{4}", pw)
