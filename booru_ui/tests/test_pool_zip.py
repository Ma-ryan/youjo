"""Pool ZIP download tests (Moebooru pool#zip, streaming implementation).

Covers: filename padding/dedup rules, the streaming archive writer
(verified with the stdlib zipfile reader), the /pool/<id>/zip/ endpoint
(member gate, 404s, missing-file skip, deleted-post skip, order), and the
pool page's Download link with human size.
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core import pool_zip as pz
from booru_core.models import LEVEL_MEMBER, Pool, PoolPost, Post, UserProfile
from booru_core.services import add_pool_post

User = get_user_model()


@pytest.fixture
def client():
    return Client()


def _make_user(username: str, level: int | None = None,
               client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    if level is not None:
        profile = UserProfile.objects.get(user=user)
        profile.level = level
        profile.save()
        user.profile = profile
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


def _make_pool(name: str, creator, **kw):
    defaults = dict(description="d", is_public=True, is_active=True)
    defaults.update(kw)
    return Pool.objects.create(name=name, creator=creator, **defaults)


def _post_with_file(post_factory, md5: str, ext: str = "png",
                    data: bytes = b"\x89PNG-fake-bytes") -> Post:
    """A post whose media file exists under MEDIA_ROOT."""
    p = post_factory(md5=md5, file_ext=ext, file_size=len(data))
    full = Path(settings.MEDIA_ROOT) / p.file_path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_bytes(data)
    return p


def _zip_bytes(response) -> bytes:
    return b"".join(response.streaming_content)


# ---------------------------------------------------------------------------
# Filename rules (Moebooru Pool::ZipMethods#get_zip_data)
# ---------------------------------------------------------------------------


def test_max_sequence_digits():
    # Moebooru example: 1, 5, 10a, 12 -> at least 3 digits
    assert pz.max_sequence_digits(["1", "5", "10a", "12"]) == 3
    assert pz.max_sequence_digits(["88-89"]) == 3
    assert pz.max_sequence_digits(["1234-5678"]) == 4
    assert pz.max_sequence_digits(["abc"]) == 3
    assert pz.max_sequence_digits([]) == 3
    assert pz.max_sequence_digits(["99999"]) == 5


def test_entry_filename_padding_and_suffix():
    assert pz.entry_filename("1", 3) == "001"
    assert pz.entry_filename("5", 3) == "005"
    assert pz.entry_filename("10a", 3) == "010a"
    assert pz.entry_filename("88-89", 3) == "088-089"
    assert pz.entry_filename("1234", 3) == "1234"
    assert pz.entry_filename("abc", 3) == "abc"
    assert pz.entry_filename("12a", 4) == "0012a"
    # duplicates
    assert pz.entry_filename("1", 3, 2) == "001 (2)"
    assert pz.entry_filename("1", 3, 3) == "001 (3)"


# ---------------------------------------------------------------------------
# Archive writer
# ---------------------------------------------------------------------------


def test_safe_entry_name_strips_traversal():
    # zip-slip defence: sequences are free text and must not escape the
    # archive root
    assert pz.safe_entry_name("../../evil") == "evil"
    assert pz.safe_entry_name("..\\..\\evil") == "evil"
    assert pz.safe_entry_name("/etc/passwd") == "passwd"
    assert pz.safe_entry_name("....//....//x") == "x"
    assert pz.safe_entry_name("..") == "_"
    assert pz.safe_entry_name("...") == "_"
    # control characters / unsafe bytes
    assert pz.safe_entry_name("a\tb\nc") == "a_b_c"
    # legitimate names pass through unchanged
    assert pz.safe_entry_name("001.png") == "001.png"
    assert pz.safe_entry_name("088-089.jpg") == "088-089.jpg"
    assert pz.safe_entry_name("010a (2).webm") == "010a (2).webm"


def test_pool_zip_entries_sanitize_traversal_sequence(client, db, settings, tmp_path,
                                                      post_factory):
    settings.MEDIA_ROOT = str(tmp_path)
    creator = _make_user("zipEvil")
    pool = _make_pool("evilpool", creator)
    p1 = _post_with_file(post_factory, "e" * 32, "jpg")
    p2 = _post_with_file(post_factory, "f" * 32, "jpg")
    # a user-set sequence containing path traversal
    add_pool_post(pool, p1.id, sequence="../../etc/passwd", user=creator)
    add_pool_post(pool, p2.id, sequence="007", user=creator)
    members = list(
        PoolPost.objects.filter(pool_id=pool.id, active=True)
        .select_related("post")
        .order_by("sequence", "post_id")
    )
    entries = pz.pool_zip_entries([(pp, pp.post) for pp in members], settings.MEDIA_ROOT)
    names = [name for name, _ in entries]
    assert "../../" not in "".join(names)
    assert all("/" not in n and not n.startswith(".") for n in names)
    assert "passwd.jpg" in names
    assert "007.jpg" in names
    # the archive itself must not contain the traversal entry
    zf = zipfile.ZipFile(io.BytesIO(b"".join(pz.zip_stream(entries))))
    assert all("../" not in n and not n.startswith("/") for n in zf.namelist())


def test_pool_zip_entries_dedupes_after_sanitisation(client, db, settings, tmp_path,
                                                     post_factory):
    """Two distinct raw sequences that sanitise to the SAME zip-safe name
    (``a/b`` and ``b`` both -> ``b``) must get the `` (2)`` suffix rather
    than silently collide. Deduping on the raw (pre-sanitised) name would
    miss this."""
    settings.MEDIA_ROOT = str(tmp_path)
    creator = _make_user("zipDedup")
    pool = _make_pool("dedup", creator)
    p1 = _post_with_file(post_factory, "a" * 32, "jpg")
    p2 = _post_with_file(post_factory, "b" * 32, "jpg")
    add_pool_post(pool, p1.id, sequence="a/b", user=creator)
    add_pool_post(pool, p2.id, sequence="b", user=creator)
    members = list(
        PoolPost.objects.filter(pool_id=pool.id, active=True)
        .select_related("post")
        .order_by("sequence", "post_id")
    )
    names = [
        n
        for n, _ in pz.pool_zip_entries(
            [(pp, pp.post) for pp in members], settings.MEDIA_ROOT
        )
    ]
    assert sorted(names) == ["b (2).jpg", "b.jpg"]


def test_pool_zip_entries_literal_paren_suffix_no_duplicate(client, db,
                                                            settings, tmp_path,
                                                            post_factory):
    """A raw sequence that already looks like a dedupe suffix (``1 (2)``)
    must not collide with the suffixes the dedupe generates: ``1``,
    ``1``, ``1 (2)`` → ``001.jpg``, ``001 (2).jpg``, ``001 (3).jpg``.
    The old occurrence-COUNTING scheme emitted ``001 (2).jpg`` twice
    (the literal ``1 (2)`` counted as a raw occurrence of the name)."""
    settings.MEDIA_ROOT = str(tmp_path)
    creator = _make_user("zipLit")
    pool = _make_pool("lit", creator)
    p1 = _post_with_file(post_factory, "c" * 32, "jpg")
    p2 = _post_with_file(post_factory, "d" * 32, "jpg")
    p3 = _post_with_file(post_factory, "e" * 32, "jpg")
    add_pool_post(pool, p1.id, sequence="1", user=creator)
    add_pool_post(pool, p2.id, sequence="1", user=creator)
    add_pool_post(pool, p3.id, sequence="1 (2)", user=creator)
    members = list(
        PoolPost.objects.filter(pool_id=pool.id, active=True)
        .select_related("post")
        .order_by("sequence", "post_id")
    )
    names = [
        n
        for n, _ in pz.pool_zip_entries(
            [(pp, pp.post) for pp in members], settings.MEDIA_ROOT
        )
    ]
    # the literal ``1 (2)`` collides with the auto suffix of the
    # duplicated ``1`` and bumps once more — never a duplicate entry
    assert len(names) == len(set(names))
    assert sorted(names) == ["001 (2) (2).jpg", "001 (2).jpg", "001.jpg"]


# ---------------------------------------------------------------------------
# Archive writer
# ---------------------------------------------------------------------------


def test_zip_stream_roundtrip():
    data_a, data_b = b"hello zip", b"\x00\x01binary\xff"
    buf = b"".join(pz.zip_stream([("001/a.png", data_a), ("b.png", data_b)]))
    zf = zipfile.ZipFile(io.BytesIO(buf))
    assert zf.namelist() == ["001/a.png", "b.png"]
    assert zf.read("001/a.png") == data_a
    assert zf.read("b.png") == data_b
    assert zf.testzip() is None


def test_zip_stream_empty():
    buf = b"".join(pz.zip_stream([]))
    zf = zipfile.ZipFile(io.BytesIO(buf))
    assert zf.namelist() == []


def test_zip_stream_zip64_eocd_when_cd_offset_crosses_limit(monkeypatch):
    """Regression: the central-directory start offset is computed *after*
    the entry loop, so it can cross the 32-bit limit inside the last
    entry's data even when no single entry (size or start offset) did.
    That must force a ZIP64 EOCD; otherwise the classic EOCD packs a
    4-GiB+ value into a 32-bit field (struct.error / corrupt archive).

    A literal 4 GiB payload isn't unit-testable, so shrink _MAX32 to 100
    and use two 60-byte entries: neither size nor entry-start offset
    crosses 100 (so the in-loop checks stay silent) but the final
    cd_offset does — isolating exactly the new post-loop guard.
    """
    monkeypatch.setattr(pz, "_MAX32", 100)
    out = b"".join(
        pz.zip_stream([("a.bin", b"a" * 60), ("b.bin", b"b" * 60)])
    )
    # ZIP64 end-of-central-directory signature 0x06064B50 (little-endian)
    assert b"\x50\x4b\x06\x06" in out


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


def test_pool_zip_download(client, db, settings, tmp_path, post_factory):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("my_pool", user)
    p1 = _post_with_file(post_factory, "a" * 32, data=b"img-one")
    p2 = _post_with_file(post_factory, "b" * 32, data=b"img-two-bytes")
    add_pool_post(pool, p1.id, user=user)
    add_pool_post(pool, p2.id, user=user)

    r = client.get(f"/pool/{pool.id}/zip/")
    assert r.status_code == 200
    assert r["Content-Type"] == "application/zip"
    assert r["X-Archive-Files"] == "zip"
    assert "my%20pool.zip" in r["Content-Disposition"]

    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes(r)))
    # natural pool order, padded names, real contents
    assert zf.namelist() == ["001.png", "002.png"]
    assert zf.read("001.png") == b"img-one"
    assert zf.read("002.png") == b"img-two-bytes"
    assert zf.testzip() is None


def test_pool_zip_anonymous_redirects(client, db, settings, tmp_path, post_factory):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    user = _make_user("alice", LEVEL_MEMBER)
    pool = _make_pool("my_pool", user)
    p1 = _post_with_file(post_factory, "a" * 32)
    add_pool_post(pool, p1.id, user=user)

    r = client.get(f"/pool/{pool.id}/zip/")
    assert r.status_code in (301, 302)
    assert "/login" in r["Location"]


def test_pool_zip_empty_pool_404(client, db):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("empty", user)
    r = client.get(f"/pool/{pool.id}/zip/")
    assert r.status_code == 404


def test_pool_zip_skips_missing_files(client, db, settings, tmp_path, post_factory):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("partial", user)
    p1 = _post_with_file(post_factory, "a" * 32, data=b"present")
    p2 = post_factory(md5="b" * 32, file_size=10)  # no file on disk
    add_pool_post(pool, p1.id, user=user)
    add_pool_post(pool, p2.id, user=user)

    r = client.get(f"/pool/{pool.id}/zip/")
    assert r.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes(r)))
    assert zf.namelist() == ["001.png"]
    assert zf.read("001.png") == b"present"


def test_pool_zip_skips_deleted_posts(client, db, settings, tmp_path, post_factory):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("deleted", user)
    p1 = _post_with_file(post_factory, "a" * 32, data=b"kept")
    p2 = _post_with_file(post_factory, "b" * 32, data=b"gone")
    add_pool_post(pool, p1.id, user=user)
    add_pool_post(pool, p2.id, user=user)
    p2.status = Post.STATUS_DELETED
    p2.save(update_fields=["status"])

    r = client.get(f"/pool/{pool.id}/zip/")
    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes(r)))
    assert zf.namelist() == ["001.png"]


def test_pool_zip_natural_order(client, db, settings, tmp_path, post_factory):
    """Sequence '2' sorts before '10' (natural sort), not '10' < '2'."""
    settings.MEDIA_ROOT = str(tmp_path / "media")
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("order", user)
    p1 = _post_with_file(post_factory, "a" * 32, data=b"two")
    p2 = _post_with_file(post_factory, "b" * 32, data=b"ten")
    add_pool_post(pool, p1.id, sequence="2", user=user)
    add_pool_post(pool, p2.id, sequence="10", user=user)

    r = client.get(f"/pool/{pool.id}/zip/")
    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes(r)))
    assert zf.namelist() == ["002.png", "010.png"]
    assert zf.read("002.png") == b"two"


def test_pool_zip_duplicate_sequences(client, db, settings, tmp_path, post_factory):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("dups", user)
    p1 = _post_with_file(post_factory, "a" * 32, data=b"first")
    p2 = _post_with_file(post_factory, "b" * 32, data=b"second")
    add_pool_post(pool, p1.id, sequence="1", user=user)
    add_pool_post(pool, p2.id, sequence="1", user=user)

    r = client.get(f"/pool/{pool.id}/zip/")
    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes(r)))
    assert zf.namelist() == ["001.png", "001 (2).png"]


# ---------------------------------------------------------------------------
# Pool page Download link
# ---------------------------------------------------------------------------


def test_pool_show_download_link(client, db, settings, tmp_path, post_factory):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("linked", user)
    p1 = _post_with_file(post_factory, "a" * 32, data=b"x" * 2048)
    add_pool_post(pool, p1.id, user=user)

    html = client.get(f"/pool/{pool.id}/").content.decode()
    assert f'/pool/{pool.id}/zip/' in html
    assert ">Download (2.0 KB)</a>" in html

    # anonymous: no link
    anon = Client()
    html = anon.get(f"/pool/{pool.id}/").content.decode()
    assert f'/pool/{pool.id}/zip/' not in html


def test_pool_show_no_download_link_when_empty(client, db):
    user = _make_user("alice", LEVEL_MEMBER, client)
    pool = _make_pool("empty", user)
    html = client.get(f"/pool/{pool.id}/").content.decode()
    assert f'/pool/{pool.id}/zip/' not in html
