import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0022_userprofile_avatar_crop"),
    ]

    operations = [
        migrations.AddField(
            model_name="userprofile",
            name="has_mail",
            field=models.BooleanField(default=False),
        ),
        migrations.CreateModel(
            name="Dmail",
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
                ("title", models.CharField(max_length=100)),
                ("body", models.TextField()),
                ("has_seen", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(db_index=True)),
                (
                    "sender",
                    models.ForeignKey(
                        db_column="from_id",
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="dmails_sent",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "to",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="dmails_received",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "parent",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="replies",
                        to="booru_core.dmail",
                    ),
                ),
            ],
            options={
                "db_table": "dmail",
                "ordering": ["-created_at", "-id"],
            },
        ),
        migrations.AddIndex(
            model_name="dmail",
            index=models.Index(
                fields=["to", "created_at"], name="dmail_to_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="dmail",
            index=models.Index(
                fields=["sender", "created_at"], name="dmail_from_idx"
            ),
        ),
    ]
