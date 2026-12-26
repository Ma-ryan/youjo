import os

from django.apps import AppConfig


class BooruMediaConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "booru_media"

    def ready(self) -> None:
        # Cap libvips' internal thread pool and disable its per-process op
        # cache: under multi-worker WSGI/Granian, default libvips settings
        # spawn cores×workers threads and hoard ~100 MiB of cached ops per
        # worker process.
        try:
            import pyvips as vips

            concurrency = max(1, int(os.environ.get("VIPS_CONCURRENCY", "2")))
            vips.concurrency_set(concurrency)
            vips.cache_set_max(0)
        except Exception:
            pass
