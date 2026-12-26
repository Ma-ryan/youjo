"""URL configuration for youjo.

Moebooru-compatible routes:
    /post/index.json   (alias /post.json)
    /tag/index.json    (alias /tag.json)
    /help/api
    /data/<shard>/<file>   media delivery (X-Accel-Redirect aware)
"""
from django.conf import settings
from django.conf.urls.static import static
from django.urls import include, path, re_path

from api import views as api_views
from booru_media import views as media_views
from booru_ui import views as ui_views

urlpatterns = [
    # --- Moebooru-compatible JSON & XML Read API -------------------------
    path("post/index.json", api_views.post_index_json, name="api-post-index"),
    path("post.json", api_views.post_index_json, name="api-post-json"),
    path("post/index.xml", api_views.post_index_xml, name="api-post-index-xml"),
    path("post.xml", api_views.post_index_xml, name="api-post-xml"),
    path("post/popular_recent.json", api_views.post_popular_recent_api, {"fmt": "json"}, name="api-post-popular-recent-json"),
    path("post/popular_recent.xml", api_views.post_popular_recent_api, {"fmt": "xml"}, name="api-post-popular-recent-xml"),
    path("post/popular_by_day.json", api_views.post_popular_by_day_api, {"fmt": "json"}, name="api-post-popular-day-json"),
    path("post/popular_by_day.xml", api_views.post_popular_by_day_api, {"fmt": "xml"}, name="api-post-popular-day-xml"),
    path("post/popular_by_week.json", api_views.post_popular_by_week_api, {"fmt": "json"}, name="api-post-popular-week-json"),
    path("post/popular_by_week.xml", api_views.post_popular_by_week_api, {"fmt": "xml"}, name="api-post-popular-week-xml"),
    path("post/popular_by_month.json", api_views.post_popular_by_month_api, {"fmt": "json"}, name="api-post-popular-month-json"),
    path("post/popular_by_month.xml", api_views.post_popular_by_month_api, {"fmt": "xml"}, name="api-post-popular-month-xml"),
    path(
        "post/similar.json",
        api_views.post_similar_json,
        name="api-post-similar",
    ),
    path("tag/index.json", api_views.tag_index_json, name="api-tag-index"),
    path("tag.json", api_views.tag_index_json, name="api-tag-json"),
    path("tag/index.xml", api_views.tag_index_xml, name="api-tag-index-xml"),
    path("tag.xml", api_views.tag_index_xml, name="api-tag-xml"),
    path(
        "tag/autocomplete.json",
        api_views.tag_autocomplete_json,
        name="api-tag-autocomplete",
    ),
    path(
        "tag/summary.json",
        api_views.tag_summary_json,
        name="api-tag-summary",
    ),
    path(
        "tag_subscription/index.json",
        api_views.tag_subscription_index_json,
        name="api-tag-subscription-index",
    ),
    path(
        "tag_subscription.json",
        api_views.tag_subscription_index_json,
        name="api-tag-subscription-json",
    ),
    path("pool/index.json", api_views.pool_index_api, {"fmt": "json"}, name="api-pool-index-json"),
    path("pool.json", api_views.pool_index_api, {"fmt": "json"}, name="api-pool-json"),
    path("pool/index.xml", api_views.pool_index_api, {"fmt": "xml"}, name="api-pool-index-xml"),
    path("pool.xml", api_views.pool_index_api, {"fmt": "xml"}, name="api-pool-xml"),
    path("pool/show.json", api_views.pool_show_api, {"fmt": "json"}, name="api-pool-show-json"),
    path("pool/show/<int:pool_id>.json", api_views.pool_show_api, {"fmt": "json"}, name="api-pool-show-id-json"),
    path("pool/show.xml", api_views.pool_show_api, {"fmt": "xml"}, name="api-pool-show-xml"),
    path("pool/show/<int:pool_id>.xml", api_views.pool_show_api, {"fmt": "xml"}, name="api-pool-show-id-xml"),
    path("note/index.json", api_views.note_index_api, {"fmt": "json"}, name="api-note-index-json"),
    path("note.json", api_views.note_index_api, {"fmt": "json"}, name="api-note-json"),
    path("note/index.xml", api_views.note_index_api, {"fmt": "xml"}, name="api-note-index-xml"),
    path("note.xml", api_views.note_index_api, {"fmt": "xml"}, name="api-note-xml"),
    path("comment/index.json", api_views.comment_index_api, {"fmt": "json"}, name="api-comment-index-json"),
    path("comment.json", api_views.comment_index_api, {"fmt": "json"}, name="api-comment-json"),
    path("comment/index.xml", api_views.comment_index_api, {"fmt": "xml"}, name="api-comment-index-xml"),
    path("comment.xml", api_views.comment_index_api, {"fmt": "xml"}, name="api-comment-xml"),
    path("comment/show.json", api_views.comment_show_api, name="api-comment-show-json"),
    path("comment/show/<int:comment_id>.json", api_views.comment_show_api, name="api-comment-show-id-json"),
    path("user/index.json", api_views.user_index_api, name="api-user-index-json"),
    path("user.json", api_views.user_index_api, name="api-user-json"),
    path("favorite/list_users.json", api_views.favorite_list_users_api, name="api-favorite-list-users"),
    path("artist/index.json", ui_views.artist_index, name="api-artist-index-json"),
    path("artist/index.xml", api_views.artist_index_xml, name="api-artist-index-xml"),
    path("artist.xml", api_views.artist_index_xml, name="api-artist-xml"),
    # --- Moebooru-compatible Write JSON API (no trailing slash!) ---------
    path("post/vote.json", api_views.post_vote_api, name="api-post-vote"),
    path("post/vote/<int:post_id>.json", api_views.post_vote_api, name="api-post-vote-id"),
    path("post/update.json", api_views.post_update_api, name="api-post-update"),
    path("post/update/<int:post_id>.json", api_views.post_update_api, name="api-post-update-id"),
    path("post/create.json", api_views.post_create_api, name="api-post-create"),
    path("post/flag.json", api_views.post_flag_api, name="api-post-flag"),
    path("post/flag/<int:post_id>.json", api_views.post_flag_api, name="api-post-flag-id"),
    path("post/destroy.json", api_views.post_destroy_api, name="api-post-destroy"),
    path("post/destroy/<int:post_id>.json", api_views.post_destroy_api, name="api-post-destroy-id"),
    path("comment/create.json", api_views.comment_create_api, name="api-comment-create"),
    path("comment/destroy.json", api_views.comment_destroy_api, name="api-comment-destroy"),
    path("comment/destroy/<int:comment_id>.json", api_views.comment_destroy_api, name="api-comment-destroy-id"),
    path("pool/create.json", api_views.pool_create_api, name="api-pool-create"),
    path("pool/update.json", api_views.pool_update_api, name="api-pool-update"),
    path("pool/update/<int:pool_id>.json", api_views.pool_update_api, name="api-pool-update-id"),
    path("pool/destroy.json", api_views.pool_destroy_api, name="api-pool-destroy"),
    path("pool/destroy/<int:pool_id>.json", api_views.pool_destroy_api, name="api-pool-destroy-id"),
    path("pool/add_post.json", api_views.pool_add_post_api, name="api-pool-add-post"),
    path("pool/remove_post.json", api_views.pool_remove_post_api, name="api-pool-remove-post"),
    path("note/update.json", ui_views.note_update, name="api-note-update"),
    path("note/history.json", api_views.note_history_api, {"fmt": "json"}, name="api-note-history-json"),
    path("note/history/<int:note_id>.json", api_views.note_history_api, {"fmt": "json"}, name="api-note-history-id-json"),
    path("note/history.xml", api_views.note_history_api, {"fmt": "xml"}, name="api-note-history-xml"),
    path("note/search.json", api_views.note_search_api, {"fmt": "json"}, name="api-note-search-json"),
    path("note/search.xml", api_views.note_search_api, {"fmt": "xml"}, name="api-note-search-xml"),
    path("note/revert.json", api_views.note_revert_api, name="api-note-revert"),
    path("note/revert/<int:note_id>.json", api_views.note_revert_api, name="api-note-revert-id"),
    # --- Secondary Moebooru JSON & XML APIs ------------------------------
    path("wiki.json", api_views.wiki_index_api, {"fmt": "json"}, name="api-wiki-json"),
    path("wiki/index.json", api_views.wiki_index_api, {"fmt": "json"}, name="api-wiki-index-json"),
    path("wiki.xml", api_views.wiki_index_api, {"fmt": "xml"}, name="api-wiki-xml"),
    path("wiki/index.xml", api_views.wiki_index_api, {"fmt": "xml"}, name="api-wiki-index-xml"),
    path("wiki/show.json", api_views.wiki_show_api, {"fmt": "json"}, name="api-wiki-show-json"),
    path("wiki/show.xml", api_views.wiki_show_api, {"fmt": "xml"}, name="api-wiki-show-xml"),
    path("wiki/history.json", api_views.wiki_history_api, {"fmt": "json"}, name="api-wiki-history-json"),
    path("wiki/history/<str:title>.json", api_views.wiki_history_api, {"fmt": "json"}, name="api-wiki-history-title-json"),
    path("wiki/history.xml", api_views.wiki_history_api, {"fmt": "xml"}, name="api-wiki-history-xml"),
    path("wiki/create.json", api_views.wiki_create_api, name="api-wiki-create"),
    path("wiki/update.json", api_views.wiki_update_api, name="api-wiki-update"),
    path("wiki/destroy.json", api_views.wiki_destroy_api, name="api-wiki-destroy"),
    path("wiki/lock.json", api_views.wiki_lock_api, {"lock": True}, name="api-wiki-lock"),
    path("wiki/unlock.json", api_views.wiki_lock_api, {"lock": False}, name="api-wiki-unlock"),
    path("wiki/revert.json", api_views.wiki_revert_api, name="api-wiki-revert"),
    path("forum.json", api_views.forum_index_api, {"fmt": "json"}, name="api-forum-json"),
    path("forum/index.json", api_views.forum_index_api, {"fmt": "json"}, name="api-forum-index-json"),
    path("forum.xml", api_views.forum_index_api, {"fmt": "xml"}, name="api-forum-xml"),
    path("forum/index.xml", api_views.forum_index_api, {"fmt": "xml"}, name="api-forum-index-xml"),
    path("tag/update.json", api_views.tag_update_api, name="api-tag-update"),
    path("tag_alias.json", api_views.tag_alias_index_api, {"fmt": "json"}, name="api-tag-alias-json"),
    path("tag_alias/index.json", api_views.tag_alias_index_api, {"fmt": "json"}, name="api-tag-alias-index-json"),
    path("tag_alias.xml", api_views.tag_alias_index_api, {"fmt": "xml"}, name="api-tag-alias-xml"),
    path("tag_alias/index.xml", api_views.tag_alias_index_api, {"fmt": "xml"}, name="api-tag-alias-index-xml"),
    path("tag_implication.json", api_views.tag_implication_index_api, {"fmt": "json"}, name="api-tag-implication-json"),
    path("tag_implication/index.json", api_views.tag_implication_index_api, {"fmt": "json"}, name="api-tag-implication-index-json"),
    path("tag_implication.xml", api_views.tag_implication_index_api, {"fmt": "xml"}, name="api-tag-implication-xml"),
    path("tag_implication/index.xml", api_views.tag_implication_index_api, {"fmt": "xml"}, name="api-tag-implication-index-xml"),
    path("artist/create.json", api_views.artist_create_api, name="api-artist-create"),
    path("artist/update.json", api_views.artist_update_api, name="api-artist-update"),
    path("artist/update/<int:artist_id>.json", api_views.artist_update_api, name="api-artist-update-id"),
    path("artist/destroy.json", api_views.artist_destroy_api, name="api-artist-destroy"),
    path("artist/destroy/<int:artist_id>.json", api_views.artist_destroy_api, name="api-artist-destroy-id"),
    path("help/api", api_views.help_api, name="help-api"),
    # --- Media delivery (never a raw Django staticfile stream) -----------
    re_path(
        r"^data/(?P<relpath>[A-Za-z0-9_./-]+)$",
        media_views.serve_media,
        name="media",
    ),
    # --- HTML UI -----------------------------------------------------------
    path("", include("booru_ui.urls")),
]

# DEBUG-only staticfiles fallback (WhiteNoise serves /static/ in all modes;
# this is a second safety net for development).
if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)

# Custom 500 page (Moebooru static#500 template) — served when DEBUG is off
handler500 = "booru_ui.views.server_error"
