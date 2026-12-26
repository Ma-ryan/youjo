"""PostHistory — post edit audit log (Moebooru histories/history_changes).

SCHEMA ONLY: no row DML in this migration. On tables with Django's
DEFERRABLE INITIALLY DEFERRED FK constraints, two row UPDATE statements in
one transaction leave pending trigger events and break a later CREATE INDEX
in the same transaction (see 0008's docstring).
"""
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0009_note_data_conversion"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PostHistory",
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
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("tags", models.TextField(blank=True, null=True)),
                ("tags_previous", models.TextField(blank=True, null=True)),
                ("rating", models.CharField(blank=True, max_length=1, null=True)),
                ("rating_previous", models.CharField(blank=True, max_length=1, null=True)),
                ("source", models.TextField(blank=True, null=True)),
                ("source_previous", models.TextField(blank=True, null=True)),
                ("parent_id", models.BigIntegerField(blank=True, null=True)),
                ("parent_id_previous", models.BigIntegerField(blank=True, null=True)),
                ("is_rating_locked", models.BooleanField(blank=True, null=True)),
                (
                    "is_rating_locked_previous",
                    models.BooleanField(blank=True, null=True),
                ),
                ("is_note_locked", models.BooleanField(blank=True, null=True)),
                ("is_note_locked_previous", models.BooleanField(blank=True, null=True)),
                ("is_shown_in_index", models.BooleanField(blank=True, null=True)),
                (
                    "is_shown_in_index_previous",
                    models.BooleanField(blank=True, null=True),
                ),
                (
                    "post",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        to="booru_core.post",
                        related_name="history",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=models.deletion.SET_NULL,
                        to=settings.AUTH_USER_MODEL,
                        related_name="post_histories",
                    ),
                ),
            ],
            options={
                "db_table": "post_history",
                "ordering": ["-id"],
            },
        ),
        migrations.AddIndex(
            model_name="posthistory",
            index=models.Index(fields=["post", "-id"], name="idx_post_history__post"),
        ),
        migrations.AddIndex(
            model_name="posthistory",
            index=models.Index(fields=["user"], name="idx_post_history__user"),
        ),
    ]
