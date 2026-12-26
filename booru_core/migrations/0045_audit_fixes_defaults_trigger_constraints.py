"""Audit remediation migration:
1. Align UserProfile.always_resize_images and receive_dmails defaults to False
   (matching Moebooru db/structure.sql) and reset pre-existing rows that
   silently inherited True while both preferences were unwired.
2. Fix PostgreSQL ``youjo_post_change_seq_fn()`` trigger so a full ``post.save()``
   carrying a stale/zero ``change_seq`` can never rewind ``change_seq`` backwards,
   and mark ``post_change_seq`` owned by ``post.change_seq``.
3. Deduplicate any existing PostFrame rows and add a UniqueConstraint on
   (post, source_left, source_top, source_width, source_height).
4. Tighten ``pools_posts.sequence_sort_key`` regex to ``^[0-9]{1,18}$`` so
   >18-digit strings are not truncated on the right by ``lpad(..., 18, '0')``.
"""

from django.db import migrations, models


_CHANGE_SEQ_FIX_SQL = """
ALTER SEQUENCE post_change_seq OWNED BY post.change_seq;

CREATE OR REPLACE FUNCTION youjo_post_change_seq_fn() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.change_seq IS NULL OR NEW.change_seq <= 0 THEN
      NEW.change_seq := nextval('post_change_seq');
    END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'UPDATE' THEN
    IF NEW.change_seq IS NULL OR NEW.change_seq <= OLD.change_seq THEN
      IF (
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
      ELSE
        NEW.change_seq := OLD.change_seq;
      END IF;
    END IF;
    RETURN NEW;
  END IF;

  RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

_CHANGE_SEQ_OLD_SQL = """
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
"""

_SEQ_SORT_KEY_FIX_SQL = """
DROP INDEX IF EXISTS pools_posts_seq_sort_idx;
ALTER TABLE pools_posts DROP COLUMN IF EXISTS sequence_sort_key;
ALTER TABLE pools_posts
  ADD COLUMN sequence_sort_key text GENERATED ALWAYS AS (
    CASE
      WHEN sequence ~ '^[0-9]{1,18}$' THEN ('0' || lpad(sequence, 18, '0'))
      ELSE ('1' || sequence)
    END
  ) STORED;
CREATE INDEX pools_posts_seq_sort_idx
  ON pools_posts (pool_id, sequence_sort_key, post_id)
  WHERE active;
"""

_SEQ_SORT_KEY_OLD_SQL = """
DROP INDEX IF EXISTS pools_posts_seq_sort_idx;
ALTER TABLE pools_posts DROP COLUMN IF EXISTS sequence_sort_key;
ALTER TABLE pools_posts
  ADD COLUMN sequence_sort_key text GENERATED ALWAYS AS (
    CASE
      WHEN sequence ~ '^[0-9]+$' THEN ('0' || lpad(sequence, 18, '0'))
      ELSE ('1' || sequence)
    END
  ) STORED;
CREATE INDEX pools_posts_seq_sort_idx
  ON pools_posts (pool_id, sequence_sort_key, post_id)
  WHERE active;
"""


def _reset_profile_defaults_and_dedupe_frames(apps, schema_editor):
    UserProfile = apps.get_model("booru_core", "UserProfile")
    UserProfile.objects.filter(receive_dmails=True).update(receive_dmails=False)
    UserProfile.objects.filter(always_resize_images=True).update(always_resize_images=False)

    PostFrame = apps.get_model("booru_core", "PostFrame")
    seen: set[tuple[int, int, int, int, int]] = set()
    dup_ids: list[int] = []
    for pf in PostFrame.objects.order_by("id"):
        key = (
            pf.post_id,
            pf.source_left,
            pf.source_top,
            pf.source_width,
            pf.source_height,
        )
        if key in seen:
            dup_ids.append(pf.id)
        else:
            seen.add(key)
    if dup_ids:
        PostFrame.objects.filter(id__in=dup_ids).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0044_userprofile_use_browser_default_false"),
    ]

    operations = [
        migrations.AlterField(
            model_name="userprofile",
            name="always_resize_images",
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name="userprofile",
            name="receive_dmails",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(
            _reset_profile_defaults_and_dedupe_frames,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.AddConstraint(
            model_name="postframe",
            constraint=models.UniqueConstraint(
                fields=(
                    "post",
                    "source_left",
                    "source_top",
                    "source_width",
                    "source_height",
                ),
                name="post_frame_unique_coords",
            ),
        ),
        migrations.RunSQL(
            sql=_CHANGE_SEQ_FIX_SQL,
            reverse_sql=_CHANGE_SEQ_OLD_SQL,
        ),
        migrations.RunSQL(
            sql=_SEQ_SORT_KEY_FIX_SQL,
            reverse_sql=_SEQ_SORT_KEY_OLD_SQL,
        ),
    ]
