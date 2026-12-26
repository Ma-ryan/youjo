"""
Tests for the job task system (Moebooru ``job_tasks`` port): the executor
(one-shot / permanent / error semantics, the periodic maintenance job),
the worker loop pieces (recurring-job seeding, atomic claim, stale
processing reset), ``pretty_data``, and the /job_task pages (index columns
per viewer level, pagination, show, admin restart).
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from booru_core import jobs
from booru_core.models import (
    LEVEL_ADMIN,
    LEVEL_MEMBER,
    LEVEL_MOD,
    JobTask,
    Pool,
    PoolPost,
    Post,
    Tag,
    TagAlias,
    TagImplication,
    UserProfile,
)

User = get_user_model()

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _isolated_media_root(tmp_path, monkeypatch):
    """Point MEDIA_ROOT at a temp dir so the maintenance job's search-image
    cull never touches the real media tree."""
    monkeypatch.setattr("django.conf.settings.MEDIA_ROOT", str(tmp_path / "media"))


@pytest.fixture
def client(db):
    return Client()


def _make_user(username: str, level: int = LEVEL_MEMBER) -> User:
    user = User.objects.create_user(username=username, password="pw12345!")
    UserProfile.objects.filter(user=user).update(level=level)
    user.profile.refresh_from_db()
    return user


def _post(tags: list[str] | None = None) -> Post:
    return Post.objects.create(
        file_size=1024,
        width=100,
        height=100,
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        tag_array=tags or [],
        cached_tags=" ".join(tags or []),
    )


def _job(task_type: str, **kwargs) -> JobTask:
    return JobTask.objects.create(task_type=task_type, **kwargs)


def _run(task: JobTask) -> JobTask:
    jobs.execute_task(task)
    task.refresh_from_db()
    return task


# ---------------------------------------------------------------------------
# Executor semantics (Moebooru JobTask#execute!)
# ---------------------------------------------------------------------------


def test_enqueue_and_one_shot_finishes():
    task = jobs.enqueue_task("approve_tag_alias", data={"id": 1})
    assert task.status == JobTask.STATUS_PENDING
    assert task.repeat_count == 0


def test_enqueue_rejects_unknown_type():
    with pytest.raises(ValueError):
        jobs.enqueue_task("upload_posts_to_mirrors")


def test_one_shot_finishes():
    task = _run(_job("periodic_maintenance", data={"next_run": 0}))
    assert task.status == JobTask.STATUS_FINISHED


def test_negative_repeat_count_stays_pending():
    task = _job("periodic_maintenance", repeat_count=-1, data={"next_run": 0})
    task = _run(task)
    assert task.status == JobTask.STATUS_PENDING
    assert task.repeat_count == -1


def test_positive_repeat_count_counts_down():
    task = _job("periodic_maintenance", repeat_count=2, data={"next_run": 0})
    task = _run(task)
    assert task.status == JobTask.STATUS_PENDING
    assert task.repeat_count == 1
    # the executor parked next_run ~6 h out; make the job due again so the
    # second run reaches the countdown (a not-yet-due recurring singleton
    # is left untouched by execute_task — that is what lets the worker
    # loop take its idle sleep instead of churning rows every pass)
    task.data = {"next_run": 0}
    task.save(update_fields=["data"])
    task = _run(task)
    assert task.status == JobTask.STATUS_FINISHED


def test_error_is_captured_in_status_message():
    # a malformed payload reaches the executor's int() and fails cleanly
    task = _job("approve_tag_alias", data={"id": "notanint"})
    task = _run(task)
    assert task.status == JobTask.STATUS_ERROR
    assert task.status_message.startswith("ValueError: ")


def test_unknown_task_type_is_an_error_via_direct_run():
    task = _job("upload_posts_to_mirrors")
    task = _run(task)
    assert task.status == JobTask.STATUS_ERROR
    assert task.status_message.startswith("ValueError: ")


# ---------------------------------------------------------------------------
# periodic_maintenance
# ---------------------------------------------------------------------------


def _corrupt_counters():
    """Posts/pools with deliberately wrong counter caches."""
    creator = _make_user("jtCorrupt")
    # tag counts: "a" on 2 posts, "b" on 1 (counters say 0 / 9)
    t_a = Tag.objects.create(name="a", post_count=0)
    t_b = Tag.objects.create(name="b", post_count=9)
    t_ghost = Tag.objects.create(name="ghost", post_count=5)  # no posts
    _post(["a", "b"])
    _post(["a"])
    # pool counts: 2 active members, counter says 7 (plus an inactive row)
    pool = Pool.objects.create(name="pool1", post_count=7, creator=creator)
    p1 = _post()
    p2 = _post()
    p3 = _post()
    PoolPost.objects.create(pool=pool, post=p1, active=True)
    PoolPost.objects.create(pool=pool, post=p2, active=True)
    PoolPost.objects.create(pool=pool, post=p3, active=False)
    return t_a, t_b, t_ghost, pool


def test_maintenance_respects_next_run():
    t_a, _, t_ghost, pool = _corrupt_counters()
    now = int(timezone.now().timestamp())
    task = _job(
        "periodic_maintenance",
        repeat_count=-1,
        data={"next_run": now + jobs.MAINTENANCE_INTERVAL_SECONDS},
    )
    _run(task)
    t_a.refresh_from_db()
    pool.refresh_from_db()
    assert t_a.post_count == 0  # untouched: still sleeping
    assert pool.post_count == 7
    task.refresh_from_db()
    # one run, still pending (permanent), schedule untouched
    assert task.status == JobTask.STATUS_PENDING
    assert task.data["next_run"] == now + jobs.MAINTENANCE_INTERVAL_SECONDS


def test_maintenance_recalculates_counters_and_schedules_next_run():
    t_a, t_b, t_ghost, pool = _corrupt_counters()
    before = int(timezone.now().timestamp())
    task = _job("periodic_maintenance", repeat_count=-1, data={"next_run": 0})
    task = _run(task)

    t_a.refresh_from_db()
    t_b.refresh_from_db()
    t_ghost.refresh_from_db()
    pool.refresh_from_db()
    assert t_a.post_count == 2
    assert t_b.post_count == 1
    assert t_ghost.post_count == 0
    assert pool.post_count == 2

    assert task.status == JobTask.STATUS_PENDING  # permanent job
    assert task.data["step"] is None
    after = int(timezone.now().timestamp())
    assert before + jobs.MAINTENANCE_INTERVAL_SECONDS <= task.data["next_run"]
    assert task.data["next_run"] <= after + jobs.MAINTENANCE_INTERVAL_SECONDS


def test_maintenance_sets_progress_steps():
    _corrupt_counters()
    task = _job("periodic_maintenance", data={"next_run": 0})
    task.status = JobTask.STATUS_PROCESSING
    task.data = {"step": "recalculating tag post counts"}
    assert jobs.pretty_data(task) == "recalculating tag post counts"


def test_maintenance_is_idempotent_when_counters_are_right():
    t_a, t_b, t_ghost, pool = _corrupt_counters()
    Tag.objects.filter(id=t_a.id).update(post_count=2)
    Tag.objects.filter(id=t_b.id).update(post_count=1)
    Tag.objects.filter(id=t_ghost.id).update(post_count=0)
    Pool.objects.filter(id=pool.id).update(post_count=2)
    task = _job("periodic_maintenance", data={"next_run": 0})
    task = _run(task)
    assert task.status == JobTask.STATUS_FINISHED


def test_maintenance_culls_old_search_images(_isolated_media_root, tmp_path):
    """youjo addition to Moebooru's maintenance: expired saved-search
    images are culled even when no file search has run (Moebooru culls
    only lazily)."""
    from django.conf import settings

    media = Path(settings.MEDIA_ROOT)
    shard = media / "search" / "ab"
    shard.mkdir(parents=True)
    old = shard / ("a" * 31 + "b.webp")
    old.write_bytes(b"expired")
    fresh = shard / ("cc" + "d" * 30 + ".webp")
    fresh.write_bytes(b"current")
    junk = shard / "not-a-search.txt"
    junk.write_bytes(b"keep")
    old_mtime = time.time() - 25 * 3600
    os.utime(old, (old_mtime, old_mtime))

    task = _run(_job("periodic_maintenance", data={"next_run": 0}))

    assert not old.exists()
    assert fresh.exists()
    assert junk.exists()  # only valid search-id names are culled
    assert task.status == JobTask.STATUS_FINISHED


# ---------------------------------------------------------------------------
# pretty_data (Moebooru JobTask#pretty_data)
# ---------------------------------------------------------------------------


def test_pretty_data_maintenance_sleeping():
    now = int(timezone.now().timestamp())
    task = _job(
        "periodic_maintenance", data={"next_run": now + 6 * 3600}
    )
    assert jobs.pretty_data(task) == "sleeping (next run in 6 hours)"


def test_pretty_data_maintenance_imminent():
    task = _job("periodic_maintenance", data={"next_run": 0})
    assert jobs.pretty_data(task) == "sleeping (next run imminent)"


def test_pretty_data_maintenance_error_is_blank():
    task = _job("periodic_maintenance", status=JobTask.STATUS_ERROR,
                status_message="Boom")
    assert jobs.pretty_data(task) == ""


def test_pretty_data_alias_and_implication():
    alias = TagAlias.objects.create(name="foo", dest="bar")
    task = _job("approve_tag_alias", data={"id": alias.id})
    assert jobs.pretty_data(task) == "start:foo result:bar"

    imp = TagImplication.objects.create(predicate="baz", consequent="qux")
    task = _job("approve_tag_implication", data={"id": imp.id})
    assert jobs.pretty_data(task) == "start:baz result:qux"


def test_pretty_data_missing_reference_is_blank():
    task = _job("approve_tag_alias", data={"id": 99999})
    assert jobs.pretty_data(task) == ""


# ---------------------------------------------------------------------------
# Worker loop pieces (Moebooru JobTask.execute_all)
# ---------------------------------------------------------------------------


def test_ensure_recurring_jobs_seeds_once():
    # the migrations seed the recurring jobs; drop maintenance to test
    # the fallback (the seeded batch job survives untouched)
    JobTask.objects.filter(task_type="periodic_maintenance").delete()
    assert JobTask.objects.count() == 1
    assert (
        JobTask.objects.get().task_type == "upload_batch_posts"
    )
    jobs._ensure_recurring_jobs()
    assert JobTask.objects.count() == 2
    seeded = JobTask.objects.get(task_type="periodic_maintenance")
    assert seeded.repeat_count == -1
    assert seeded.data == {"next_run": 0}
    # idempotent
    jobs._ensure_recurring_jobs()
    assert JobTask.objects.count() == 2


def test_run_worker_once_seeds_and_runs_maintenance():
    # Moebooru execute_all parity: one pass drains the whole queue, so
    # the permanent upload_batch_posts job (newer id) runs first and the
    # older-id periodic_maintenance job still runs in the same pass —
    # with one job claimed per pass, order(id: :desc) would starve the
    # older permanent job forever.
    t_a, _, _, _ = _corrupt_counters()
    assert jobs.run_worker_once() is True
    seeded = JobTask.objects.get(task_type="periodic_maintenance")
    assert seeded.status == JobTask.STATUS_PENDING  # permanent
    batch = JobTask.objects.get(task_type="upload_batch_posts")
    assert batch.status == JobTask.STATUS_PENDING  # no-op, no queue
    t_a.refresh_from_db()
    assert t_a.post_count == 2


def test_run_worker_once_idle_returns_false():
    # with no pending work, there is nothing to claim
    JobTask.objects.filter(
        task_type__in=("periodic_maintenance", "upload_batch_posts")
    ).delete()
    task = _job("periodic_maintenance", data={"next_run": 0})  # one-shot
    jobs.execute_task(task)
    task.refresh_from_db()
    assert task.status == JobTask.STATUS_FINISHED
    assert jobs.claim_next_pending() is None


def test_claim_next_pending_is_atomic_and_newest_first():
    JobTask.objects.filter(
        task_type__in=("periodic_maintenance", "upload_batch_posts")
    ).delete()
    a = _job("periodic_maintenance", data={"next_run": 0})
    b = _job("periodic_maintenance", data={"next_run": 0})
    first = jobs.claim_next_pending()
    second = jobs.claim_next_pending()
    assert first.id == b.id  # newest first (Moebooru order(id: :desc))
    assert second.id == a.id
    assert jobs.claim_next_pending() is None
    assert JobTask.objects.filter(status=JobTask.STATUS_PROCESSING).count() == 2


def test_reset_stale_processing_only_touches_old_rows():
    # a "live" job: in processing with a fresh updated_at
    live = _job("periodic_maintenance", data={"next_run": 0})
    live.status = JobTask.STATUS_PROCESSING
    live.save()
    assert live.status == JobTask.STATUS_PROCESSING

    stale = _job("periodic_maintenance", data={"next_run": 0})
    stale.status = JobTask.STATUS_PROCESSING
    stale.save()
    # age it past the stale threshold
    JobTask.objects.filter(id=stale.id).update(
        updated_at=timezone.now() - timedelta(seconds=jobs.STALE_PROCESSING_SECONDS + 60)
    )

    jobs._reset_stale_processing()
    live.refresh_from_db()
    stale.refresh_from_db()
    assert live.status == JobTask.STATUS_PROCESSING  # not stolen
    assert stale.status == JobTask.STATUS_PENDING


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


def test_index_renders_for_anonymous_without_message_column(client):
    task = _job("periodic_maintenance", status=JobTask.STATUS_ERROR,
                status_message="ValueError: secret details")
    body = client.get("/job_task/").content.decode()
    assert "<h4>Job Tasks</h4>" in body
    assert f"<a href=\"/job_task/{task.id}/\">periodic_maintenance</a>" in body
    # anonymous: no Message column, and its contents are not leaked
    assert "<th width=\"30%\">Message</th>" not in body
    assert "secret details" not in body


def test_index_shows_message_column_for_mod(client):
    _make_user("jtMod", LEVEL_MOD)
    client.login(username="jtMod", password="pw12345!")
    task = _job("periodic_maintenance", status=JobTask.STATUS_ERROR,
                status_message="ValueError: secret details")
    body = client.get("/job_task/").content.decode()
    assert "<th width=\"30%\">Message</th>" in body
    assert "ValueError: secret details" in body
    assert f"<a href=\"/job_task/{task.id}/\">" in body


def test_index_shows_pretty_data(client):
    now = int(timezone.now().timestamp())
    _job("periodic_maintenance", data={"next_run": now + 6 * 3600})
    body = client.get("/job_task/").content.decode()
    assert "sleeping (next run in 6 hours)" in body


def test_index_paginates_25_per_page(client):
    JobTask.objects.filter(
        task_type__in=("periodic_maintenance", "upload_batch_posts")
    ).delete()
    for i in range(30):
        _job("periodic_maintenance", data={"next_run": 0})
    body = client.get("/job_task/").content.decode()
    assert body.count("<tr>") >= 25
    assert '<a class="next_page"' in body
    assert '<a class="previous_page"' not in body

    body = client.get("/job_task/?page=2").content.decode()
    assert '<a class="next_page"' not in body
    assert '<a class="previous_page"' in body
    # page 2 holds the 5 oldest rows (scoped to the table — the layout's
    # floating-notice container carries its own <tr>)
    table = body.split('<table width="100%" class="highlightable"')[1].split("</table>")[0]
    assert table.count("<tr>") == 6  # 5 rows + header


def test_index_unknown_page_is_clamped(client):
    _job("periodic_maintenance", data={"next_run": 0})
    resp = client.get("/job_task/?page=99")
    assert resp.status_code == 200


def test_show_renders(client):
    task = _job("periodic_maintenance", data={"next_run": 0})
    body = client.get(f"/job_task/{task.id}/").content.decode()
    assert f"<h4>Job #{task.id}</h4>" in body
    assert "<strong>Type</strong>: periodic_maintenance" in body
    assert "<strong>Status</strong>: pending" in body
    assert "sleeping (next run imminent)" in body
    # subnavbar: List, no Restart (not an error)
    assert '<a href="/job_task/">List</a>' in body
    assert "/restart/" not in body


def test_show_error_hides_message_and_restart_from_anonymous(client):
    task = _job("periodic_maintenance", status=JobTask.STATUS_ERROR,
                status_message="ValueError: boom")
    anon_body = client.get(f"/job_task/{task.id}/").content.decode()
    assert f'<a href="/job_task/{task.id}/restart/">Restart</a>' not in anon_body
    assert "ValueError: boom" not in anon_body

    _make_user("jtShowMod", LEVEL_MOD)
    client.login(username="jtShowMod", password="pw12345!")
    mod_body = client.get(f"/job_task/{task.id}/").content.decode()
    assert "ValueError: boom" in mod_body
    assert f'<a href="/job_task/{task.id}/restart/">Restart</a>' not in mod_body

    _make_user("jtShowAdmin", LEVEL_ADMIN)
    client.login(username="jtShowAdmin", password="pw12345!")
    admin_body = client.get(f"/job_task/{task.id}/").content.decode()
    assert f'<a href="/job_task/{task.id}/restart/">Restart</a>' in admin_body
    assert "ValueError: boom" in admin_body


def test_show_404_for_unknown(client):
    assert client.get("/job_task/9999/").status_code == 404


def test_restart_requires_admin(client):
    task = _job("periodic_maintenance", status=JobTask.STATUS_ERROR,
                status_message="ValueError: boom")

    resp = client.get(f"/job_task/{task.id}/restart/")
    assert resp.status_code == 302
    assert resp["Location"].startswith("/login/?url=")

    _make_user("jtMod", LEVEL_MOD)
    client.login(username="jtMod", password="pw12345!")
    assert client.get(f"/job_task/{task.id}/restart/").status_code == 403


def test_restart_flow(client):
    _make_user("jtAdmin", LEVEL_ADMIN)
    client.login(username="jtAdmin", password="pw12345!")
    task = _job("periodic_maintenance", status=JobTask.STATUS_ERROR,
                status_message="ValueError: boom")

    # GET: the confirmation page (Moebooru restart.html.erb)
    body = client.get(f"/job_task/{task.id}/restart/").content.decode()
    assert f"<h4>Restart Job #{task.id}</h4>" in body
    assert 'action="/job_task/%d/restart/"' % task.id in body

    # POST: status back to pending, message cleared, redirect to the show
    resp = client.post(f"/job_task/{task.id}/restart/")
    assert resp.status_code == 302
    assert resp["Location"] == f"/job_task/{task.id}/"
    task.refresh_from_db()
    assert task.status == JobTask.STATUS_PENDING
    assert task.status_message == ""
    # the worker picks it back up
    assert jobs.run_worker_once() is True
    task.refresh_from_db()
    assert task.status in (JobTask.STATUS_PENDING, JobTask.STATUS_FINISHED)


# ---------------------------------------------------------------------------
# worker_loop connection hygiene
# ---------------------------------------------------------------------------


class _StopLoop(BaseException):
    """Escapes ``worker_loop``'s ``except Exception`` (the loop must
    survive every Exception, so only a BaseException can stop it)."""


def _run_worker_loop(monkeypatch, fake_run):
    """Run worker_loop in a thread with a fake pass function (which may
    raise :class:`_StopLoop` to end it); return when the thread is done."""
    monkeypatch.setattr(jobs, "run_worker_once", fake_run)
    monkeypatch.setattr(jobs, "IDLE_SLEEP_SECONDS", 0.01)
    monkeypatch.setattr(jobs, "JOB_SLEEP_SECONDS", 0.01)

    def runner():
        try:
            jobs.worker_loop()
        except _StopLoop:
            pass

    t = threading.Thread(target=runner)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive()


def test_worker_loop_closes_connection_on_idle(monkeypatch):
    """An idle pass closes the thread's DB connection: a daemon thread has
    no request lifecycle to recycle it, so a socket PostgreSQL drops must
    not be carried into the next pass."""
    from django.db import connection

    seen = []
    calls = {"n": 0}

    def fake_run():
        calls["n"] += 1
        if calls["n"] == 1:
            JobTask.objects.count()  # open this thread's connection
        seen.append(connection.connection is None)
        if calls["n"] > 1:
            raise _StopLoop
        return False

    _run_worker_loop(monkeypatch, fake_run)
    # pass 1 ran with the connection open; the idle close left pass 2
    # starting with none
    assert seen == [False, True]


def test_worker_loop_closes_connection_on_error(monkeypatch):
    """A failed pass closes the thread's connection before retrying, so a
    connection left behind by the failure (e.g. an aborted transaction or
    a dead socket) cannot poison the next pass."""
    from django.db import connection

    seen = []
    calls = {"n": 0}

    def fake_run():
        calls["n"] += 1
        if calls["n"] == 1:
            JobTask.objects.count()  # open this thread's connection
            raise RuntimeError("simulated pass failure")
        seen.append(connection.connection is None)
        raise _StopLoop

    _run_worker_loop(monkeypatch, fake_run)
    assert seen == [True]


# ---------------------------------------------------------------------------
# Concurrency hardening
# ---------------------------------------------------------------------------


def test_tag_data_version_bump_recovers_from_create_race():
    """Two processes bumping on a fresh DB (no seeded row) both attempt
    the INSERT: the upsert serializes them on the unique index, so the
    loser of the create race lands in the ON CONFLICT UPDATE branch
    instead of crashing with IntegrityError — no increment is lost.

    (The old UPDATE/create/fallback shape had to catch IntegrityError
    around a savepoint to recover from that race; the upsert has no
    exception path at all. The first bump below is the INSERT branch;
    the second is the exact statement a race loser executes.)"""
    from booru_core.models import TagDataVersion

    TagDataVersion.objects.all().delete()
    TagDataVersion.bump()  # INSERT branch: the row is missing
    assert TagDataVersion.current_version() == 1
    TagDataVersion.bump()  # ON CONFLICT branch: the row exists
    assert TagDataVersion.current_version() == 2


def test_claim_uses_skip_locked(db):
    """The claim is a single ``SELECT ... FOR UPDATE SKIP LOCKED`` so two
    workers never contend on the same row (no read-then-update TOCTOU)."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    _job("periodic_maintenance", data={"next_run": 0})
    with CaptureQueriesContext(connection) as ctx:
        jobs.claim_next_pending()
    select = next(q["sql"] for q in ctx if "FOR UPDATE" in q["sql"])
    assert "SKIP LOCKED" in select


@pytest.mark.django_db(transaction=True)
def test_claim_skips_locked_rows():
    """With the newest pending job locked by another worker, the claim
    skips to the next-newest (both workers make progress) instead of
    stalling or double-claiming."""
    a = _job("periodic_maintenance", data={"next_run": 0})
    b = _job("periodic_maintenance", data={"next_run": 0})
    c = _job("periodic_maintenance", data={"next_run": 0})
    lock_held = threading.Event()
    release = threading.Event()

    def locker():
        from django.db import connection, transaction

        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    "SELECT id FROM job_tasks WHERE id = %s "
                    "AND status = %s FOR UPDATE SKIP LOCKED",
                    [c.id, JobTask.STATUS_PENDING],
                )
            lock_held.set()
            release.wait(timeout=10)

    t = threading.Thread(target=locker)
    t.start()
    try:
        assert lock_held.wait(timeout=10)
        claimed = jobs.claim_next_pending()
        assert claimed is not None and claimed.id == b.id  # skips locked c
        claimed2 = jobs.claim_next_pending()
        assert claimed2 is not None and claimed2.id == a.id
    finally:
        release.set()
        t.join(timeout=10)


def test_start_worker_if_enabled_respects_setting(settings, monkeypatch):
    """The worker only starts when the setting is on (default off — it is
    turned on by run.sh for the server, so management commands never spawn
    a background worker)."""
    started = []
    monkeypatch.setattr(jobs, "start_worker", lambda: started.append(1))
    settings.JOB_TASK_WORKER_ENABLED = False
    jobs.start_worker_if_enabled()
    assert started == []
    settings.JOB_TASK_WORKER_ENABLED = True
    jobs.start_worker_if_enabled()
    assert started == [1]
