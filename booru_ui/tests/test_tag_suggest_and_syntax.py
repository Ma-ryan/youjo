"""Tests for full Moebooru tag syntax, /admin/settings/, and POST /tag/suggest.json."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone

from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_MEMBER,
    LEVEL_MOD,
    LEVEL_PRIVILEGED,
    Ban,
    Post,
    Tag,
    TagAlias,
    UserProfile,
    normalize_tag,
)
from booru_core.services import parse_tag_string, replace_post_tags
from booru_core.site_settings import (
    can_use_tagger,
    get_tagger_policy,
    save_tagger_policy,
)
from booru_core.tagger_client import TaggerClientError

User = get_user_model()


def _make_user(username: str, level: int = LEVEL_MEMBER, *, banned: bool = False):
    user = User.objects.create_user(username=username, password="testpass123")
    profile = UserProfile.objects.get(user=user)
    profile.level = level
    profile.save(update_fields=["level"])
    if banned:
        Ban.objects.create(
            user=user,
            reason="test ban",
            expires_at=timezone.now() + timedelta(days=7),
        )
    return user, profile


# ---------------------------------------------------------------------------
# Full Moebooru tag syntax end-to-end
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_moebooru_punctuated_tags_save_search_and_routes(post_factory):
    """Emoticons, colons, parentheses, slashes, apostrophes, and hyphens
    survive ingest, search, tag list, and tag edit routing."""
    raw_input = (
        ":D :p ^_^ fate/grand_order Photoshop_(Medium) "
        "Re:Zero_kara_Hajimeru_Isekai_Seikatsu Girls'_Frontline t-shirt :/"
    )
    parsed = parse_tag_string(raw_input)
    expected = {
        ":d",
        ":p",
        "^_^",
        "fate/grand_order",
        "photoshop_(medium)",
        "re:zero_kara_hajimeru_isekai_seikatsu",
        "girls'_frontline",
        "t-shirt",
        ":/",
    }
    assert set(parsed.tags) == expected

    post = post_factory(cached_tags="tagme", tag_array=["tagme"])
    replace_post_tags(post, set(parsed.tags), {"tagme"})
    post.refresh_from_db()
    assert set(post.tag_list) == expected

    c = Client()
    for query in (
        ":d",
        ":p",
        "^_^",
        "fate/grand_order",
        "photoshop_(medium)",
        "re:zero_kara_hajimeru_isekai_seikatsu",
        "girls'_frontline",
        "fate/*",
        "*_(medium)",
    ):
        resp = c.get("/", {"tags": query})
        assert resp.status_code == 200, query
        assert f"/post/{post.id}/" in resp.content.decode(), query

    # Exclusion of colon-bearing emoticon tag
    resp_excl = c.get("/", {"tags": "-:d"})
    assert resp_excl.status_code == 200
    assert f"/post/{post.id}/" not in resp_excl.content.decode()

    # Tag routes with slashes & colons
    _make_user("tag_editor", LEVEL_MEMBER)
    assert c.login(username="tag_editor", password="testpass123")
    assert c.get("/tag/fate/grand_order/edit/").status_code == 200
    assert c.get("/tag/photoshop_(medium)/edit/").status_code == 200
    assert c.get("/tag/edit/", {"name": ":/"}).status_code == 200
    # Tag list links slash-containing tags cleanly to /tag/edit/?name=...
    list_html = c.get("/tag/", {"name": "fate/grand_order"}).content.decode()
    assert "/tag/edit/?name=fate%2Fgrand_order" in list_html

    # Backticks are stripped so /tag/summary.json stays well-formed
    assert normalize_tag("bad`tag") == "badtag"


# ---------------------------------------------------------------------------
# Admin Site Settings (/admin/settings/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_admin_settings_permissions_and_persistence(settings):
    settings.TAGGER_URL = "http://127.0.0.1:8100"
    settings.TAGGER_ENABLED = True
    settings.TAGGER_MIN_LEVEL = LEVEL_MEMBER
    settings.TAGGER_RATE_LIMIT = 15

    _make_user("normal_member", LEVEL_MEMBER)
    _make_user("mod_user", LEVEL_MOD)
    _make_user("site_admin", LEVEL_ADMIN)

    c = Client()
    # Guest -> redirected to login
    assert c.get("/admin/settings/").status_code == 302
    # Member -> 403
    assert c.login(username="normal_member", password="testpass123")
    assert c.get("/admin/settings/").status_code == 403
    # Mod -> 403
    assert c.login(username="mod_user", password="testpass123")
    assert c.get("/admin/settings/").status_code == 403
    # Admin -> 200 and linked from /admin/
    assert c.login(username="site_admin", password="testpass123")
    assert "/admin/settings/" in c.get("/admin/").content.decode()
    assert c.get("/admin/settings/").status_code == 200

    # Admin disables tagger and raises min_level to Privileged
    resp = c.post(
        "/admin/settings/",
        {
            "tagger_min_level": str(LEVEL_PRIVILEGED),
            "tagger_rate_limit": "5",
        },
    )
    assert resp.status_code == 302
    pol = get_tagger_policy()
    assert pol.enabled is False
    assert pol.is_active is False
    assert pol.min_level == LEVEL_PRIVILEGED
    assert pol.rate_limit == 5

    # Re-enable
    resp2 = c.post(
        "/admin/settings/",
        {
            "tagger_enabled": "1",
            "tagger_min_level": str(LEVEL_PRIVILEGED),
            "tagger_rate_limit": "10",
        },
    )
    assert resp2.status_code == 302
    pol2 = get_tagger_policy()
    assert pol2.enabled is True
    assert pol2.is_active is True
    assert pol2.min_level == LEVEL_PRIVILEGED
    assert pol2.rate_limit == 10


# ---------------------------------------------------------------------------
# Suggest tags UI visibility & POST /tag/suggest.json
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_suggest_tags_visibility_and_level_gating(settings, post_factory):
    post = post_factory(cached_tags="1girl", tag_array=["1girl"], file_ext="jpg")
    video = post_factory(cached_tags="music", tag_array=["music"], file_ext="webm")

    member, m_prof = _make_user("mem1", LEVEL_MEMBER)
    priv, p_prof = _make_user("priv1", LEVEL_PRIVILEGED)
    banned_u, b_prof = _make_user("ban1", LEVEL_MEMBER, banned=True)

    # Default (TAGGER_URL empty): hidden everywhere
    settings.TAGGER_URL = ""
    assert not can_use_tagger(member, m_prof)
    c = Client()
    assert c.login(username="mem1", password="testpass123")
    assert 'data-type="auto-tag"' not in c.get("/upload/").content.decode()
    assert 'data-type="auto-tag"' not in c.get(f"/post/{post.id}/").content.decode()
    assert c.post("/tag/suggest.json", {"post_id": str(post.id)}).status_code == 403

    # Configure TAGGER_URL -> visible to all logged-in non-banned members by default
    settings.TAGGER_URL = "http://127.0.0.1:8100"
    assert can_use_tagger(member, m_prof)
    assert not can_use_tagger(banned_u, b_prof)
    assert 'data-type="auto-tag"' in c.get("/upload/").content.decode()
    assert 'data-type="auto-tag"' in c.get(f"/post/{post.id}/").content.decode()
    # Hidden on video posts
    assert 'data-type="auto-tag"' not in c.get(f"/post/{video.id}/").content.decode()

    # Anonymous visitor sees no Suggest tags link and gets 401 from API
    anon = Client()
    assert 'data-type="auto-tag"' not in anon.get(f"/post/{post.id}/").content.decode()
    assert anon.post("/tag/suggest.json", {"post_id": str(post.id)}).status_code == 401

    # Admin raises min level to Privileged -> member blocked, privileged allowed
    save_tagger_policy(enabled=True, min_level=LEVEL_PRIVILEGED, rate_limit=15)
    assert not can_use_tagger(member, m_prof)
    assert can_use_tagger(priv, p_prof)
    assert 'data-type="auto-tag"' not in c.get("/upload/").content.decode()
    assert c.post("/tag/suggest.json", {"post_id": str(post.id)}).status_code == 403

    cp = Client()
    assert cp.login(username="priv1", password="testpass123")
    assert 'data-type="auto-tag"' in cp.get("/upload/").content.decode()

    # Admin disables Suggest tags completely -> even privileged blocked
    save_tagger_policy(enabled=False, min_level=LEVEL_MEMBER, rate_limit=15)
    assert 'data-type="auto-tag"' not in cp.get("/upload/").content.decode()
    assert cp.post("/tag/suggest.json", {"post_id": str(post.id)}).status_code == 403


@pytest.mark.django_db
def test_suggest_tags_post_id_file_alias_types_and_errors(settings, tmp_path, post_factory):
    settings.TAGGER_URL = "http://127.0.0.1:8100"
    settings.TAGGER_ENABLED = True
    settings.TAGGER_MIN_LEVEL = LEVEL_MEMBER
    settings.TAGGER_RATE_LIMIT = 0
    settings.MEDIA_ROOT = tmp_path

    # Seed tag types and an approved alias
    Tag.objects.update_or_create(
        name="touhou", defaults={"tag_type": Tag.TYPE_COPYRIGHT, "post_count": 50}
    )
    Tag.objects.update_or_create(
        name="hakurei_reimu", defaults={"tag_type": Tag.TYPE_CHARACTER, "post_count": 20}
    )
    TagAlias.objects.create(name="reimu", dest="hakurei_reimu", is_pending=False)

    post = post_factory(
        md5="ab" + "0" * 30,
        file_ext="jpg",
        sample_width=800,
        sample_height=600,
        cached_tags="1girl",
        tag_array=["1girl"],
    )
    sample_file = Path(tmp_path) / post.sample_path
    sample_file.parent.mkdir(parents=True, exist_ok=True)
    sample_file.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg-data")

    _make_user("tagger_user", LEVEL_MEMBER)
    c = Client()
    assert c.login(username="tagger_user", password="testpass123")

    fake_resp = {
        "tags": {
            "1girl": 0.99,
            "reimu": 0.88,
            "touhou": 0.95,
            ":d": 0.72,
            "photoshop_(medium)": 0.61,
        },
        "threshold": 0.4,
        "elapsed_ms": 42.5,
    }
    with patch("booru_core.tagger_client.evaluate_image", return_value=fake_resp) as mock_eval:
        resp = c.post("/tag/suggest.json", {"post_id": str(post.id)})
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        # Sorted by Moebooru tag type (copyright -> character -> general), then name
        assert [(t["name"], t["tag_type"]) for t in body["tags"]] == [
            ("touhou", "copyright"),
            ("hakurei_reimu", "character"),
            ("1girl", "general"),
            (":d", "general"),
            ("photoshop_(medium)", "general"),
        ]
        assert mock_eval.call_count == 1

    # Direct file upload path (/upload/)
    with patch("booru_core.tagger_client.evaluate_image", return_value=fake_resp):
        upload = SimpleUploadedFile("art.jpg", b"\xff\xd8\xff\xe0abc", content_type="image/jpeg")
        resp_f = c.post("/tag/suggest.json", {"file": upload})
        assert resp_f.status_code == 200
        assert resp_f.json()["success"] is True

    # Upstream unavailable -> graceful 503 JSON
    with patch(
        "booru_core.tagger_client.evaluate_image",
        side_effect=TaggerClientError("Auto-tagger service is currently unavailable.", status=503),
    ):
        upload2 = SimpleUploadedFile("art.jpg", b"\xff\xd8\xff\xe0abc", content_type="image/jpeg")
        resp_err = c.post("/tag/suggest.json", {"file": upload2})
        assert resp_err.status_code == 503
        assert resp_err.json()["success"] is False


@pytest.mark.django_db
def test_suggest_tags_rate_limit(settings, post_factory):
    settings.TAGGER_URL = "http://127.0.0.1:8100"
    settings.TAGGER_ENABLED = True
    settings.TAGGER_MIN_LEVEL = LEVEL_MEMBER
    settings.TAGGER_RATE_LIMIT = 2
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "tagger-rl-test",
        }
    }
    from django.core.cache import cache

    cache.clear()

    _make_user("rl_member", LEVEL_MEMBER)
    _make_user("rl_mod", LEVEL_MOD)

    fake_resp = {"tags": {"1girl": 0.99}, "threshold": 0.4, "elapsed_ms": 10.0}

    c = Client()
    assert c.login(username="rl_member", password="testpass123")
    with patch("booru_core.tagger_client.evaluate_image", return_value=fake_resp):
        for i in range(2):
            f = SimpleUploadedFile("a.jpg", b"img", content_type="image/jpeg")
            assert c.post("/tag/suggest.json", {"file": f}).status_code == 200
        # 3rd request within same minute -> 429
        f3 = SimpleUploadedFile("a.jpg", b"img", content_type="image/jpeg")
        assert c.post("/tag/suggest.json", {"file": f3}).status_code == 429

    # Moderator is exempt from rate limit
    cm = Client()
    assert cm.login(username="rl_mod", password="testpass123")
    with patch("booru_core.tagger_client.evaluate_image", return_value=fake_resp):
        for _ in range(4):
            f = SimpleUploadedFile("a.jpg", b"img", content_type="image/jpeg")
            assert cm.post("/tag/suggest.json", {"file": f}).status_code == 200
