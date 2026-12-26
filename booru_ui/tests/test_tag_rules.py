"""
Tag alias + implication tests: rule engine, search/save integration,
and the /tag/alias/ + /tag/implication/ endpoints.
"""
from __future__ import annotations

from urllib.parse import unquote

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from booru_core.models import (
    LEVEL_MOD,
    Post,
    Tag,
    TagAlias,
    TagImplication,
)
from booru_core.search import SearchQuery
from booru_core.services import replace_post_tags, touch_tags
from booru_core.tag_rules import (
    TagRuleError,
    approve_tag_aliases,
    approve_tag_implication_ids,
    apply_tag_aliases,
    apply_tag_implications,
    canonicalize_tags,
    create_tag_alias,
    create_tag_implication,
)

User = get_user_model()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    return Client()


def _make_user(username: str, level: int = 20, client: Client | None = None):
    user = User.objects.create_user(username=username, password="testpass123")
    profile = user.profile
    profile.level = level
    profile.save(update_fields=["level"])
    user.profile = profile
    if client is not None:
        assert client.login(username=username, password="testpass123")
    return user


def _tagged_post(tags: list[str]) -> Post:
    post = Post.objects.create(
        md5=f"{Tag.objects.count() + 1:032x}",
        file_ext="jpg",
        file_size=1024,
        width=100,
        height=100,
        status=Post.STATUS_ACTIVE,
        cached_tags=" ".join(sorted(tags)),
        tag_array=sorted(tags),
    )
    touch_tags(tags, +1)
    return post


def _approve(alias: TagAlias) -> TagAlias:
    alias.is_pending = False
    alias.save(update_fields=["is_pending", "updated_at"])
    return alias


# ---------------------------------------------------------------------------
# rule engine — aliases
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_apply_tag_aliases_resolves_only_approved(db):
    u = _make_user("a1")
    a = create_tag_alias(u, "old_name", "new_name")
    assert a.is_pending
    # pending: no effect
    assert apply_tag_aliases(["old_name"]) == ["old_name"]
    _approve(a)
    assert apply_tag_aliases(["old_name", "other"]) == ["new_name", "other"]


@pytest.mark.django_db
def test_apply_tag_aliases_passthrough_and_empty(db):
    assert apply_tag_aliases([]) == []
    assert apply_tag_aliases(["solo"]) == ["solo"]


@pytest.mark.django_db
def test_apply_tag_implications_transitive(db):
    u = _make_user("i1")
    a = _approve(create_tag_alias(u, "miniskirt", "skirt"))
    assert a is not None
    _approve(create_tag_implication(u, "skirt", "female_clothes"))
    # alias first, then implication expansion
    assert canonicalize_tags(["miniskirt"]) == ["skirt", "female_clothes"]


@pytest.mark.django_db
def test_apply_tag_implications_chain_and_dedupe(db):
    u = _make_user("i2")
    _approve(create_tag_implication(u, "a", "b"))
    _approve(create_tag_implication(u, "b", "c"))
    out = apply_tag_implications(["a", "b"])
    # order-preserving, deduped, transitive
    assert out == ["a", "b", "c"]


@pytest.mark.django_db
def test_apply_tag_implications_ignore_pending(db):
    u = _make_user("i3")
    create_tag_implication(u, "x", "y")  # pending
    assert apply_tag_implications(["x"]) == ["x"]


# ---------------------------------------------------------------------------
# rule engine — creation validation
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_create_tag_alias_normalizes_and_pending(db):
    u = _make_user("c1")
    a = create_tag_alias(u, "  Old Name ", "new_name", "  because  ")
    assert a.name == "old_name"
    assert a.dest == "new_name"
    assert a.is_pending
    assert a.creator_id == u.id
    assert a.reason == "because"


@pytest.mark.django_db
def test_create_tag_alias_rejects_self_and_blank(db):
    u = _make_user("c2")
    with pytest.raises(TagRuleError):
        create_tag_alias(u, "same", "same")
    with pytest.raises(TagRuleError):
        create_tag_alias(u, "", "x")
    with pytest.raises(TagRuleError):
        create_tag_alias(u, "x", "   ")


@pytest.mark.django_db
def test_create_tag_alias_rejects_duplicate_source(db):
    u = _make_user("c3")
    create_tag_alias(u, "src", "dst")
    with pytest.raises(TagRuleError):
        create_tag_alias(u, "src", "other")


@pytest.mark.django_db
def test_create_tag_alias_rejects_source_equal_to_existing_dest(db):
    u = _make_user("c4")
    create_tag_alias(u, "aaa", "bbb")
    # making bbb (an existing destination) a new source would create a chain
    with pytest.raises(TagRuleError):
        create_tag_alias(u, "bbb", "ccc")


@pytest.mark.django_db
def test_create_tag_alias_rejects_dest_that_is_a_source(db):
    u = _make_user("c5")
    create_tag_alias(u, "aaa", "bbb")
    with pytest.raises(TagRuleError):
        create_tag_alias(u, "ccc", "aaa")


@pytest.mark.django_db
def test_create_tag_alias_allows_multiple_sources_same_dest(db):
    u = _make_user("c6")
    create_tag_alias(u, "s1", "common")
    create_tag_alias(u, "s2", "common")
    assert apply_tag_aliases([]) == []
    _approve(TagAlias.objects.get(name="s1"))
    _approve(TagAlias.objects.get(name="s2"))
    assert apply_tag_aliases(["s1", "s2"]) == ["common", "common"]


@pytest.mark.django_db
def test_create_tag_implication_basic(db):
    u = _make_user("i4")
    i = create_tag_implication(u, "miniskirt", "skirt", "is-a")
    assert i.predicate == "miniskirt"
    assert i.consequent == "skirt"
    assert i.is_pending


@pytest.mark.django_db
def test_create_tag_implication_rejects_dup_and_reverse(db):
    u = _make_user("i5")
    create_tag_implication(u, "p", "c")
    with pytest.raises(TagRuleError):
        create_tag_implication(u, "p", "c")
    with pytest.raises(TagRuleError):
        create_tag_implication(u, "c", "p")


@pytest.mark.django_db
def test_create_tag_implication_rejects_cycle(db):
    u = _make_user("i6")
    _approve(create_tag_implication(u, "a", "b"))
    _approve(create_tag_implication(u, "b", "c"))
    with pytest.raises(TagRuleError):
        create_tag_implication(u, "c", "a")


@pytest.mark.django_db
def test_create_tag_implication_rejects_self(db):
    u = _make_user("i7")
    with pytest.raises(TagRuleError):
        create_tag_implication(u, "same", "same")


# ---------------------------------------------------------------------------
# rule engine — approval re-tagging
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_approve_tag_alias_retags_posts_and_counters(db):
    u = _make_user("ap1")
    post = _tagged_post(["old_name", "other"])
    assert Tag.objects.get(name="old_name").post_count == 1
    a = create_tag_alias(u, "old_name", "new_name")
    approve_tag_aliases([a.id], u)
    post.refresh_from_db()
    assert post.tag_array == ["new_name", "other"]
    assert Tag.objects.get(name="new_name").post_count == 1
    assert Tag.objects.filter(name="old_name").first() is None or \
        Tag.objects.get(name="old_name").post_count == 0
    assert TagAlias.objects.get(id=a.id).is_pending is False


@pytest.mark.django_db
def test_approve_tag_implication_adds_implied_tags(db):
    u = _make_user("ap2")
    post = _tagged_post(["miniskirt"])
    i = create_tag_implication(u, "miniskirt", "skirt")
    approve_tag_implication_ids([i.id], u)
    post.refresh_from_db()
    assert set(post.tag_array) == {"miniskirt", "skirt"}
    assert Tag.objects.get(name="skirt").post_count == 1


@pytest.mark.django_db
def test_approve_tag_implication_transitive_on_retag(db):
    u = _make_user("ap3")
    _approve(create_tag_implication(u, "skirt", "clothes"))
    post = _tagged_post(["miniskirt"])
    i = create_tag_implication(u, "miniskirt", "skirt")
    approve_tag_implication_ids([i.id], u)
    post.refresh_from_db()
    assert set(post.tag_array) == {"miniskirt", "skirt", "clothes"}


# ---------------------------------------------------------------------------
# save-time integration
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_replace_post_tags_bakes_alias_and_implication(db):
    u = _make_user("sv1")
    _approve(create_tag_alias(u, "alias_src", "alias_dst"))
    _approve(create_tag_implication(u, "alias_dst", "implied"))
    post = _tagged_post(["base"])
    replace_post_tags(post, {"alias_src"}, set())
    post.refresh_from_db()
    assert set(post.tag_array) == {"base", "alias_dst", "implied"}
    assert Tag.objects.get(name="implied").post_count == 1


@pytest.mark.django_db
def test_replace_post_tags_counter_diff_with_implied(db):
    u = _make_user("sv2")
    _approve(create_tag_implication(u, "p1", "p2"))
    post = _tagged_post(["p1", "p2"])  # already implied
    before = Tag.objects.get(name="p2").post_count
    replace_post_tags(post, {"extra"}, set())
    post.refresh_from_db()
    assert set(post.tag_array) == {"p1", "p2", "extra"}
    # p2 was already present → counter must not double-count
    assert Tag.objects.get(name="p2").post_count == before
    assert Tag.objects.get(name="extra").post_count == 1


# ---------------------------------------------------------------------------
# search-time integration
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_search_resolves_alias_required(db):
    u = _make_user("sr1")
    _tagged_post(["new_name"])
    _approve(create_tag_alias(u, "old_name", "new_name"))
    sq = SearchQuery.parse("old_name")
    posts = list(sq.apply(Post.objects.all()))
    assert len(posts) == 1
    assert posts[0].tag_array == ["new_name"]


@pytest.mark.django_db
def test_search_resolves_alias_excluded(db):
    u = _make_user("sr2")
    _tagged_post(["new_name"])
    other = _tagged_post(["unrelated"])
    _approve(create_tag_alias(u, "old_name", "new_name"))
    sq = SearchQuery.parse("-old_name")
    posts = list(sq.apply(Post.objects.all()))
    assert [p.id for p in posts] == [other.id]


@pytest.mark.django_db
def test_search_does_not_expand_implications(db):
    u = _make_user("sr3")
    # a post carrying the consequent directly (not via implication at save)
    _tagged_post(["skirt"])
    _approve(create_tag_implication(u, "miniskirt", "skirt"))
    # searching the predicate should NOT surface the skirt-only post
    sq = SearchQuery.parse("miniskirt")
    assert list(sq.apply(Post.objects.all())) == []


@pytest.mark.django_db
def test_search_alias_pending_not_applied(db):
    u = _make_user("sr4")
    _tagged_post(["new_name"])
    create_tag_alias(u, "old_name", "new_name")  # pending
    sq = SearchQuery.parse("old_name")
    assert list(sq.apply(Post.objects.all())) == []


# ---------------------------------------------------------------------------
# views — alias index
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_alias_index_empty(client, db):
    html = client.get("/tag/alias/").content.decode()
    assert "No tag aliases" in html
    # Moebooru tag_alias/index.html.erb: no page heading, no sidebar
    assert "<h3>" not in html
    assert 'class="sidebar"' not in html


@pytest.mark.django_db
def test_alias_index_lists_pending_first_with_counts(client, db):
    u = _make_user("ai1", client=client)
    _tagged_post(["dst_tag"])
    approved = _approve(create_tag_alias(u, "aaa", "dst_tag"))
    pending = create_tag_alias(u, "zzz", "dst_tag")
    html = client.get("/tag/alias/").content.decode()
    # pending first (ordering -is_pending, name)
    assert html.index(pending.name) < html.index(approved.name)
    assert "pending-target" in html
    assert f'({Tag.objects.get(name="dst_tag").post_count})' in html


@pytest.mark.django_db
def test_alias_index_query_filters(client, db):
    u = _make_user("ai2", client=client)
    create_tag_alias(u, "matchme", "d1")
    create_tag_alias(u, "nomatch", "d2")
    html = client.get("/tag/alias/?query=matchme").content.decode()
    assert "matchme" in html
    assert "nomatch" not in html


@pytest.mark.django_db
def test_alias_index_paginates_twenty(client, db):
    u = _make_user("ai3", client=client)
    for i in range(25):
        create_tag_alias(u, f"page_{i:02d}", f"dst_{i:02d}")
    html = client.get("/tag/alias/").content.decode()
    assert "page=2" in html or "Next" in html
    html2 = client.get("/tag/alias/?page=2").content.decode()
    assert "page_24" in html2


# ---------------------------------------------------------------------------
# views — alias create
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_alias_create_requires_login(client, db):
    resp = client.post("/tag/alias/create/", {"tag_alias[name]": "a", "tag_alias[alias]": "b"})
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]


@pytest.mark.django_db
def test_alias_create_member_pending(client, db):
    u = _make_user("ac1", client=client)
    resp = client.post("/tag/alias/create/", {
        "tag_alias[name]": "src1", "tag_alias[alias]": "dst1",
        "tag_alias[reason]": "dup",
    })
    assert resp.status_code == 302
    assert "Tag alias created" in unquote(resp["Location"])
    a = TagAlias.objects.get(name="src1")
    assert a.is_pending and a.creator_id == u.id


@pytest.mark.django_db
def test_alias_create_validation_notice(client, db):
    u = _make_user("ac2", client=client)
    client.post("/tag/alias/create/", {"tag_alias[name]": "dup", "tag_alias[alias]": "x"})
    resp = client.post("/tag/alias/create/", {"tag_alias[name]": "dup", "tag_alias[alias]": "y"})
    assert "Error:" in unquote(resp["Location"])


# ---------------------------------------------------------------------------
# views — alias delete + approve permissions
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_alias_delete_creator_own_pending(client, db):
    u = _make_user("ad1", client=client)
    a = create_tag_alias(u, "mine", "dst")
    resp = client.post("/tag/alias/delete/", {"ids": [str(a.id)]})
    assert resp.status_code == 302
    assert not TagAlias.objects.filter(id=a.id).exists()


@pytest.mark.django_db
def test_alias_delete_non_creator_denied(client, db):
    u = _make_user("ad2")
    a = create_tag_alias(u, "theirs", "dst")
    other = _make_user("other", client=client)
    resp = client.post("/tag/alias/delete/", {"ids": [str(a.id)]})
    assert resp.status_code == 403
    assert other is not None
    assert TagAlias.objects.filter(id=a.id).exists()


@pytest.mark.django_db
def test_alias_delete_mod_allowed(client, db):
    u = _make_user("ad3")
    a = create_tag_alias(u, "x", "y")
    _make_user("mod", level=LEVEL_MOD, client=client)
    resp = client.post("/tag/alias/delete/", {"ids": [str(a.id)]})
    assert resp.status_code == 302
    assert not TagAlias.objects.filter(id=a.id).exists()


@pytest.mark.django_db
def test_alias_approve_mod_only_and_retags(client, db):
    u = _make_user("aa1")
    _tagged_post(["old_tag"])
    a = create_tag_alias(u, "old_tag", "new_tag")
    # non-mod denied
    _make_user("low", client=client)
    resp = client.post("/tag/alias/approve/", {"ids": [str(a.id)]})
    assert resp.status_code == 403
    # mod approves
    _make_user("mod", level=LEVEL_MOD, client=client)
    resp = client.post("/tag/alias/approve/", {"ids": [str(a.id)]})
    assert resp.status_code == 302
    assert TagAlias.objects.get(id=a.id).is_pending is False
    assert Post.objects.filter(tag_array__contains=["new_tag"]).count() == 1


# ---------------------------------------------------------------------------
# views — implication index / create / delete / approve
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_implication_index_lists(client, db):
    u = _make_user("ii1", client=client)
    i = create_tag_implication(u, "pred", "cons")
    html = client.get("/tag/implication/").content.decode()
    assert "pred" in html and "cons" in html
    assert f'value="{i.id}"' in html
    # Moebooru tag_implication/index.html.erb: no page heading, no sidebar
    assert "<h3>" not in html
    assert 'class="sidebar"' not in html


@pytest.mark.django_db
def test_implication_index_query(client, db):
    u = _make_user("ii2", client=client)
    create_tag_implication(u, "findme", "c")
    create_tag_implication(u, "p2", "hidden_tag")
    html = client.get("/tag/implication/?query=findme").content.decode()
    assert '<a href="/?tags=findme">findme</a>' in html
    assert '<a href="/?tags=hidden_tag">hidden_tag</a>' not in html


@pytest.mark.django_db
def test_implication_create_member_pending(client, db):
    u = _make_user("ic1", client=client)
    resp = client.post("/tag/implication/create/", {
        "tag_implication[predicate]": "p", "tag_implication[consequent]": "c",
    })
    assert resp.status_code == 302
    assert "Tag implication created" in unquote(resp["Location"])
    assert TagImplication.objects.get(predicate="p").is_pending


@pytest.mark.django_db
def test_implication_create_cycle_notice(client, db):
    u = _make_user("ic2", client=client)
    _approve(create_tag_implication(u, "a", "b"))
    _approve(create_tag_implication(u, "b", "c"))
    resp = client.post("/tag/implication/create/", {
        "tag_implication[predicate]": "c", "tag_implication[consequent]": "a",
    })
    assert "Error:" in unquote(resp["Location"])


@pytest.mark.django_db
def test_implication_approve_mod_only_and_retags(client, db):
    u = _make_user("ia1")
    _tagged_post(["miniskirt"])
    i = create_tag_implication(u, "miniskirt", "skirt")
    _make_user("low", client=client)
    resp = client.post("/tag/implication/approve/", {"ids": [str(i.id)]})
    assert resp.status_code == 403
    _make_user("mod", level=LEVEL_MOD, client=client)
    resp = client.post("/tag/implication/approve/", {"ids": [str(i.id)]})
    assert resp.status_code == 302
    assert TagImplication.objects.get(id=i.id).is_pending is False
    assert Post.objects.filter(tag_array__overlap=["skirt"]).count() == 1


# ---------------------------------------------------------------------------
# nav + help
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_tags_submenu_has_alias_and_implication_links(client, db):
    html = client.get("/tag/").content.decode()
    assert '<a href="/tag/alias/">Aliases</a>' in html
    assert '<a href="/tag/implication/">Implications</a>' in html


@pytest.mark.django_db
def test_help_pages_render(client, db):
    h1 = client.get("/help/alias").content.decode()
    h2 = client.get("/help/implication").content.decode()
    assert "Help: Tag Aliases" in h1
    assert "Help: Tag Implications" in h2


# ---------------------------------------------------------------------------
# approval chunking (large-archive safety: one short transaction per
# RETAG_CHUNK_SIZE posts instead of one giant transaction)
# ---------------------------------------------------------------------------

def _bulk_tagged_posts(tag: str, n: int) -> list:
    import uuid

    posts = []
    for _ in range(n):
        posts.append(Post.objects.create(
            md5=uuid.uuid4().hex,
            file_ext="jpg",
            file_size=1024,
            width=100,
            height=100,
            status=Post.STATUS_ACTIVE,
            cached_tags=tag,
            tag_array=[tag],
        ))
    touch_tags([tag], n)
    return posts


@pytest.mark.django_db
def test_approve_alias_chunks_cover_all_posts(monkeypatch, db):
    """With the chunk size forced below the post count, the sweep must
    still retag every post (cursor forward progress, no stragglers) and
    keep the tag counter cache exact."""
    import booru_core.tag_rules as tr

    monkeypatch.setattr(tr, "RETAG_CHUNK_SIZE", 2)
    u = _make_user("chunk_alias")
    posts = _bulk_tagged_posts("src_tag", 5)
    alias = create_tag_alias(u, "src_tag", "dst_tag")

    assert approve_tag_aliases([alias.id], u) == 1
    assert TagAlias.objects.get(id=alias.id).is_pending is False
    for p in Post.objects.filter(id__in=[p.id for p in posts]):
        assert "dst_tag" in p.tag_array
        assert "src_tag" not in p.tag_array
    assert Tag.objects.get(name="src_tag").post_count == 0
    assert Tag.objects.get(name="dst_tag").post_count == 5


@pytest.mark.django_db
def test_approve_implication_chunks_terminate_with_trigger_tag_kept(monkeypatch, db):
    """Implication re-tags keep the predicate tag, so posts keep matching
    the sweep filter — the id cursor must guarantee termination."""
    import booru_core.tag_rules as tr

    monkeypatch.setattr(tr, "RETAG_CHUNK_SIZE", 2)
    u = _make_user("chunk_impl")
    posts = _bulk_tagged_posts("pred_tag", 5)
    impl = create_tag_implication(u, "pred_tag", "conseq_tag")

    assert approve_tag_implication_ids([impl.id], u) == 1
    assert TagImplication.objects.get(id=impl.id).is_pending is False
    for p in Post.objects.filter(id__in=[p.id for p in posts]):
        assert "pred_tag" in p.tag_array  # predicate kept
        assert "conseq_tag" in p.tag_array  # consequent added
    assert Tag.objects.get(name="conseq_tag").post_count == 5
