"""Pools + PoolPost (Moebooru pools/pools_posts).

SCHEMA ONLY: no row DML in this migration. On tables with Django's
DEFERRABLE INITIALLY DEFERRED FK constraints, row UPDATEs in the same
transaction as a later CREATE INDEX leave pending trigger events (see
0008's docstring).
"""
from django.conf import settings
from django.contrib.postgres.search import SearchVectorField
from django.db import migrations, models


SEARCH_INDEX_FN = """
CREATE OR REPLACE FUNCTION youjo_pool_search_index_fn() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.search_index := to_tsvector('english',
        COALESCE(NEW.name, '') || ' ' || COALESCE(NEW.description, ''));
    RETURN NEW;
END;
$$;
"""

POOL_TRIGGER = """
CREATE TRIGGER youjo_pool_search_index
BEFORE INSERT OR UPDATE OF name, description ON pools
FOR EACH ROW EXECUTE FUNCTION youjo_pool_search_index_fn();
"""

POOL_GIN = "CREATE INDEX pool_search_gin ON pools USING gin (search_index);"


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0010_posthistory"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Pool",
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
                ("name", models.CharField(db_index=True, max_length=255, unique=True)),
                ("description", models.TextField(blank=True, default="")),
                ("is_public", models.BooleanField(default=True)),
                ("is_active", models.BooleanField(default=True, db_index=True)),
                ("post_count", models.IntegerField(db_index=True, default=0)),
                ("search_index", SearchVectorField(editable=False, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
                (
                    "creator",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        to=settings.AUTH_USER_MODEL,
                        related_name="pools",
                    ),
                ),
            ],
            options={
                "db_table": "pools",
                "ordering": ["name"],
            },
        ),
        migrations.CreateModel(
            name="PoolPost",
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
                ("sequence", models.CharField(default="0", max_length=255)),
                ("active", models.BooleanField(default=True, db_index=True)),
                ("next_post_id", models.BigIntegerField(blank=True, null=True)),
                ("prev_post_id", models.BigIntegerField(blank=True, null=True)),
                (
                    "pool",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        to="booru_core.pool",
                        related_name="pool_posts",
                    ),
                ),
                (
                    "post",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        to="booru_core.post",
                        related_name="pool_posts",
                    ),
                ),
            ],
            options={
                "db_table": "pools_posts",
                "unique_together": {("pool", "post")},
            },
        ),
        migrations.AddIndex(
            model_name="pool",
            index=models.Index(fields=["-created_at"], name="idx_pools__created_at"),
        ),
        migrations.AddIndex(
            model_name="pool",
            index=models.Index(fields=["-updated_at"], name="idx_pools__updated_at"),
        ),
        migrations.AddIndex(
            model_name="poolpost",
            index=models.Index(fields=["post", "pool"], name="idx_pools_posts__post"),
        ),
        migrations.RunSQL(sql=SEARCH_INDEX_FN, reverse_sql=""),
        migrations.RunSQL(sql=POOL_TRIGGER, reverse_sql=""),
        migrations.RunSQL(sql=POOL_GIN, reverse_sql=""),
    ]
