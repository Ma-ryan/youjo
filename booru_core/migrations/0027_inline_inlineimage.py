import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0026_alter_dmail_created_at"),
    ]

    operations = [
        migrations.CreateModel(
            name="Inline",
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
                ("description", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        related_name="inlines",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": "inline",
                "ordering": ["-created_at", "-id"],
            },
        ),
        migrations.CreateModel(
            name="InlineImage",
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
                ("sequence", models.PositiveIntegerField(default=1)),
                ("md5", models.CharField(db_index=True, max_length=32)),
                ("file_ext", models.CharField(max_length=8)),
                ("width", models.PositiveIntegerField()),
                ("height", models.PositiveIntegerField()),
                (
                    "sample_width",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                (
                    "sample_height",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                ("description", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "inline",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        related_name="inline_images",
                        to="booru_core.inline",
                    ),
                ),
            ],
            options={
                "db_table": "inline_image",
                "ordering": ["sequence", "id"],
            },
        ),
        migrations.AddIndex(
            model_name="inlineimage",
            index=models.Index(
                fields=["inline", "sequence"], name="inline_image_seq_idx"
            ),
        ),
    ]
