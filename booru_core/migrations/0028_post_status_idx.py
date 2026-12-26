# Moebooru parity: ``post_status_idx`` — btree (status) WHERE status <
# 'active' (enum order deleted < flagged < pending < active), i.e. a
# partial index over the non-active statuses. Serves the moderation
# lists and ``status:`` searches without a seq scan. CharField parity:
# the enum comparison becomes an IN list.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('booru_core', '0027_inline_inlineimage'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='post',
            index=models.Index(
                fields=['status'],
                condition=models.Q(
                    ('status__in', ['pending', 'deleted', 'flagged'])
                ),
                name='post_status_idx',
            ),
        ),
    ]
