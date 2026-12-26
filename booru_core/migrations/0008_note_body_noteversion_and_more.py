# Note model alignment with Moebooru's ``notes``/``note_versions`` tables
# (SCHEMA ONLY — the data conversion lives in 0009):
#
#   * ``left``/``top`` (percentages, look-alike stub) -> ``x``/``y`` pixels;
#   * ``tags`` -> ``body`` (free text, ``<tn>`` marks translated lines);
#   * adds ``is_active``, ``version``, ``updated_at``, ``search_index``;
#   * new ``note_versions`` table (acts_as_versioned snapshots) with its own
#     tsvector search index (spec §3.3 ``trg_note_search_update``).
#
# This migration deliberately performs **no row UPDATEs**: on PostgreSQL a
# table with DEFERRABLE INITIALLY DEFERRED FK constraints (Django's default)
# queues deferred constraint-trigger events from row updates, and any
# CREATE INDEX on that table issued later in the same transaction fails with
# "cannot CREATE INDEX ... because it has pending trigger events". Keeping
# DDL and DML in separate migrations avoids the collision entirely.

from django.contrib.postgres.search import SearchVectorField
from django.db import migrations, models
from django.utils import timezone


CREATE_TRIGGER_FUNCTION = """
CREATE OR REPLACE FUNCTION youjo_note_search_index_fn() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.search_index := to_tsvector('english', COALESCE(NEW.body, ''));
    RETURN NEW;
END;
$$;
"""

DROP_TRIGGER_FUNCTION = (
    "DROP FUNCTION IF EXISTS youjo_note_search_index_fn();"
)

CREATE_NOTE_TRIGGER = """
CREATE TRIGGER youjo_note_search_index
BEFORE INSERT OR UPDATE OF body ON note
FOR EACH ROW EXECUTE FUNCTION youjo_note_search_index_fn();
"""
DROP_NOTE_TRIGGER = "DROP TRIGGER IF EXISTS youjo_note_search_index ON note;"

CREATE_NOTE_VERSION_TRIGGER = """
CREATE TRIGGER youjo_note_version_search_index
BEFORE INSERT OR UPDATE OF body ON note_versions
FOR EACH ROW EXECUTE FUNCTION youjo_note_search_index_fn();
"""
DROP_NOTE_VERSION_TRIGGER = (
    "DROP TRIGGER IF EXISTS youjo_note_version_search_index ON note_versions;"
)

CREATE_NOTE_GIN = (
    "CREATE INDEX note_search_gin ON note USING gin (search_index);"
)
DROP_NOTE_GIN = "DROP INDEX IF EXISTS note_search_gin;"

CREATE_NOTE_VERSION_GIN = (
    "CREATE INDEX note_version_search_gin ON note_versions USING gin (search_index);"
)
DROP_NOTE_VERSION_GIN = "DROP INDEX IF EXISTS note_version_search_gin;"


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0007_comment_is_spam_comment_search_index"),
    ]

    operations = [
        # --- note: rename + new fields ------------------------------------
        migrations.RenameField(model_name="note", old_name="left", new_name="x"),
        migrations.RenameField(model_name="note", old_name="top", new_name="y"),
        migrations.AddField(
            model_name="note",
            name="body",
            field=models.TextField(default=""),
        ),
        migrations.AddField(
            model_name="note",
            name="is_active",
            field=models.BooleanField(db_index=True, default=True),
        ),
        migrations.AddField(
            model_name="note",
            name="version",
            field=models.IntegerField(default=1),
        ),
        migrations.AddField(
            model_name="note",
            name="updated_at",
            field=models.DateTimeField(auto_now=True, default=timezone.now),
        ),
        migrations.AddField(
            model_name="note",
            name="search_index",
            field=SearchVectorField(editable=False, null=True),
        ),
        # --- state reconciliation (match the model definitions) -----------
        migrations.AlterField(
            model_name="note",
            name="created_at",
            field=models.DateTimeField(auto_now_add=True, db_index=True),
        ),
        migrations.AlterField(
            model_name="note",
            name="updated_at",
            field=models.DateTimeField(auto_now=True),
        ),
        # --- note indexes + tsvector pipeline ------------------------------
        migrations.AddIndex(
            model_name="note",
            index=models.Index(fields=["post"], name="idx_notes__post"),
        ),
        migrations.RunSQL(sql=CREATE_TRIGGER_FUNCTION, reverse_sql=DROP_TRIGGER_FUNCTION),
        migrations.RunSQL(sql=CREATE_NOTE_TRIGGER, reverse_sql=DROP_NOTE_TRIGGER),
        migrations.RunSQL(sql=CREATE_NOTE_GIN, reverse_sql=DROP_NOTE_GIN),
        # --- note_versions ---------------------------------------------------
        migrations.CreateModel(
            name="NoteVersion",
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
                ("version", models.IntegerField(default=1)),
                ("x", models.IntegerField(default=0)),
                ("y", models.IntegerField(default=0)),
                ("width", models.IntegerField(default=0)),
                ("height", models.IntegerField(default=0)),
                ("body", models.TextField(default="")),
                ("is_active", models.BooleanField(default=True)),
                (
                    "search_index",
                    SearchVectorField(editable=False, null=True),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "author",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=models.deletion.SET_NULL,
                        related_name="note_versions",
                        to="auth.user",
                    ),
                ),
                (
                    "note",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        related_name="versions",
                        to="booru_core.note",
                    ),
                ),
                (
                    "post",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        related_name="note_versions",
                        to="booru_core.post",
                    ),
                ),
            ],
            options={
                "db_table": "note_versions",
                "ordering": ["-id"],
            },
        ),
        migrations.AddIndex(
            model_name="noteversion",
            index=models.Index(fields=["note"], name="idx_note_versions__note"),
        ),
        migrations.AddIndex(
            model_name="noteversion",
            index=models.Index(fields=["post"], name="idx_note_versions__post"),
        ),
        migrations.AddIndex(
            model_name="noteversion",
            index=models.Index(fields=["author"], name="idx_note_versions__user"),
        ),
        migrations.RunSQL(
            sql=CREATE_NOTE_VERSION_TRIGGER, reverse_sql=DROP_NOTE_VERSION_TRIGGER
        ),
        migrations.RunSQL(
            sql=CREATE_NOTE_VERSION_GIN, reverse_sql=DROP_NOTE_VERSION_GIN
        ),
    ]
