"""
HTML UI contract tests: the web index honours the same deleted bypass as
the JSON API — an explicit ``id:`` form or a ``deleted:``/``status:deleted``
query surfaces deleted posts, while the default index keeps them hidden.
"""
from __future__ import annotations

import re

import pytest
from django.test import Client

from booru_core.models import Post


@pytest.fixture
def client():
    return Client()


def _member(client, username="tester", level=20):
    """Create + log in an account at the given level; returns the user."""
    from django.contrib.auth import get_user_model

    from booru_core.models import UserProfile

    User = get_user_model()
    user = User.objects.create_user(username=username, password="testpass123")
    profile = UserProfile.objects.get(user=user)
    profile.level = level
    profile.save(update_fields=["level"])
    assert client.login(username=username, password="testpass123")
    return user


def _delete_one_post() -> Post:
    p = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    p.status = Post.STATUS_DELETED
    p.save(update_fields=["status"])
    return p


@pytest.mark.django_db
def test_index_hides_deleted_by_default(client, seed_posts):
    p = _delete_one_post()

    resp = client.get("/", {"limit": 100})
    assert resp.status_code == 200
    assert f"/post/{p.id}/" not in resp.content.decode()


def test_index_next_link_at_exact_multiple_of_page_size(client, post_factory):
    """page_items fetches ``limit + 1`` rows and drops the spare: a full
    page is not the end of the list, so the Next link must survive exact
    multiples of the page size (previously a full page read as "last
    page" — a dead Next link)."""
    for _ in range(5):
        post_factory()
    html = client.get("/", {"limit": 5}).content.decode()
    assert '<a class="next_page"' not in html
    post_factory()
    html = client.get("/", {"limit": 5}).content.decode()
    assert '<a class="next_page"' in html
    assert 'class="arrow' not in html


@pytest.mark.django_db
def test_index_shows_deleted_via_id_query(client, seed_posts):
    p = _delete_one_post()

    resp = client.get("/", {"tags": f"id:{p.id}"})
    assert resp.status_code == 200
    assert f"/post/{p.id}/" in resp.content.decode()


@pytest.mark.django_db
def test_index_shows_deleted_via_status_query(client, seed_posts):
    p = _delete_one_post()

    resp = client.get("/", {"tags": "status:deleted"})
    assert resp.status_code == 200
    assert f"/post/{p.id}/" in resp.content.decode()


@pytest.mark.django_db
def test_index_shows_deleted_via_deleted_metatag(client, seed_posts):
    p = _delete_one_post()

    resp = client.get("/", {"tags": "deleted:true"})
    assert resp.status_code == 200
    assert f"/post/{p.id}/" in resp.content.decode()


# ---------------------------------------------------------------------------
# Static serving & Moebooru theme
# ---------------------------------------------------------------------------
def _body(resp) -> str:
    # WhiteNoise serves via streaming responses
    if hasattr(resp, "streaming_content"):
        return b"".join(resp.streaming_content).decode()
    return resp.content.decode()


def test_static_css_served(client):
    """WhiteNoise serves the stylesheet under the ASGI stack (no Nginx)."""
    resp = client.get("/static/booru_ui/css/style.css")
    assert resp.status_code == 200
    assert "text/css" in resp["Content-Type"]
    body = _body(resp)
    assert "background: #222" in body
    assert "a.directlink" in body
    assert "#ee8887" in body


def test_static_js_served(client):
    resp = client.get("/static/booru_ui/js/main.js")
    assert resp.status_code == 200
    assert "javascript" in resp["Content-Type"]
    assert "keydown" in _body(resp)


@pytest.mark.django_db
def test_index_theme_structure(client, seed_posts):
    """The index renders the authentic two-column Moebooru layout
    (layouts/default.html.erb: #header > #title + #main-menu,
    #post-list > .sidebar + .content, div.footer > #subnavbar)."""
    resp = client.get("/", {"limit": 10})
    assert resp.status_code == 200
    html = resp.content.decode()
    # stylesheet + script hooks (manifest storage may hash the filenames)
    assert "{% static %}" not in html
    assert "/static/booru_ui/css/style" in html
    assert "/static/booru_ui/js/main" in html
    # header: logo image + main menu with submenu markers
    assert 'id="logo"' in html
    assert 'id="main-menu"' in html
    for tab in ("Posts", "Comments", "Notes", "Artists", "Tags", "Pools", "Wiki", "Help"):
        assert f">{tab}</a>" in html, tab
    # the Wiki tab opens the help:home wiki page (Moebooru/Danbooru parity)
    assert '<a href="/wiki/show/?title=help%3Ahome">Wiki</a>' in html
    # no central search bar — search lives in the sidebar
    assert 'class="search-form"' not in html
    # sidebar: search widget + <h5>Tags</h5> flat list (post/_tags.html.erb)
    assert "search-box" in html
    assert "<h5>Search</h5>" in html
    assert "<h5>Tags</h5>" in html
    assert 'id="tag-sidebar"' in html
    # ?-wiki link (Moebooru tag_links: direct li child, artist tags point at
    # the artist page) + the name link as a direct li child (coloured by
    # .tag-type-* > a) + the post count
    import re as _re
    assert _re.search(
        r'<a href="/(?:wiki/show/\?title=|artist/show/\?name=)[^"]+">\?</a>', html
    ), "missing tag-sidebar ? link"
    assert _re.search(
        r'<li class="tag-type-\w+">.*?<a href="/\?tags=[^"]+">[^<]+</a>'
        r'\s*<span class="post-count">\d+</span>',
        html,
        re.S,
    ), "name link must be a direct li child"
    assert "post-count" in html
    # post grid: Moebooru ul#post-list-posts with directlink bars
    assert 'id="post-list-posts"' in html
    assert 'style="width: 160px;"' in html
    assert 'class="inner" style="width: 150px; height: 150px;"' in html
    assert 'class="thumb"' in html
    assert 'class="preview"' in html
    assert "directlink " in html
    assert "directlink-res" in html
    assert "directlink-info" in html
    # no "Post Index" page head — the grid starts right under the header
    assert "Post Index" not in html
    # footer subnavbar row (post/_footer.html.erb)
    assert 'id="subnavbar"' in html
    assert "Image Search" in html
    assert "Random" in html


@pytest.mark.django_db
def test_sidebar_sorted_by_tag_type(client, seed_posts):
    """Empty-query sidebar: flat list sorted Moebooru-style
    Artist -> Circle -> Copyright -> Character -> General -> Faults."""
    import re

    resp = client.get("/", {"limit": 10})
    html = resp.content.decode()
    classes = re.findall(r'<li class="(tag-type-\w+)">', html)
    assert classes, "sidebar tag list is empty"
    order = {
        "tag-type-artist": 0,
        "tag-type-circle": 1,
        "tag-type-copyright": 2,
        "tag-type-character": 3,
        "tag-type-general": 4,
        "tag-type-faults": 5,
    }
    ranks = [order[c] for c in classes]
    assert ranks == sorted(ranks), f"sidebar not in type order: {classes}"
    assert len(classes) <= 25
    # each row: ? wiki link, tag-name link (direct li child), count —
    # Moebooru TagHelper#tag_links markup
    assert re.search(
        r'<li class="tag-type-\w+">\s*'
        r'<a href="/(?:wiki/show/\?title=|artist/show/\?name=)[^"]+">\?</a>\s*'
        r'<a href="/\?tags=[^"]+">[^<]+</a>\s*'
        r'<span class="post-count">\d+</span>',
        html,
    ), "sidebar row format mismatch"


@pytest.mark.django_db
def test_sidebar_shows_query_tags(client, seed_posts):
    """Non-empty query sidebar: the query's own tags (excluded first)."""
    resp = client.get("/", {"tags": "1girl -solo"})
    html = resp.content.decode()
    assert 'href="/?tags=1girl"' in html
    assert 'href="/?tags=-solo"' in html
    # excluded tag row precedes included rows
    assert html.index('-solo') < html.index('href="/?tags=1girl"')


@pytest.mark.django_db
def test_post_grid_directlink_details(client, seed_posts):
    """Each li carries the post anchor, 150px thumbnail box and a directlink
    bar with the star info span and a W x H resolution span
    (PostHelper#print_preview)."""
    import re

    resp = client.get("/", {"limit": 5})
    html = resp.content.decode()
    ids = re.findall(r'<li style="width: 160px;" id="(p\d+)"', html)
    assert ids, "no post-list li items found"
    for pid in ids:
        m = re.search(
            r'<li style="width: 160px;" id="%s"[^>]*>(.*?)</li>' % pid, html, re.S
        )
        assert m, pid
        block = m.group(1)
        assert f'<a class="thumb" href="/post/{pid[1:]}/">' in block
        assert f'class="directlink ' in block
        assert "directlink-info" in block and "directlink-res" in block
        assert re.search(r">\d+ x \d+<", block), "missing W x H directlink-res"


@pytest.mark.django_db
def test_post_grid_thumb_uses_preview_box(client, post_factory):
    """PostHelper#print_preview sizes the grid img from
    preview_dimensions (the 150x150 box), not raw_preview_dimensions —
    otherwise a 300px preview overflows the 150px .inner box and renders
    as a zoomed-in crop."""
    p = post_factory(
        preview_width=150, preview_height=100,
        actual_preview_width=300, actual_preview_height=200,
    )
    resp = client.get("/", {"limit": 5})
    html = resp.content.decode()
    m = re.search(r'<li style="width: 160px;" id="p%d".*?</li>' % p.id,
                  html, re.S)
    assert m, "post not in grid"
    img = re.search(r"<img src=\"[^\"]*\" class=\"preview\"[^>]*>", m.group(0))
    assert img
    tag = img.group(0)
    # the 150px grid box dims, not the 300px file dims
    assert 'width="150"' in tag and 'height="100"' in tag
    assert 'width="300"' not in tag and 'height="200"' not in tag


@pytest.mark.django_db
def test_index_pager_numbered(client, seed_posts):
    """Moebooru will_paginate markup: ← Previous … 1 [2] 3 4 5 … N-1 N … Next →.
    Current page is a bare <em class="current">, prev/next and page links are
    boxed <a> without the legacy borderless ``arrow`` class."""
    resp = client.get("/", {"limit": 24, "page": 2})
    assert resp.status_code == 200
    html = resp.content.decode()
    assert 'id="paginator"' in html
    assert '<a class="previous_page" aria-label="Previous page" rel="prev"' in html
    assert "&#8592; Previous</a>" in html
    assert '<a class="next_page" aria-label="Next page" rel="next"' in html
    assert "Next &#8594;</a>" in html
    assert 'class="arrow' not in html
    # current page rendered as em.current (will_paginate), not a link
    assert re.search(
        r'<em class="current" aria-label="Page 2" aria-current="page">2</em>',
        html,
    )
    # first page, 5-page inner window (1..5), an ellipsis, last two
    assert 'aria-label="Page 1" rel="prev" href="/?limit=24&amp;page=1">1</a>' in html
    assert 'class="gap"' in html
    nums = [
        int(n)
        for n in re.findall(r'<a aria-label="Page (\d+)"[^>]*>\1</a>', html)
    ]
    assert nums[:4] == [1, 3, 4, 5]
    # the last two pages are always shown, adjacent to each other
    assert len(nums) >= 6 and nums[-1] > 5 and nums[-2] == nums[-1] - 1


@pytest.mark.django_db
def test_section_stubs_render(client, seed_posts):
    # /similar/ is a real page now (image search; test_similar.py) — the
    # legacy path 302s to /post/similar/
    for path, title in (("/comment/", "Comments"), ("/pool/", "Pools"),
                        ("/history/", "History")):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert title in resp.content.decode()


@pytest.mark.django_db
def test_post_detail_structure(client, seed_posts):
    """yande.re show page (post/show.html.erb): sidebar
    Search/Tags/Statistics/Options/Related Posts + #right-col image with
    Edit | Respond footer, hidden #edit table.form, #comments response-list."""
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    resp = client.get(f"/post/{post.id}/")
    assert resp.status_code == 200
    html = resp.content.decode()
    # Moebooru html_title: "title_tags | #id" — a SINGLE hash (the
    # source's `##{` is literal # + interpolation), space-separated tags
    assert f"| #{post.id}" in html
    assert f"##{post.id}" not in html
    # black show-page backdrop class on <html> (.action-post-show > body);
    # anonymous (no advanced editing) gets the Moebooru hide class
    assert "action-post-show" in html
    assert "hide-advanced-editing" in html
    # sidebar panels (h5 headers, moebooru style)
    assert "<h5>Statistics</h5>" in html
    assert "<h5>Options</h5>" in html
    assert "<h5>Related Posts</h5>" in html
    assert 'id="stats"' in html
    assert f"Id: {post.id}" in html
    # Moebooru Post#image?: the Size line is raster-only
    if post.file_ext.lower() in ("jpg", "jpeg", "gif", "png", "webp"):
        assert f"Size: {post.width}x{post.height}" in html
    # Moebooru posted line: relative time + date: search link + uploader
    assert 'Posted: <a title="' in html
    assert 'href="/?tags=date:' in html
    assert "ago</a> by " in html
    if post.source and post.source[:4] == "http":
        # Moebooru: scheme stripped, first 20 chars + "...", linked to
        # normalized_source (http(s) sources pass through unchanged).
        import re as _re

        display = _re.sub(r"\Ahttps?://", "", post.source)[:20]
        assert (
            f'Source: <a href="{post.source}" rel="nofollow noopener noreferrer" '
            f'target="_blank">{display}...</a>' in html
        )
    # Options panel: the Moebooru favourites <li> pair (always rendered)
    assert '<li id="add-to-favs"><a href="#">Add to favorites</a></li>' in html
    assert '<li id="remove-from-favs"><a href="#">Remove from favorites</a></li>' in html
    # Add to pool is advanced-editing (hidden for anonymous by CSS)
    assert '<li id="add-to-pool" class="advanced-editing">' in html
    assert "Download image" in html or "Download larger version" in html
    assert "Random" in html
    # post tags in the sidebar with counts; names display with spaces
    assert 'id="tag-sidebar"' in html
    assert "post-count" in html
    under_tag = next((t for t in post.tag_list if "_" in t), None)
    if under_tag is not None:
        assert f'<a href="/?tags={under_tag}">{under_tag.replace("_", " ")}</a>' in html
    # +/– quick-search links are shown to all users (including anonymous/members)
    assert 'class="no-browser-link"' in html
    # image + Edit | Respond footer (post/show_partials)
    assert 'id="image"' in html
    assert 'class="image-footer"' in html
    assert 'class="js-posts-show-edit-tab">Edit' in html
    assert 'class="js-posts-show-comments-tab">Respond' in html
    # hidden edit form: table.form with rating/parent/source/tags + #post_tags
    assert 'id="edit" style="display: none;"' in html
    assert 'class="form"' in html
    assert 'id="post_tags"' in html
    assert 'name="post[rating]"' in html
    # exact _edit.html.erb rows (anonymous view)
    assert 'name="post[parent_id]"' in html
    assert 'name="post[is_shown_in_index]"' in html
    assert 'name="post[source]"' in html
    assert "Parent Post</label>" in html
    assert "Edit Tags</label>" in html
    # the th help paragraphs show for anonymous (non-privileged) viewers
    assert "Explicit tags include sex, pussy, penis, masturbation, blowjob, etc." in html
    assert "Separate tags with spaces" in html
    # Moebooru radio values are the pretty labels
    assert 'value="Questionable"' in html
    assert 'value="Explicit"' in html
    assert 'value="Safe"' in html
    # Rails check_box hidden 0 field
    assert '<input type="hidden" name="post[is_shown_in_index]" value="0">' in html
    # related-tags links incl. the artist-url "Find artists" (enable_artists)
    assert 'data-toggle="related-tags" data-type="all">Related tags' in html
    assert 'data-toggle="related-tags" data-type="artist-url">Find artists' in html
    assert "Related Tags</h5>" in html
    assert '<div style="margin-bottom: 1em;" id="related"><em>None</em></div>' in html
    # Moebooru submit_tag
    assert 'value="Save changes"' in html
    assert ">Save changes</button>" not in html
    # the textarea carries the type-sorted tag string
    from booru_ui.views import _post_sidebar_tags
    expected_tags = " ".join(t["name"] for t in _post_sidebar_tags(post))
    assert f'<textarea name="post[tags]" id="post_tags" cols="50" rows="4" tabindex="10">{expected_tags}</textarea>' in html
    # comments response-list + reply form
    assert 'id="comments"' in html
    assert 'class="response-list"' in html
    assert 'action="/comment/create/"' in html
    # related tags are fetched on demand (no static JSON block)
    assert 'id="related-data"' not in html


@pytest.mark.django_db
def test_post_sidebar_tags_sorted_by_type_then_alphabetical(client, post_factory):
    """Moebooru post#show sorts tags by (tag_type, name) with count_sorting off,
    not by post_count descending."""
    from booru_core.models import Tag
    from booru_ui.views import _post_sidebar_tags

    Tag.objects.update_or_create(
        name="zeta_general",
        defaults={"tag_type": Tag.TYPE_GENERAL, "post_count": 500},
    )
    Tag.objects.update_or_create(
        name="alpha_general",
        defaults={"tag_type": Tag.TYPE_GENERAL, "post_count": 1},
    )
    Tag.objects.update_or_create(
        name="mid_general",
        defaults={"tag_type": Tag.TYPE_GENERAL, "post_count": 50},
    )
    Tag.objects.update_or_create(
        name="beta_artist",
        defaults={"tag_type": Tag.TYPE_ARTIST, "post_count": 2},
    )
    Tag.objects.update_or_create(
        name="alpha_artist",
        defaults={"tag_type": Tag.TYPE_ARTIST, "post_count": 100},
    )

    tag_names = ["alpha_artist", "alpha_general", "beta_artist", "mid_general", "zeta_general"]
    post = post_factory(
        cached_tags=" ".join(tag_names),
        tag_array=tag_names,
    )
    expected = [
        "alpha_artist",
        "beta_artist",
        "alpha_general",
        "mid_general",
        "zeta_general",
    ]
    assert [t["name"] for t in _post_sidebar_tags(post)] == expected

    # Verify rendered /post/<id>/ HTML sidebar + edit textarea order too
    _member(client)
    html = client.get(f"/post/{post.id}/").content.decode()
    positions = [html.index(f">{name.replace('_', ' ')}</a>") for name in expected]
    assert positions == sorted(positions)
    assert f">{' '.join(expected)}</textarea>" in html


# ---------------------------------------------------------------------------
# Post edit (post#update) & comments (comment#create)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_post_update_replaces_tags_and_rating(client, seed_posts):
    _member(client)
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    resp = client.post(f"/post/{post.id}/update/", {
        "post[tags]": " ".join(post.tag_list) + " solo test_tag",
        "post[rating]": "s",
        "post[source]": "https://example.com/1",
        "post[parent_id]": "",
        "post[is_shown_in_index]": "on",
    })
    assert resp.status_code == 302
    post.refresh_from_db()
    assert "solo" in post.tag_list and "test_tag" in post.tag_list
    assert post.rating == "s"
    assert post.source == "https://example.com/1"
    assert post.is_shown_in_index is True


@pytest.mark.django_db
def test_post_update_sets_recent_tags_cookie(client, seed_posts):
    # Moebooru save_tags_to_cookie (after_action on post update/create):
    # the submitted tags (lowercased, alias-resolved) are prepended to the
    # recent_tags cookie (20 max) — the edit form's "Recent Tags" column.
    _member(client)
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    client.cookies["recent_tags"] = "old_tag another_old"
    resp = client.post(f"/post/{post.id}/update/", {
        "post[tags]": "NEW_Tag old_tag",
        "post[rating]": post.rating,
        "post[source]": post.source,
        "post[parent_id]": "",
    })
    assert resp.status_code == 302
    assert resp.cookies["recent_tags"].value == "new_tag old_tag another_old"


@pytest.mark.django_db
def test_post_update_accepts_pretty_rating_label(client, seed_posts):
    # Moebooru's edit form submits "Explicit"/"Questionable"/"Safe";
    # Post::RatingMethods#rating= folds them to the first letter.
    _member(client)
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    resp = client.post(f"/post/{post.id}/update/", {
        "post[tags]": " ".join(post.tag_list),
        "post[rating]": "Explicit",
        "post[source]": post.source,
        "post[parent_id]": "",
    })
    assert resp.status_code == 302
    post.refresh_from_db()
    assert post.rating == "e"


@pytest.mark.django_db
def test_post_detail_privileged_view(client, seed_posts):
    # Moebooru _edit.html.erb: the th help paragraphs are hidden for
    # privileged+ viewers; the tag sidebar gains the +/– quick-search
    # links (tag_links is_privileged_or_higher? branch).
    _member(client, username="priv_view", level=30)
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    html = client.get(f"/post/{post.id}/").content.decode()
    assert "Explicit tags include sex, pussy, penis, masturbation, blowjob, etc." not in html
    assert "Separate tags with spaces" not in html
    tag = next(t for t in post.tag_list)
    assert f'class="no-browser-link" href="/?tags={tag}%20">+</a>' in html
    assert f'class="no-browser-link" href="/?tags=-{tag}%20">&ndash;</a>' in html
    # a fresh privileged profile still defaults advanced-editing off
    assert "hide-advanced-editing" in html


@pytest.mark.django_db
def test_post_detail_tag_aliases_hidden_span(client, seed_posts):
    # Moebooru @include_tag_reverse_aliases — a display:none span lists
    # the alias names pointing at the post's tags.
    from booru_core.models import TagAlias

    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    target = post.tag_list[0]
    TagAlias.objects.create(name="alias_for_target", dest=target, is_pending=False)
    html = client.get(f"/post/{post.id}/").content.decode()
    assert '<span style="display: none;">alias for target</span>' in html


@pytest.mark.django_db
def test_post_detail_rating_line_capitalised(client, seed_posts):
    # Moebooru Post#pretty_rating (Statistics + preview tooltips)
    post = Post.objects.filter(status=Post.STATUS_ACTIVE, rating="s").order_by("-id").first()
    if post is None:
        pytest.skip("no safe-rated seed post")
    html = client.get(f"/post/{post.id}/").content.decode()
    assert 'Rating: Safe <span class="vote-desc"></span>' in html


@pytest.mark.django_db
def test_post_detail_deleted_edit_form_readonly(client, seed_posts):
    # Moebooru _edit.html.erb: the tags textarea is readonly and the
    # related-tags links are omitted when can_be_seen_by? is false —
    # which for a deleted post holds for EVERY viewer, because the edit
    # partial calls can_be_seen_by? without :show_deleted (verified on
    # yande.re's deleted-post pages: readonly textarea, no links).
    p = _delete_one_post()
    html = client.get(f"/post/{p.id}/").content.decode()
    assert 'tabindex="10" readonly>' in html
    assert 'data-toggle="related-tags"' not in html
    # the Related Tags panel itself stays (empty until a link fetches)
    assert "Related Tags</h5>" in html
    assert '<div style="margin-bottom: 1em;" id="related"><em>None</em></div>' in html


@pytest.mark.django_db
def test_post_detail_deleted_edit_form_readonly_for_janitor(client, seed_posts):
    # Same gate applies to janitors/mods (no :show_deleted option in the
    # edit partial) — the textarea stays readonly and the links stay off.
    _member(client, username="janitor_view", level=35)
    p = _delete_one_post()
    html = client.get(f"/post/{p.id}/").content.decode()
    assert 'tabindex="10" readonly>' in html
    assert 'data-toggle="related-tags"' not in html


@pytest.mark.django_db
def test_post_detail_quick_search_builds_on_scratch(client, seed_posts):
    # youjo extension over Moebooru: the +/– quick-search links build on
    # the session scratch search (the last non-empty index search), so an
    # accumulated tag list survives clicking between posts: +dress on one
    # post, then +blue_eyes on the next searches both tags.
    from urllib.parse import quote

    _member(client, username="scratch_user", level=30)
    post_a = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    post_b = Post.objects.exclude(id=post_a.id).filter(
        status=Post.STATUS_ACTIVE
    ).order_by("-id").first()
    tag_a = next(t for t in post_a.tag_list)
    tag_b = next(t for t in post_b.tag_list)

    # 1. searching the index stores the scratch
    client.get("/", {"tags": "dress"})
    # 2. post A's + link appends it
    html = client.get(f"/post/{post_a.id}/").content.decode()
    assert f'class="no-browser-link" href="/?tags={quote(tag_a + " dress")}"' in html
    # 2b. an explicit ?tags= on the post URL beats the scratch
    html = client.get(f"/post/{post_a.id}/", {"tags": "explicit"}).content.decode()
    assert f'class="no-browser-link" href="/?tags={quote(tag_a + " explicit")}"' in html
    # 3. post B (clicked through, no ?tags=) still builds on "dress"
    html = client.get(f"/post/{post_b.id}/").content.decode()
    assert f'class="no-browser-link" href="/?tags={quote(tag_b + " dress")}"' in html
    # 4. a plain tag search on the index replaces the scratch
    client.get("/", {"tags": "cat"})
    html = client.get(f"/post/{post_b.id}/").content.decode()
    assert f'class="no-browser-link" href="/?tags={quote(tag_b + " cat")}"' in html
    # 5. the bare index (List) clears it — Moebooru's trailing space returns
    client.get("/")
    html = client.get(f"/post/{post_b.id}/").content.decode()
    assert f'class="no-browser-link" href="/?tags={quote(tag_b + " ")}"' in html


@pytest.mark.django_db
def test_post_update_removes_tags(client, seed_posts):
    _member(client)
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    original = list(post.tag_list)
    resp = client.post(f"/post/{post.id}/update/", {
        "post[tags]": "",
        "post[rating]": post.rating,
        "post[source]": post.source,
        "post[parent_id]": "",
    })
    assert resp.status_code == 302
    post.refresh_from_db()
    # spec §3.2 step 3: an emptied tag list becomes "tagme" (Moebooru)
    assert post.tag_list == ["tagme"]
    assert original, "seed post had no tags to remove"
    # checkbox absent from POST -> unchecked (Rails check_box semantics)
    assert post.is_shown_in_index is False


@pytest.mark.django_db
def test_comment_create_and_index(client, seed_posts):
    user = _member(client)
    post = Post.objects.filter(status=Post.STATUS_ACTIVE).order_by("-id").first()
    resp = client.post("/comment/create/", {
        "comment[post_id]": str(post.id),
        "comment[body]": "hello from a test",
    })
    assert resp.status_code == 302
    from booru_core.models import Comment
    c = Comment.objects.get(post=post, body="hello from a test")
    assert c.author_id == user.id
    # show page lists it in the response-list
    html = client.get(f"/post/{post.id}/").content.decode()
    assert "hello from a test" in html
    assert f'id="c{c.id}"' in html
    # comment index shows it too
    html = client.get("/comment/").content.decode()
    assert "hello from a test" in html
