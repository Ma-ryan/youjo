from django.db import migrations, models


def seed_recurring_jobs(apps, schema_editor):
    # Moebooru parity: the recurring maintenance job is created by the
    # migration itself (20081105030832_add_periodic_maintenance...), so the
    # worker threads that start in each server process never race to create
    # it.
    JobTask = apps.get_model("booru_core", "JobTask")
    if not JobTask.objects.filter(task_type="periodic_maintenance").exists():
        JobTask.objects.create(
            task_type="periodic_maintenance",
            status="pending",
            repeat_count=-1,
            data={"next_run": 0},
        )


def unseed_recurring_jobs(apps, schema_editor):
    JobTask = apps.get_model("booru_core", "JobTask")
    JobTask.objects.filter(task_type="periodic_maintenance").delete()


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0023_dmail_userprofile_has_mail"),
    ]

    operations = [
        migrations.CreateModel(
            name="JobTask",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("task_type", models.CharField(max_length=64)),
                ("data", models.JSONField(blank=True, default=dict)),
                ("status", models.CharField(default="pending", max_length=16)),
                ("status_message", models.TextField(blank=True, default="")),
                ("repeat_count", models.IntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "job_tasks",
            },
        ),
        migrations.AddIndex(
            model_name="jobtask",
            index=models.Index(fields=["status", "-id"], name="job_tasks_status_id_idx"),
        ),
        migrations.RunPython(seed_recurring_jobs, unseed_recurring_jobs),
    ]
