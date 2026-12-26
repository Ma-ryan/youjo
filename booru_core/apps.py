import sys

from django.apps import AppConfig


class BooruCoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "booru_core"

    def ready(self):
        # Connect model signals (User post_save -> UserProfile creation).
        from booru_core import signals  # noqa: F401

        # Start the background job worker (Moebooru's job_task process),
        # one daemon thread per Granian worker. Never under pytest: the
        # tests exercise the queue synchronously and must own it. Gated
        # on JOB_TASK_WORKER_ENABLED (default off) so management commands
        # don't spawn a worker; run.sh enables it for the server.
        if "pytest" in sys.modules:
            return
        from booru_core import jobs

        jobs.start_worker_if_enabled()
