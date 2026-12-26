"""Add Post.is_held, Post.change_seq (+ PG sequence & trigger), Post JPEG
derivative metadata (jpeg_width/jpeg_height/jpeg_file_size), Post.frames /
frames_pending, and the PostFrame model (Moebooru feature parity).
"""
from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


_CHANGE_SEQ_SQL = """
CREATE SEQUENCE IF NOT EXISTS post_change_seq;

CREATE OR REPLACE FUNCTION youjo_post_change_seq_fn() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.change_seq IS NULL OR NEW.change_seq = 0 THEN
      NEW.change_seq := nextval('post_change_seq');
    END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'UPDATE' THEN
    IF NEW.change_seq = OLD.change_seq AND (
      NEW.cached_tags IS DISTINCT FROM OLD.cached_tags
      OR NEW.tag_array IS DISTINCT FROM OLD.tag_array
      OR NEW.rating IS DISTINCT FROM OLD.rating
      OR NEW.source IS DISTINCT FROM OLD.source
      OR NEW.parent_id IS DISTINCT FROM OLD.parent_id
      OR NEW.has_children IS DISTINCT FROM OLD.has_children
      OR NEW.status IS DISTINCT FROM OLD.status
      OR NEW.is_held IS DISTINCT FROM OLD.is_held
      OR NEW.is_shown_in_index IS DISTINCT FROM OLD.is_shown_in_index
      OR NEW.is_note_locked IS DISTINCT FROM OLD.is_note_locked
      OR NEW.is_rating_locked IS DISTINCT FROM OLD.is_rating_locked
      OR NEW.score IS DISTINCT FROM OLD.score
      OR NEW.approver_id IS DISTINCT FROM OLD.approver_id
      OR NEW.frames IS DISTINCT FROM OLD.frames
      OR NEW.frames_pending IS DISTINCT FROM OLD.frames_pending
    ) THEN
      NEW.change_seq := nextval('post_change_seq');
    END IF;
    RETURN NEW;
  END IF;

  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS youjo_post_change_seq ON post;
CREATE TRIGGER youjo_post_change_seq
  BEFORE INSERT OR UPDATE ON post
  FOR EACH ROW EXECUTE FUNCTION youjo_post_change_seq_fn();
"""

_CHANGE_SEQ_REVERSE_SQL = """
DROP TRIGGER IF EXISTS youjo_post_change_seq ON post;
DROP FUNCTION IF EXISTS youjo_post_change_seq_fn();
DROP SEQUENCE IF EXISTS post_change_seq;
"""

_BACKFILL_CHANGE_SEQ_SQL = """
UPDATE post
SET change_seq = nextval('post_change_seq')
WHERE change_seq = 0;
"""


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0042_pgvector_functional_indexes_triggers"),
    ]

    operations = [
        migrations.AddField(
            model_name="post",
            name="jpeg_width",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="post",
            name="jpeg_height",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="post",
            name="jpeg_file_size",
            field=models.BigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="post",
            name="is_held",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="post",
            name="change_seq",
            field=models.BigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="post",
            name="frames",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="post",
            name="frames_pending",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.CreateModel(
            name="PostFrame",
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
                ("is_target", models.BooleanField(default=False)),
                ("is_active", models.BooleanField(default=False)),
                ("is_created", models.BooleanField(default=False)),
                ("source_top", models.IntegerField()),
                ("source_left", models.IntegerField()),
                ("source_width", models.IntegerField()),
                ("source_height", models.IntegerField()),
                (
                    "created_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                (
                    "post",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="post_frames",
                        to="booru_core.post",
                    ),
                ),
            ],
            options={
                "db_table": "post_frame",
            },
        ),
        migrations.AddIndex(
            model_name="post",
            index=models.Index(
                condition=models.Q(("is_held", True)),
                fields=["-id"],
                name="post_is_held_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="post",
            index=models.Index(
                fields=["change_seq"],
                name="post_change_seq_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="postframe",
            index=models.Index(
                fields=["post", "is_active"],
                name="post_frame_post_active_idx",
            ),
        ),
        migrations.RunSQL(
            sql=_CHANGE_SEQ_SQL,
            reverse_sql=_CHANGE_SEQ_REVERSE_SQL,
        ),
        migrations.RunSQL(
            sql=_BACKFILL_CHANGE_SEQ_SQL,
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
