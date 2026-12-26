"""
Initial schema: extensions first, then models and indexes.

The btree_gin + pg_trgm extensions must exist before the GIN indexes are
created, so they are applied at the top of this migration.
"""
import django.contrib.postgres.fields.array
import django.contrib.postgres.indexes
import django.contrib.postgres.operations
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # --- required PostgreSQL extensions (before any GIN index) --------
        django.contrib.postgres.operations.BtreeGinExtension(),
        django.contrib.postgres.operations.TrigramExtension(),
        # --- models ---------------------------------------------------------
        migrations.CreateModel(
            name="Tag",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(db_index=True, max_length=128, unique=True)),
                ("tag_type", models.SmallIntegerField(choices=[(0, "General"), (1, "Artist"), (3, "Copyright"), (4, "Character"), (5, "Circle"), (6, "Faults")], default=0)),
                ("post_count", models.IntegerField(default=0)),
                ("ambiguous", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "tag",
                "ordering": [],
            },
        ),
        migrations.CreateModel(
            name="Post",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("file_size", models.BigIntegerField()),
                ("width", models.IntegerField()),
                ("height", models.IntegerField()),
                ("md5", models.CharField(db_index=True, max_length=32, unique=True)),
                ("file_ext", models.CharField(max_length=8)),
                ("sample_width", models.IntegerField(blank=True, null=True)),
                ("sample_height", models.IntegerField(blank=True, null=True)),
                ("sample_file_size", models.BigIntegerField(default=0)),
                ("preview_width", models.IntegerField(default=150)),
                ("preview_height", models.IntegerField(default=150)),
                ("actual_preview_width", models.IntegerField(default=150)),
                ("actual_preview_height", models.IntegerField(default=150)),
                ("rating", models.CharField(default="q", max_length=1)),
                ("score", models.IntegerField(default=0)),
                ("status", models.CharField(choices=[("active", "Active"), ("pending", "Pending (held)"), ("deleted", "Deleted")], db_index=True, default="active", max_length=16)),
                ("source", models.TextField(blank=True, default="")),
                ("has_children", models.BooleanField(default=False)),
                ("cached_tags", models.TextField(blank=True, default="")),
                ("tag_array", django.contrib.postgres.fields.array.ArrayField(base_field=models.CharField(max_length=128), default=list, size=None)),
                ("creator", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="posts", to=settings.AUTH_USER_MODEL)),
                ("parent", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="children", to="booru_core.post")),
            ],
            options={
                "db_table": "post",
                "ordering": [],
            },
        ),
        migrations.CreateModel(
            name="Note",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("left", models.IntegerField(default=0)),
                ("top", models.IntegerField(default=0)),
                ("width", models.IntegerField(default=0)),
                ("height", models.IntegerField(default=0)),
                ("tags", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("post", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="notes", to="booru_core.post")),
                ("author", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="notes", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "db_table": "note",
                "ordering": ["id"],
            },
        ),
        # --- indexes ----------------------------------------------------------
        # pg_trgm GIN index for tag autocomplete / substring search
        migrations.AddIndex(
            model_name="tag",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["name"], name="tag_name_trgm_gin", opclasses=["gin_trgm_ops"]
            ),
        ),
        migrations.AddIndex(
            model_name="tag",
            index=models.Index(fields=["-created_at"], name="tag_created_at_desc_idx"),
        ),
        migrations.AddIndex(
            model_name="tag",
            index=models.Index(fields=["-post_count"], name="tag_post_count_desc_idx"),
        ),
        migrations.AddIndex(
            model_name="tag",
            index=models.Index(fields=["tag_type", "-created_at"], name="tag_type_created_idx"),
        ),
        # Composite GIN (btree_gin): tag_array @> ARRAY[...] + id (bigint)
        migrations.AddIndex(
            model_name="post",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["tag_array", "id"],
                name="post_tag_array_id_gin",
                opclasses=["array_ops", "int8_ops"],
            ),
        ),
        migrations.AddIndex(
            model_name="post",
            index=models.Index(fields=["-id"], name="post_id_desc_idx"),
        ),
        migrations.AddIndex(
            model_name="post",
            index=models.Index(fields=["-score", "-id"], name="post_score_desc_idx"),
        ),
        migrations.AddIndex(
            model_name="post",
            index=models.Index(fields=["-created_at"], name="post_created_at_desc_idx"),
        ),
    ]
