from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0003_comment"),
    ]

    operations = [
        migrations.AddField(
            model_name="post",
            name="is_shown_in_index",
            field=models.BooleanField(default=True),
        ),
    ]
