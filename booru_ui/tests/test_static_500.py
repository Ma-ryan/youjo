"""
Tests for the custom 500 page (Moebooru ``static#500`` port): the
``/static/500/`` endpoint — a GET/POST route that always answers 500
(Moebooru's route was wired to a template whose ``@ex`` was never set,
so it always crashed; youjo makes that deterministic with a sentinel
exception) — and the site-wide ``handler500`` (``server_error``) that
serves the same template when DEBUG is off.
"""
from __future__ import annotations

import pytest
from django.test import Client, RequestFactory, override_settings
from django.urls import path

from booru_ui import views

pytestmark = pytest.mark.django_db


@pytest.fixture
def client():
    return Client()


# URLconf used only by the end-to-end handler500 test (a view that
# raises, so Django's exception machinery has something to handle).
def _boom(request):
    raise RuntimeError("integration boom")


urlpatterns = [path("boom/", _boom, name="test-boom")]
handler500 = "booru_ui.views.server_error"


# ---------------------------------------------------------------------------
# /static/500/ — the endpoint
# ---------------------------------------------------------------------------


class TestStatic500Endpoint:
    def test_get_returns_500_page(self, client):
        resp = client.get("/static/500/")
        assert resp.status_code == 500
        html = resp.content.decode()
        # Moebooru template: "<h1>{@ex.class} exception raised</h1>"
        assert "<h1>RuntimeError exception raised</h1>" in html
        assert "Simulated server error (Moebooru static#500)" in html

    def test_post_returns_500_page(self, client):
        # Moebooru route: match "static/500", via: [:post, :get]
        resp = client.post("/static/500/")
        assert resp.status_code == 500
        assert "exception raised" in resp.content.decode()

    def test_put_is_404(self, client):
        assert client.put("/static/500/").status_code == 404

    def test_delete_is_404(self, client):
        assert client.delete("/static/500/").status_code == 404

    def test_backtrace_lines_hidden_when_debug_off(self, client):
        # Security: server filesystem paths must not leak when DEBUG=False.
        html = client.get("/static/500/").content.decode()
        assert "views.py" not in html
        assert 'File &quot;' not in html

    def test_backtrace_lines_rendered_when_debug_on(self, client, settings):
        settings.DEBUG = True
        # Moebooru template: each backtrace line in a monospace <li>
        html = client.get("/static/500/").content.decode()
        assert "font-family: monospace" in html
        assert "views.py" in html
        assert "static_500" in html

    def test_uses_base_layout(self, client):
        html = client.get("/static/500/").content.decode()
        assert "<title>500</title>" in html


# ---------------------------------------------------------------------------
# server_error — the site-wide handler500
# ---------------------------------------------------------------------------


class TestServerErrorHandler:
    def test_handler500_registered(self):
        from config.urls import handler500

        assert handler500 == "booru_ui.views.server_error"

    def test_with_exception(self, settings):
        request = RequestFactory().get("/x/")
        try:
            raise RuntimeError("boom")
        except RuntimeError as ex:
            resp_prod = views.server_error(request, exception=ex)
            settings.DEBUG = True
            resp_debug = views.server_error(request, exception=ex)
        assert resp_prod.status_code == 500
        assert 'File &quot;' not in resp_prod.content.decode()
        assert resp_debug.status_code == 500
        html = resp_debug.content.decode()
        assert "<h1>RuntimeError exception raised</h1>" in html
        assert "boom" in html
        # raised exception in DEBUG → backtrace lines (auto-escaped quotes)
        assert 'File &quot;' in html

    def test_without_exception(self):
        # Django 5.2 calls handler500 with the request only
        request = RequestFactory().get("/x/")
        resp = views.server_error(request)
        assert resp.status_code == 500
        html = resp.content.decode()
        assert "Internal server error" in html
        # constructed-but-never-raised exception → no backtrace lines
        assert 'File &quot;' not in html

    def test_resolver_returns_handler(self):
        # the same code path Django's exception machinery uses
        from django.urls import get_resolver

        callback = get_resolver().resolve_error_handler(500)
        request = RequestFactory().get("/boom/")
        resp = callback(request)
        assert resp.status_code == 500
        assert "exception raised" in resp.content.decode()

    @override_settings(ROOT_URLCONF=__name__)
    def test_unhandled_exception_serves_custom_page(self):
        # end-to-end: a raising view, DEBUG off (test env) → handler500
        # → the custom page, not Django's default 500
        client = Client(raise_request_exception=False)
        resp = client.get("/boom/")
        assert resp.status_code == 500
        html = resp.content.decode()
        assert "exception raised" in html
        assert "Internal server error" in html
        # Django 5.2 hands the handler no exception, so the original
        # message must not leak through the generic page
        assert "integration boom" not in html
        # and it is the custom template, not Django's built-in page
        assert "We're sorry, but something went wrong" not in html
