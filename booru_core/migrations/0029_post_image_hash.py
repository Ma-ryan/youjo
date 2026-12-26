from django.db import migrations

from booru_core.models import ImageHashField


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0028_post_status_idx"),
    ]

    operations = [
        migrations.AddField(
            model_name="post",
            name="image_hash",
            field=ImageHashField(blank=True, null=True),
        ),
    ]
