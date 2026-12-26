"""Dedicated background job worker process (Moebooru ``JobTask.execute_all``).

Run alongside web workers started with ``JOB_TASK_WORKER_ENABLED=0`` so only
one process polls the queue and runs maintenance/retag/batch jobs without
contending with HTTP request threads.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand

from booru_core import jobs


class Command(BaseCommand):
    help = "Run the youjo background JobTask worker loop."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--once",
            action="store_true",
            help="Run a single queue pass and exit.",
        )

    def handle(self, *args, **options) -> None:
        if options["once"]:
            ran = jobs.run_worker_once()
            self.stdout.write(
                self.style.SUCCESS(
                    "Worker pass completed (work executed)."
                    if ran
                    else "Worker pass completed (queue idle)."
                )
            )
            return
        self.stdout.write("Starting youjo background job worker loop...")
        try:
            jobs.worker_loop()
        except KeyboardInterrupt:
            self.stdout.write("\nWorker stopped.")
