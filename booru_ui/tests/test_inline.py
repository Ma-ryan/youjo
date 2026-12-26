"""
Tests for the inline image groups (Moebooru InlineController port).

Covers the index (public, own-first ordering, 20/page), create/copy
(member-only), the permission gate (mod+ or owner), add-by-file and
add-by-source (http(s):// only — Moebooru's http:// guard plus https),
per-group md5
deduplication, update/reorder, delete with media-file GC (shared by md5
across copies), the crop action, and the DText ``image #<id>`` rendering
in forum/wiki/comment bodies.
"""
from __future__ import annotations

import os
import time
import uuid
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone

import pyvips as vips

from booru_core import services
from booru_core.dtext import dtext_parse
from booru_core.inlines import format_inlines
from booru_core.models import (
    LEVEL_MOD,
    Comment,
    ForumPost,
    Inline,
    InlineImage,
    Post,
    UserProfile,
    WikiPage,
)

User = get_user_model()

pytestmark = pytest.mark.django_db

PASSWORD = "pw12345!"


@pytest.fixture
def client(db):
    return Client()


@pytest.fixture
def media(settings, tmp_path):
    """Point MEDIA_ROOT at a scratch dir (the real pipeline writes there)."""
    root = tmp_path / "media"
    root.mkdir()
    settings.MEDIA_ROOT = str(root)
    return root


@pytest.fixture(autouse=True)
def _no_gc_grace(monkeypatch):
    """The production GC skips files written within the last
    ``_GC_INLINE_GRACE`` seconds (an in-flight writer may reference a
    not-yet-committed row). Tests write and delete within the same
    second, so stand the window down to keep the delete-then-assert-
    gone semantics."""
    monkeypatch.setattr(services, "_GC_INLINE_GRACE", 0.0)


def _make_user(name: str, level: int = 20) -> User:
    user = User.objects.create_user(username=name, password=PASSWORD)
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _login(client: Client, name: str) -> None:
    assert client.login(username=name, password=PASSWORD)


def _notice(resp) -> str:
    """The ``?notice=`` value of a redirect (URL-decoded)."""
    query = urlparse(resp["Location"]).query
    values = parse_qs(query).get("notice")
    return values[0] if values else ""


def _jpg_bytes(width: int = 400, height: int = 300) -> bytes:
    img = vips.Image.black(width, height)
    img = img.draw_rect(255, width // 4, height // 4, width // 2, height // 2)
    return bytes(img.write_to_buffer(".jpg", Q=80))


def _jpg_upload(width: int = 400, height: int = 300,
                name: str = "img.jpg") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, _jpg_bytes(width, height),
                              content_type="image/jpeg")


def _make_image(inline: Inline, *, width: int = 400, height: int = 300,
                description: str = "", sequence: int | None = None,
                md5: str | None = None, media_root=None) -> InlineImage:
    md5 = md5 or uuid.uuid4().hex
    image = InlineImage.objects.create(
        inline=inline,
        sequence=sequence if sequence is not None
        else (InlineImage.objects.filter(inline=inline).count() + 1),
        md5=md5,
        file_ext="jpg",
        width=width,
        height=height,
        description=description,
    )
    if media_root is not None:
        rel = image.file_path
        path = media_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_jpg_bytes(width, height))
    return image


def _post(client: Client, url: str, data: dict | None = None):
    return client.post(url, data or {})


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------


def test_index_is_public(client):
    assert client.get("/inline/").status_code == 200


def test_edit_is_public(client, media):
    inline = Inline.objects.create(user=_make_user("owner"))
    _make_image(inline, media_root=media)
    body = client.get(f"/inline/{inline.id}/edit/").content.decode()
    # the group's own rendered block (expandable viewer) is embedded
    assert 'class="inline-image"' in body
    assert f"InlineImage.register(\"inline-{inline.id}-0\"" in body
    # regression guard: the block must be HTML, not a template Node repr
    assert "Block Node" not in body


def test_create_requires_login(client):
    resp = client.post("/inline/create/")
    assert resp.status_code == 302
    assert resp["Location"].startswith("/login/?url=")


def test_add_image_requires_permission(client, media):
    owner = _make_user("owner")
    other = _make_user("other")
    inline = Inline.objects.create(user=owner)

    # anonymous → login redirect
    resp = client.post(f"/inline/{inline.id}/add_image/")
    assert resp["Location"].startswith("/login/?url=")

    # another member → 403
    _login(client, "other")
    resp = client.post(f"/inline/{inline.id}/add_image/", {"image[source]": ""})
    assert resp.status_code == 403
    assert "Access denied." in resp.content.decode()


def test_mod_can_manage_others_inline(client, media):
    owner = _make_user("owner")
    mod = _make_user("mod", LEVEL_MOD)
    inline = Inline.objects.create(user=owner)
    _login(client, "mod")
    assert client.get(f"/inline/{inline.id}/crop/").status_code == 200
    resp = _post(client, f"/inline/delete/{inline.id}/")
    assert resp.status_code == 302
    assert not Inline.objects.filter(id=inline.id).exists()


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def test_create_makes_group_and_redirects(client):
    _make_user("me")
    _login(client, "me")
    resp = _post(client, "/inline/create/")
    assert resp.status_code == 302
    inline_id = int(urlparse(resp["Location"]).path.strip("/").split("/")[1])
    assert Inline.objects.filter(id=inline_id).exists()
    assert resp["Location"] == f"/inline/{inline_id}/edit/"


def test_create_reuses_empty_group(client):
    me = _make_user("me")
    _login(client, "me")
    first = _post(client, "/inline/create/")["Location"]
    second = _post(client, "/inline/create/")["Location"]
    assert first == second
    assert Inline.objects.filter(user=me).count() == 1


def test_create_after_adding_image_makes_new_group(client, media):
    me = _make_user("me")
    _login(client, "me")
    first_id = int(
        urlparse(_post(client, "/inline/create/")["Location"]).path
        .strip("/").split("/")[1]
    )
    img = _jpg_upload()
    _post(client, f"/inline/{first_id}/add_image/", {"image[file]": img})
    second_id = int(
        urlparse(_post(client, "/inline/create/")["Location"]).path
        .strip("/").split("/")[1]
    )
    assert second_id != first_id
    assert Inline.objects.filter(user=me).count() == 2


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------


def test_index_lists_groups(client, media):
    owner = _make_user("owner")
    inline = Inline.objects.create(user=owner, description="my edits")
    _make_image(inline, media_root=media)
    body = client.get("/inline/").content.decode()
    assert "my edits" in body
    assert f'/inline/{inline.id}/edit/' in body
    assert f'/user/owner/' in body
    assert "ago" in body  # created-ago column


def test_index_empty_state(client):
    body = client.get("/inline/").content.decode()
    assert "No inline image groups yet." in body


def test_index_own_groups_first(client):
    me = _make_user("me")
    other = _make_user("other")
    # the other user's group is newer
    other_inline = Inline.objects.create(user=other, description="other")
    me_inline = Inline.objects.create(user=me, description="mine")
    Inline.objects.filter(id=other_inline.id).update(
        created_at=timezone.now() + timezone.timedelta(seconds=100)
    )
    _login(client, "me")
    body = client.get("/inline/").content.decode()
    assert body.index("mine") < body.index("other")


def test_index_paginates_20_per_page(client):
    me = _make_user("me")
    for i in range(21):
        Inline.objects.create(user=me, description=f"n{i:02d}")
    body = client.get("/inline/").content.decode()
    assert "Next &#8594;" in body
    # newest first: the 20 newest groups (n20..n01) on page 1, n00 on page 2
    assert 'n20' in body
    assert 'n00' not in body
    body2 = client.get("/inline/?page=2").content.decode()
    assert 'n00' in body2
    assert 'n20' not in body2


# ---------------------------------------------------------------------------
# Add image (file / source)
# ---------------------------------------------------------------------------


def test_add_by_file(client, media):
    me = _make_user("me")
    _login(client, "me")
    inline_id = int(urlparse(_post(client, "/inline/create/")["Location"]).path
                    .strip("/").split("/")[1])
    resp = _post(client, f"/inline/{inline_id}/add_image/",
                 {"image[file]": _jpg_upload(400, 300)})
    assert resp.status_code == 302
    image = InlineImage.objects.get(inline_id=inline_id)
    assert (image.width, image.height) == (400, 300)
    assert (media / image.file_path).is_file()
    assert (media / image.preview_path).is_file()


def test_add_duplicate_in_group_rejected(client, media):
    me = _make_user("me")
    _login(client, "me")
    inline_id = int(urlparse(_post(client, "/inline/create/")["Location"]).path
                    .strip("/").split("/")[1])
    _post(client, f"/inline/{inline_id}/add_image/", {"image[file]": _jpg_upload()})
    resp = client.post(
        f"/inline/{inline_id}/add_image/",
        {"image[file]": SimpleUploadedFile("same.jpg", _jpg_bytes(),
                                           content_type="image/jpeg")},
    )
    assert resp.status_code == 200  # respond_to_error: back on the edit page
    assert "#1 already exists." in resp.content.decode()
    assert InlineImage.objects.filter(inline_id=inline_id).count() == 1


def test_same_md5_across_groups_allowed(client, media):
    a = _make_user("a")
    b = _make_user("b")
    inline_a = Inline.objects.create(user=a)
    inline_b = Inline.objects.create(user=b)
    _login(client, "a")
    _post(client, f"/inline/{inline_a.id}/add_image/",
          {"image[file]": _jpg_upload()})
    _login(client, "b")
    _post(client, f"/inline/{inline_b.id}/add_image/",
          {"image[file]": SimpleUploadedFile("x.jpg", _jpg_bytes(),
                                             content_type="image/jpeg")})
    image_a = InlineImage.objects.get(inline_id=inline_a.id)
    image_b = InlineImage.objects.get(inline_id=inline_b.id)
    assert image_a.md5 == image_b.md5
    assert (media / image_a.file_path).is_file()


def test_add_invalid_file_rejected(client, media):
    me = _make_user("me")
    _login(client, "me")
    inline_id = int(urlparse(_post(client, "/inline/create/")["Location"]).path
                    .strip("/").split("/")[1])
    resp = client.post(
        f"/inline/{inline_id}/add_image/",
        {"image[file]": SimpleUploadedFile("x.txt", b"hello",
                                           content_type="text/plain")},
    )
    assert resp.status_code == 200
    assert "invalid content type" in resp.content.decode()
    assert InlineImage.objects.filter(inline_id=inline_id).count() == 0


def test_add_nothing_rejected(client, media):
    me = _make_user("me")
    _login(client, "me")
    inline_id = int(urlparse(_post(client, "/inline/create/")["Location"]).path
                    .strip("/").split("/")[1])
    resp = _post(client, f"/inline/{inline_id}/add_image/")
    assert resp.status_code == 200
    assert "no file received" in resp.content.decode()


def test_add_by_source(client, media, monkeypatch):
    me = _make_user("me")
    _login(client, "me")
    inline_id = int(urlparse(_post(client, "/inline/create/")["Location"]).path
                    .strip("/").split("/")[1])

    def fake_download(source, dest):
        with open(dest, "wb") as fh:
            fh.write(_jpg_bytes(200, 150))

    monkeypatch.setattr(services, "_download_source", fake_download)
    resp = client.post(
        f"/inline/{inline_id}/add_image/",
        {"image[source]": "http://example.com/image.jpg"},
    )
    assert resp.status_code == 302
    image = InlineImage.objects.get(inline_id=inline_id)
    assert (image.width, image.height) == (200, 150)


def test_add_source_scheme_guard(client, media, monkeypatch):
    """Moebooru admits only http://; youjo also accepts https:// (the
    httpfetch SSRF guard is the real safety boundary). Anything else is
    rejected."""
    me = _make_user("me")
    _login(client, "me")
    inline_id = int(urlparse(_post(client, "/inline/create/")["Location"]).path
                   .strip("/").split("/")[1])

    # non-http(s) scheme rejected
    resp = client.post(
        f"/inline/{inline_id}/add_image/",
        {"image[source]": "ftp://example.com/image.jpg"},
    )
    assert resp.status_code == 200
    assert "must be an http(s):// URL" in resp.content.decode()
    assert InlineImage.objects.filter(inline_id=inline_id).count() == 0

    # https accepted (Moebooru-parity extension over its http-only guard)
    def fake_download(source, dest):
        assert source == "https://example.com/image.jpg"
        with open(dest, "wb") as fh:
            fh.write(_jpg_bytes(200, 150))

    monkeypatch.setattr(services, "_download_source", fake_download)
    resp = client.post(
        f"/inline/{inline_id}/add_image/",
        {"image[source]": "https://example.com/image.jpg"},
    )
    assert resp.status_code == 302
    image = InlineImage.objects.get(inline_id=inline_id)
    assert (image.width, image.height) == (200, 150)



def test_add_source_download_error(client, media, monkeypatch):
    me = _make_user("me")
    _login(client, "me")
    inline_id = int(urlparse(_post(client, "/inline/create/")["Location"]).path
                    .strip("/").split("/")[1])

    def boom(source, dest):
        raise OSError("connection refused")

    monkeypatch.setattr(services, "_download_source", boom)
    resp = client.post(
        f"/inline/{inline_id}/add_image/",
        {"image[source]": "http://example.com/down.jpg"},
    )
    assert resp.status_code == 200
    # the apostrophe in "couldn't" is HTML-escaped in the notice
    assert "be opened: connection refused" in resp.content.decode()


def test_add_increments_sequence(client, media):
    me = _make_user("me")
    _login(client, "me")
    inline_id = int(urlparse(_post(client, "/inline/create/")["Location"]).path
                    .strip("/").split("/")[1])
    for i in range(3):
        resp = client.post(
            f"/inline/{inline_id}/add_image/",
            {"image[file]": _jpg_upload(400 + i, 300)},
        )
        assert resp.status_code == 302
    sequences = list(
        InlineImage.objects.filter(inline_id=inline_id)
        .order_by("sequence").values_list("sequence", flat=True)
    )
    assert sequences == [1, 2, 3]


# ---------------------------------------------------------------------------
# Update (description + reorder)
# ---------------------------------------------------------------------------


def test_update_description_and_images(client):
    me = _make_user("me")
    _login(client, "me")
    inline = Inline.objects.create(user=me)
    a = _make_image(inline)
    b = _make_image(inline)
    # move b above a: post b.sequence=1, a.sequence=2
    resp = _post(client, f"/inline/{inline.id}/update/", {
        "inline[description]": "new description",
        f"image[{a.id}][description]": "img a",
        f"image[{a.id}][sequence]": "2",
        f"image[{b.id}][description]": "img b",
        f"image[{b.id}][sequence]": "1",
    })
    assert resp.status_code == 302
    inline.refresh_from_db()
    a.refresh_from_db()
    b.refresh_from_db()
    assert inline.description == "new description"
    assert a.description == "img a"
    assert b.description == "img b"
    assert (a.sequence, b.sequence) == (2, 1)


def test_update_renumbers_gaps(client):
    me = _make_user("me")
    _login(client, "me")
    inline = Inline.objects.create(user=me)
    a = _make_image(inline)
    b = _make_image(inline)
    c = _make_image(inline)
    # post a non-dense sequence set (gap at 2)
    _post(client, f"/inline/{inline.id}/update/", {
        "inline[description]": "",
        f"image[{a.id}][sequence]": "1",
        f"image[{b.id}][sequence]": "5",
        f"image[{c.id}][sequence]": "1",  # duplicate → stable (seq, id) order
    })
    sequences = {
        img.id: img.sequence
        for img in InlineImage.objects.filter(inline_id=inline.id)
    }
    assert sorted(sequences.values()) == [1, 2, 3]
    # a and c tie on sequence 1: id order puts a first
    assert sequences[a.id] < sequences[c.id]


# ---------------------------------------------------------------------------
# Delete (image / group) + file GC
# ---------------------------------------------------------------------------


def test_delete_image_removes_row(client):
    me = _make_user("me")
    _login(client, "me")
    inline = Inline.objects.create(user=me)
    image = _make_image(inline)
    resp = _post(client, f"/inline/delete_image/{image.id}/")
    assert resp.status_code == 302
    assert not InlineImage.objects.filter(id=image.id).exists()


def test_delete_image_gc_files(client, media):
    me = _make_user("me")
    _login(client, "me")
    inline = Inline.objects.create(user=me)
    image = _make_image(inline, media_root=media)
    assert (media / image.file_path).is_file()
    _post(client, f"/inline/delete_image/{image.id}/")
    assert not (media / image.file_path).exists()
    assert not (media / image.preview_path).exists()


def test_gc_skips_freshly_written_files(monkeypatch, media):
    """GC race guard: the exists()-check and the unlink are not atomic —
    a concurrent add/crop can write a file for an md5 *before* its row
    lands. A GC racing that window must not unlink the file the
    in-flight request is about to reference: files written within the
    grace window are skipped (reclaimed by a later pass), while files
    older than the window go."""
    monkeypatch.setattr(services, "_GC_INLINE_GRACE", 60.0)
    me = _make_user("gcgrace")
    inline = Inline.objects.create(user=me)
    image = _make_image(inline, media_root=media)
    md5, ext, path = image.md5, image.file_ext, media / image.file_path
    image.delete()  # row gone, file still on disk
    services._gc_inline_media(md5, ext)
    assert path.exists(), "file inside the grace window must be kept"
    old = time.time() - 60.0 - 5
    os.utime(path, (old, old))
    services._gc_inline_media(md5, ext)
    assert not path.exists(), "file outside the window must be reclaimed"


def test_delete_keeps_shared_file(client, media):
    a = _make_user("a")
    b = _make_user("b")
    inline_a = Inline.objects.create(user=a)
    inline_b = Inline.objects.create(user=b)
    md5 = uuid.uuid4().hex
    image_a = _make_image(inline_a, md5=md5, media_root=media)
    image_b = _make_image(inline_b, md5=md5)  # shares the file (no rewrite)
    _login(client, "a")
    _post(client, f"/inline/delete_image/{image_a.id}/")
    # b still references the md5 → file survives
    assert (media / image_a.file_path).is_file()
    _login(client, "b")
    _post(client, f"/inline/delete_image/{image_b.id}/")
    assert not (media / image_a.file_path).exists()


def test_delete_group(client, media):
    me = _make_user("me")
    _login(client, "me")
    inline = Inline.objects.create(user=me)
    image = _make_image(inline, media_root=media)
    resp = _post(client, f"/inline/delete/{inline.id}/")
    assert resp.status_code == 302
    assert _notice(resp) == "Image group deleted"
    assert not Inline.objects.filter(id=inline.id).exists()
    assert not (media / image.file_path).exists()


def test_delete_group_keeps_file_shared_with_other_group(client, media):
    """Group delete must not unlink a file another group still
    references (md5 sharing) — the batched GC checks every md5 of the
    deleted group in one query and GCs only the unreferenced ones."""
    a = _make_user("a")
    b = _make_user("b")
    inline_a = Inline.objects.create(user=a)
    inline_b = Inline.objects.create(user=b)
    md5 = uuid.uuid4().hex
    shared = _make_image(inline_a, md5=md5, media_root=media)
    _make_image(inline_b, md5=md5)  # shares the file (no rewrite)
    own = _make_image(inline_a, width=410, media_root=media)

    _login(client, "a")
    _post(client, f"/inline/delete/{inline_a.id}/")
    assert not Inline.objects.filter(id=inline_a.id).exists()
    # still referenced by b's group → the file survives
    assert (media / shared.file_path).is_file()
    # the group's own (now unreferenced) file is GC'd
    assert not (media / own.file_path).exists()


# ---------------------------------------------------------------------------
# Copy
# ---------------------------------------------------------------------------


def test_copy_creates_owned_copy(client):
    owner = _make_user("owner")
    me = _make_user("me")
    inline = Inline.objects.create(user=owner, description="orig")
    image = _make_image(inline, description="pic")
    _login(client, "me")
    resp = _post(client, f"/inline/copy/{inline.id}/")
    assert resp.status_code == 302
    new_id = int(urlparse(resp["Location"]).path.strip("/").split("/")[1])
    new_inline = Inline.objects.get(id=new_id)
    assert new_inline.user_id == me.id
    assert new_inline.description == "orig"
    new_image = InlineImage.objects.get(inline_id=new_id)
    assert new_image.md5 == image.md5
    assert new_image.description == "pic"
    assert new_image.sequence == image.sequence


def test_copy_requires_login(client):
    inline = Inline.objects.create(user=_make_user("owner"))
    resp = client.post(f"/inline/copy/{inline.id}/")
    assert resp["Location"].startswith("/login/?url=")


# ---------------------------------------------------------------------------
# Crop
# ---------------------------------------------------------------------------


def test_crop_page_shows_first_image(client, media):
    me = _make_user("me")
    _login(client, "me")
    inline = Inline.objects.create(user=me)
    image = _make_image(inline, width=800, height=600, media_root=media)
    body = client.get(f"/inline/{inline.id}/crop/").content.decode()
    assert f'src="{image.file_url}"' in body
    assert 'name="left"' in body and 'name="bottom"' in body
    assert 'action="/inline/%d/crop/"' % inline.id in body


def test_crop_applies_to_all_images(client, media,
                                    django_capture_on_commit_callbacks):
    me = _make_user("me")
    _login(client, "me")
    inline = Inline.objects.create(user=me)
    a = _make_image(inline, width=400, height=300, description="a",
                    media_root=media)
    b = _make_image(inline, width=400, height=300, description="b",
                    media_root=media)
    old_paths = {a.file_path, b.file_path}
    old_md5s = {a.md5, b.md5}
    # the pre-crop files are GC'd only AFTER the crop commits (a mid-
    # crop failure rolls the rows back to the old md5s — deleting the
    # files pre-commit would orphan them); run the on_commit hooks.
    with django_capture_on_commit_callbacks(execute=True):
        resp = client.post(f"/inline/{inline.id}/crop/", {
            "left": "0.25", "right": "0.75", "top": "0.25",
            "bottom": "0.75",
        })
    assert resp.status_code == 302
    a.refresh_from_db()
    b.refresh_from_db()
    assert (a.width, a.height) == (200, 150)
    assert (b.width, b.height) == (200, 150)
    # each image got a fresh md5 (the cropped re-encode)
    assert a.md5 not in old_md5s and b.md5 not in old_md5s
    assert a.description == "a" and b.description == "b"
    for old_path in old_paths:
        assert not (media / old_path).exists()  # pre-crop files GC'd
    assert (media / a.file_path).is_file()


def test_crop_failure_orphans_no_crop_files(client, media):
    """A mid-group crop failure (second source file missing) rolls the
    rows back to their old md5s — the re-encode of the FIRST image,
    written before the failure, must be cleaned up instead of left
    orphaned on disk, and the still-referenced originals must survive."""
    me = _make_user("me")
    _login(client, "me")
    inline = Inline.objects.create(user=me)
    a = _make_image(inline, width=400, height=300, description="a",
                    media_root=media)
    b = _make_image(inline, width=420, height=300, description="b",
                    media_root=media)
    old_a = a.md5
    old_b = b.md5
    (media / b.file_path).unlink()  # b's crop step will fail

    resp = client.post(f"/inline/{inline.id}/crop/", {
        "left": "0.25", "right": "0.75", "top": "0.25",
        "bottom": "0.75",
    })
    assert resp.status_code == 200
    a.refresh_from_db()
    b.refresh_from_db()
    # all-or-nothing: the rows keep their pre-crop md5s
    assert a.md5 == old_a and b.md5 == old_b
    # a's re-encode (image + sample + preview) was orphaned by the
    # rollback — only a's original file remains on disk
    leftovers = sorted(
        p.relative_to(media).as_posix()
        for p in (media / "inline").rglob("*") if p.is_file()
    )
    assert leftovers == [a.file_path]


def test_crop_validation_error(client, media):
    me = _make_user("me")
    _login(client, "me")
    inline = Inline.objects.create(user=me)
    image = _make_image(inline, width=400, height=300, media_root=media)
    old_md5 = image.md5
    # left >= right
    resp = client.post(f"/inline/{inline.id}/crop/", {
        "left": "0.5", "right": "0.2", "top": "0", "bottom": "0.5",
    })
    assert resp.status_code == 200
    image.refresh_from_db()
    assert image.md5 == old_md5
    # out of range
    resp = client.post(f"/inline/{inline.id}/crop/", {
        "left": "0", "right": "0.2", "top": "0", "bottom": "1.5",
    })
    assert resp.status_code == 200
    image.refresh_from_db()
    assert image.md5 == old_md5


def test_crop_requires_permission(client, media):
    owner = _make_user("owner")
    other = _make_user("other")
    inline = Inline.objects.create(user=owner)
    _make_image(inline, media_root=media)
    _login(client, "other")
    assert client.get(f"/inline/{inline.id}/crop/").status_code == 403
    assert client.post(f"/inline/{inline.id}/crop/").status_code == 403


# ---------------------------------------------------------------------------
# DText "image #N" rendering
# ---------------------------------------------------------------------------


def _inline_with_image() -> Inline:
    owner = _make_user(f"owner{uuid.uuid4().hex[:6]}")
    inline = Inline.objects.create(user=owner, description="group")
    _make_image(inline, description="one")
    return inline


def test_format_inlines_replaces_mention():
    inline = _inline_with_image()
    out = format_inlines(f'<p>before image #{inline.id} after</p>', 42)
    assert f'id="inline-42-0"' in out
    assert 'class="inline-image"' in out
    assert f"InlineImage.register(\"inline-42-0\"" in out
    assert f"image #{inline.id}" not in out.replace(
        f'InlineImage.register("inline-42-0"', ""
    ).split("<script")[0]


def test_format_inlines_unknown_id_stays_literal():
    out = format_inlines("<p>image #999999</p>", 1)
    assert "image #999999" in out
    assert "<script" not in out


def test_format_inlines_out_of_range_ids_ignored():
    """Stored-DoS guard: ``image #99999999999999999999`` (or ``#0``) in a
    stored comment/wiki body would otherwise reach the id lookup as an
    out-of-range bigint → unhandled DataError (HTTP 500) on every page
    render. The mention stays literal, like any unknown id."""
    out = format_inlines(
        "<p>image #99999999999999999999 and image #0 and image #18446744073709551616</p>",
        1,
    )
    assert "image #99999999999999999999" in out
    assert "image #0" in out
    assert "<script" not in out
    # a real id in the same body still resolves
    inline = _inline_with_image()
    out = format_inlines(f"image #99999999999999999999 image #{inline.id}", 1)
    assert f'id="inline-1-0"' in out


def test_materialize_upload_oversized_capped(monkeypatch):
    """The inline-upload materialiser enforces MAX_IMAGE_SIZE in the app
    (it must not trust the reverse proxy's upload limit) and removes the
    partial temp file when the cap trips."""
    import glob
    import io
    import tempfile

    from booru_core.services import InlineImageError
    from booru_media import download

    class _Big:
        file = io.BytesIO()

        def chunks(self, chunk_size=16 * 1024 * 1024):
            for _ in range(3):
                yield b"\x00" * chunk_size

    monkeypatch.setattr(download, "MAX_IMAGE_SIZE", 16 * 1024 * 1024)
    tmpdir = tempfile.gettempdir()
    before = set(glob.glob(os.path.join(tmpdir, "youjo_inline_*")))
    with pytest.raises(InlineImageError, match="file is too large"):
        services._materialize_upload(_Big())
    assert set(glob.glob(os.path.join(tmpdir, "youjo_inline_*"))) == before


def test_format_inlines_empty_inline_disappears():
    owner = _make_user("emptyowner")
    inline = Inline.objects.create(user=owner)
    out = format_inlines(f"<p>x image #{inline.id} y</p>", 1)
    assert f"image #{inline.id}" not in out
    assert "<script" not in out


def test_format_inlines_multiple_mentions_numbered():
    inline = _inline_with_image()
    out = format_inlines(f"image #{inline.id} and image #{inline.id}", 7)
    assert 'id="inline-7-0"' in out
    assert 'id="inline-7-1"' in out
    assert out.count("InlineImage.register(") == 2


def test_format_inlines_case_insensitive():
    inline = _inline_with_image()
    out = format_inlines(f"IMAGE #{inline.id}!", 3)
    assert 'id="inline-3-0"' in out


def test_format_inlines_batches_inline_lookup_into_one_query():
    """All mentioned ids in a body are fetched in a single batched query
    (plus one prefetch for their images), not one per unique mention."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    a = _inline_with_image()
    b = _inline_with_image()
    html = f"image #{a.id} and image #{b.id} and image #{a.id}"

    with CaptureQueriesContext(connection) as ctx:
        format_inlines(html, 1)

    # Count queries that read the "inline" table itself (not "inline_image").
    inline_selects = [
        q for q in ctx.captured_queries
        if 'FROM "inline" ' in q["sql"]
    ]
    assert len(inline_selects) == 1


def test_format_inlines_payload_cannot_break_out_of_script():
    """A hostile description must not be able to close the <script> block
    (or start an HTML comment / raw tag) inside the register payload.
    <, >, &, / and the line/paragraph separators all escape to \\uXXXX."""
    import json as _json

    evil = (
        "</script><script>alert(1)</script><!--"
        " a & b < c > d \u2028\u2029"
    )
    owner = _make_user(f"esc{uuid.uuid4().hex[:6]}")
    inline = Inline.objects.create(user=owner, description="grp")
    _make_image(inline, description=evil)

    out = format_inlines(f"<p>image #{inline.id}</p>", 9)

    # Locate the JSON argument of InlineImage.register("...", <json>);
    marker = 'InlineImage.register("'
    start = out.index(marker) + len(marker)
    json_start = out.index('", ', start) + 3
    obj, end = _json.JSONDecoder().raw_decode(out[json_start:])
    raw = out[json_start : json_start + end]
    # the payload is terminated immediately by the register call
    assert out[json_start + end : json_start + end + 2] == ");"

    # No raw <, >, & or line/paragraph separator may survive into the
    # payload — so no literal "</script" or "<!--" sequence exists either.
    assert "<" not in raw
    assert ">" not in raw
    assert "&" not in raw
    assert "\u2028" not in raw
    assert "\u2029" not in raw
    assert "</script" not in raw
    assert "<!--" not in raw

    # Only one literal "</script>" in the whole output: the wrapper's own
    # closing tag (the two in the evil description are now \u003c escapes).
    assert out.count("</script>") == 1

    # The escape is reversible: the payload round-trips to the exact
    # original description, so the viewer JS sees no corruption.
    assert obj["images"][0]["description"] == evil


def test_dtext_filter_with_owner_id():
    from django.template import engines

    inline = _inline_with_image()
    tpl = engines["django"].from_string(
        "{% load booru_extras %}{{ body|dtext:5 }}"
    )
    out = tpl.render({"body": f"hello image #{inline.id}"})
    assert 'id="inline-5-0"' in out
    # without the arg, mentions stay literal (pool/notes parity)
    tpl_plain = engines["django"].from_string(
        "{% load booru_extras %}{{ body|dtext }}"
    )
    out_plain = tpl_plain.render({"body": f"hello image #{inline.id}"})
    assert f"image #{inline.id}" in out_plain


def test_forum_post_renders_inline():
    author = _make_user("poster")
    inline = _inline_with_image()
    topic = ForumPost.objects.create(
        title="t", body=f"see image #{inline.id}", creator=author,
        last_updated_by=author,
    )
    client = Client()
    body = client.get(f"/forum/{topic.id}/").content.decode()
    assert f'id="inline-{topic.id}-0"' in body


def test_comment_renders_inline():
    author = _make_user("commenter")
    post = Post.objects.create(
        md5=uuid.uuid4().hex, file_ext="jpg", file_size=1, width=10, height=10,
        status=Post.STATUS_ACTIVE, cached_tags="x", tag_array=["x"],
    )
    comment = Comment.objects.create(post=post, author=author, body="c")
    inline = _inline_with_image()
    Comment.objects.filter(pk=comment.pk).update(
        body=f"see image #{inline.id}"
    )
    client = Client()
    body = client.get(f"/post/{post.id}/").content.decode()
    assert f'id="inline-{comment.id}-0"' in body


def test_wiki_page_renders_inline():
    author = _make_user("wikiedit")
    inline = _inline_with_image()
    page = WikiPage.objects.create(
        title=f"Page{uuid.uuid4().hex[:6]}", body=f"image #{inline.id}",
        user=author,
    )
    client = Client()
    body = client.get(f"/wiki/show/?title={page.title}").content.decode()
    # Moebooru wiki parity: owner id is fixed at 1
    assert 'id="inline-1-0"' in body


# ---------------------------------------------------------------------------
# Per-user inline caps (group size, image count, bytes) + seq lock
# ---------------------------------------------------------------------------

def _new_inline_id(client: Client, name: str = "me") -> int:
    _make_user(name)
    _login(client, name)
    loc = _post(client, "/inline/create/")["Location"]
    return int(urlparse(loc).path.strip("/").split("/")[1])


def test_add_image_stores_file_size(client, media):
    me = _make_user("me")
    _login(client, "me")
    inline_id = int(urlparse(_post(client, "/inline/create/")["Location"]).path
                    .strip("/").split("/")[1])
    _post(client, f"/inline/{inline_id}/add_image/",
          {"image[file]": _jpg_upload(400, 300)})
    image = InlineImage.objects.get(inline_id=inline_id)
    on_disk = (media / image.file_path).stat().st_size
    assert image.file_size == on_disk
    assert image.file_size > 0


def test_add_image_group_capped(client, media, monkeypatch):
    monkeypatch.setenv("INLINE_MAX_GROUP_IMAGES", "2")
    inline_id = _new_inline_id(client)
    for w in (400, 420):
        resp = _post(client, f"/inline/{inline_id}/add_image/",
                     {"image[file]": _jpg_upload(w, 300)})
        assert resp.status_code == 302
    # third add trips the per-group cap
    resp = client.post(
        f"/inline/{inline_id}/add_image/",
        {"image[file]": _jpg_upload(440, 300)},
    )
    assert resp.status_code == 200
    assert "group is full" in resp.content.decode()
    assert InlineImage.objects.filter(inline_id=inline_id).count() == 2


def test_add_image_user_image_quota(client, media, monkeypatch):
    monkeypatch.setenv("INLINE_MAX_USER_IMAGES", "1")
    inline_id = _new_inline_id(client)
    resp = _post(client, f"/inline/{inline_id}/add_image/",
                 {"image[file]": _jpg_upload(400, 300)})
    assert resp.status_code == 302
    assert InlineImage.objects.count() == 1
    # second image (any group of the same user) trips the per-user cap
    resp = client.post(
        f"/inline/{inline_id}/add_image/",
        {"image[file]": _jpg_upload(401, 300)},
    )
    assert resp.status_code == 200
    assert "image limit reached" in resp.content.decode()
    assert InlineImage.objects.count() == 1


def test_add_image_user_byte_quota_no_orphan(client, media, monkeypatch):
    monkeypatch.setenv("INLINE_MAX_USER_BYTES", "100")  # any real jpg exceeds
    me = _make_user("me")
    _login(client, "me")
    inline = Inline.objects.create(user=me)
    resp = client.post(
        f"/inline/{inline.id}/add_image/",
        {"image[file]": _jpg_upload(400, 300)},
    )
    assert resp.status_code == 200
    assert "storage limit reached" in resp.content.decode()
    # no row, and the processed files must not be left orphaned
    # (cleanup unlinks the files; the empty md5 dirs may remain)
    assert InlineImage.objects.count() == 0
    leftovers = [p for p in (media / "inline").rglob("*") if p.is_file()]
    assert leftovers == []


def test_copy_inline_respects_user_quota(client, media, monkeypatch):
    monkeypatch.setenv("INLINE_MAX_USER_IMAGES", "1")
    owner = _make_user("owner")
    src = Inline.objects.create(user=owner)
    _make_image(src)  # two images (file_size 0, count-based quota)
    _make_image(src)
    assert InlineImage.objects.filter(inline=src).count() == 2

    me = _make_user("me")
    _login(client, "me")
    resp = _post(client, f"/inline/copy/{src.id}/")
    assert resp.status_code == 200
    assert "image limit reached" in resp.content.decode()
    assert not Inline.objects.filter(user=me).exists()
    assert InlineImage.objects.count() == 2


def test_copy_inline_rejects_oversized_source_group(client, media, monkeypatch):
    monkeypatch.setenv("INLINE_MAX_GROUP_IMAGES", "1")
    owner = _make_user("owner")
    src = Inline.objects.create(user=owner)
    _make_image(src)
    _make_image(src)

    me = _make_user("me")
    _login(client, "me")
    resp = _post(client, f"/inline/copy/{src.id}/")
    assert resp.status_code == 200
    # (the message apostrophe is HTML-escaped in the rendered page)
    assert "copy a group with 2 images" in resp.content.decode()
    assert not Inline.objects.filter(user=me).exists()


@pytest.mark.django_db(transaction=True)
def test_add_image_sequence_read_under_inline_row_lock(media):
    """The sequence max must be read while holding a FOR UPDATE lock on
    the inline row — Moebooru's unlocked max+1 let two concurrent adds
    mint the same sequence (breaking (sequence, id) ordering and
    renumber's dense 1..N invariant).

    Proven deterministically: a second connection holds the inline row
    lock; with a short lock_timeout the add must block on that exact
    lock and fail with a lock timeout (transaction=True so the row is
    committed and visible to the second connection)."""
    import psycopg
    from django.db import connection, OperationalError, DatabaseError

    me = _make_user("me")
    inline = Inline.objects.create(user=me)
    _make_image(inline, media_root=media)  # seed row, plain insert

    sd = connection.settings_dict
    kwargs = {"dbname": sd["NAME"]}
    if sd.get("HOST"):
        kwargs["host"] = sd["HOST"]
        kwargs["port"] = str(sd.get("PORT") or 5432)
    if sd.get("USER"):
        kwargs["user"] = sd["USER"]
    if sd.get("PASSWORD"):
        kwargs["password"] = sd["PASSWORD"]
    lock_conn = psycopg.connect(**kwargs)
    lock_conn.autocommit = False
    with lock_conn.cursor() as lcur:
        lcur.execute(
            "SELECT id FROM inline WHERE id = %s FOR UPDATE", [inline.id])
        lcur.fetchall()  # lock held until rollback below

    with connection.cursor() as cur:
        cur.execute("SET lock_timeout = '750ms'")
    try:
        with pytest.raises(DatabaseError) as excinfo:
            services.add_inline_image(inline, me, file=_jpg_upload())
        msg = str(excinfo.value).lower()
        assert "lock" in msg and "timeout" in msg, msg
    finally:
        lock_conn.rollback()  # release the row lock
        lock_conn.close()
        try:
            connection.rollback()  # the failed add aborted the tx
        except Exception:
            pass
        with connection.cursor() as cur:
            cur.execute("RESET lock_timeout")


def test_crop_updates_file_size(client, media, monkeypatch):
    inline_id = _new_inline_id(client)
    for w in (400, 420):
        _post(client, f"/inline/{inline_id}/add_image/",
              {"image[file]": _jpg_upload(w, 300)})
    before = list(InlineImage.objects.filter(inline_id=inline_id)
                  .values_list("file_size"))
    assert all(s > 0 for (s,) in before)
    resp = _post(client, f"/inline/{inline_id}/crop/",
                 {"top": "0.1", "bottom": "0.9", "left": "0.1", "right": "0.9"})
    assert resp.status_code == 302
    after = list(InlineImage.objects.filter(inline_id=inline_id)
                 .values_list("file_size"))
    assert all(s > 0 for (s,) in after)
    # md5s changed (re-encode) but each row still tracks a live file
    for image in InlineImage.objects.filter(inline_id=inline_id):
        assert (media / image.file_path).is_file()
