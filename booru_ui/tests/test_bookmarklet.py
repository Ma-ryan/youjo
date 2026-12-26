"""
Bookmarklet feature tests.

Moebooru's bookmarklet (``help/bookmarklet`` help topic + the upload
page's ``?url=`` handling): the bookmark navigates to
``/upload/?url=<current page>``; the upload page then pre-fills the
source field and renders the URL as an image preview (scaled to 400px
tall). youjo's stub URL ``/static/bookmarklet/`` now 301s to the help
page (Moebooru parity: the page is a help topic).
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import LEVEL_MEMBER, UserProfile

User = get_user_model()


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def member(client):
    user = User.objects.create_user(username="member", password="testpass123")
    profile = UserProfile.objects.get(user=user)
    profile.level = LEVEL_MEMBER
    profile.save(update_fields=["level"])
    if not client.login(username="member", password="testpass123"):
        raise AssertionError("login failed")
    return user


# ---------------------------------------------------------------------------
# /help/bookmarklet — the help page
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_help_page_renders(client):
    resp = client.get("/help/bookmarklet")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "<h1>Help: Bookmarklet</h1>" in body
    assert (
        'href="javascript:location.href=\'http://testserver/upload/?url=\''
        "+encodeURIComponent(location.href)\"" in body
    )
    assert ">Post to youjo</a>" in body
    assert '<li><a href="/help/">Help</a></li>' in body


@pytest.mark.django_db
def test_help_page_bookmark_uses_request_host(settings):
    settings.ALLOWED_HOSTS = ["*"]
    # the bookmark's javascript: URL embeds the upload URL of the
    # requesting host (Moebooru: CONFIG['server_host'])
    body = Client().get(
        "/help/bookmarklet", HTTP_HOST="board.example.com"
    ).content.decode()
    assert "http://board.example.com/upload/?url=" in body
    assert "testserver" not in body


@pytest.mark.django_db
def test_help_index_links_bookmarklet(client):
    body = client.get("/help/").content.decode()
    assert '<a href="/help/bookmarklet">Bookmarklet</a>' in body


# ---------------------------------------------------------------------------
# /static/bookmarklet/ — legacy stub URL now redirects
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_legacy_static_path_redirects(client):
    resp = client.get("/static/bookmarklet/")
    assert resp.status_code == 301
    assert resp["Location"] == "/help/bookmarklet"
    resp = client.get("/static/bookmarklet/", follow=True)
    assert resp.status_code == 200
    assert "<h1>Help: Bookmarklet</h1>" in resp.content.decode()


@pytest.mark.django_db
def test_static_more_links_help_page(client):
    body = client.get("/static/more/").content.decode()
    assert '<a href="/help/bookmarklet">Bookmarklet</a>' in body
    assert "/static/bookmarklet/" not in body


# ---------------------------------------------------------------------------
# /upload/?url= — the upload page's bookmarklet handling
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_upload_with_url_shows_preview_and_source(client, member):
    url = "https://example.com/image.png"
    resp = client.get("/upload/", {"url": url})
    assert resp.status_code == 200
    body = resp.content.decode()
    # Moebooru: <img id="image" src=url alt=url title="Preview">
    assert (
        f'<img id="image" src="{url}" alt="{url}" title="Preview" referrerpolicy="no-referrer">'
        in body
    )
    # the source field is pre-filled with the URL
    assert f'<input type="text" name="source" id="source" size="50"\n' \
           f'                     value="{url}">' in body
    # scale-to-400px JS
    assert "naturalHeight > 400" in body
    assert '"Scaled " + Math.round(100 * ratio) + "%"' in body


@pytest.mark.django_db
def test_upload_without_url_has_no_preview(client, member):
    body = client.get("/upload/").content.decode()
    assert '<img id="image"' not in body
    assert 'value=""' in body  # empty source pre-fill


@pytest.mark.django_db
def test_upload_with_url_escapes_special_chars(client, member):
    url = 'https://example.com/a.png"onerror="alert(1)'
    body = client.get("/upload/", {"url": url}).content.decode()
    # the raw URL can never break out of the attribute (auto-escaping)
    assert (
        f'<img id="image" src="{url[:25]}&quot;onerror=&quot;alert(1)"'
        in body
    )
    assert 'value="https://example.com/a.png&quot;onerror=&quot;alert(1)"' in body


@pytest.mark.django_db
def test_upload_with_url_is_never_a_href(client, member):
    # Non-http(s) schemes are stripped from the preview <img> entirely and
    # must never appear as an anchor href anywhere on the page.
    body = client.get(
        "/upload/", {"url": "javascript:alert(document.domain)"}
    ).content.decode()
    assert '<img id="image"' not in body
    assert 'href="javascript:' not in body


@pytest.mark.django_db
def test_upload_anonymous_still_needs_login(client):
    resp = client.get("/upload/", {"url": "https://example.com/x.png"})
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


# ---------------------------------------------------------------------------
# regression guard: Django's template tokenizer ({#.*?#} without DOTALL)
# does NOT strip {# #} comments that span a newline — they leak into the
# rendered HTML. Keep every template comment on one line.
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_rendered_pages_contain_no_template_comments(client, member):
    for resp in (
        client.get("/help/bookmarklet"),
        client.get("/upload/", {"url": "https://example.com/x.png"}),
    ):
        body = resp.content.decode()
        # a comment the tokenizer failed to strip leaves either the {#
        # opener (unclosed) or a bare #} tail (closed early by a #}
        # embedded in the comment text) behind
        assert "{#" not in body, resp.request["PATH_INFO"]
        assert "#}" not in body, resp.request["PATH_INFO"]


def test_no_multiline_template_comments_in_any_template():
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1] / "templates"
    for path in sorted(root.rglob("*.html")):
        src = path.read_text()
        i = 0
        while True:
            i = src.find("{#", i)
            if i == -1:
                break
            close = src.find("#}", i + 2)
            assert close != -1, f"unclosed {{#}} comment in {path}"
            line = src[:i].count(chr(10)) + 1
            span = src[i:close + 2]
            # Django's tokenizer strips {#.*?#} WITHOUT dotall: a comment
            # that crosses a newline is never stripped...
            assert "\n" not in span, (
                f"multi-line {{#}} comment (leaks into HTML) in "
                f"{path}:{line}"
            )
            # ...and a #} (or {#) inside the comment text closes the
            # outer comment early, leaking the tail.
            inner = span[2:-2]
            assert "#}" not in inner and "{#" not in inner, (
                f"{{#}}/#}} inside comment text (closes early) in "
                f"{path}:{line}"
            )
            i = close + 2
