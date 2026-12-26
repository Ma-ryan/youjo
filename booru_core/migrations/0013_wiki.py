"""Wiki pages + versions (Moebooru wiki_pages / wiki_page_versions).

Schema-only migration (no row DML), so the deferred-FK / CREATE INDEX
quirk documented in 0008/0010/0011/0012 does not apply.

* ``wiki_pages`` — one row per page; ``title`` unique (normalized to
  lowercase underscores); ``search_index`` tsvector over title + body,
  maintained by a BEFORE trigger and GIN-indexed (same pattern as
  note/comment full-text search).
* ``wiki_page_versions`` — one immutable snapshot per versioned save;
  unique ``(wiki_page, version)``.
"""

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
from django.contrib.postgres.search import SearchVectorField


SEARCH_INDEX_FN = """
CREATE OR REPLACE FUNCTION youjo_wiki_page_search_index_fn() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.search_index := to_tsvector('english',
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.body, ''));
    RETURN NEW;
END;
$$;
"""

DROP_SEARCH_INDEX_FN = "DROP FUNCTION IF EXISTS youjo_wiki_page_search_index_fn();"

CREATE_TRIGGER = """
CREATE TRIGGER youjo_wiki_page_search_index
BEFORE INSERT OR UPDATE ON wiki_pages
FOR EACH ROW EXECUTE FUNCTION youjo_wiki_page_search_index_fn();
"""

DROP_TRIGGER = (
    "DROP TRIGGER IF EXISTS youjo_wiki_page_search_index ON wiki_pages;"
)

CREATE_GIN = (
    "CREATE INDEX wiki_page_search_gin ON wiki_pages USING gin (search_index);"
)

DROP_GIN = "DROP INDEX IF EXISTS wiki_page_search_gin;"


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0012_poolhistory"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="WikiPage",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("title", models.CharField(db_index=True, max_length=255, unique=True)),
                ("body", models.TextField(default="")),
                ("is_locked", models.BooleanField(db_index=True, default=False)),
                ("version", models.IntegerField(default=1)),
                ("ip_addr", models.GenericIPAddressField(blank=True, null=True)),
                ("search_index", SearchVectorField(editable=False, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "wiki_pages",
                "ordering": ["title"],
            },
        ),
        migrations.CreateModel(
            name="WikiPageVersion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("title", models.CharField(max_length=255)),
                ("body", models.TextField(default="")),
                ("is_locked", models.BooleanField(default=False)),
                ("version", models.IntegerField(default=1)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "wiki_page_versions",
                "ordering": ["-version"],
            },
        ),
        migrations.AddField(
            model_name="wikipage",
            name="user",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="wiki_pages",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="wikipageversion",
            name="user",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="wiki_page_versions",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="wikipageversion",
            name="wiki_page",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="versions",
                to="booru_core.wikipage",
            ),
        ),
        migrations.AddIndex(
            model_name="wikipage",
            index=models.Index(fields=["user"], name="idx_wiki_pages__user"),
        ),
        migrations.AddIndex(
            model_name="wikipage",
            index=models.Index(fields=["-updated_at"], name="idx_wiki_pages__updated_at"),
        ),
        migrations.AddIndex(
            model_name="wikipageversion",
            index=models.Index(
                fields=["user", "-id"], name="idx_wiki_page_versions__user"
            ),
        ),
        migrations.AddConstraint(
            model_name="wikipageversion",
            constraint=models.UniqueConstraint(
                fields=["wiki_page", "version"],
                name="uniq_wiki_page_versions__version",
            ),
        ),
        migrations.RunSQL(SEARCH_INDEX_FN, DROP_SEARCH_INDEX_FN),
        migrations.RunSQL(CREATE_TRIGGER, DROP_TRIGGER),
        migrations.RunSQL(CREATE_GIN, DROP_GIN),
    ]
