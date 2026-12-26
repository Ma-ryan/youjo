from django.urls import path
from django.views.generic import RedirectView

from booru_ui import views

urlpatterns = [
    path("", views.index, name="index"),
    # Moebooru URL aliases for scrapers & "Open in browser" links
    path("post", views.moebooru_post_index_redirect, name="moebooru-post-index-bare"),
    path("post/", views.moebooru_post_index_redirect, name="moebooru-post-index"),
    path("post/index", views.moebooru_post_index_redirect, name="moebooru-post-index-alt-bare"),
    path("post/index/", views.moebooru_post_index_redirect, name="moebooru-post-index-alt"),
    path("post/show/<int:post_id>", views.moebooru_post_show_redirect, name="moebooru-post-show-bare"),
    path("post/show/<int:post_id>/", views.moebooru_post_show_redirect, name="moebooru-post-show"),
    path("post/show/<int:post_id>/<path:slug>", views.moebooru_post_show_redirect, name="moebooru-post-show-slug"),
    path("post/random/", views.post_random, name="post-random"),
    path("post/activate/", views.post_activate, name="post-activate"),
    path("post/activate.json", views.post_activate, name="post-activate-json"),
    path("post/revert_tags/", views.post_revert_tags, name="post-revert-tags"),
    path("post/revert_tags.json", views.post_revert_tags, name="post-revert-tags-json"),
    path("post/<int:post_id>/revert_tags/", views.post_revert_tags, name="post-revert-tags-id"),
    path("post/<int:post_id>/", views.post_detail, name="post-detail"),
    path("post/<int:post_id>/update/", views.post_update, name="post-update"),
    path("post/<int:post_id>/reparent/", views.post_reparent, name="post-reparent"),
    path("post/<int:post_id>/vote/", views.post_vote, name="post-vote"),
    path("post/<int:post_id>/flag/", views.post_flag, name="post-flag"),
    path("post/<int:post_id>/delete/", views.post_delete, name="post-delete"),
    path("post/<int:post_id>/approve/", views.post_approve, name="post-approve"),
    path("post/<int:post_id>/undelete/", views.post_undelete, name="post-undelete"),
    path("post/moderate/", views.post_moderate, name="post-moderate"),
    # deleted-posts table + the new-deletions badge ack (Moebooru
    # post#deleted_index / post#acknowledge_new_deleted_posts)
    path("post/deleted_index/", views.deleted_index, name="post-deleted-index"),
    path(
        "post/acknowledge_new_deleted_posts/",
        views.acknowledge_new_deleted_posts,
        name="post-acknowledge-new-deleted",
    ),
    path(
        "post/acknowledge_new_deleted_posts.json",
        views.acknowledge_new_deleted_posts,
        name="post-acknowledge-new-deleted-json",
    ),
    path("post/update_batch/", views.post_update_batch, name="post-update-batch"),
    path(
        "post/update_batch.json",
        views.post_update_batch,
        name="post-update-batch-json",
    ),
    # literals precede the post/<int:post_id>/ catch-all
    path("post/atom/", views.post_atom, name="post-atom"),
    # Moebooru also exposes the post feed at root ``/atom`` (routes.rb).
    path("atom/", views.post_atom, name="root-atom"),
    path("post/piclens", views.post_piclens, name="post-piclens-bare"),
    path("post/piclens/", views.post_piclens, name="post-piclens"),
    path("post/piclens.rss", views.post_piclens, name="post-piclens-rss"),
    path("post/popular_recent/", views.post_popular_recent, name="popular-recent"),
    path("post/popular_by_day/", views.post_popular_by_day, name="popular-by-day"),
    path("post/popular_by_week/", views.post_popular_by_week, name="popular-by-week"),
    path("post/popular_by_month/", views.post_popular_by_month, name="popular-by-month"),
    path("comment/create/", views.comment_create, name="comment-create"),
    path("comment/search/", views.comment_search, name="comment-search"),
    path("comment/moderate/", views.comment_moderate, name="comment-moderate"),
    path("comment/<int:comment_id>/", views.comment_show, name="comment-show"),
    path("comment/<int:comment_id>/edit/", views.comment_edit, name="comment-edit"),
    path("comment/<int:comment_id>/update/", views.comment_update, name="comment-update"),
    path("comment/<int:comment_id>/delete/", views.comment_delete, name="comment-delete"),
    path("comment/<int:comment_id>/flag/", views.comment_flag, name="comment-flag"),
    # comment index at the Moebooru-parity /comment/ URL (singular); the
    # legacy /comments/ still 302s here with the query string preserved
    path("comment/", views.comments, name="comment-index"),
    path("comments/", views.comment_index_redirect, name="comment-index-legacy"),
    # favourites (Moebooru "My Favorites") — the member's voted posts
    path("favorites/", views.favorites, name="favorites"),
    # tag index at the Moebooru-parity /tag/ URL (Moebooru's tag#index
    # lives at /tag); the legacy /tags/ still 302s here
    path("tag/", views.tag_list, name="tag-list"),
    path("tags/", views.tag_index_redirect, name="tag-list-legacy"),
    path("tags/<int:tag_id>/", views.tag_list_by_id, name="tag-list-id"),
    # tag aliases + implications (Moebooru TagAlias/TagImplication controllers)
    path("tag/alias/", views.tag_alias_index, name="tag-alias-index"),
    path("tag/alias/create/", views.tag_alias_create, name="tag-alias-create"),
    path("tag/alias/delete/", views.tag_alias_delete, name="tag-alias-delete"),
    path("tag/alias/approve/", views.tag_alias_approve, name="tag-alias-approve"),
    path(
        "tag/implication/",
        views.tag_implication_index,
        name="tag-implication-index",
    ),
    path(
        "tag/implication/create/",
        views.tag_implication_create,
        name="tag-implication-create",
    ),
    path(
        "tag/implication/delete/",
        views.tag_implication_delete,
        name="tag-implication-delete",
    ),
    path(
        "tag/implication/approve/",
        views.tag_implication_approve,
        name="tag-implication-approve",
    ),
    # tag cloud + popular tag clouds (Moebooru tag#cloud /
    # tag#popular_by_day / #popular_by_week / #popular_by_month); declared
    # BEFORE the tag/<str:name>/ catch-all
    path("tag/cloud/", views.tag_cloud, name="tag-cloud"),
    path("tag/popular_by_day/", views.tag_popular_by_day, name="tag-popular-day"),
    path("tag/popular_by_week/", views.tag_popular_by_week, name="tag-popular-week"),
    path("tag/popular_by_month/", views.tag_popular_by_month, name="tag-popular-month"),
    path("tag/mass_edit/", views.tag_mass_edit, name="tag-mass-edit"),
    # the mass-edit preview fragment (fetched by the page's Preview button)
    path("tag/edit_preview/", views.tag_edit_preview, name="tag-edit-preview"),
    # related-tags JSON API (Moebooru ``tag/related(.:format)``) — the
    # .json path and the bare path (JSON-negotiated, 406 otherwise);
    # declared BEFORE the tag/<str:name>/ catch-all
    path("tag/related.json", views.tag_related, name="tag-related-json"),
    path("tag/related/", views.tag_related, name="tag-related"),
    path("tag/suggest.json", views.tag_suggest, name="tag-suggest-json"),
    path(
        "tag/autocomplete_name/",
        views.tag_autocomplete_name,
        name="tag-autocomplete-name",
    ),
    path(
        "tag/autocomplete_name.json",
        views.tag_autocomplete_name,
        name="tag-autocomplete-name-json",
    ),
    path("tag/edit/", views.tag_edit_standalone, name="tag-edit-standalone"),
    # tag detail (Moebooru TagController#show/edit/update; name-centric
    # URLs instead of DB ids — declared AFTER the /tag/alias/ +
    # /tag/implication/ literals so those keep matching first, and using
    # <path:name> so tags containing '/' like fate/grand_order match).
    path("tag/<path:name>/edit/", views.tag_edit, name="tag-edit"),
    path("tag/<path:name>/update/", views.tag_update, name="tag-update"),
    path("tag/<path:name>/", views.tag_show, name="tag-show"),
    path("upload/", views.upload, name="upload"),
    # batch uploads (Moebooru BatchController, contributor+)
    path("batch/", views.batch_index, name="batch-index"),
    path("batch/create/", views.batch_create, name="batch-create"),
    path("batch/enqueue/", views.batch_enqueue, name="batch-enqueue"),
    path("batch/update/", views.batch_update, name="batch-update"),
    # accounts (Moebooru UserController) — specific paths first
    path("login/", views.user_login, name="login"),
    path("logout/", views.user_logout, name="logout"),
    path("register/", views.user_signup, name="signup"),
    path("account/", views.user_home, name="account-home"),
    path("user/settings/", views.user_settings, name="user-settings"),
    path("settings/api/", views.settings_api, name="settings-api"),
    # tag blacklist line editor (Moebooru user#modify_blacklist)
    path(
        "user/modify_blacklist/",
        views.user_modify_blacklist,
        name="user-modify-blacklist",
    ),
    path(
        "user/modify_blacklist.json",
        views.user_modify_blacklist,
        name="user-modify-blacklist-json",
    ),
    # login popup JSON flow (Moebooru user#check / #authenticate /
    # #autocomplete_name) — literals precede the user/<str:name>/
    # catch-all
    path("user/check/", views.user_check, name="user-check"),
    path(
        "user/check.json",
        views.user_check,
        name="user-check-json",
    ),
    path("user/authenticate/", views.user_authenticate, name="user-authenticate"),
    path(
        "user/authenticate.json",
        views.user_authenticate,
        name="user-authenticate-json",
    ),
    path(
        "user/autocomplete_name/",
        views.user_autocomplete_name,
        name="user-autocomplete-name",
    ),
    path(
        "user/autocomplete_name.json",
        views.user_autocomplete_name,
        name="user-autocomplete-name-json",
    ),
    path("user/", views.user_index, name="user-index"),
    path("user/password/", views.user_change_password, name="user-change-password"),
    path("user/email/", views.user_change_email, name="user-change-email"),
    path("user/blocked/", views.user_blocked, name="user-blocked"),
    # IP bans (Moebooru BlocksController + BannedController)
    path("blocks/block_ip/", views.block_ip, name="block-ip"),
    path("blocks/unblock_ip/", views.unblock_ip, name="unblock-ip"),
    path("banned/", views.banned_index, name="banned"),
    # user ban (Moebooru user#block / #unblock / #show_blocked_users) —
    # literals precede the user/<str:name>/ catch-all
    path("user/block/<int:user_id>/", views.user_block, name="user-block"),
    path("user/unblock/", views.user_unblock, name="user-unblock"),
    path("user/<str:name>/favorites/", views.user_favorites, name="user-favorites"),
    path("user/favorite_tags/add/", views.favorite_tag_add, name="favorite-tag-add"),
    path("user/favorite_tags/remove/", views.favorite_tag_remove, name="favorite-tag-remove"),
    # avatars (Moebooru user#set_avatar / #remove_avatar) — literal paths
    # must precede the user/<str:name>/ route
    path("user/set_avatar/<int:post_id>/", views.set_avatar, name="set-avatar"),
    path("user/remove_avatar/<int:user_id>/", views.remove_avatar, name="remove-avatar"),
    # invites (Moebooru user#invites); these literal paths must precede the
    # user/<str:name>/ route
    path("user/invites/", views.user_invites, name="user-invites"),
    path("user/reset_password/", views.user_reset_password, name="user-reset-password"),
    path("user/activate_user/", views.user_activate_user, name="user-activate-user"),
    path("user/activate_user", views.user_activate_user, name="user-activate-user-bare"),
    path("user/resend_confirmation/", views.user_resend_confirmation, name="user-resend-confirmation"),
    path("user/resend_confirmation", views.user_resend_confirmation, name="user-resend-confirmation-bare"),
    path("user/show/<int:user_id>", views.moebooru_user_show_redirect, name="moebooru-user-show-bare"),
    path("user/show/<int:user_id>/", views.moebooru_user_show_redirect, name="moebooru-user-show"),
    path("user/show/", views.moebooru_user_show_redirect, name="moebooru-user-show-query"),
    path("user/<str:name>/", views.user_show, name="user-show"),
    # user records (Moebooru UserRecordController)
    path("user_record/", views.user_record_index, name="user-record-index"),
    path("user_record/create/", views.user_record_create, name="user-record-create"),
    path("user_record/delete/", views.user_record_destroy, name="user-record-destroy"),
    # dmail (Moebooru DmailController)
    path("dmail/inbox/", views.dmail_inbox, name="dmail-inbox"),
    path("dmail/compose/", views.dmail_compose, name="dmail-compose"),
    path("dmail/preview/", views.dmail_preview, name="dmail-preview"),
    path("dmail/mark_all_read/", views.dmail_mark_all_read, name="dmail-mark-all-read"),
    path("dmail/<int:dmail_id>/", views.dmail_show, name="dmail-show"),
    # inline images (Moebooru InlineController) — literal paths precede
    # the /inline/<int:inline_id>/... family
    path("inline/", views.inline_index, name="inline-index"),
    path("inline/create/", views.inline_create, name="inline-create"),
    path("inline/copy/<int:inline_id>/", views.inline_copy, name="inline-copy"),
    path("inline/delete/<int:inline_id>/", views.inline_delete, name="inline-delete"),
    path("inline/delete_image/<int:image_id>/", views.inline_delete_image, name="inline-delete-image"),
    path("inline/<int:inline_id>/edit/", views.inline_edit, name="inline-edit"),
    path("inline/<int:inline_id>/add_image/", views.inline_add_image, name="inline-add-image"),
    path("inline/<int:inline_id>/update/", views.inline_update, name="inline-update"),
    path("inline/<int:inline_id>/crop/", views.inline_crop, name="inline-crop"),
    # tag subscriptions (Moebooru TagSubscriptionController, explicit endpoints)
    path("tag_subscription/", views.tag_subscription_index, name="tag-subscription-index"),
    path("tag_subscription/create/", views.tag_subscription_create, name="tag-subscription-create"),
    path(
        "tag_subscription/<int:subscription_id>/update/",
        views.tag_subscription_update,
        name="tag-subscription-update",
    ),
    path(
        "tag_subscription/<int:subscription_id>/delete/",
        views.tag_subscription_delete,
        name="tag-subscription-delete",
    ),
    path("help/ratings", views.help_ratings, name="help-ratings"),
    path("help/tags", views.help_tags, name="help-tags"),
    path("help/alias", views.help_alias, name="help-alias"),
    path("help/implication", views.help_implication, name="help-implication"),
    path("help/tag_aliases", RedirectView.as_view(url="/help/alias", permanent=False), name="help-tag-aliases"),
    path("help/tag_implications", RedirectView.as_view(url="/help/implication", permanent=False), name="help-tag-implications"),
    path("help/mass_tag_edit", views.help_mass_tag_edit, name="help-mass-tag-edit"),
    path("help/tag_scripts", views.help_tag_scripts, name="help-tag-scripts"),
    path("help/artists", views.help_artists, name="help-artists"),
    # literal (needs the request host for the bookmark's javascript: URL)
    path("help/bookmarklet", views.help_bookmarklet, name="help-bookmarklet"),
    path("help/", views.help_index, name="help-index"),
    # remaining static topics (declared after the literal /help/<name>
    # routes above so those keep matching first)
    path("help/<str:topic>", views.help_page, name="help-page"),
    path("pool/", views.pool_index, name="pools"),
    path("pool.atom", views.pool_atom, name="pool-atom"),
    path("pool/select/", views.pool_select, name="pool-select"),
    path("pool/new/", views.pool_create, name="pool-create"),
    path(
        "pool/transfer_metadata/",
        views.pool_transfer_metadata,
        name="pool-transfer-metadata",
    ),
    path("pool/add_post/<int:post_id>/", views.pool_add_post, name="pool-add-post"),
    path("pool/show/<int:pool_id>", views.moebooru_pool_show_redirect, name="moebooru-pool-show-bare"),
    path("pool/show/<int:pool_id>/", views.moebooru_pool_show_redirect, name="moebooru-pool-show"),
    path("pool/<int:pool_id>/", views.pool_show, name="pool-show"),
    path("pool/<int:pool_id>/edit/", views.pool_update, name="pool-update"),
    path("pool/<int:pool_id>/delete/", views.pool_destroy, name="pool-destroy"),
    path("pool/<int:pool_id>/copy/", views.pool_copy, name="pool-copy"),
    path("pool/<int:pool_id>/order/", views.pool_order, name="pool-order"),
    path("pool/<int:pool_id>/import/", views.pool_import, name="pool-import"),
    path(
        "pool/<int:pool_id>/remove_post/<int:post_id>/",
        views.pool_remove_post,
        name="pool-remove-post",
    ),
    path(
        "pool/<int:pool_id>/change_sequence/<int:post_id>/",
        views.pool_change_sequence,
        name="pool-change-sequence",
    ),
    path(
        "pool/<int:pool_id>/transfer_post/<int:post_id>/",
        views.pool_transfer_post,
        name="pool-transfer-post",
    ),
    path("pool/<int:pool_id>/zip/", views.pool_zip, name="pool-zip"),
    # wiki (Moebooru WikiController)
    path("wiki/", views.wiki, name="wiki"),
    path("wiki/show/", views.wiki_show, name="wiki-show"),
    path("wiki/new/", views.wiki_new, name="wiki-new"),
    path("wiki/edit/", views.wiki_edit, name="wiki-edit"),
    path("wiki/history/", views.wiki_history, name="wiki-history"),
    path("wiki/diff/", views.wiki_diff, name="wiki-diff"),
    path("wiki/recent_changes/", views.wiki_recent_changes, name="wiki-recent-changes"),
    path("wiki/preview/", views.wiki_preview, name="wiki-preview"),
    path("wiki/rename/", views.wiki_rename, name="wiki-rename"),
    path("wiki/lock/", views.wiki_lock, name="wiki-lock"),
    path("wiki/unlock/", views.wiki_unlock, name="wiki-unlock"),
    path("wiki/revert/", views.wiki_revert, name="wiki-revert"),
    path("wiki/delete/", views.wiki_delete, name="wiki-delete"),
    # forum (Moebooru ForumController)
    path("forum/", views.forum_index, name="forum-index"),
    path("forum/new/", views.forum_new, name="forum-new"),
    path("forum/create/", views.forum_create, name="forum-create"),
    path("forum/update/", views.forum_update, name="forum-update"),
    path("forum/search/", views.forum_search, name="forum-search"),
    path("forum/mark_all_read/", views.forum_mark_all_read, name="forum-mark-all-read"),
    path("forum/preview/", views.forum_preview, name="forum-preview"),
    path("forum/<int:post_id>/", views.forum_show, name="forum-show"),
    path("forum/<int:post_id>/edit/", views.forum_edit, name="forum-edit"),
    path("forum/<int:post_id>/delete/", views.forum_destroy, name="forum-delete"),
    path("forum/<int:post_id>/stick/", views.forum_stick, name="forum-stick"),
    path("forum/<int:post_id>/unstick/", views.forum_unstick, name="forum-unstick"),
    path("forum/<int:post_id>/lock/", views.forum_lock, name="forum-lock"),
    path("forum/<int:post_id>/unlock/", views.forum_unlock, name="forum-unlock"),
    # notes / translations (Moebooru NoteController)
    path("note/", views.note_index, name="note-index"),
    path("note/search/", views.note_search, name="note-search"),
    path("note/history/", views.note_history, name="note-history"),
    path("note/update/", views.note_update, name="note-update"),
    path("note/revert/", views.note_revert, name="note-revert"),
    # artist registry (Moebooru ArtistController) — Moebooru parity index
    # at /artist/ (the legacy /artists/ 302s there); literals before the
    # <int:artist_id> routes
    path("artist/", views.artist_index, name="artist-index"),
    # Moebooru `match "artist(.:format)" => "artist#index"` — /artist.json
    # serves the index as a JSON array (the edit form's "Find artists"
    # posts {url, limit} to it). Declared like the other .json literals.
    path("artist.json", views.artist_index, name="artist-index-json"),
    path("artists/", views.artists, name="artists"),
    path("artist/new/", views.artist_new, name="artist-new"),
    path("artist/show/", views.artist_show_by_name, name="artist-show-name"),
    path("artist/preview/", views.artist_preview, name="artist-preview"),
    path("artist/<int:artist_id>/", views.artist_show, name="artist-show"),
    path("artist/<int:artist_id>/edit/", views.artist_edit, name="artist-edit"),
    path("artist/<int:artist_id>/update/", views.artist_update, name="artist-update"),
    path("artist/<int:artist_id>/delete/", views.artist_delete, name="artist-delete"),
    path("more/", views.more, name="more"),
    # site map (Moebooru static#more) — every feature it lists is a real
    # Moebooru: match "static/500", via: [:post, :get] — the custom 500
    # page (always a 500, like Moebooru's never-wired @ex route)
    path("static/500/", views.static_500, name="static-500"),
    # page now (the feature-stub mechanism was removed)
    path("static/more/", views.static_more, name="static-more"),
    # the bookmarklet page lives at /help/bookmarklet (Moebooru parity:
    # it is a help topic); this URL is kept as a permanent redirect.
    path("static/bookmarklet/", RedirectView.as_view(url="/help/bookmarklet", permanent=True), name="static-bookmarklet"),
    path("static/terms_of_service/", views.terms_of_service, name="terms-of-service"),
    path("opensearch.xml", views.static_opensearch, name="opensearch-xml"),
    path("opensearch/", views.static_opensearch, name="opensearch"),
    path("opensearch", views.static_opensearch, name="opensearch-bare"),
    path("report/note_updates/", views.report_note_updates, name="report-note-updates"),
    path("report/tag_updates/", views.report_tag_updates, name="report-tag-updates"),
    path("report/wiki_updates/", views.report_wiki_updates, name="report-wiki-updates"),
    path("report/post_uploads/", views.report_post_uploads, name="report-post-uploads"),
    path("report/votes/", views.report_votes, name="report-votes"),
    # Moebooru: match "report/set_dates", via: [:post, :get] — the route
    # exists but its action is private in Moebooru, so it 404s (parity)
    path("report/set_dates/", views.report_set_dates, name="report-set-dates"),
    path("job_task/", views.job_task_index, name="job-task-index"),
    path("job_task/<int:job_id>/", views.job_task_show, name="job-task-show"),
    path("job_task/<int:job_id>/restart/", views.job_task_restart, name="job-task-restart"),
    path("job_task/<int:job_id>/destroy/", views.job_task_destroy, name="job-task-destroy"),
    # Moebooru: get "admin" + get "admin/index" (APPEND_SLASH 301s the
    # bare /admin to /admin/)
    path("admin/", views.admin_index, name="admin-index"),
    path("admin/index/", views.admin_index, name="admin-index-alt"),
    path("admin/edit_user/", views.admin_edit_user, name="admin-edit-user"),
    path("admin/reset_password/", views.admin_reset_password, name="admin-reset-password"),
    path("admin/settings/", views.admin_settings, name="admin-settings"),
    # Moebooru post#browse — the fullscreen single-post browser; the
    # canonical path is /post/browse/ (Moebooru: get "post/browse"),
    # with /browse/ kept as the short alias the site links use.
    path("post/browse/", views.post_browse, name="post-browse"),
    path("browse/", views.post_browse, name="browse"),
    # image search (Moebooru post#similar): the form at /post/similar/ and
    # the post-scoped /post/similar/<id>/; legacy /similar/ 302s here
    path("post/similar/", views.similar, name="similar"),
    path("post/similar/<int:id>/", views.similar, name="similar-post"),
    path("similar/", RedirectView.as_view(url="/post/similar/", permanent=False), name="similar-legacy"),
    path("history/", views.history_index, name="history"),
    path("history/undo/", views.history_undo, name="history-undo"),
    path("400", views.query_error, name="query-error"),
]
