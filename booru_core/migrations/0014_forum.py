"""Forums (Moebooru ``forum_posts``) + user read marker.

Schema-only migration (no row DML).

* ``forum_post`` — Moebooru's flat single-table forum: topics have
  ``parent_id NULL``; replies point at their topic. ``search_index``
  tsvector over title + body (trigger + GIN, same pattern as
  note/comment/wiki full-text search).
* ``user_profile.last_forum_topic_read_at`` — Moebooru
  ``users.last_forum_topic_read_at`` (moved onto the profile table,
  which is youjo's account-data table).
"""
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
from django.contrib.postgres.search import SearchVectorField


SEARCH_INDEX_FN = """
CREATE OR REPLACE FUNCTION youjo_forum_post_search_index_fn() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.search_index := to_tsvector('english',
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.body, ''));
    RETURN NEW;
END;
$$;
"""

DROP_SEARCH_INDEX_FN = (
    "DROP FUNCTION IF EXISTS youjo_forum_post_search_index_fn();"
)

CREATE_TRIGGER = """
CREATE TRIGGER youjo_forum_post_search_index
BEFORE INSERT OR UPDATE ON forum_post
FOR EACH ROW EXECUTE FUNCTION youjo_forum_post_search_index_fn();
"""

DROP_TRIGGER = "DROP TRIGGER IF EXISTS youjo_forum_post_search_index ON forum_post;"

CREATE_GIN = (
    "CREATE INDEX forum_post_search_gin ON forum_post USING gin (search_index);"
)

DROP_GIN = "DROP INDEX IF EXISTS forum_post_search_gin;"


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0013_wiki"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ForumPost",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("title", models.CharField(blank=True, default="", max_length=255)),
                ("body", models.TextField()),
                ("response_count", models.IntegerField(default=0)),
                ("is_sticky", models.BooleanField(default=False)),
                ("is_locked", models.BooleanField(default=False)),
                ("search_index", SearchVectorField(editable=False, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "forum_post",
                "ordering": ["id"],
            },
        ),
        migrations.AddField(
            model_name="userprofile",
            name="last_forum_topic_read_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="forumpost",
            name="creator",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="forum_posts",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="forumpost",
            name="last_updated_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="forum_posts_updated",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="forumpost",
            name="parent",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="children",
                to="booru_core.forumpost",
            ),
        ),
        migrations.AddIndex(
            model_name="forumpost",
            index=models.Index(
                fields=["parent", "id"], name="idx_forum_post__parent"
            ),
        ),
        migrations.AddIndex(
            model_name="forumpost",
            index=models.Index(
                fields=["-updated_at"], name="idx_forum_post__updated_at"
            ),
        ),
        migrations.RunSQL(SEARCH_INDEX_FN, DROP_SEARCH_INDEX_FN),
        migrations.RunSQL(CREATE_TRIGGER, DROP_TRIGGER),
        migrations.RunSQL(CREATE_GIN, DROP_GIN),
    ]
