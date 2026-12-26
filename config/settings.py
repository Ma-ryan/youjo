"""
Django settings for "youjo" — a high-performance, moebooru-compatible imageboard.

Lean configuration: no Django REST Framework, no admin, no sessions.
Django 5.x + psycopg 3 against PostgreSQL 16+ (btree_gin + pg_trgm).
There is intentionally **no SQLite fallback** — non-Postgres DATABASE_URL
values raise at import time.
"""
import os
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus, urlparse

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name, default)


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------
# Fail closed: DEBUG off by default, and the built-in development secret
# is refused when DEBUG is off (session signing with a public secret lets
# anyone forge auth cookies). Local development opts back in via .env
# (DEBUG=1) — see .env.example.
DEBUG = env("DEBUG", "0") == "1"

_INSECURE_DEV_SECRET = "insecure-dev-secret-key-set-SECRET_KEY-in-production"


def _resolve_secret_key(secret: str | None, debug: bool) -> str:
    """SECRET_KEY policy: an explicit unique value always wins; the
    built-in development secret is only acceptable while DEBUG is on."""
    if not secret or secret == _INSECURE_DEV_SECRET:
        if debug:
            return _INSECURE_DEV_SECRET
        raise ImproperlyConfigured(
            "SECRET_KEY must be set to a unique value when DEBUG is off — "
            "the built-in development secret is public and would let "
            "anyone forge session cookies. Set the SECRET_KEY env var."
        )
    return secret


SECRET_KEY = _resolve_secret_key(env("SECRET_KEY"), DEBUG)
ALLOWED_HOSTS = [h.strip() for h in env("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]

# Proxy/TLS: when the app sits behind a reverse proxy that terminates TLS
# (deploy/nginx.conf.example), TRUSTED_PROXY_CIDRS names the proxy hops;
# booru_ui.middleware.client_ip then honours X-Forwarded-For (IP bans are
# dead otherwise — REMOTE_ADDR is the proxy's address), and
# X-Forwarded-Proto is trusted so is_secure() drives the HSTS/secure-cookie
# headers below.
TRUSTED_PROXY_CIDRS = env("TRUSTED_PROXY_CIDRS", "") or ""
if TRUSTED_PROXY_CIDRS:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Secure cookies + HSTS in any non-debug deployment (HSTS is only emitted
# on requests Django sees as secure — direct plain-HTTP dev traffic is
# unaffected while DEBUG=1).
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SECURE_HSTS_SECONDS = 31536000 if not DEBUG else 0

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.postgres",
    "django.contrib.staticfiles",
    # youjo apps
    "booru_core",
    "booru_media",
    "api",
    "booru_ui",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # WhiteNoise must sit right after SecurityMiddleware so it can honour
    # SECURE_* content-encoding headers; serves /static/ under Granian.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    # IP ban enforcement early: block banned IPs before session/auth/API
    # credential checks or user cookie emission (WhiteNoise serves /static/
    # ahead of it).
    "booru_ui.middleware.IpBanMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # Stateless API key / Basic Auth for Moebooru clients (zero DB queries
    # for browser/anonymous traffic; sets token-only CSRF exemption before
    # CsrfViewMiddleware).
    "booru_ui.middleware.ApiKeyAuthMiddleware",
    # Moebooru init_cookies parity: has_mail / user_id / mod_pending
    # cookies for logged-in users (client-side menu + mail badge).
    "booru_ui.middleware.UserCookieMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "booru_ui.context_processors.moebooru_context",
            ],
        },
    },
]


# ---------------------------------------------------------------------------
# Database — PostgreSQL only (psycopg 3 driver, no SQLite fallback)
# ---------------------------------------------------------------------------
def _parse_database_url(url: str) -> dict:
    """Parse DATABASE_URL into Django's DATABASES entry.

    Raises ImproperlyConfigured for anything that is not PostgreSQL.
    """
    if not url:
        raise ImproperlyConfigured("DATABASE_URL is not set")
    parsed = urlparse(url)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise ImproperlyConfigured(
            "DATABASE_URL must use the postgres:// or postgresql:// scheme "
            f"(got {parsed.scheme!r}). This project requires PostgreSQL 16+; "
            "the SQLite fallback is intentionally disabled."
        )
    if not parsed.path or parsed.path == "/":
        raise ImproperlyConfigured("DATABASE_URL is missing a database name")

    options: dict = {}
    query = parse_qs(parsed.query)
    if "sslmode" in query:
        options["sslmode"] = query["sslmode"][0]
    if "connect_timeout" in query:
        options["connect_timeout"] = int(query["connect_timeout"][0])

    use_pool = env("DB_POOL", "1") not in ("0", "false", "no", "")
    if use_pool:
        options["pool"] = {
            "min_size": int(env("DB_POOL_MIN_SIZE", "2")),
            "max_size": int(env("DB_POOL_MAX_SIZE", "16")),
            "timeout": float(env("DB_POOL_TIMEOUT", "10")),
            "max_idle": float(env("DB_POOL_MAX_IDLE", "300")),
        }
    options.setdefault("prepare_threshold", 5)

    return {
        "ENGINE": "django.db.backends.postgresql",  # psycopg 3 (with C extensions)
        "NAME": parsed.path.lstrip("/"),
        "USER": unquote_plus(parsed.username or "booru"),
        "PASSWORD": unquote_plus(parsed.password or "booru_pass"),
        "HOST": parsed.hostname or "localhost",
        "PORT": str(parsed.port or 5432),
        # When psycopg_pool is active, Django requires CONN_MAX_AGE=0 (the pool
        # manages connection reuse and health directly); otherwise keep 60 s.
        "CONN_MAX_AGE": 0 if use_pool else 60,
        "CONN_HEALTH_CHECKS": not use_pool,
        "OPTIONS": options,
    }


DATABASE_URL = env("DATABASE_URL", "postgres://booru:booru_pass@localhost:5432/booru_db")
DATABASES = {"default": _parse_database_url(DATABASE_URL)}

# ---------------------------------------------------------------------------
# Caching & Sessions — Redis (shared across Granian workers) with LocMem fallback
# ---------------------------------------------------------------------------
REDIS_URL = (env("REDIS_URL", "redis://127.0.0.1:6379/1") or "").strip()
if REDIS_URL and REDIS_URL.lower() not in ("none", "0", "false"):
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            "KEY_PREFIX": "youjo",
        }
    }
    SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "youjo-local",
        }
    }

# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = []  # lean: no password policy machinery

LANGUAGE_CODE = "en"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Account/session settings (booru_ui.auth). Django's own auth machinery
# (ModelBackend + PBKDF2 password hashing) is used, but login/logout are
# custom views so Moebooru semantics (case-insensitive names, `url`
# redirect param, blocked-account handling) are preserved.
SESSION_COOKIE_AGE = 60 * 60 * 24 * 30  # 30 days, like Moebooru's session
SESSION_EXPIRE_AT_BROWSER_CLOSE = False

# ---------------------------------------------------------------------------
# Request-body caps (Django defaults, made explicit)
# ---------------------------------------------------------------------------
# File uploads are *additionally* capped at 256 MiB in the upload views
# (Moebooru CONFIG["max_image_size"] parity); these settings bound the
# non-file form data of a POST and the point at which file parts spill
# from memory to a temp file.
DATA_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 1000
DATA_UPLOAD_MAX_NUMBER_FILES = 100

# ---------------------------------------------------------------------------
# Media / image pipeline
# ---------------------------------------------------------------------------
# Files are sharded: MEDIA_ROOT/{image,sample,preview}/{md5[:2]}/{md5}.{ext}
MEDIA_ROOT = Path(env("MEDIA_ROOT", str(BASE_DIR / "media")))
MEDIA_URL = "/data/"

# When set (e.g. "/internal-media/"), the media view responds with an
# X-Accel-Redirect header and never streams bytes; nginx (see
# deploy/nginx.conf.example) serves the file from MEDIA_ROOT internally.
# Leave empty in development to use a plain FileResponse fallback.
X_ACCEL_PREFIX = env("X_ACCEL_PREFIX", "")

# Source-URL uploads (booru_media/download.py) resolve the destination
# hostname and refuse private/loopback/link-local/reserved addresses
# (SSRF guard; Moebooru's http_get_streaming has no such guard). Enable
# only for pipelines that upload from LAN image hosts; test suites need
# it for their local image servers.
SOURCE_DOWNLOAD_ALLOW_PRIVATE = env("SOURCE_DOWNLOAD_ALLOW_PRIVATE", "0") == "1"

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# Django 5.x form of STATICFILES_STORAGE (the latter is deprecated since 5.1):
# gzip-compressed static files + manifest hashing, served by WhiteNoise.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}
WHITENOISE_COMPRESS = True

# ---------------------------------------------------------------------------
# Background jobs (booru_core.jobs — the Moebooru job_tasks worker)
# ---------------------------------------------------------------------------
# A daemon thread in each server process claims and runs pending JobTask
# rows (atomic claim, so the Granian workers never double-run a job).
# Off by default so short-lived management commands (migrate, shell,
# collectstatic, ...) never spawn a background worker that races them;
# run.sh turns it on for the actual server. Also never on under pytest
# (the test client must own the queue).
JOB_TASK_WORKER_ENABLED = env("JOB_TASK_WORKER_ENABLED", "0") not in ("0", "false", "")
# Offload tag alias/implication approval retag sweeps to background JobTasks in
# production so HTTP POSTs never block workers for minutes on popular tags.
ASYNC_TAG_RULE_APPROVAL = env("ASYNC_TAG_RULE_APPROVAL", "1") not in ("0", "false", "")

# ---------------------------------------------------------------------------
# Upload dupe check (Moebooru CONFIG["dupe_check_on_upload"])
# ---------------------------------------------------------------------------
# When on, a fresh raster upload (Moebooru Post#image?, no parent) redirects
# to /post/similar/<id>/?initial=1 instead of the post page — the similar
# page bounces back to the post page when nothing matches, so a clean upload
# costs one extra redirect. Moebooru ships the flag off (init_config.rb);
# youjo matches that default. DUPE_CHECK_ON_UPLOAD=1 turns it on.
DUPE_CHECK_ON_UPLOAD = env("DUPE_CHECK_ON_UPLOAD", "0") in ("1", "true", "yes")

# ---------------------------------------------------------------------------
# Full-resolution JPEG derivatives for PNG uploads (Moebooru CONFIG["jpeg_*"])
# ---------------------------------------------------------------------------
# When enabled, PNG uploads also produce a high-quality progressive JPEG copy
# under data/jpeg/{md5[:2]}/{md5}.jpg (capped to JPEG_MAX_WIDTH/HEIGHT) when
# smaller than the original PNG, populating post.jpeg_url / jpeg_file_size.
JPEG_ENABLE = env("JPEG_ENABLE", "1") not in ("0", "false", "no", "")
JPEG_MAX_WIDTH = int(env("JPEG_MAX_WIDTH", "3500"))
JPEG_MAX_HEIGHT = int(env("JPEG_MAX_HEIGHT", "3500"))
JPEG_RATIO = float(env("JPEG_RATIO", "1.25"))
JPEG_QUALITY = int(env("JPEG_QUALITY", "94"))

# ---------------------------------------------------------------------------
# Account email confirmation (Moebooru CONFIG["enable_account_email_activation"])
# ---------------------------------------------------------------------------
# When enabled, newly registered accounts start at LEVEL_UNACTIVATED (0),
# receive a signed activation link via e-mail, and must visit
# /user/activate_user/?hash=... before logging in. Off by default so local
# dev/test instances work without SMTP.
ENABLE_ACCOUNT_EMAIL_ACTIVATION = env(
    "ENABLE_ACCOUNT_EMAIL_ACTIVATION", "0"
) in ("1", "true", "yes")

# ---------------------------------------------------------------------------
# E-mail (common mail infra — password reset, and any future mailer)
# ---------------------------------------------------------------------------
# Moebooru ships SMTP settings per-deployment (CONFIG["email_smtp_settings"]
# via Rails credentials, email_from falling back to admin_contact). youjo
# mirrors that: everything is env-driven.
#
# Backend default: console under DEBUG (dev convenience — "check your
# e-mail" is literally true, it's in the log), SMTP otherwise. The
# console backend prints the FULL message body to the server log, and
# the password-reset mail carries the plaintext throwaway password —
# a log-reading leak on a live board, so it is never the production
# default. An explicit EMAIL_BACKEND always wins (dev servers may keep
# console on purpose). Under the test runner Django swaps in the locmem
# backend, so tests assert against django.core.mail.outbox.
def _resolve_email_backend(debug: bool, explicit: str | None) -> str:
    if explicit:
        return explicit
    if debug:
        return "django.core.mail.backends.console.EmailBackend"
    return "django.core.mail.backends.smtp.EmailBackend"


EMAIL_BACKEND = _resolve_email_backend(DEBUG, env("EMAIL_BACKEND"))
EMAIL_HOST = env("EMAIL_HOST", "localhost")
EMAIL_PORT = int(env("EMAIL_PORT", "587"))
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env("EMAIL_USE_TLS", "1") not in ("0", "false", "")
#: Moebooru CONFIG["email_from"] (falls back to admin_contact there).
DEFAULT_FROM_EMAIL = env("EMAIL_FROM", "youjo@localhost")
#: Absolute base used to build links inside e-mail bodies (Moebooru
# CONFIG["server_host"]); defaults to the request host at send time.
SITE_HOST = env("SITE_HOST", "")

#: Canonical source-code URL surfaced in the global footer, /more, /help/api,
#: and /post/browse/ (AGPL-3.0 §13 Corresponding Source offer). Modified
#: deployments should set SOURCE_URL to their own modified source repository.
SOURCE_URL = (
    (env("SOURCE_URL", "https://github.com/Ma-ryan/youjo") or "").strip()
    or "https://github.com/Ma-ryan/youjo"
)

# ---------------------------------------------------------------------------
# Auto-tagger ("Suggest tags") — optional youjo-tagger microservice proxy
# ---------------------------------------------------------------------------
# Point TAGGER_URL at a running `youjo-tagger serve` instance (e.g.
# http://127.0.0.1:8100). Leave empty to keep "Suggest tags" disabled.
# URL and token remain strictly in server env (never editable from web UI)
# so even a compromised admin session cannot retarget internal HTTP calls.
TAGGER_URL = (env("TAGGER_URL", "") or "").strip().rstrip("/")
TAGGER_TOKEN = (env("TAGGER_TOKEN", "") or "").strip()
TAGGER_TIMEOUT = max(1.0, float(env("TAGGER_TIMEOUT", "15") or "15"))
# Defaults when no override is saved in /admin/settings/:
# enabled whenever TAGGER_URL is set, accessible to all logged-in non-banned
# members (LEVEL_MEMBER = 20), 15 requests/minute per non-mod user.
TAGGER_ENABLED = env("TAGGER_ENABLED", "1") not in ("0", "false", "no", "")
TAGGER_MIN_LEVEL = int(env("TAGGER_MIN_LEVEL", "20") or "20")
TAGGER_RATE_LIMIT = max(0, int(env("TAGGER_RATE_LIMIT", "15") or "15"))
