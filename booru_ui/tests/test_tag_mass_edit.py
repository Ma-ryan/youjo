"""
Tag mass edit tests: the /tag/mass_edit/ page + /tag/edit_preview/
fragment (mod+), the Tag.mass_edit sweep (booru_core.tag_rules.mass_tag_edit)
and the mass_tag_edit job task executor.
"""
from __future__ import annotations

import uuid
from urllib.parse import unquote

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core import jobs
from booru_core.models import (
    LEVEL_MOD,
    JobTask,
    Post,
    PostHistory,
    Tag,
    TagAlias,
    TagImplication,
)
from booru_core.tag_rules import mass_tag_edit

User = get_user_model()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    return Client()


def _make_user(username: str, level: int, client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    profile = user.profile
    profile.level = level
    profile.save(update_fields=["level"])
    user.profile = profile
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


def _post(tags: list[str], *, status: str = Post.STATUS_ACTIVE,
          score: int = 0, shown: bool = True) -> Post:
    return Post.objects.create(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=1024,
        width=100,
        height=100,
        status=status,
        score=score,
        is_shown_in_index=shown,
        cached_tags=" ".join(sorted(tags)),
        tag_array=sorted(tags),
    )


def _approved_alias(src: str, dest: str) -> TagAlias:
    return TagAlias.objects.create(name=src, dest=dest, is_pending=False)


def _approved_implication(predicate: str, consequent: str) -> TagImplication:
    return TagImplication.objects.create(
        predicate=predicate, consequent=consequent, is_pending=False
    )


# ---------------------------------------------------------------------------
# core sweep (Moebooru Tag.mass_edit)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_mass_edit_removes_start_and_adds_result(db):
    mod = _make_user("mod", LEVEL_MOD)
    match1 = _post(["a", "keep"])
    match2 = _post(["a", "b"])
    nomatch = _post(["c"])

    changed = mass_tag_edit("a", "d", updater=mod)

    assert changed == 2
    match1.refresh_from_db()
    match2.refresh_from_db()
    nomatch.refresh_from_db()
    assert match1.tag_array == ["d", "keep"]
    assert match2.tag_array == ["b", "d"]
    assert nomatch.tag_array == ["c"]


@pytest.mark.django_db
def test_mass_edit_writes_while_holding_chunk_row_locks(db, monkeypatch):
    """Regression: the sweep used to fetch the chunk in one atomic block
    and write it in a SECOND — the first commit released the FOR UPDATE
    locks before the writes, so a concurrent tag edit could slip into the
    gap and be clobbered (lost update + tag counter drift).

    Assert the invariant with no timing dependence: the savepoint (i.e.
    the transaction) the chunk is SELECT … FOR UPDATE'd inside must still
    be open when the sweep writes that chunk. If the fetch block had
    committed first, its savepoint would be gone and a different one
    would be open at write time."""
    import booru_core.tag_rules as tag_rules
    from django.db import connection
    from django.db.models.query import QuerySet

    mod = _make_user("mod", LEVEL_MOD)
    target = _post(["a", "keep"])
    # chronological mix of ("fetch", sps) / ("write", sps) — the sweep
    # fetches a trailing empty chunk after the last write, so events must
    # be paired by order, not by index
    events: list[tuple] = []

    orig_sfu = QuerySet.select_for_update

    def _sfu_spy(self, *args, **kwargs):
        qs = orig_sfu(self, *args, **kwargs)
        events.append(("fetch", tuple(connection.savepoint_ids)))
        return qs

    orig_ret = tag_rules._apply_retag_chunk

    def _ret_spy(posts, transform):
        events.append(("write", tuple(connection.savepoint_ids)))
        return orig_ret(posts, transform)

    monkeypatch.setattr(QuerySet, "select_for_update", _sfu_spy)
    monkeypatch.setattr(tag_rules, "_apply_retag_chunk", _ret_spy)

    changed = mass_tag_edit("a", "d", updater=mod)

    assert changed == 1
    target.refresh_from_db()
    assert target.tag_array == ["d", "keep"]
    assert any(k == "write" for k, _ in events), "the sweep never wrote"
    last_fetch: tuple | None = None
    for kind, sps in events:
        if kind == "fetch":
            last_fetch = sps
        else:
            assert last_fetch is not None
            # the innermost savepoint open at fetch time must still be
            # open at write time — the same transaction holds the FOR
            # UPDATE locks and does the writes
            assert last_fetch[-1] in sps, (
                f"the chunk was locked in savepoint {last_fetch[-1]!r} but "
                f"written in {sps!r} — the fetch committed before the "
                "write, so a concurrent tag edit could clobber the sweep"
            )


@pytest.mark.django_db
def test_mass_edit_syncs_counters_set_based(db):
    """Regression: the old sweep paid ~7–8 round-trips per post inside the
    chunk's FOR UPDATE lock window (post UPDATE + two touch_tags calls,
    each a count snapshot / row creation / counter UPDATE / occasional
    version bump). The counter-cache sync must stay a small constant
    number of queries whatever the chunk holds."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from booru_core.models import Tag, TagDataVersion

    mod = _make_user("mod", LEVEL_MOD)
    n = 40
    [_post(["a", "keep"]) for _ in range(n)]
    version_before = TagDataVersion.current_version()

    with CaptureQueriesContext(connection) as ctx:
        changed = mass_tag_edit("a", "d", updater=mod)

    assert changed == n
    total = len(ctx.captured_queries)
    # the per-post path was ~7 × n (≈280 for n=40); set-based is single
    # digit regardless of chunk size
    assert total <= 15, [q["sql"] for q in ctx.captured_queries]
    counter_updates = [
        q["sql"] for q in ctx.captured_queries
        if q["sql"].lstrip().upper().startswith("UPDATE")
        and "post_count" in q["sql"]
    ]
    # exactly ONE counter-cache UPDATE for the whole chunk (the CASE),
    # not one per post
    assert len(counter_updates) == 1, counter_updates
    # counters + completion-blob membership correct
    assert Tag.objects.get(name="a").post_count == 0
    assert Tag.objects.get(name="d").post_count == n
    # 'a' left the positive set and 'd' entered it → one bump
    assert TagDataVersion.current_version() == version_before + 1


@pytest.mark.django_db
def test_mass_edit_start_metatags_only_affect_matching(db):
    mod = _make_user("mod", LEVEL_MOD)
    low = _post(["x"], score=5)
    high = _post(["x"], score=20)

    changed = mass_tag_edit("x score:15..", "d", updater=mod)

    assert changed == 1
    low.refresh_from_db()
    high.refresh_from_db()
    assert low.tag_array == ["x"]
    # the start tag itself is removed, the result tag added
    assert high.tag_array == ["d"]
    # metatags are stripped, never stored as tags
    assert not Tag.objects.filter(name__startswith="score:").exists()


@pytest.mark.django_db
def test_mass_edit_expands_aliases_on_both_sides(db):
    mod = _make_user("mod", LEVEL_MOD)
    _approved_alias("a", "b")
    # start side: the aliased source matches + removes the destination tag
    via_start = _post(["b", "keep1"])
    # result side: the aliased source is stored under the destination tag
    via_result = _post(["keep2"])

    mass_tag_edit("a", "c", updater=mod)
    mass_tag_edit("keep2", "a", updater=mod)

    via_start.refresh_from_db()
    via_result.refresh_from_db()
    assert via_start.tag_array == ["c", "keep1"]
    assert via_result.tag_array == ["b"]


@pytest.mark.django_db
def test_mass_edit_canonicalizes_result_with_implications(db):
    mod = _make_user("mod", LEVEL_MOD)
    _approved_implication("b", "c")
    post = _post(["keep"])

    changed = mass_tag_edit("keep", "b", updater=mod)

    assert changed == 1
    post.refresh_from_db()
    # the start tag is removed, the implied tag is baked in
    assert post.tag_array == ["b", "c"]


@pytest.mark.django_db
def test_mass_edit_writes_history_for_changed_posts(db):
    mod = _make_user("mod", LEVEL_MOD)
    changed = _post(["a", "keep"])
    nomatch = _post(["c"])

    mass_tag_edit("a", "d", updater=mod)

    rows = PostHistory.objects.filter(post=changed)
    assert rows.count() == 1
    row = rows.get()
    assert row.user_id == mod.id
    assert row.tags == "d keep"
    assert row.tags_previous == "a keep"
    assert not PostHistory.objects.filter(post=nomatch).exists()


@pytest.mark.django_db
def test_mass_edit_default_scope_is_active_and_pending_shown(db):
    mod = _make_user("mod", LEVEL_MOD)
    active = _post(["a"])
    pending = _post(["a"], status=Post.STATUS_PENDING)
    deleted = _post(["a"], status=Post.STATUS_DELETED)
    hidden = _post(["h"], shown=False)

    changed = mass_tag_edit("a", "d", updater=mod)

    assert changed == 2
    for post in (active, pending, deleted, hidden):
        post.refresh_from_db()
    assert active.tag_array == ["d"]
    assert pending.tag_array == ["d"]
    assert deleted.tag_array == ["a"]
    assert hidden.tag_array == ["h"]
    # explicit metatags widen the scope
    assert mass_tag_edit("status:deleted a", "d", updater=mod) == 1
    deleted.refresh_from_db()
    assert deleted.tag_array == ["d"]
    # (bare rating-shortcut tokens like "e" are metatags, not tags —
    # Tag.scan_tags parity, see _TAG_METATAG_RE)
    assert mass_tag_edit("shown:all h", "zz", updater=mod) == 1
    hidden.refresh_from_db()
    assert hidden.tag_array == ["zz"]


@pytest.mark.django_db
def test_mass_edit_no_op_change_writes_nothing(db):
    mod = _make_user("mod", LEVEL_MOD)
    post = _post(["a", "keep"])

    assert mass_tag_edit("a", "a", updater=mod) == 0
    post.refresh_from_db()
    assert post.tag_array == ["a", "keep"]
    assert not PostHistory.objects.filter(post=post).exists()


@pytest.mark.django_db
def test_mass_edit_chunks_and_terminates_when_result_keeps_start(monkeypatch, db):
    import booru_core.tag_rules as tag_rules

    monkeypatch.setattr(tag_rules, "RETAG_CHUNK_SIZE", 2)
    mod = _make_user("mod", LEVEL_MOD)
    posts = [_post(["a", "t"]) for _ in range(3)]

    # the result re-adds the start tag, so every chunk re-matches — the id
    # cursor must still drive the sweep to termination
    changed = mass_tag_edit("a", "b a", updater=mod)

    assert changed == 3
    for post in posts:
        post.refresh_from_db()
        assert post.tag_array == ["a", "b", "t"]


# ---------------------------------------------------------------------------
# the /tag/mass_edit/ page (Moebooru tag#mass_edit, mod+)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_mass_edit_page_requires_mod(client, db):
    assert client.get("/tag/mass_edit/").status_code == 302  # anonymous → login
    _make_user("member", 20, client=client)
    resp = client.get("/tag/mass_edit/")
    assert resp.status_code == 403
    assert b"Access denied." in resp.content


@pytest.mark.django_db
def test_mass_edit_page_renders_form(client, db):
    _make_user("mod", LEVEL_MOD, client=client)
    resp = client.get("/tag/mass_edit/")

    assert resp.status_code == 200
    for fragment in (
        b"Tag Mass Edit",
        b'action="/tag/mass_edit/"',
        b'name="start"',
        b'name="result"',
        b'id="preview-btn"',
        b"/tag/alias/",
        b"/tag/implication/",
    ):
        assert fragment in resp.content


@pytest.mark.django_db
def test_mass_edit_post_missing_start_renders_424(client, db):
    _make_user("mod", LEVEL_MOD, client=client)
    resp = client.post(
        "/tag/mass_edit/", {"start": "   ", "result": "d e"}
    )

    assert resp.status_code == 424
    assert b"Start tag missing" in resp.content
    # the form re-renders with the values preserved
    assert b'value="d e"' in resp.content
    assert not JobTask.objects.filter(task_type="mass_tag_edit").exists()


@pytest.mark.django_db
def test_mass_edit_post_queues_job_and_redirects(client, db):
    mod = _make_user("mod", LEVEL_MOD, client=client)
    resp = client.post(
        "/tag/mass_edit/", {"start": "a b", "result": "c d"}
    )

    assert resp.status_code == 302
    assert (
        unquote(resp.url) == "/job_task/?notice=Mass tag edit job created"
    )
    task = JobTask.objects.get(task_type="mass_tag_edit")
    assert task.task_type == "mass_tag_edit"
    assert task.status == JobTask.STATUS_PENDING
    assert task.data == {
        "start_tags": "a b",
        "result_tags": "c d",
        "updater_id": mod.id,
    }


# ---------------------------------------------------------------------------
# the /tag/edit_preview/ fragment (Moebooru tag#edit_preview, mod+)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_edit_preview_requires_mod(client, db):
    assert client.get("/tag/edit_preview/").status_code == 302
    _make_user("member", 20, client=client)
    assert client.get("/tag/edit_preview/").status_code == 403


@pytest.mark.django_db
def test_edit_preview_lists_matching_posts_without_layout(client, db):
    _make_user("mod", LEVEL_MOD, client=client)
    post = _post(["x", "y"])
    _post(["z"])

    resp = client.get("/tag/edit_preview/", {"tags": "x"})

    assert resp.status_code == 200
    # a bare fragment: no base layout
    assert b"<html" not in resp.content
    assert f'<a href="/post/{post.id}/"'.encode() in resp.content
    assert b"x y" in resp.content
    assert b"No posts found" not in resp.content


@pytest.mark.django_db
def test_edit_preview_empty_for_blank_or_invalid_query(client, db):
    _make_user("mod", LEVEL_MOD, client=client)
    _post(["x"])

    assert b"No posts found" in client.get(
        "/tag/edit_preview/", {"tags": ""}
    ).content
    assert b"No posts found" in client.get(
        "/tag/edit_preview/", {"tags": "score:abc"}
    ).content
    assert b"No posts found" in client.get(
        "/tag/edit_preview/", {"tags": "nomatch"}
    ).content


@pytest.mark.django_db
def test_edit_preview_caps_at_500_posts(client, db):
    _make_user("mod", LEVEL_MOD, client=client)
    for _ in range(501):
        _post(["x"])

    resp = client.get("/tag/edit_preview/", {"tags": "x"})

    assert resp.status_code == 200
    assert resp.content.count(b'<a href="/post/') == 500


@pytest.mark.django_db
def test_edit_preview_excludes_deleted_by_default(client, db):
    _make_user("mod", LEVEL_MOD, client=client)
    _post(["x"])
    _post(["x"], status=Post.STATUS_DELETED)

    resp = client.get("/tag/edit_preview/", {"tags": "x"})

    assert resp.content.count(b'<a href="/post/') == 1


# ---------------------------------------------------------------------------
# the job task executor (Moebooru JobTask#execute_mass_tag_edit)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_job_executes_mass_edit_with_updater(db):
    mod = _make_user("mod", LEVEL_MOD)
    post = _post(["a", "keep"])
    task = JobTask.objects.create(
        task_type="mass_tag_edit",
        data={"start_tags": "a", "result_tags": "d", "updater_id": mod.id},
    )

    jobs.execute_task(task)
    task.refresh_from_db()

    assert task.status == JobTask.STATUS_FINISHED
    assert task.status_message == ""
    post.refresh_from_db()
    assert post.tag_array == ["d", "keep"]
    row = PostHistory.objects.get(post=post)
    assert row.user_id == mod.id
    assert row.tags_previous == "a keep"
    assert row.tags == "d keep"


@pytest.mark.django_db
def test_job_missing_updater_degrades_to_anonymous_history(db):
    post = _post(["a"])
    task = JobTask.objects.create(
        task_type="mass_tag_edit",
        data={"start_tags": "a", "result_tags": "d", "updater_id": 99999},
    )

    jobs.execute_task(task)
    task.refresh_from_db()

    assert task.status == JobTask.STATUS_FINISHED
    row = PostHistory.objects.get(post=post)
    assert row.user is None


@pytest.mark.django_db
def test_pretty_data_mass_tag_edit(db):
    task = JobTask.objects.create(
        task_type="mass_tag_edit",
        data={"start_tags": "a b", "result_tags": "c d", "updater_id": 1},
    )

    assert jobs.pretty_data(task) == "start:a b result:c d"


@pytest.mark.django_db
def test_mass_edit_start_query_operators_not_stripped(db):
    """The start tag set comes from the parsed SEARCH query's required
    tags — search operators in the start query (``width:>100``) must
    never be normalised into literal tags and stripped from the matched
    posts. The old ``parse_tag_string(start_query)`` path (the UPLOAD
    parser) turned ``width:>100`` into the literal tag ``width_100`` —
    a post that merely stored that tag had it deleted as a side effect
    (and ``-excluded``/``~optional`` terms the same way)."""
    mod = _make_user("massop", LEVEL_MOD)
    post = Post.objects.create(
        md5=uuid.uuid4().hex,
        file_ext="jpg",
        file_size=1024,
        width=200,
        height=200,
        status=Post.STATUS_ACTIVE,
        is_shown_in_index=True,
        cached_tags="foo width_100",
        tag_array=["foo", "width_100"],
    )

    assert mass_tag_edit("foo width:>100", "newtag", mod) == 1
    post.refresh_from_db()
    # the required tag is stripped, the result tag added...
    assert "foo" not in post.tag_array
    assert "newtag" in post.tag_array
    # ...and the search operator did not become a literal tag to strip
    assert "width_100" in post.tag_array
