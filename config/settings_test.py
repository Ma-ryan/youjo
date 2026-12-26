"""Test settings: everything is identical to ``config.settings`` except
the security posture.

The real module fails closed — DEBUG off by default and the built-in
development SECRET_KEY refused when DEBUG is off. The test process
provides neither a secret nor a meaningful DEBUG value, and tests must
run with the dev posture (session signing, debug pages) without real
secrets, so the suite pins DEBUG=1 and an explicit test-only key before
importing the real module.

The server (config/asgi.py, run.sh) never touches this file.
"""
import os

os.environ.setdefault("DEBUG", "1")
os.environ.setdefault("SECRET_KEY", "youjo-pytest-secret-key-not-for-production")
# the popular-tags sidebar scan (booru_ui.views._popular_sidebar_tags)
# runs uncached in tests
os.environ.setdefault("POPULAR_TAGS_TTL", "0")
# the IP-ban set cache (booru_ui.middleware) must see ban changes made
# mid-test immediately
os.environ.setdefault("IP_BAN_CACHE_TTL", "0")
# isolate tests from Redis and connection pooling (clean test DB teardown)
os.environ.setdefault("REDIS_URL", "none")
os.environ.setdefault("DB_POOL", "0")

from config import settings as _real
from config.settings import *  # noqa: E402,F401,F403

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.dummy.DummyCache",
    }
}
SESSION_ENGINE = "django.contrib.sessions.backends.db"
ASYNC_TAG_RULE_APPROVAL = False

# sanity: the wrapper must have forced the dev posture
assert DEBUG is True
assert SECRET_KEY != _real._INSECURE_DEV_SECRET
