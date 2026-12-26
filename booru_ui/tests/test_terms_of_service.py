"""
Terms of service tests (Moebooru static#terms_of_service port): the
page and its sections, the "I Agree" url/cookie flow, and the signup
+ site map links.
"""
from __future__ import annotations

import pytest
from django.test import Client


@pytest.fixture
def client():
    return Client()


@pytest.mark.django_db
def test_terms_page_renders_for_anonymous(client, db):
    resp = client.get("/static/terms_of_service/")

    assert resp.status_code == 200
    body = resp.content.decode()
    for fragment in (
        "<h4>Terms of Service</h4>",
        "<h6>Prohibited Content</h6>",
        "<h4>Copyright Infringement</h4>",
        "<h4>Privacy Policy</h4>",
        "<h4>Agreement</h4>",
        # the board name comes from the context processor
        'the "youjo" website',
        # in-page links (Moebooru: tagging guidelines + admin contact;
        # youjo routes copyright requests through dmail)
        '<a href="/help/tags">tagging guidelines</a>',
        '<a href="/dmail/compose/">send the staff a dmail</a>',
        # not a stub page anymore
    ):
        assert fragment in body
    assert "not been ported to youjo yet" not in body


@pytest.mark.django_db
def test_terms_page_kept_moebooru_body(client, db):
    body = client.get("/static/terms_of_service/").content.decode()
    for fragment in (
        "The Site reserves the right to change these terms at any time.",
        "You will make a best faith effort to upload only high quality anime-related images.",
        "Child pornography: Any photograph or photorealistic drawing",
        "Watermarked: Any image where a person who is not the original copyright owner",
        "we only respect requests from original artists or copyright owners, not derivative works",
        "The Site will not disclose the IP address or email address of any user except to the staff.",
    ):
        assert fragment in body


@pytest.mark.django_db
def test_terms_agree_link_defaults_to_root(client, db):
    body = client.get("/static/terms_of_service/").content.decode()
    assert '<a id="tos-agree" href="/">I Agree</a>' in body
    assert '<a href="/">Cancel</a>' in body


@pytest.mark.django_db
def test_terms_agree_link_honours_same_site_url(client, db):
    body = client.get(
        "/static/terms_of_service/", {"url": "/?tags=1girl"}
    ).content.decode()
    assert '<a id="tos-agree" href="/?tags=1girl">I Agree</a>' in body


@pytest.mark.django_db
def test_terms_agree_link_rejects_non_same_site_url(client, db):
    for bad in ("//evil.example", "https://evil.example", "javascript:alert(1)"):
        body = client.get(
            "/static/terms_of_service/", {"url": bad}
        ).content.decode()
        assert '<a id="tos-agree" href="/">I Agree</a>' in body, bad


@pytest.mark.django_db
def test_terms_agree_sets_tos_cookie(client, db):
    body = client.get("/static/terms_of_service/").content.decode()
    # Moebooru's onclick Cookies('tos', '1') ported to an addEventListener
    assert 'document.getElementById("tos-agree")' in body
    assert "tos=1; path=/; max-age=31536000" in body


@pytest.mark.django_db
def test_signup_links_terms_of_service(client, db):
    body = client.get("/register/").content.decode()
    assert '<a href="/static/terms_of_service/">terms of service</a>' in body


@pytest.mark.django_db
def test_site_map_links_terms_of_service(client, db):
    body = client.get("/static/more/").content.decode()
    assert '<a href="/static/terms_of_service/">Terms of Service</a>' in body
