"""
Background job execution — the youjo side of Moebooru's ``job_tasks``
system (``JobTask#execute!`` / ``execute_all`` and the dedicated worker
process).

Moebooru runs a separate process looping over ``JobTask.execute_all``:
reset interrupted jobs to pending, run every pending job (newest first,
1 s apart), sleep 10 s when the queue is empty. youjo runs the same loop
as a daemon thread inside each server process; because Granian runs two
workers, a job is claimed with an atomic ``pending -> processing``
transition first, so exactly one process executes it.

Job types (Moebooru's list is larger — it also mirrors posts, post frames
and tag-subscription counts, none of which exist in youjo):

* ``periodic_maintenance`` (permanent, ``repeat_count = -1``) —
  recalculates the ``Tag.post_count`` / ``Pool.post_count`` counter caches
  (Moebooru's ``Post.recalculate_row_count`` / ``Tag.recalculate_post_count``
  / ``Tag.purge_tags`` reduced to the counters youjo maintains), then
  sleeps until ``data["next_run"]`` (6 h, Moebooru parity).
* ``approve_tag_alias`` / ``approve_tag_implication`` (one-shot) — the
  retag sweeps the inline approval path uses, run from the queue.
* ``upload_batch_posts`` (permanent, ``repeat_count = -1``) — claims the
  oldest pending ``BatchUpload`` and ingests it (Moebooru
  ``JobTask#execute_upload_batch_posts`` + ``BatchUpload#run``).
"""
from __future__ import annotations

import logging
import os
import tempfile
import threading
import time

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from booru_core.models import (
    JobTask,
    TagAlias,
    TagImplication,
    User,
)

logger = logging.getLogger(__name__)

#: Moebooru: ``data["next_run"] = Time.now.to_i + 60 * 60 * 6``
MAINTENANCE_INTERVAL_SECONDS = 6 * 60 * 60

#: A ``processing`` row older than this has a dead owner (crashed worker)
#: and is reset to pending. Moebooru only needs this on process restart
#: (one worker); with one thread per Granian process it is an age check.
STALE_PROCESSING_SECONDS = 15 * 60

#: Moebooru execute_once: ``sleep 1`` between jobs, execute_all:
#: ``sleep 10`` between passes.
JOB_SLEEP_SECONDS = 1
IDLE_SLEEP_SECONDS = 10

#: How often the executor heartbeat refreshes a ``processing`` row's
#: ``updated_at``. Must be well under STALE_PROCESSING_SECONDS so a live
#: job (mass tag edit, large batch upload) is never mistaken for a dead
#: owner by another worker process's stale reset.
JOB_HEARTBEAT_SECONDS = 60


# ---------------------------------------------------------------------------
# Execution (Moebooru JobTask#execute!)
# ---------------------------------------------------------------------------


class _Heartbeat:
    """Keep a ``processing`` row's ``updated_at`` fresh for a job's
    lifetime.

    A daemon thread ticks a *conditional* UPDATE (``id`` +
    ``status=processing``) every ``JOB_HEARTBEAT_SECONDS``: a live job —
    even one that runs longer than ``STALE_PROCESSING_SECONDS`` (a mass
    tag edit, a very large batch upload) — is never reset to ``pending``
    by another worker process's ``_reset_stale_processing``, which is
    what would otherwise let two processes run the same job (and the same
    batch upload) at once. Moebooru needs no heartbeat (one worker);
    with one worker per Granian process the age check would otherwise
    fire on long live jobs.

    The thread's database connection is closed on exit (a daemon thread
    has no request lifecycle to recycle it — same hygiene as
    ``worker_loop``).
    """

    def __init__(self, task_id: int):
        self._task_id = task_id
        self.batch_upload_id: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name=f"job-heartbeat-{self._task_id}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=JOB_HEARTBEAT_SECONDS + 5)

    def _run(self) -> None:
        try:
            while not self._stop.wait(JOB_HEARTBEAT_SECONDS):
                try:
                    now = timezone.now()
                    JobTask.objects.filter(
                        id=self._task_id, status=JobTask.STATUS_PROCESSING
                    ).update(updated_at=now)
                    batch_id = self.batch_upload_id
                    if batch_id is not None:
                        from booru_core.models import BatchUpload

                        BatchUpload.objects.filter(
                            id=batch_id, active=True
                        ).update(updated_at=now)
                except Exception:
                    logger.exception("Heartbeat tick failed for job %s", self._task_id)
                    connection.close()
        finally:
            connection.close()


def execute_task(task: JobTask) -> bool:
    """Run one job and update its status (Moebooru ``JobTask#execute!``).
    Returns ``did_work`` — False when a recurring job was not due (the
    worker loop uses this to tell idle passes from busy ones; see
    :func:`run_worker_once`).

    ``repeat_count`` semantics (parity): ``> 0`` decrements to zero and
    finishes; ``0`` finishes after one run; ``< 0`` is permanent — the job
    goes back to pending unchanged. Errors are captured in
    ``status_message`` as ``"ExceptionClass: message"`` (the backtrace goes
    to the log, Moebooru ``logger.fatal`` parity) and the job is left in
    ``error`` for an admin to restart.

    A heartbeat keeps the row's ``updated_at`` fresh for the whole run so
    the other worker processes' stale reset never steals a live job.
    """
    # Not yet due (maintenance still sleeping, no queued batch upload):
    # leave the row completely untouched. The old flow claimed the job
    # (UPDATE → processing), spawned a heartbeat thread and released it
    # (UPDATE → pending) on *every* worker pass — the two permanent jobs
    # made run_worker_once return True forever, so the worker never took
    # its 10 s idle sleep and churned rows/threads/connections ~2s apart.
    if task.task_type in RECURRING_SINGLETONS and not _recurring_due(task):
        # If the caller already claimed the row into STATUS_PROCESSING (e.g.,
        # run_worker_once raced with another worker), release it back to
        # STATUS_PENDING so it is not stranded until the 15-minute stale sweep.
        if task.status == JobTask.STATUS_PROCESSING:
            task.status = JobTask.STATUS_PENDING
            task.save(update_fields=["status", "updated_at"])
        return False

    if task.repeat_count > 0:
        count = task.repeat_count - 1
    else:
        count = task.repeat_count

    if task.status != JobTask.STATUS_PROCESSING:
        task.status = JobTask.STATUS_PROCESSING
        task.save(update_fields=["status", "updated_at"])
    heartbeat = _Heartbeat(task.id)
    _loop_state.active_heartbeat = heartbeat
    heartbeat.start()
    did_work = False
    try:
        try:
            executor = _EXECUTORS.get(task.task_type)
            if executor is None:
                raise ValueError(f"unknown task_type {task.task_type!r}")
            did_work = bool(executor(task))
        except Exception as exc:  # noqa: BLE001 — Moebooru rescues everything
            logger.exception(
                "error executing job %s (id %s)", task.task_type, task.id
            )
            task.status = JobTask.STATUS_ERROR
            task.status_message = f"{type(exc).__name__}: {exc}"
            task.save(update_fields=["status", "status_message", "updated_at"])
            return False
        if count == 0:
            task.status = JobTask.STATUS_FINISHED
            task.save(update_fields=["status", "updated_at"])
        else:
            task.status = JobTask.STATUS_PENDING
            task.repeat_count = count
            task.save(update_fields=["status", "repeat_count", "updated_at"])
    finally:
        _loop_state.active_heartbeat = None
        heartbeat.stop()
    return did_work


#: Recurring singletons (seeded once — migrations 0024/0030 +
#: _ensure_recurring_jobs): enqueuing one resets the seeded row instead
#: of forking a duplicate (the check-then-create race that let two
#: workers run the same maintenance pass). No DB-level uniqueness on
#: task_type: one-shot job types legitimately share names, and duplicate
#: recurring rows are functionally idempotent — the in-place reset below
#: is the guard.
RECURRING_SINGLETONS = ("periodic_maintenance", "upload_batch_posts")


def _recurring_due(task: JobTask) -> bool:
    """Has a recurring singleton any work right now?

    * ``periodic_maintenance`` — due once ``data["next_run"]`` passes
      (Moebooru's ``return if data["next_run"] > Time.now.to_i``);
    * ``upload_batch_posts`` — due only while a claimable (pending,
      inactive) :class:`BatchUpload` exists, after clearing uploads whose
      worker died mid-claim (otherwise a stuck ``active`` row would make
      the job look due forever, or — without the reset — hide real work).

    One-shot types always have work (they were enqueued for a reason).
    """
    if task.task_type == "periodic_maintenance":
        next_run = (task.data or {}).get("next_run")
        return not next_run or next_run <= int(timezone.now().timestamp())
    if task.task_type == "upload_batch_posts":
        if not getattr(_loop_state, "batch_stale_reset_done", False):
            _reset_stale_batch_uploads()
        from booru_core.models import BatchUpload

        return BatchUpload.objects.filter(
            status=BatchUpload.STATUS_PENDING, active=False
        ).exists()
    return True


def enqueue_task(task_type: str, *, data: dict | None = None,
                 repeat_count: int = 0) -> JobTask:
    """Create a pending job (Moebooru ``JobTask.create(status: "pending")``).

    Recurring singleton types are reset in place (the row already exists
    by design) — but never while ``processing``: unconditionally resetting
    a live row wiped the running job's ``step``/``next_run`` metadata and
    let a second worker claim the same job mid-run. A live row is
    returned as-is (the running pass returns it to pending when it
    finishes, which satisfies the enqueue)."""
    if task_type not in JobTask.TASK_TYPES:
        raise ValueError(f"unknown task_type {task_type!r}")
    if task_type in RECURRING_SINGLETONS:
        # select_for_update: the read-then-reset must be atomic against a
        # concurrent claim (pending → processing) from the worker loop.
        with transaction.atomic():
            task = (
                JobTask.objects.select_for_update()
                .filter(task_type=task_type)
                .first()
            )
            if task is not None:
                if task.status != JobTask.STATUS_PROCESSING:
                    task.status = JobTask.STATUS_PENDING
                    task.data = data or {}
                    task.save(update_fields=["status", "data", "updated_at"])
                return task
    return JobTask.objects.create(
        task_type=task_type, data=data or {}, repeat_count=repeat_count
    )


# ---------------------------------------------------------------------------
# The executors
# ---------------------------------------------------------------------------


def _set_data(task: JobTask, **fields) -> None:
    """Moebooru ``JobTask#update_data``: merge into and save ``data``."""
    data = dict(task.data or {})
    data.update(fields)
    task.data = data
    task.save(update_fields=["data", "updated_at"])


def _recalculate_tag_post_counts() -> int:
    """Recompute every ``Tag.post_count`` from the posts' ``tag_array``.

    Uses a two-step MVCC-safe snapshot + CAS update:
    1. A single read-only query captures each tag's snapshot ``old_count`` and
       actual ``new_count`` from the same MVCC snapshot without locking ``tag``
       during the full ``post`` unnest scan, returning only drifted rows.
    2. Only drifted rows are updated with ``WHERE tag.post_count = x.old_count``
       so concurrent uploads/edits that modified a tag's counter mid-scan are
       never overwritten with stale counts.
    """
    with connection.cursor() as cur:
        cur.execute(
            """
            WITH counts AS (
                SELECT unnest(tag_array) AS tag_name, COUNT(*)::int AS cnt
                FROM post
                WHERE status <> 'deleted'
                GROUP BY 1
            )
            SELECT t.id, t.post_count, COALESCE(c.cnt, 0) AS new_count
            FROM tag t
            LEFT JOIN counts c ON c.tag_name = t.name
            WHERE t.post_count <> COALESCE(c.cnt, 0)
            ORDER BY t.id
            """
        )
        drifted = cur.fetchall()
        if not drifted:
            return 0
        updated = 0
        crossed = False
        for i in range(0, len(drifted), 1000):
            chunk = drifted[i : i + 1000]
            ids = [int(r[0]) for r in chunk]
            old_cs = [int(r[1]) for r in chunk]
            new_cs = [int(r[2]) for r in chunk]
            if any((o > 0) != (n > 0) for _, o, n in chunk):
                crossed = True
            cur.execute(
                """
                UPDATE tag
                SET post_count = x.new_count
                FROM unnest(%s::bigint[], %s::int[], %s::int[])
                  AS x(id, old_count, new_count)
                WHERE tag.id = x.id AND tag.post_count = x.old_count
                """,
                [ids, old_cs, new_cs],
            )
            updated += cur.rowcount
    if crossed and updated:
        from booru_core.models import TagDataVersion

        TagDataVersion.bump()
    return updated


def _recalculate_pool_post_counts() -> int:
    """Recompute every ``Pool.post_count`` from active ``PoolPost`` rows using
    the same read-only snapshot + CAS update pattern as
    :func:`_recalculate_tag_post_counts`."""
    with connection.cursor() as cur:
        cur.execute(
            """
            WITH counts AS (
                SELECT pp.pool_id, COUNT(*)::int AS cnt
                FROM pools_posts pp
                JOIN post p ON p.id = pp.post_id
                WHERE pp.active AND p.status <> 'deleted'
                GROUP BY 1
            )
            SELECT p.id, p.post_count, COALESCE(c.cnt, 0) AS new_count
            FROM pools p
            LEFT JOIN counts c ON c.pool_id = p.id
            WHERE p.post_count <> COALESCE(c.cnt, 0)
            ORDER BY p.id
            """
        )
        drifted = cur.fetchall()
        if not drifted:
            return 0
        updated = 0
        for i in range(0, len(drifted), 1000):
            chunk = drifted[i : i + 1000]
            ids = [int(r[0]) for r in chunk]
            old_cs = [int(r[1]) for r in chunk]
            new_cs = [int(r[2]) for r in chunk]
            cur.execute(
                """
                UPDATE pools
                SET post_count = x.new_count
                FROM unnest(%s::bigint[], %s::int[], %s::int[])
                  AS x(id, old_count, new_count)
                WHERE pools.id = x.id AND pools.post_count = x.old_count
                """,
                [ids, old_cs, new_cs],
            )
            updated += cur.rowcount
        return updated


def _execute_periodic_maintenance(task: JobTask) -> None:
    """Moebooru ``execute_periodic_maintenance`` (reduced to the counters
    youjo maintains — there is no row-count cache or tag purging).

    youjo addition: Moebooru culls expired saved-search images purely
    lazily (on the next file search); when file searches are rare that
    leaves media/search/ growing unbounded, so the 6-hourly maintenance
    run culls them too."""
    from django.conf import settings

    from booru_media import search_cache

    now = int(timezone.now().timestamp())
    next_run = task.data.get("next_run")
    if next_run and next_run > now:
        # Moebooru: `return if data["next_run"] > Time.now.to_i`
        # (execute_task's _recurring_due guard makes this a rare TOCTOU —
        # another worker ran the pass between the due check and the run)
        return False
    _set_data(task, step="recalculating tag post counts")
    with transaction.atomic():
        _recalculate_tag_post_counts()
    _set_data(task, step="recalculating pool post counts")
    with transaction.atomic():
        _recalculate_pool_post_counts()
    _set_data(task, step="culling old search images")
    search_cache.cull_old_searches(settings.MEDIA_ROOT)
    _set_data(task, next_run=now + MAINTENANCE_INTERVAL_SECONDS, step=None)
    return True


def _execute_approve_tag_alias(task: JobTask) -> bool:
    from booru_core.tag_rules import approve_tag_aliases

    approve_tag_aliases([int(task.data["id"])], user=None)
    return True


def _execute_approve_tag_implication(task: JobTask) -> bool:
    from booru_core.tag_rules import approve_tag_implication_ids

    approve_tag_implication_ids([int(task.data["id"])], user=None)
    return True


def _execute_mass_tag_edit(task: JobTask) -> bool:
    """Moebooru ``JobTask#execute_mass_tag_edit``. The updater is looked up
    by id (a deleted account degrades to an anonymous history row, like
    every other youjo history write)."""
    from booru_core.models import User
    from booru_core.tag_rules import mass_tag_edit

    updater = User.objects.filter(id=task.data.get("updater_id")).first()
    mass_tag_edit(
        task.data["start_tags"], task.data["result_tags"], updater=updater
    )
    return True


def _run_batch_upload(upload) -> dict:
    """Moebooru ``BatchUpload#run``: download the queued URL and ingest it
    as a held post for the user who queued it.

    Never raises — every failure is recorded as the row's outcome data
    (Moebooru's ``Post.create`` likewise reports via errors, and an error
    must not kill the permanent queue job).
    """
    from urllib.parse import urlparse

    from django.core.files import File

    from booru_core.models import Post
    from booru_core.services import (
        apply_tag_directives,
        parse_tag_string,
        replace_post_tags,
    )
    from booru_media import httpfetch
    from booru_media.download import MAX_IMAGE_SIZE
    from booru_media.ingest import UnsupportedImageError, ingest_upload
    from booru_media.video import VideoProcessingError

    user = upload.user
    profile = getattr(user, "profile", None) if user else None
    if user is None or not user.is_active or (
        profile is not None and profile.active_ban is not None
    ):
        return {"success": False, "error": "Account is blocked or inactive"}
    parsed = parse_tag_string(upload.tags)
    rating = "q"
    source = upload.url
    status = (
        Post.STATUS_ACTIVE
        if (profile is not None and profile.is_privileged_or_higher())
        else Post.STATUS_PENDING
    )
    is_held = False
    is_shown = True
    want_flag = False
    for meta in parsed.metas:
        if meta == "hold":
            is_held = True
        elif meta == "hide":
            is_shown = False
        elif meta == "+flag":
            want_flag = True
        elif meta in ("s", "q", "e"):
            rating = meta
        elif meta.startswith("rating:"):
            r = meta[len("rating:"):][:1]
            if r in ("s", "q", "e"):
                rating = r
        elif meta.startswith("source:"):
            source = meta[len("source:"):].strip()[:5000]

    name = "upload" + (os.path.splitext(urlparse(upload.url).path)[1] or ".bin")
    # Stream the download straight to a temp file: the old code buffered
    # the whole body (up to MAX_IMAGE_SIZE per queued URL) in the worker
    # process before ingesting it.
    fd, tmp_path = tempfile.mkstemp(prefix="youjo_batch_", suffix=".bin")
    os.close(fd)
    try:
        try:
            httpfetch.fetch_url_to_file(
                upload.url, tmp_path, timeout=30.0,
                user_agent="youjo batch upload", max_size=MAX_IMAGE_SIZE)
        except Exception as exc:  # noqa: BLE001 — recorded, never re-raised
            return {"success": False, "error": f"Download failed: {exc}"}
        try:
            with open(tmp_path, "rb") as fh:
                post, created, _proc = ingest_upload(
                    File(fh, name=name),
                    tags=parsed.tags,
                    rating=rating,
                    source=source,
                    creator=user,
                    status=status,
                    is_shown_in_index=is_shown,
                    is_held=is_held,
                )
        except (UnsupportedImageError, VideoProcessingError) as exc:
            return {"success": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 — recorded, never re-raised
            logger.exception("batch upload %s failed to ingest", upload.id)
            return {"success": False, "error": f"Ingestion failed: {exc}"}
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    if not created:
        return {
            "success": False,
            "error": "Post already exists",
            "post_id": post.id,
        }

    apply_tag_directives(set(post.tag_list), parsed.directives)
    if parsed.metas:
        from booru_core.services import apply_post_metatags

        apply_post_metatags(post, user, parsed.metas)
    if want_flag and post.status != Post.STATUS_FLAGGED:
        from booru_core.models import Flag

        post.status = Post.STATUS_FLAGGED
        post.save(update_fields=["status"])
        Flag.objects.update_or_create(
            post=post,
            defaults={
                "user": user,
                "reason": "Flagged via metatag",
                "created_at": timezone.now(),
                "is_resolved": False,
            },
        )
    if post.status in (Post.STATUS_PENDING, Post.STATUS_FLAGGED):
        from booru_ui.middleware import invalidate_mod_pending_cache

        invalidate_mod_pending_cache()

    # Moebooru CONFIG["dupe_check_on_upload"] for image posts without a
    # parent: run the local similarity search and flag near-dupes.
    from booru_core.similar import DUPE_CHECK_EXTS

    if (settings.DUPE_CHECK_ON_UPLOAD
            and post.file_ext in DUPE_CHECK_EXTS
            and post.parent_id is None):
        from booru_core.similar import DUPLICATE_RAW_THRESHOLD
        from booru_media import similar_search

        res = similar_search.run_similar_search(
            id_raw=str(post.id), media_root=settings.MEDIA_ROOT,
            # the tag means "likely duplicate": Danbooru's duplicate tier
            # (>= 85 calibrated), not just a weak perceptual match
            threshold=DUPLICATE_RAW_THRESHOLD / 100)
        if res.get("ranked"):
            replace_post_tags(post, {"possible_duplicate"}, set())

    return {"success": True, "post_id": post.id}


def _reset_stale_batch_uploads() -> int:
    """Clear ``active`` on batch uploads whose worker is gone.

    A worker that dies (crash, deploy, OOM kill) between claiming a row
    (``active=True``) and recording its outcome leaves it stuck: the claim
    requires ``active=False`` and nothing else ever clears the flag, so the
    upload would sit "Uploading" forever with no recovery. The staleness
    clock is the row's ``updated_at`` (refreshed at claim time); the
    executor heartbeat keeps a live run's *job* row fresh, so this only
    fires for genuinely orphaned rows. Even in the pathological overlap —
    a single download slower than the threshold — the MD5 dedup caps the
    damage at one "Post already exists" outcome.
    """
    from booru_core.models import BatchUpload

    cutoff = timezone.now() - _stale_delta()
    return BatchUpload.objects.filter(
        active=True, updated_at__lt=cutoff
    ).update(active=False)


def _execute_upload_batch_posts(task: JobTask) -> bool:
    """Moebooru ``JobTask#execute_upload_batch_posts``: take the oldest
    pending batch upload and run it. Returns ``did_work``.

    The claim is a ``SELECT … FOR UPDATE`` inside a short transaction
    (Moebooru's single worker needs no lock; youjo runs one worker per
    process, so the row lock plus the ``active`` flag make a double-run
    impossible). The job's ``data`` mirrors Moebooru's
    ``update(data: {id, user_id, url})``.
    """
    from booru_core.models import BatchUpload

    if not getattr(_loop_state, "batch_stale_reset_done", False):
        _reset_stale_batch_uploads()
    with transaction.atomic():
        upload = (
            BatchUpload.objects.select_for_update()
            .filter(status=BatchUpload.STATUS_PENDING, active=False)
            .order_by("id")
            .first()
        )
        if upload is None:
            return False
        upload.active = True
        # ``updated_at`` is the staleness clock for
        # _reset_stale_batch_uploads (auto_now is not applied by
        # update_fields saves, so it must be listed explicitly).
        upload.save(update_fields=["active", "updated_at"])

    hb = getattr(_loop_state, "active_heartbeat", None)
    if hb is not None:
        hb.batch_upload_id = upload.id
    data = None
    try:
        _set_data(task, id=upload.id, user_id=upload.user_id, url=upload.url)
        data = _run_batch_upload(upload)
    finally:
        if hb is not None:
            hb.batch_upload_id = None
        if data is None:
            upload.active = False
            upload.save(update_fields=["active", "updated_at"])
    upload.active = False
    upload.status = (
        BatchUpload.STATUS_FINISHED
        if data.get("success")
        else BatchUpload.STATUS_ERROR
    )
    upload.data = data
    upload.save(update_fields=["active", "status", "data"])
    return True


_EXECUTORS = {
    "periodic_maintenance": _execute_periodic_maintenance,
    "approve_tag_alias": _execute_approve_tag_alias,
    "approve_tag_implication": _execute_approve_tag_implication,
    "mass_tag_edit": _execute_mass_tag_edit,
    "upload_batch_posts": _execute_upload_batch_posts,
}


# ---------------------------------------------------------------------------
# Display (Moebooru JobTask#pretty_data)
# ---------------------------------------------------------------------------


def pretty_data(task: JobTask, *, preload: dict | None = None) -> str:
    """The Data column of the job pages (Moebooru ``pretty_data``).

    Errors show nothing here — the message column carries them (Moebooru's
    ``pretty_data`` returns nil for error-status maintenance jobs).

    ``preload`` (optional, used by the paginated index) maps
    ``"alias"``/``"implication"``/``"user"`` to ``{id: row}`` dicts
    fetched once for the whole page — without it each row pays its own
    lookup (25-row page = up to 75 extra queries).
    """
    data = task.data or {}
    if task.task_type == "periodic_maintenance":
        if task.status == JobTask.STATUS_PROCESSING:
            return data.get("step") or ""
        if task.status == JobTask.STATUS_ERROR:
            return ""
        next_run = int(data.get("next_run") or 0)
        minutes_left = (next_run - int(timezone.now().timestamp())) // 60
        if minutes_left > 0:
            eta = f"next run in {round(minutes_left / 60.0)} hours"
        else:
            eta = "next run imminent"
        return f"sleeping ({eta})"
    if task.task_type == "approve_tag_alias":
        alias = (
            preload["alias"].get(data.get("id")) if preload
            else TagAlias.objects.filter(id=data.get("id")).first()
        )
        if alias is None:
            return ""
        return f"start:{alias.name} result:{alias.dest}"
    if task.task_type == "approve_tag_implication":
        implication = (
            preload["implication"].get(data.get("id")) if preload
            else TagImplication.objects.filter(id=data.get("id")).first()
        )
        if implication is None:
            return ""
        return f"start:{implication.predicate} result:{implication.consequent}"
    if task.task_type == "mass_tag_edit":
        # Moebooru pretty_data for mass_tag_edit: the tag strings
        return f'start:{data.get("start_tags", "")} result:{data.get("result_tags", "")}'
    if task.task_type == "upload_batch_posts":
        if task.status == JobTask.STATUS_PENDING:
            return "idle"
        if task.status == JobTask.STATUS_PROCESSING:
            user = (
                preload["user"].get(data.get("user_id")) if preload
                else User.objects.filter(id=data.get("user_id")).first()
            )
            username = user.username if user is not None else "unknown"
            return f"uploading {data.get('url', '')} for {username}"
        return ""
    return ""


# ---------------------------------------------------------------------------
# The worker loop (Moebooru JobTask.execute_all)
# ---------------------------------------------------------------------------

_worker_started = False
_worker_lock = threading.Lock()
_loop_state = threading.local()


def _ensure_recurring_jobs() -> None:
    """Fallback for boards whose seed migration predates the job system
    (Moebooru seeds the recurring jobs in its migrations — youjo's 0024
    and 0030 do the same; this only (re)creates a deleted row)."""
    for task_type, data in (
        ("periodic_maintenance", {"next_run": 0}),
        ("upload_batch_posts", {}),
    ):
        # exists() (not get_or_create): other code paths may legitimately
        # hold several rows of the same type, so a bare get() could raise
        # MultipleObjectsReturned. A startup race that forks a duplicate
        # row is harmless — maintenance is idempotent and enqueue_task
        # keeps future enqueues on a single row (see RECURRING_SINGLETONS).
        if JobTask.objects.filter(task_type=task_type).exists():
            continue
        JobTask.objects.create(
            task_type=task_type,
            status=JobTask.STATUS_PENDING,
            repeat_count=-1,
            data=data,
        )


def _reset_stale_processing() -> int:
    """Reset ``processing`` rows whose owner is gone (crashed) to pending.

    Moebooru does this on worker start (it runs one worker); with one
    thread per Granian process it becomes an age check so a live job in
    the other process is never stolen."""
    cutoff = timezone.now() - _stale_delta()
    return JobTask.objects.filter(
        status=JobTask.STATUS_PROCESSING, updated_at__lt=cutoff
    ).update(status=JobTask.STATUS_PENDING)


def _stale_delta():
    from datetime import timedelta

    return timedelta(seconds=STALE_PROCESSING_SECONDS)


def claim_next_pending() -> JobTask | None:
    """Atomically claim the newest pending job (Moebooru runs ``order(id:
    :desc)``). Returns ``None`` when the queue is empty.

    Uses ``SELECT ... FOR UPDATE SKIP LOCKED`` so two worker processes
    never contend on the same row: if the newest pending job is already
    locked by the other worker, this claims the next-newest one instead
    (both workers make progress; no lost wake-ups).
    """
    with transaction.atomic():
        task = (
            JobTask.objects.select_for_update(skip_locked=True)
            .filter(status=JobTask.STATUS_PENDING)
            .order_by("-id")
            .first()
        )
        if task is None:
            return None
        task.status = JobTask.STATUS_PROCESSING
        task.save(update_fields=["status", "updated_at"])
        return task


def _claim_job(task_id: int) -> JobTask | None:
    """Atomically claim one specific pending row (the pass iterates a
    snapshot of ids, so it claims by id instead of "newest pending").

    ``SKIP LOCKED``: when the other worker process holds the row, the
    pass skips it (that worker is running it) and moves on."""
    with transaction.atomic():
        task = (
            JobTask.objects.select_for_update(skip_locked=True)
            .filter(id=task_id, status=JobTask.STATUS_PENDING)
            .first()
        )
        if task is None:
            return None
        task.status = JobTask.STATUS_PROCESSING
        task.save(update_fields=["status", "updated_at"])
        return task


def run_worker_once() -> bool:
    """One pass of Moebooru's execute_all: ensure the recurring jobs,
    reset stale rows, then run every *due* pending job (newest first,
    ``JOB_SLEEP_SECONDS`` apart). Returns True when a job did real work —
    recurring singletons still sleeping (maintenance between runs, no
    queued batch upload) are left pending untouched and do NOT count,
    which is what lets the loop take its idle sleep.

    Two parity points versus a naive "claim the newest pending job"
    loop:

    * the pass iterates a *snapshot* of the pending rows (Moebooru
      builds the list once and iterates it): permanent jobs that go
      back to pending during the pass wait for the next pass (the 10 s
      idle sleep) — without the snapshot the pass would re-claim them
      and never terminate;
    * the whole queue drains each pass: with only one claim per pass,
      ``order(id: :desc)`` would keep picking the newer permanent job
      and starve the older one forever.
    """
    if not getattr(_loop_state, "recurring_seeded", False):
        _ensure_recurring_jobs()
    _reset_stale_processing()
    ran = False
    _loop_state.batch_stale_reset_done = False
    try:
        for row in (
            JobTask.objects.filter(status=JobTask.STATUS_PENDING)
            .order_by("-id")
            .values("id", "task_type", "data")
        ):
            if row["task_type"] in RECURRING_SINGLETONS:
                if row["task_type"] == "periodic_maintenance":
                    next_run = (row["data"] or {}).get("next_run")
                    if next_run and next_run > int(timezone.now().timestamp()):
                        continue
                else:  # upload_batch_posts
                    if not _loop_state.batch_stale_reset_done:
                        _reset_stale_batch_uploads()
                        _loop_state.batch_stale_reset_done = True
                    from booru_core.models import BatchUpload

                    if not BatchUpload.objects.filter(
                        status=BatchUpload.STATUS_PENDING, active=False
                    ).exists():
                        continue
            task = _claim_job(row["id"])
            if task is None:
                continue
            if execute_task(task):
                ran = True
                if row["task_type"] != "upload_batch_posts" and JOB_SLEEP_SECONDS > 0:
                    time.sleep(JOB_SLEEP_SECONDS)
    finally:
        _loop_state.batch_stale_reset_done = False
    return ran


def worker_loop() -> None:
    """The daemon-thread body (Moebooru ``execute_all``'s infinite loop).

    The thread's own database connection is closed on idle passes and
    after errors: a daemon thread has no request lifecycle to recycle
    it, so a socket that PostgreSQL drops (restart, idle timeout,
    network blip) — or a connection left behind by a failed pass — would
    otherwise be reused on the next pass and fail. ``connection.close()``
    is thread-local, so request-handling connections are untouched.
    """
    _loop_state.recurring_seeded = False
    while True:
        try:
            ran = run_worker_once()
            _loop_state.recurring_seeded = True
            if not ran:
                # idle pass: drop this thread's connection (a socket
                # PostgreSQL dropped would otherwise be reused on the
                # next pass) and rest
                connection.close()
                time.sleep(IDLE_SLEEP_SECONDS)
            # busy pass: loop straight into the next pass
        except Exception:  # noqa: BLE001 — the loop must survive anything
            _loop_state.recurring_seeded = False
            logger.exception("job task worker loop error")
            connection.close()
            time.sleep(IDLE_SLEEP_SECONDS)


def start_worker() -> None:
    """Start the worker thread once per process. Called from
    ``booru_core.apps.BooruCoreConfig.ready()`` when
    ``settings.JOB_TASK_WORKER_ENABLED`` is set (off under pytest)."""
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
    threading.Thread(target=worker_loop, name="job-task-worker", daemon=True).start()


def start_worker_if_enabled() -> None:
    if getattr(settings, "JOB_TASK_WORKER_ENABLED", True):
        start_worker()
