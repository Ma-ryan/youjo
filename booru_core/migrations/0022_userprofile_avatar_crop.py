from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0021_userprofile_avatar_post_userrecord"),
    ]

    operations = [
        migrations.AddField(
            model_name="userprofile",
            name="avatar_left",
            field=models.FloatField(default=0.0),
        ),
        migrations.AddField(
            model_name="userprofile",
            name="avatar_right",
            field=models.FloatField(default=0.0),
        ),
        migrations.AddField(
            model_name="userprofile",
            name="avatar_top",
            field=models.FloatField(default=0.0),
        ),
        migrations.AddField(
            model_name="userprofile",
            name="avatar_bottom",
            field=models.FloatField(default=0.0),
        ),
    ]
