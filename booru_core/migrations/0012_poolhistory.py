"""PoolHistory — pool activity audit trail (schema only).

SCHEMA ONLY: no row DML in this migration. On tables with Django's
DEFERRABLE INITIALLY DEFERRED FK constraints, row UPDATEs in the same
transaction as a later CREATE INDEX leave pending trigger events (see
0008's docstring).

``pool_id`` is denormalized (no FK) like Moebooru's
``histories.group_by_id``: rows must survive the pool's hard delete.
"""
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0011_pool_poolpost"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PoolHistory",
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
                ("pool_id", models.BigIntegerField(blank=True, null=True)),
                (
                    "pool_name",
                    models.CharField(blank=True, max_length=255, null=True),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("action", models.CharField(db_index=True, max_length=32)),
                ("name", models.CharField(blank=True, max_length=255, null=True)),
                ("name_previous", models.CharField(blank=True, max_length=255, null=True)),
                ("description", models.TextField(blank=True, null=True)),
                ("description_previous", models.TextField(blank=True, null=True)),
                ("is_public", models.BooleanField(blank=True, null=True)),
                ("is_public_previous", models.BooleanField(blank=True, null=True)),
                ("is_active", models.BooleanField(blank=True, null=True)),
                ("is_active_previous", models.BooleanField(blank=True, null=True)),
                ("post_id", models.BigIntegerField(blank=True, null=True)),
                ("post_id_previous", models.BigIntegerField(blank=True, null=True)),
                ("sequence", models.CharField(blank=True, max_length=255, null=True)),
                ("sequence_previous", models.CharField(blank=True, max_length=255, null=True)),
                ("active", models.BooleanField(blank=True, null=True)),
                ("active_previous", models.BooleanField(blank=True, null=True)),
                (
                    "user",
                    models.ForeignKey(
                        null=True,
                        on_delete=models.deletion.SET_NULL,
                        related_name="pool_histories",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": "pool_history",
                "ordering": ["-id"],
            },
        ),
        migrations.AddIndex(
            model_name="poolhistory",
            index=models.Index(
                fields=["pool_id", "-id"], name="idx_pool_history__pool"
            ),
        ),
        migrations.AddIndex(
            model_name="poolhistory",
            index=models.Index(
                fields=["user", "-id"], name="idx_pool_history__user"
            ),
        ),
    ]
