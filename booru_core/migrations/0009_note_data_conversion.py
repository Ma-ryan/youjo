# Data conversion for the note model alignment (companion to 0008).
#
# Runs the look-alike stub's percentage coordinates to full-size pixels and
# moves the stub's ``tags`` into ``body``. Setting ``body`` fires the
# ``youjo_note_search_index`` BEFORE trigger (installed in 0008), which
# populates ``search_index`` — no separate backfill is needed.
#
# No CREATE INDEX is issued here (see 0008's docstring for why DML and
# index builds must not share a transaction on this table).

from django.db import migrations

CONVERT_PERCENT_TO_PX = """
UPDATE note AS n
SET
    x = round(n.x * 0.01 * p.width)::int,
    y = round(n.y * 0.01 * p.height)::int,
    width = round(n.width * 0.01 * p.width)::int,
    height = round(n.height * 0.01 * p.height)::int,
    body = n.tags
FROM post AS p
WHERE n.post_id = p.id;
"""


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0008_note_body_noteversion_and_more"),
    ]

    operations = [
        migrations.RunSQL(sql=CONVERT_PERCENT_TO_PX, reverse_sql=""),
        migrations.RemoveField(model_name="note", name="tags"),
    ]
