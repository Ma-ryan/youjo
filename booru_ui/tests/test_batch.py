"""
Tests for batch uploads (Moebooru ``BatchController`` + ``BatchUpload`` +
``JobTask#execute_upload_batch_posts`` port): the /batch/ queue page
(permissions, user scoping, pagination, status rendering), /batch/create/
(page fetch + image-link extraction), /batch/enqueue/ (tag-string
construction, per-user dedup), /batch/update/ (pause / resume / retry /
clear / cancel), the job executor (download → held post, MD5 duplicates,
perceptual dupes, error recording, permanent-job semantics), and the
contributor-only nav link.
"""
from __future__ import annotations

import re

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from booru_core import jobs
from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_CONTRIBUTOR,
    LEVEL_JANITOR,
    LEVEL_MEMBER,
    LEVEL_MOD,
    BatchUpload,
    JobTask,
    Post,
    UserProfile,
)
from booru_ui import views

import pyvips as vips

from conftest import make_jpeg_bytes

User = get_user_model()


@pytest.fixture
def client(db):
    return Client()


@pytest.fixture
def media_root(tmp_path, settings):
    root = tmp_path / "media"
    root.mkdir()
    settings.MEDIA_ROOT = str(root)
    return root


def _make_user(username: str, level: int = LEVEL_CONTRIBUTOR) -> User:
    user = User.objects.create_user(username=username, password="pw12345!")
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _batch(user, url: str, tags: str = "rating:q test hold",
           status: str = BatchUpload.STATUS_PENDING,
           active: bool = False, data: dict | None = None) -> BatchUpload:
    return BatchUpload.objects.create(
        user=user, url=url, tags=tags, status=status,
        active=active, data=data or {},
    )


def _queue_task(**kw) -> JobTask:
    # the upload_batch_posts job is a seeded singleton (unique constraint)
    # — reuse the row and apply the requested field overrides
    task, _ = JobTask.objects.get_or_create(
        task_type="upload_batch_posts", defaults={"repeat_count": -1}
    )
    for key, value in kw.items():
        setattr(task, key, value)
    task.save()
    return task


def _run(task: JobTask) -> JobTask:
    jobs.execute_task(task)
    task.refresh_from_db()
    return task


def _fetch_to_file(body_of):
    """Stand-in for ``booru_media.httpfetch.fetch_url_to_file``: the
    executor streams the download to a temp file (the old code buffered
    the body in RAM), so the seam the tests patch writes bytes to the
    destination path. ``body_of`` is fixed bytes or a callable
    ``url -> bytes``."""
    if isinstance(body_of, bytes):
        fixed = body_of

        def body_of(url):  # noqa: F811 — uniform the two shapes
            return fixed

    def _fetch(url, path, *args, **kwargs):
        with open(path, "wb") as fh:
            fh.write(body_of(url))

    return _fetch


def _square_jpeg(x0, size=120, y0=20, w=60, h=60, quality=90) -> bytes:
    """White square on black (test_similar convention)."""
    img = vips.Image.black(size, size).draw_rect(255, x0, y0, w, h)
    return img.write_to_buffer(".jpg", Q=quality)


# ---------------------------------------------------------------------------
# ExtractUrls.extract_image_urls port
# ---------------------------------------------------------------------------


class TestExtractImageUrls:
    def test_absolute_and_relative(self):
        body = (
            "<html><body>"
            "<a href=\"http://example.com/img/1.jpg\">x</a>"
            "<a href=\"img/2.png\">y</a>"
            "<a href=\"/img/3.jpeg\">z</a>"
            "</body></html>"
        )
        urls = views._extract_image_urls("http://example.com/gallery/", body)
        assert urls == [
            "http://example.com/img/1.jpg",
            # Moebooru joins against url + "/" — relative hrefs land below
            # the page URL.
            "http://example.com/gallery/img/2.png",
            "http://example.com/img/3.jpeg",
        ]

    def test_case_insensitive_extensions(self):
        body = (
            "<a href=\"a.PNG\">1</a><a href=\"b.Jpg\">2</a>"
            "<a href=\"c.JPEG\">3</a>"
        )
        assert views._extract_image_urls(
            "http://x.com/", body
        ) == ["http://x.com/a.PNG", "http://x.com/b.Jpg", "http://x.com/c.JPEG"]

    def test_non_image_links_excluded(self):
        # Moebooru only matches .png / .jpg / .jpeg — nothing else
        body = (
            "<a href=\"page.html\">1</a>"
            "<a href=\"img.webp\">2</a>"
            "<a href=\"video.mp4\">3</a>"
            "<a href=\"1.gif\">4</a>"
            "<a href=\"/next\">5</a>"
        )
        assert views._extract_image_urls("http://x.com/", body) == []

    def test_query_string_disqualifies(self):
        # Moebooru matches /\.(png|jpe?g)\z/ on the raw href — a query
        # string (or fragment) fails the end-of-string anchor.
        body = (
            "<a href=\"a.png?x=1\">1</a>"
            "<a href=\"b.jpeg#frag\">2</a>"
            "<a href=\"c.jpg\">3</a>"
        )
        assert views._extract_image_urls(
            "http://x.com/", body
        ) == ["http://x.com/c.jpg"]


# ---------------------------------------------------------------------------
# Permissions (Moebooru before_action :contributor_only)
# ---------------------------------------------------------------------------


class TestPermissions:
    def test_anonymous_redirected_to_login(self, client, db):
        resp = client.get("/batch/")
        assert resp.status_code == 302
        assert resp.url.startswith("/login/")

    def test_member_denied(self, client, db):
        _make_user("member", LEVEL_MEMBER)
        assert client.login(username="member", password="pw12345!")
        for path in ("/batch/", "/batch/create/",
                     "/batch/enqueue/", "/batch/update/"):
            assert client.get(path).status_code == 403, path

    def test_contributor_allowed(self, client, db):
        _make_user("contrib", LEVEL_CONTRIBUTOR)
        assert client.login(username="contrib", password="pw12345!")
        assert client.get("/batch/").status_code == 200
        assert client.get("/batch/create/").status_code == 200


# ---------------------------------------------------------------------------
# batch#index
# ---------------------------------------------------------------------------


class TestIndex:
    def test_renders_rows(self, client, db):
        user = _make_user("contrib")
        _batch(user, "http://x.com/a/b.jpg", "rating:s foo bar")
        assert client.login(username="contrib", password="pw12345!")
        body = client.get("/batch/").content.decode()
        assert "Batch Uploads" in body
        assert "/user/contrib/" in body
        assert "b.jpg" in body  # File.basename(url)
        assert "rating:s foo bar" in body
        assert "Pending" in body

    def test_status_rendering(self, client, db):
        user = _make_user("contrib")
        _batch(user, "http://x.com/1.jpg", active=False)
        _batch(user, "http://x.com/2.jpg", active=True)
        _batch(user, "http://x.com/3.jpg", status=BatchUpload.STATUS_PAUSED)
        _batch(user, "http://x.com/4.jpg", status=BatchUpload.STATUS_FINISHED,
               data={"success": True, "post_id": 42})
        _batch(user, "http://x.com/5.jpg", status=BatchUpload.STATUS_ERROR,
               data={"success": False, "error": "Download failed: boom"})
        _batch(user, "http://x.com/6.jpg", status=BatchUpload.STATUS_ERROR,
               data={"success": False, "error": "Post already exists",
                     "post_id": 7})
        assert client.login(username="contrib", password="pw12345!")
        body = client.get("/batch/").content.decode()
        flat = re.sub(r"\s+", " ", body)
        assert "> Pending <" in flat
        assert "> Uploading <" in flat
        assert "> Paused <" in flat
        assert 'href="/post/42/">#42</a> complete' in body
        assert "Download failed: boom" in body
        assert 'href="/post/7/">#7</a> already exists' in body

    def test_paginates_25_per_page(self, client, db):
        user = _make_user("contrib")
        for i in range(30):
            _batch(user, f"http://x.com/{i}.jpg")
        assert client.login(username="contrib", password="pw12345!")
        body = client.get("/batch/").content.decode()
        assert body.count("<tr class=") == 25
        assert 'href="/batch/?page=2"' in body
        body2 = client.get("/batch/?page=2").content.decode()
        assert body2.count("<tr class=") == 5
        assert 'href="/batch/?page=1"' in body2

    def test_user_scoping(self, client, db):
        a = _make_user("usera")
        b = _make_user("userb")
        _batch(a, "http://x.com/a.jpg")
        _batch(b, "http://x.com/b.jpg")
        assert client.login(username="usera", password="pw12345!")
        # a non-mod always sees only their own queue, whatever they ask for
        body = client.get("/batch/").content.decode()
        assert "a.jpg" in body and "b.jpg" not in body
        body = client.get("/batch/?user_id=all").content.decode()
        assert "a.jpg" in body and "b.jpg" not in body

        # userb's own view (userb is not a mod either)
        assert client.login(username="userb", password="pw12345!")
        body = client.get("/batch/").content.decode()
        assert "b.jpg" in body and "a.jpg" not in body

    def test_mod_can_filter(self, client, db):
        a = _make_user("usera")
        b = _make_user("userb")
        _make_user("mod", LEVEL_MOD)
        _batch(a, "http://x.com/a.jpg")
        _batch(b, "http://x.com/b.jpg")
        assert client.login(username="mod", password="pw12345!")
        body = client.get("/batch/?user_id=all").content.decode()
        assert "a.jpg" in body and "b.jpg" in body
        body = client.get(
            f"/batch/?user_id={a.id}"
        ).content.decode()
        assert "a.jpg" in body and "b.jpg" not in body

    def test_notice_rendered(self, client, db):
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        body = client.get("/batch/?notice=Queued%202%20files").content.decode()
        assert "Queued 2 files" in body


# ---------------------------------------------------------------------------
# batch#create
# ---------------------------------------------------------------------------


class TestCreate:
    def test_form_without_url(self, client, db):
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        body = client.get("/batch/create/").content.decode()
        assert 'name="url"' in body
        assert "Load file index" in body
        assert 'name="files[]"' not in body

    def test_urls_render_file_picker(self, client, db, monkeypatch):
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")

        page = (
            "<html><body>"
            "<a href=\"http://x.com/img/1.jpg\">1</a>"
            "<a href=\"http://x.com/img/2.png\">2</a>"
            "<a href=\"/next\">next</a>"
            "</body></html>"
        ).encode()

        def _fake_download(url, timeout=30.0):
            assert url == "http://x.com/gallery/"
            return page

        monkeypatch.setattr(
            "booru_media.similar_search.download_image_url", _fake_download
        )
        body = client.get(
            "/batch/create/?url=http://x.com/gallery/"
        ).content.decode()
        assert 'name="files[]"' in body
        assert '<option value="http://x.com/img/1.jpg"' in body
        assert "<option value=\"http://x.com/img/2.png\"" in body
        assert "/next" not in body
        assert "Start Upload" in body
        assert 'name="post[tags]"' in body
        assert 'name="post[rating]"' in body
        assert "http://x.com/gallery/" in body

    def test_tags_and_rating_round_trip(self, client, db, monkeypatch):
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        monkeypatch.setattr(
            "booru_media.similar_search.download_image_url",
            lambda url, timeout=30.0: b"<a href='a.jpg'>x</a>",
        )
        body = client.get(
            "/batch/create/?url=http://x.com/&tags=foo+bar&rating=s"
        ).content.decode()
        assert ">foo bar</textarea>" in body
        # the safe radio is checked
        assert 'value="s" checked' in body

    def test_fetch_failure_shows_error(self, client, db, monkeypatch):
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")

        def _boom(url, timeout=30.0):
            raise ValueError("no scheme")

        monkeypatch.setattr(
            "booru_media.similar_search.download_image_url", _boom
        )
        resp = client.get("/batch/create/?url=ftp://x.com/")
        body = resp.content.decode()
        assert "Failed to load" in body
        assert 'name="files[]"' not in body


# ---------------------------------------------------------------------------
# batch#enqueue
# ---------------------------------------------------------------------------


class TestEnqueue:
    def test_queues_selected_files(self, client, db):
        user = _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        resp = client.post("/batch/enqueue/", {
            "files[]": ["http://x.com/1.jpg", "http://x.com/2.jpg"],
            "post[tags]": "foo bar",
            "post[rating]": "s",
        })
        assert resp.status_code == 302
        assert "Queued%202%20files" in resp.url
        rows = BatchUpload.objects.order_by("id")
        assert [r.url for r in rows] == [
            "http://x.com/1.jpg", "http://x.com/2.jpg"
        ]
        # rating: prepended, hold appended, order kept, deduped
        assert all(r.tags == "rating:s foo bar hold" for r in rows)
        assert all(r.status == BatchUpload.STATUS_PENDING for r in rows)
        assert all(r.user_id == user.id for r in rows)
        assert all(r.ip == "127.0.0.1" for r in rows)

    def test_no_rating_when_blank(self, client, db):
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        client.post("/batch/enqueue/", {
            "files[]": ["http://x.com/1.jpg"],
            "post[tags]": "foo",
            "post[rating]": "",
        })
        assert BatchUpload.objects.get().tags == "foo hold"

    def test_tags_deduped(self, client, db):
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        client.post("/batch/enqueue/", {
            "files[]": ["http://x.com/1.jpg"],
            "post[tags]": "rating:s hold foo",
            "post[rating]": "s",
        })
        # rating:s once (form + typed), hold once (typed + appended):
        # [rating:s, rating:s, hold, foo, hold] -> dedup keeps order
        assert BatchUpload.objects.get().tags == "rating:s hold foo"

    def test_same_user_same_url_updates_tags(self, client, db):
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        client.post("/batch/enqueue/", {
            "files[]": ["http://x.com/1.jpg"],
            "post[tags]": "one",
            "post[rating]": "q",
        })
        client.post("/batch/enqueue/", {
            "files[]": ["http://x.com/1.jpg"],
            "post[tags]": "two",
            "post[rating]": "e",
        })
        assert BatchUpload.objects.count() == 1
        row = BatchUpload.objects.get()
        assert row.tags == "rating:e two hold"

    def test_different_user_same_url_is_a_new_row(self, client, db):
        a = _make_user("usera")
        b = _make_user("userb")
        assert client.login(username="usera", password="pw12345!")
        client.post("/batch/enqueue/", {
            "files[]": ["http://x.com/1.jpg"],
            "post[tags]": "one",
            "post[rating]": "q",
        })
        assert client.login(username="userb", password="pw12345!")
        client.post("/batch/enqueue/", {
            "files[]": ["http://x.com/1.jpg"],
            "post[tags]": "two",
            "post[rating]": "q",
        })
        assert BatchUpload.objects.count() == 2

    def test_no_files_selected(self, client, db):
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        resp = client.post("/batch/enqueue/", {
            "post[tags]": "foo",
            "post[rating]": "q",
        })
        assert "Queued%200%20files" in resp.url
        assert BatchUpload.objects.count() == 0

    def test_get_redirects_to_create(self, client, db):
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        resp = client.get("/batch/enqueue/")
        assert resp.status_code == 302
        assert resp.url == "/batch/create/"

    def test_invalid_urls_rejected_at_enqueue(self, client, db):
        """The url field is a TextField and the URL reaches the server
        log via error tracebacks — non-http(s), over-length, and
        control-char-laden lines must not become rows."""
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        resp = client.post("/batch/enqueue/", {
            "files[]": [
                "http://x.com/1.jpg\n[INFO] fake log line",  # control char
                "http://x.com/" + "a" * 3000,                # over-length
                "ftp://x.com/1.jpg",                         # bad scheme
                "not a url",                                 # no scheme
                "http://x.com/ok.jpg",                       # valid
            ],
            "post[tags]": "foo",
        })
        assert resp.status_code == 302
        assert "4%20invalid" in resp.url
        rows = BatchUpload.objects.order_by("id")
        assert [r.url for r in rows] == ["http://x.com/ok.jpg"]

    def test_enqueue_file_count_capped(self, client, db):
        """One POST must not mint unbounded rows (each is a row + a
        later download + a job-data JSON)."""
        _make_user("contrib")
        assert client.login(username="contrib", password="pw12345!")
        urls = [f"http://x.com/{i}.jpg" for i in range(505)]
        resp = client.post("/batch/enqueue/", {
            "files[]": urls, "post[tags]": "foo",
        })
        assert resp.status_code == 302
        assert BatchUpload.objects.count() == views.BATCH_MAX_FILES_PER_ENQUEUE
        assert "5%20invalid" in resp.url  # the 5 lines past the cap


# ---------------------------------------------------------------------------
# batch#update
# ---------------------------------------------------------------------------


class TestUpdate:
    @pytest.fixture
    def user(self, db):
        u = _make_user("contrib")
        return u

    def test_pause(self, client, db, user):
        a = _batch(user, "http://x.com/1.jpg")
        b = _batch(user, "http://x.com/2.jpg",
                   status=BatchUpload.STATUS_FINISHED,
                   data={"success": True, "post_id": 1})
        assert client.login(username="contrib", password="pw12345!")
        resp = client.post("/batch/update/", {"do": "pause"})
        assert "Paused%201%20uploads" in resp.url
        a.refresh_from_db()
        b.refresh_from_db()
        assert a.status == BatchUpload.STATUS_PAUSED
        assert b.status == BatchUpload.STATUS_FINISHED

    def test_unpause(self, client, db, user):
        a = _batch(user, "http://x.com/1.jpg",
                   status=BatchUpload.STATUS_PAUSED)
        assert client.login(username="contrib", password="pw12345!")
        client.post("/batch/update/", {"do": "unpause"})
        a.refresh_from_db()
        assert a.status == BatchUpload.STATUS_PENDING

    def test_retry(self, client, db, user):
        a = _batch(user, "http://x.com/1.jpg",
                   status=BatchUpload.STATUS_ERROR,
                   data={"success": False, "error": "x"})
        assert client.login(username="contrib", password="pw12345!")
        client.post("/batch/update/", {"do": "retry"})
        a.refresh_from_db()
        assert a.status == BatchUpload.STATUS_PENDING

    def test_clear_finished(self, client, db, user):
        _batch(user, "http://x.com/1.jpg",
               status=BatchUpload.STATUS_FINISHED,
               data={"success": True, "post_id": 1})
        _batch(user, "http://x.com/2.jpg",
               status=BatchUpload.STATUS_ERROR,
               data={"success": False, "error": "x"})
        _batch(user, "http://x.com/3.jpg")
        assert client.login(username="contrib", password="pw12345!")
        resp = client.post("/batch/update/", {"do": "clear_finished"})
        assert "Cleared%202%20finished%20uploads" in resp.url
        assert [r.url for r in BatchUpload.objects.all()] == [
            "http://x.com/3.jpg"
        ]

    def test_abort_all(self, client, db, user):
        _batch(user, "http://x.com/1.jpg")
        _batch(user, "http://x.com/2.jpg",
               status=BatchUpload.STATUS_PAUSED)
        _batch(user, "http://x.com/3.jpg",
               status=BatchUpload.STATUS_FINISHED,
               data={"success": True, "post_id": 1})
        assert client.login(username="contrib", password="pw12345!")
        resp = client.post("/batch/update/", {"do": "abort_all"})
        assert "Cancelled%202%20uploads" in resp.url
        assert [r.url for r in BatchUpload.objects.all()] == [
            "http://x.com/3.jpg"
        ]

    def test_active_rows_never_touched(self, client, db, user):
        a = _batch(user, "http://x.com/1.jpg", active=True)
        assert client.login(username="contrib", password="pw12345!")
        client.post("/batch/update/", {"do": "pause"})
        a.refresh_from_db()
        assert a.status == BatchUpload.STATUS_PENDING

    def test_cannot_touch_others(self, client, db, user):
        other = _make_user("other")
        a = _batch(other, "http://x.com/1.jpg")
        _batch(user, "http://x.com/2.jpg")
        assert client.login(username="contrib", password="pw12345!")
        resp = client.post("/batch/update/", {"do": "pause"})
        assert "Paused%201%20uploads" in resp.url
        a.refresh_from_db()
        assert a.status == BatchUpload.STATUS_PENDING

    def test_mod_user_id_all(self, client, db, user):
        other = _make_user("other")
        _make_user("mod", LEVEL_MOD)
        a = _batch(user, "http://x.com/1.jpg")
        b = _batch(other, "http://x.com/2.jpg")
        assert client.login(username="mod", password="pw12345!")
        client.post("/batch/update/", {"do": "pause", "user_id": "all"})
        a.refresh_from_db()
        b.refresh_from_db()
        assert a.status == BatchUpload.STATUS_PAUSED
        assert b.status == BatchUpload.STATUS_PAUSED

    def test_mod_specific_user(self, client, db, user):
        other = _make_user("other")
        _make_user("mod", LEVEL_MOD)
        a = _batch(user, "http://x.com/1.jpg")
        b = _batch(other, "http://x.com/2.jpg")
        assert client.login(username="mod", password="pw12345!")
        client.post("/batch/update/",
                    {"do": "pause", "user_id": str(other.id)})
        a.refresh_from_db()
        b.refresh_from_db()
        assert a.status == BatchUpload.STATUS_PENDING
        assert b.status == BatchUpload.STATUS_PAUSED

    def test_get_redirects_to_index(self, client, db, user):
        assert client.login(username="contrib", password="pw12345!")
        resp = client.get("/batch/update/")
        assert resp.status_code == 302
        assert resp.url.startswith("/batch/")


# ---------------------------------------------------------------------------
# The job executor (Moebooru BatchUpload#run)
# ---------------------------------------------------------------------------


class TestExecutor:
    def test_permanent_job_seeded_by_migration(self, db):
        task = JobTask.objects.filter(
            task_type="upload_batch_posts"
        ).first()
        assert task is not None
        assert task.repeat_count == -1
        assert task.status == JobTask.STATUS_PENDING

    def test_idle_when_nothing_pending(self, db):
        task = _queue_task()
        task = _run(task)
        assert task.status == JobTask.STATUS_PENDING
        assert task.data == {}

    def test_stays_pending_after_run(self, db, media_root, monkeypatch):
        _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(make_jpeg_bytes(64, 64)),
        )
        row = BatchUpload.objects.create(
            user=User.objects.get(username="contrib"),
            url="http://x.com/1.jpg", tags="hold",
        )
        task = _run(_queue_task())
        assert task.status == JobTask.STATUS_PENDING
        assert task.repeat_count == -1
        row.refresh_from_db()
        assert row.status == BatchUpload.STATUS_FINISHED
        assert row.active is False
        assert task.data["id"] == row.id

    def test_stale_active_row_is_reset_and_reclaimed(self, db, media_root,
                                                    monkeypatch):
        """A worker that dies between claiming a row (``active=True``) and
        recording its outcome leaves it stuck "Uploading" forever (the claim
        requires ``active=False`` and nothing else cleared the flag). The
        stale reset must clear it — but only for rows older than the
        threshold, never a live one — so the next pass re-processes it."""
        from datetime import timedelta
        from django.utils import timezone

        user = _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(make_jpeg_bytes(64, 64)),
        )
        # a row whose (dead) worker claimed it long ago
        stale = _batch(user, "http://x.com/stale.jpg", "hold", active=True)
        BatchUpload.objects.filter(pk=stale.pk).update(
            updated_at=timezone.now()
            - timedelta(seconds=jobs.STALE_PROCESSING_SECONDS + 60)
        )
        # a row a live worker is processing right now (fresh clock)
        fresh = _batch(user, "http://x.com/fresh.jpg", "hold", active=True)

        jobs._reset_stale_batch_uploads()
        stale.refresh_from_db()
        fresh.refresh_from_db()
        assert stale.active is False      # orphaned -> cleared
        assert fresh.active is True       # live -> untouched

        # the next pass re-claims and finishes the cleared row
        _run(_queue_task())
        stale.refresh_from_db()
        fresh.refresh_from_db()
        assert stale.status == BatchUpload.STATUS_FINISHED
        assert stale.active is False
        assert fresh.active is True       # still owned by the "live" worker

    def test_downloads_and_ingests_held_post(self, db, media_root, monkeypatch):
        user = _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(make_jpeg_bytes(64, 64)),
        )
        _batch(user, "http://x.com/1.jpg", "rating:s foo bar hold")
        _run(_queue_task())
        row = BatchUpload.objects.get()
        assert row.status == BatchUpload.STATUS_FINISHED
        post = Post.objects.get(id=row.data["post_id"])
        # hold → is_held=True regardless of privilege; creator + source recorded
        assert post.is_held is True
        assert post.creator_id == user.id
        assert post.source == "http://x.com/1.jpg"
        assert post.rating == "s"
        assert set(post.tag_list) == {"foo", "bar"}

    def test_hold_wins_even_for_admins(self, db, media_root, monkeypatch):
        admin = _make_user("boss", LEVEL_ADMIN)
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(make_jpeg_bytes(64, 64)),
        )
        _batch(admin, "http://x.com/1.jpg", "hold")
        _run(_queue_task())
        post = Post.objects.get()
        assert post.is_held is True

    def test_flag_metatag(self, db, media_root, monkeypatch):
        user = _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(make_jpeg_bytes(64, 64)),
        )
        # without hold, +flag lands the post flagged
        _batch(user, "http://x.com/1.jpg", "+flag")
        _run(_queue_task())
        assert Post.objects.get().status == Post.STATUS_FLAGGED

    def test_hold_after_flag_wins(self, db, media_root, monkeypatch):
        # "+flag hold" marks both status=flagged and is_held=True independently
        user = _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(make_jpeg_bytes(64, 64)),
        )
        _batch(user, "http://x.com/1.jpg", "+flag hold")
        _run(_queue_task())
        p = Post.objects.get()
        assert p.status == Post.STATUS_FLAGGED
        assert p.is_held is True

    def test_hide_metatag(self, db, media_root, monkeypatch):
        user = _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(make_jpeg_bytes(64, 64)),
        )
        _batch(user, "http://x.com/1.jpg", "hide hold")
        _run(_queue_task())
        assert Post.objects.get().is_shown_in_index is False

    def test_source_metatag_overrides_url(self, db, media_root, monkeypatch):
        user = _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(make_jpeg_bytes(64, 64)),
        )
        _batch(user, "http://x.com/1.jpg", "source:http://origin.example/99 hold")
        _run(_queue_task())
        assert Post.objects.get().source == "http://origin.example/99"

    def test_typed_rating_overrides_form_rating(self, db, media_root,
                                                monkeypatch):
        user = _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(make_jpeg_bytes(64, 64)),
        )
        # enqueue would have prepended rating:q; a rating:e typed in the
        # tags comes later → it wins (metas run in input order).
        _batch(user, "http://x.com/1.jpg", "rating:q rating:e hold")
        _run(_queue_task())
        assert Post.objects.get().rating == "e"

    def test_download_failure_is_an_error_row(self, db, monkeypatch):
        user = _make_user("contrib")

        def _fetch(url, path, *args, **kwargs):
            raise OSError("connection refused")

        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file", _fetch
        )
        _batch(user, "http://x.com/1.jpg")
        task = _run(_queue_task())
        row = BatchUpload.objects.get()
        assert row.status == BatchUpload.STATUS_ERROR
        assert row.active is False
        assert row.data["success"] is False
        assert "Download failed" in row.data["error"]
        assert row.data.get("post_id") is None
        # the permanent job itself stays healthy
        assert task.status == JobTask.STATUS_PENDING
        assert Post.objects.count() == 0

    def test_unsupported_content_is_an_error_row(self, db, media_root,
                                                 monkeypatch):
        user = _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(b"this is not an image at all"),
        )
        _batch(user, "http://x.com/1.jpg")
        _run(_queue_task())
        row = BatchUpload.objects.get()
        assert row.status == BatchUpload.STATUS_ERROR
        assert "unrecognised media format" in row.data["error"]

    def test_md5_duplicate_is_an_error_row_with_post_id(
        self, db, media_root, monkeypatch
    ):
        user = _make_user("contrib")
        payload = make_jpeg_bytes(64, 64)
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(payload),
        )
        from booru_media.ingest import ingest_upload

        existing, _created, _ = ingest_upload(
            SimpleUploadedFile("dup.jpg", payload,
                               content_type="image/jpeg"),
            tags=["test"], media_root=str(media_root),
        )
        _batch(user, "http://x.com/dup.jpg")
        _run(_queue_task())
        row = BatchUpload.objects.get()
        assert row.status == BatchUpload.STATUS_ERROR
        assert row.data == {
            "success": False,
            "error": "Post already exists",
            "post_id": existing.id,
        }

    def test_oldest_pending_first(self, db, media_root, monkeypatch):
        user = _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(
                lambda url: make_jpeg_bytes(
                    64, 64, seed=1 if url.endswith("1.jpg") else 2
                )
            ),
        )
        a = _batch(user, "http://x.com/1.jpg")
        b = _batch(user, "http://x.com/2.jpg")
        _run(_queue_task())
        a.refresh_from_db()
        b.refresh_from_db()
        assert a.status == BatchUpload.STATUS_FINISHED
        assert b.status == BatchUpload.STATUS_PENDING

    def test_paused_rows_are_not_claimed(self, db, media_root, monkeypatch):
        user = _make_user("contrib")
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            _fetch_to_file(make_jpeg_bytes(64, 64)),
        )
        _batch(user, "http://x.com/1.jpg",
               status=BatchUpload.STATUS_PAUSED)
        task = _run(_queue_task())
        assert task.status == JobTask.STATUS_PENDING
        assert BatchUpload.objects.get().status == BatchUpload.STATUS_PAUSED
        assert Post.objects.count() == 0

    def test_possible_duplicate_tag(self, db, media_root, settings, monkeypatch):
        """Moebooru CONFIG["dupe_check_on_upload"]: a batch upload that
        perceptually matches an existing post at the duplicate tier (Danbooru
        >= 85 calibrated; the flag ships off by default — opt in here) gets
        possible_duplicate."""
        settings.DUPE_CHECK_ON_UPLOAD = True
        from booru_media.ingest import ingest_upload

        user = _make_user("contrib")
        ingest_upload(
            SimpleUploadedFile("base.jpg", _square_jpeg(10),
                               content_type="image/jpeg"),
            tags=["base"], media_root=str(media_root),
        )
        monkeypatch.setattr(
            "booru_media.httpfetch.fetch_url_to_file",
            # same composition re-encoded: dHash-near-identical (raw ~97%)
            _fetch_to_file(_square_jpeg(10, quality=70)),
        )
        _batch(user, "http://x.com/shifted.jpg", "hold")
        _run(_queue_task())
        post = Post.objects.get(source="http://x.com/shifted.jpg")
        assert "possible_duplicate" in post.tag_list

    def test_pretty_data(self, db):
        user = _make_user("contrib")
        task = _queue_task()
        assert jobs.pretty_data(task) == "idle"
        task.status = JobTask.STATUS_PROCESSING
        task.data = {"id": 1, "user_id": user.id,
                     "url": "http://x.com/1.jpg"}
        assert jobs.pretty_data(task) == (
            "uploading http://x.com/1.jpg for contrib"
        )
        task.status = JobTask.STATUS_FINISHED
        assert jobs.pretty_data(task) == ""

    def test_enqueue_accepts_new_task_type(self, db):
        # Moebooru migration parity: the type is in TASK_TYPES
        task = jobs.enqueue_task("upload_batch_posts")
        assert task.task_type == "upload_batch_posts"
        task.delete()


# ---------------------------------------------------------------------------
# The nav link (contributor+, Moebooru _menu.html.erb)
# ---------------------------------------------------------------------------


class TestNav:
    def test_contributor_sees_batch_link(self, client, db):
        _make_user("contrib", LEVEL_CONTRIBUTOR)
        assert client.login(username="contrib", password="pw12345!")
        body = client.get("/").content.decode()
        assert 'href="/batch/"' in body

    def test_janitor_sees_it_too(self, client, db):
        _make_user("jan", LEVEL_JANITOR)
        assert client.login(username="jan", password="pw12345!")
        assert 'href="/batch/"' in client.get("/").content.decode()

    def test_member_does_not(self, client, db):
        _make_user("member", LEVEL_MEMBER)
        assert client.login(username="member", password="pw12345!")
        assert 'href="/batch/"' not in client.get("/").content.decode()

    def test_anonymous_does_not(self, client, db):
        assert 'href="/batch/"' not in client.get("/").content.decode()
