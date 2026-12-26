import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0024_jobtask"),
    ]

    operations = [
        migrations.AddField(
            model_name="userprofile",
            name="invite_count",
            field=models.IntegerField(default=0),
        ),
        migrations.AddField(
            model_name="userprofile",
            name="invited_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="invited_profiles",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
