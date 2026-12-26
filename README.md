# youjo

A high-performance, Moebooru-compatible imageboard (`yande.re` / `Konachan` style) built with **Python 3.12**, **Django 5.2**, **PostgreSQL 16+** (`btree_gin`, `pg_trgm`, `pgvector`), **Redis**, **libvips** (`pyvips`), **FFmpeg**, and **Granian**.

`youjo` provides classic Moebooru visual and behavioral parity for end users alongside read/write JSON and XML API compatibility for booru viewers and scrapers (Hydrus Network, Grabber, gallery-dl, Pybooru, etc.), while modernizing the storage engine, media pipeline, caching, and security posture.

```
youjo/
├── config/            Django settings (fail-closed), URL routing, ASGI/WSGI entrypoints
├── booru_core/        Models, PostgreSQL GIN/pgvector/FTS migrations, search compiler,
│                      services, DText parser, background JobTask worker, management commands
├── booru_media/       pyvips/FFmpeg ingestion pipeline, SSRF-guarded HTTP fetcher,
│                      byte-range & X-Accel-Redirect media delivery
├── api/               Moebooru JSON & XML APIs (orjson + .values(), no ORM instances in hot path)
├── booru_ui/          Moebooru HTML UI templates, vanilla JS (main.js, browse.js), CSS, middleware
├── deploy/            Production Nginx reverse-proxy config (TLS, X-Accel-Redirect, static offload)
├── media/             Content-addressed sharded media storage
└── run.sh             Granian WSGI (with Uvicorn fallback) launcher
```

---

## Feature Set

### Posts, Media & Discovery
- **Raster formats:** JPEG, PNG, GIF, WebP, AVIF, JPEG XL (`.jxl`), BMP, and TIFF. Automatic WebP sample generation (long edge ≤ 1280 px) for large images and non-universal rasters (`jxl`, `tif`, `tiff`, `bmp`), 150 px WebP previews, and optional progressive full-resolution JPEG derivatives (`JPEG_ENABLE`) for PNG uploads.
- **Video formats:** MP4 and WebM with `ffprobe` metadata extraction, `ffmpeg` WebP poster/preview frames, and RFC 7233 HTTP byte-range streaming (`206 Partial Content`).
- **Post lifecycle:** Local file upload, source-URL download & bookmarklet prefill, contributor batch URL upload queue (`/batch/`), upload holds (`is_held` + `/post/activate/`), parent/child relationships and reparenting, soft-delete/undelete with recently-deleted notices, flagging and flagger self-unflagging, moderation queue (`/post/moderate/`), monotonic `change_seq` tracking, and full post/pool edit history (`/history/`) with undo/redo and tag revert (`/post/revert_tags/`).
- **Post Frames:** Moebooru `LxT,WxH;...` crop regions with an interactive frame editor in browse mode, rendered JPEG crop/preview files, and API exposure (`frames`, `frames_pending`).
- **Similar & duplicate image search:** In-process `/post/similar/` and `/post/similar.json` powered by 64-bit perceptual dHashes indexed with PostgreSQL `pgvector` HNSW (optional `DUPE_CHECK_ON_UPLOAD`).
- **Feeds & browsing:** Atom feed (`/post/atom/`), PicLens MediaRSS (`/post/piclens`), Popular by Day / Week / Month / Recent, Random post, idle thumbnail prefetching (`PreloadPosts`), and fullscreen single-post browse mode (`/post/browse/`) with zoom, minimap navigator, keyboard shortcuts, inline editing, and moderation controls.

### Search & Tagging
- **Moebooru query grammar:** Required tags (`tag1 tag2`), exclusions (`-tag`), OR unions (`~tag1 ~tag2`), wildcards (`hatsune_*`, `*hair`), ratings (`rating:s|q|e` and bare `s`/`q`/`e`), numeric ranges/sets (`width:>1920`, `height:1000..2000`, `score:5..`, `id:1,2,3`), `mpixels:`, `ratio:16:9`, `date:`, `ext:`, `md5:`, `source:`, `user:`/`creator:`, `parent:`/`parent:none`, `pool:`, `vote:`/`fav:`, `sub:<user>:<name>`, `status:`, `deleted:`, `holds:`, `shown:`, `pending:`, `change:`, `unlocked:rating`, `order:*` (`id`, `id_desc`, `score`, `mpixels`, `portrait`, `landscape`, `vote`, `change`, `random`), and `limit:`.
- **Tag management:** 6 tag categories (`General`, `Artist`, `Copyright`, `Character`, `Circle`, `Faults`), ambiguous tag notices, tag aliases and implications (chain/cycle validation + async background retag sweeps), mass tag edit with live preview, tag clouds, popular tags by day/week/month, co-occurring related tags, user tag subscriptions, and localStorage-cached client-side tag completion (`/tag/summary.json`).

### Community, UI & Moderation
- **Interactive UI:** Classic dark Moebooru layout using vanilla JavaScript (no frontend build step), translation notes overlay (drag/resize/edit/history/revert + `is_note_locked`), 1–3 star voting & favorites, PostModeMenu (QuickEdit, Tag Scripts including `[if:]` and `-pool:`, Approve, Flag, Reparent, Remove from pool), Shift-hover post metadata overlay, sidebar tag hover highlighting, client-side tag blacklists, and cropped post avatars.
- **Board subsystems:** Comments (DText, bump threshold, search, moderation), Pools (natural sequence ordering, import/copy/reorder, transfer-to-parent, streaming ZIP64 archive downloads), Wiki (versioned history, diffs, lock/unlock, revert, artist integration), Artists (aliases, groups, URL lookup), Forums (topics, replies, sticky/lock, unread tracking, DText preview), Inline image groups (`image #<id>`), Direct Mail (`dmail` threads, blocked-user mod contact, optional email notifications), User Records, Activity Reports (`tag_updates`, `note_updates`, `wiki_updates`, `post_uploads`, `votes`), and Job Queue inspector (`/job_task/`).
- **Accounts & access control:** Role levels matching Moebooru — Unactivated (`0`), Blocked (`10`), Member (`20`), Privileged (`30`), Contributor (`33`), Janitor (`35`), Mod (`40`), Admin (`50`) — plus member quotas, invite promotions, CIDR IP bans, account bans, optional email confirmation, password reset, and DB-backed brute-force rate limiting.

### Moebooru-Compatible API
All endpoints support Moebooru's path and parameter conventions, `api_version=2` (`{posts, tags, votes, pools, pool_posts}`), HTTP Basic Auth (`username:api_key`) or `login` + `api_key` parameters (never raw passwords over API). Full endpoint docs are served live at `/help/api`.

| Category | Endpoints |
|---|---|
| **Posts** | `GET /post.json`, `/post/index.json`, `/post.xml`, `/post/popular_{recent,by_day,by_week,by_month}.{json,xml}`, `/post/similar.json`; `POST /post/{create,update,update_batch,vote,flag,destroy,activate,revert_tags}.json` |
| **Tags & Rules** | `GET /tag.{json,xml}`, `/tag/autocomplete.json`, `/tag/summary.json`, `/tag_subscription.json`, `/tag_alias.{json,xml}`, `/tag_implication.{json,xml}`; `POST /tag/update.json` |
| **Pools** | `GET /pool.{json,xml}`, `/pool/show.{json,xml}`; `POST /pool/{create,update,destroy,add_post,remove_post}.json` |
| **Notes & Comments** | `GET /note.{json,xml}`, `/note/history.{json,xml}`, `/note/search.{json,xml}`, `/comment.{json,xml}`, `/comment/show.json`; `POST /note/{update,revert}.json`, `/comment/{create,destroy}.json` |
| **Wiki, Forum, Artists & Users** | `GET /wiki.{json,xml}`, `/wiki/show.{json,xml}`, `/wiki/history.{json,xml}`, `/forum.{json,xml}`, `/artist/index.{json,xml}`, `/user.json`, `/favorite/list_users.json`; `POST /wiki/{create,update,destroy,lock,unlock,revert}.json`, `/artist/{create,update,destroy}.json` |

---

## Local Development Setup

### 1. System prerequisites

Install the native dependencies for your OS:
- **Python 3.12** (with `venv` / `pip`)
- **PostgreSQL 16+** with the **`pgvector`** extension (`btree_gin` and `pg_trgm` are bundled in `postgresql-contrib`)
- **libvips** (8.14+, with WebP/AVIF/JXL/TIFF/JPEG/PNG loaders as desired)
- **FFmpeg** (`ffmpeg` and `ffprobe` on `PATH` for MP4/WebM support)
- **Redis** (optional in dev; falls back to Django `LocMemCache` when `REDIS_URL=none`)

Example on Debian/Ubuntu (adjust PostgreSQL version if using 17):

```bash
sudo apt update
sudo apt install -y python3.12 python3.12-venv postgresql postgresql-contrib \
  postgresql-16-pgvector libvips42 ffmpeg redis-server
```

### 2. Create the PostgreSQL role and database

`youjo` requires PostgreSQL (there is no SQLite fallback). Grant the role permission to create extensions—or pre-enable `btree_gin`, `pg_trgm`, and `vector` as a superuser:

```bash
sudo -u postgres psql <<'SQL'
CREATE USER booru WITH PASSWORD 'booru_pass' CREATEDB;
CREATE DATABASE booru_db OWNER booru;
\c booru_db
CREATE EXTENSION IF NOT EXISTS btree_gin;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS vector;
SQL
```

*(Granting `CREATEDB` lets `pytest-django` create and tear down the `test_booru_db` test database. If your `pytest` user is not a superuser, also install the three extensions in `template1` so test databases inherit them automatically.)*

### 3. Clone and install Python dependencies

```bash
git clone https://github.com/Ma-ryan/youjo.git
cd youjo
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 4. Configure `.env` for local development

`config/settings.py` is **fail-closed** (`DEBUG=0` and a unique `SECRET_KEY` required by default). Copy `.env.example` and enable dev settings:

```bash
cp .env.example .env
```

Edit `.env` for local dev:

```dotenv
DEBUG=1
SECRET_KEY=dev-only-local-secret
DATABASE_URL=postgres://booru:booru_pass@localhost:5432/booru_db
ALLOWED_HOSTS=localhost,127.0.0.1
MEDIA_ROOT=/path/to/youjo/media
# Uncomment if you do not have Redis running locally:
# REDIS_URL=none
HOST=127.0.0.1
PORT=8000
WORKERS=2
```

*(Under `DEBUG=1`, emails print to the console via `console.EmailBackend`, media is served by Django's `FileResponse` fallback with range support, and `Secure`/HSTS cookie flags are relaxed for plain HTTP on `localhost`.)*

### 5. Migrate, create an admin user, and optionally seed data

```bash
set -a; . ./.env; set +a
.venv/bin/python manage.py migrate
.venv/bin/python manage.py collectstatic --noinput

# Create an initial admin account (sets both Django superuser and Moebooru LEVEL_ADMIN=50)
.venv/bin/python manage.py shell -c "
from django.contrib.auth import get_user_model
from booru_core.models import LEVEL_ADMIN, UserProfile
u = get_user_model().objects.create_user('admin', 'admin@localhost', 'changeme123')
u.is_staff = u.is_superuser = True
u.save()
UserProfile.objects.filter(user=u).update(level=LEVEL_ADMIN)
"

# Optional: seed 1,000 dummy posts (add --with-media for real JPEG/WebP files on disk)
.venv/bin/python manage.py seed_dummy_posts 1000 --with-media
```

### 6. Run locally

```bash
./run.sh        # Starts Granian WSGI on http://127.0.0.1:8000 with embedded job worker
```

For quick single-process template/code hot-reloading during development, you can also run:

```bash
set -a; . ./.env; set +a
.venv/bin/python manage.py runserver 127.0.0.1:8000
```

*(Note: `runserver` leaves `JOB_TASK_WORKER_ENABLED=0` by default; run `.venv/bin/python manage.py run_worker --once` or `run_worker` in a second terminal if testing async background jobs.)*

---

## Production Deployment

### 1. Prepare host services

Provision **PostgreSQL 16+** (with `btree_gin`, `pg_trgm`, and `pgvector`), **Redis**, **libvips**, **FFmpeg**, and **Nginx** on the host (or dedicated DB/cache hosts). Create a non-root service user (e.g. `youjo`) with write access to `MEDIA_ROOT` and read access to the app directory.

### 2. Configure production `.env`

Generate a cryptographically random `SECRET_KEY`:

```bash
.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(50))"
```

Example `/srv/youjo/.env` (`chmod 600`):

```dotenv
# Core (fail-closed)
DEBUG=0
SECRET_KEY=<generated-50-byte-secret>
ALLOWED_HOSTS=booru.example.com
SITE_HOST=https://booru.example.com

# Database & connection pool
DATABASE_URL=postgres://booru:<strong-password>@127.0.0.1:5432/booru_db
DB_POOL=1
DB_POOL_MIN_SIZE=2
DB_POOL_MAX_SIZE=16

# Shared cache & cached_db sessions
REDIS_URL=redis://127.0.0.1:6379/1

# Media & reverse proxy
MEDIA_ROOT=/srv/youjo/media
TRUSTED_PROXY_CIDRS=127.0.0.1/8,::1/128
# Set if routing /data/ through Django for IP-banned media gating:
# X_ACCEL_PREFIX=/internal-media/

# Web server & dedicated worker separation
HOST=127.0.0.1
PORT=8000
WORKERS=8
THREADS=4
JOB_TASK_WORKER_ENABLED=0
ASYNC_TAG_RULE_APPROVAL=1

# Optional features
JPEG_ENABLE=1
DUPE_CHECK_ON_UPLOAD=0
ENABLE_ACCOUNT_EMAIL_ACTIVATION=1

# SMTP (required in production for password resets / activation / dmail emails)
EMAIL_HOST=smtp.example.com
EMAIL_PORT=587
EMAIL_HOST_USER=noreply@booru.example.com
EMAIL_HOST_PASSWORD=<smtp-password>
EMAIL_USE_TLS=1
EMAIL_FROM=noreply@booru.example.com
```

### 3. Migrate and collect static files

```bash
set -a; . ./.env; set +a
.venv/bin/python manage.py check
.venv/bin/python manage.py migrate
.venv/bin/python manage.py collectstatic --noinput
```

If migrating existing posts that predate perceptual hashing, populate their 64-bit dHashes once:

```bash
.venv/bin/python manage.py backfill_image_hashes
```

### 4. Run web and background worker services (`systemd`)

In multi-worker production, run the **web server** with `JOB_TASK_WORKER_ENABLED=0` and a **single dedicated background worker** (`manage.py run_worker`) so periodic maintenance, batch uploads, and large alias/implication retag sweeps do not compete with HTTP worker threads.

Example `/etc/systemd/system/youjo-web.service`:

```ini
[Unit]
Description=youjo web server (Granian WSGI)
After=network.target postgresql.service redis-server.service

[Service]
User=youjo
Group=youjo
WorkingDirectory=/srv/youjo
EnvironmentFile=/srv/youjo/.env
ExecStart=/srv/youjo/.venv/bin/granian config.wsgi:application \
  --interface wsgi \
  --host ${HOST} --port ${PORT} \
  --workers ${WORKERS} \
  --blocking-threads ${THREADS}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

Example `/etc/systemd/system/youjo-worker.service`:

```ini
[Unit]
Description=youjo background JobTask worker
After=network.target postgresql.service redis-server.service

[Service]
User=youjo
Group=youjo
WorkingDirectory=/srv/youjo
EnvironmentFile=/srv/youjo/.env
ExecStart=/srv/youjo/.venv/bin/python manage.py run_worker
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now youjo-web youjo-worker
```

### 5. Configure Nginx + TLS

Use [deploy/nginx.conf.example](deploy/nginx.conf.example) as a starting template:
- Terminate TLS 1.2/1.3 (e.g. Let's Encrypt) and forward `X-Forwarded-For` + `X-Forwarded-Proto: https` alongside `TRUSTED_PROXY_CIDRS` in `.env` so IP bans, rate limits, `Secure` cookies, and HSTS engage accurately.
- Keep `client_max_body_size 270m;` (just above the app's 256 MiB upload cap).
- Serve `/static/` directly from `STATIC_ROOT` (`gzip_static on;`) and `/data/` directly from `MEDIA_ROOT` with `Cache-Control: public, max-age=31536000, immutable` and `X-Content-Type-Options: nosniff` (or proxy `/data/` to Django with `X_ACCEL_PREFIX=/internal-media/` if IP-ban enforcement on media files is required).
- **Do not add an unkeyed Nginx `proxy_cache` on JSON API endpoints:** responses are viewer-dependent (e.g. deleted-post flag details for moderators and per-user vote state).
- **Scrub query strings in Nginx access logs** (`$uri` instead of `$request_uri`) so Moebooru clients passing `?api_key=...` never write credentials to disk logs (see the commented `log_format youjo_safe` snippet in `deploy/nginx.conf.example`).

### Environment Variable Reference

| Variable | Default | Purpose |
|---|---|---|
| `DEBUG` | `0` | Fail-closed; set `1` only in local dev |
| `SECRET_KEY` | *(required when `DEBUG=0`)* | Django cryptographic signing key |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | Comma-separated permitted `Host` headers |
| `SITE_HOST` | `""` | Canonical base URL for links inside outbound emails (prevents Host-header spoofing) |
| `SOURCE_URL` | `https://github.com/Ma-ryan/youjo` | Source-code link shown in the global footer, `/more`, `/help/api`, and `/post/browse/` (AGPL-3.0 §13; override for modified forks) |
| `DATABASE_URL` | `postgres://booru:booru_pass@localhost:5432/booru_db` | PostgreSQL connection URI (`sslmode` / `connect_timeout` supported) |
| `DB_POOL` / `DB_POOL_{MIN,MAX}_SIZE` | `1` / `2` / `16` | `psycopg_pool` connection pool sizing per worker |
| `REDIS_URL` | `redis://127.0.0.1:6379/1` | Shared Redis cache & `cached_db` sessions (`none` for `LocMemCache`) |
| `MEDIA_ROOT` | `<repo>/media` | Filesystem root for content-addressed media |
| `TRUSTED_PROXY_CIDRS` | `""` | Comma-separated proxy CIDRs trusted for `X-Forwarded-For` / `X-Forwarded-Proto` |
| `X_ACCEL_PREFIX` | `""` | Internal Nginx path (e.g. `/internal-media/`) for zero-copy media offload |
| `JOB_TASK_WORKER_ENABLED` | `0` (`1` in `run.sh`) | Spawn in-process worker thread (`0` when running `manage.py run_worker`) |
| `ASYNC_TAG_RULE_APPROVAL` | `1` | Queue alias/implication approval retag sweeps as background jobs |
| `JPEG_ENABLE` / `JPEG_QUALITY` / `JPEG_MAX_{WIDTH,HEIGHT}` / `JPEG_RATIO` | `1` / `94` / `3500` / `1.25` | Progressive full-res JPEG derivative settings for PNG uploads |
| `DUPE_CHECK_ON_UPLOAD` | `0` | Redirect fresh raster uploads to `/post/similar/<id>/?initial=1` |
| `ENABLE_ACCOUNT_EMAIL_ACTIVATION` | `0` | Require email confirmation before new accounts can log in |
| `SOURCE_DOWNLOAD_ALLOW_PRIVATE` | `0` | Bypass private-IP SSRF guard for LAN source uploads (keep `0` in prod) |
| `EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `EMAIL_FROM` | SMTP (`DEBUG=0`) / Console (`DEBUG=1`) | Outbound mail configuration |

---

## Architecture & Design Choices

### 1. Array-First Tag Storage (`tag_array text[]` + Composite GIN)
Instead of a classic `posts_tags` join table (`ManyToManyField`), every `Post` stores both `cached_tags` (canonical sorted string) and `tag_array text[]` indexed by a composite GIN index `post_tag_array_id_gin (tag_array, id)` using `array_ops` + `btree_gin` (`int8_ops`).
- Multi-tag inclusions compile to `tag_array @> ARRAY[...]` and exclusions/unions to `tag_array && ARRAY[...]`, avoiding expensive multi-way self-joins.
- `EXPLAIN (ANALYZE, BUFFERS)` guardrail tests ([test_index_scan.py](booru_core/tests/test_index_scan.py)) verify **zero sequential scans** on a 10,000-row table for empty, single-tag, two-tag, negative, wildcard, and rating queries.
- PostgreSQL functional `UPPER(...)` indexes accelerate case-insensitive lookups on usernames, pools, and tag subscriptions; a stored `sequence_sort_key` generated column accelerates natural pool ordering; a covering index on `post_vote` accelerates per-user vote lookups; and column-scoped triggers maintain full-text search vectors and monotonic `change_seq` values.

### 2. No `SELECT COUNT(*)` on Hot Paths & Keyset Pagination
- JSON/XML API endpoints never issue `SELECT COUNT(*)`; they fetch `limit + 1` rows for `has_more` detection and support keyset pagination (`page=b<id>` / `before_id` for posts, `after_id` for tags) so scrapers can traverse the entire board without deep `OFFSET` scans.
- HTML paginators estimate totals from `pg_class.reltuples` (empty queries), `Tag.post_count` counter caches (single-tag queries), or bounded counts—never full-table count scans.
- Tag and pool counters are maintained atomically with `F()` updates inside transactions, with chunked, `ORDER BY id FOR UPDATE`-locked reconciliation in periodic background maintenance to prevent deadlocks and drift.

### 3. Zero-ORM Hot-Path Serialization
`api/serializers.py` projects columns directly via `.values()` and serializes with **`orjson`**, bypassing Django model instantiation and Python's stdlib `json` encoder on high-throughput scraper traffic.

### 4. Single-Pass Streaming Media Pipeline (`pyvips` + FFmpeg)
`booru_media/processor.py` processes uploads with minimal memory and CPU:
- **Duplicate check before decode:** MD5 is hashed in a streaming pass (offloaded to a thread because `hashlib` releases the GIL) and checked against the unique `post.md5` index before any image decoding occurs.
- **One decode per upload:** Uses sequential libvips access, JPEG shrink-on-read (`shrink` 2/4/8 via DCT subsampling) + Lanczos-3 resize, and derives the 150 px preview + 64-bit dHash directly from the in-memory sample.
- **Content-addressed & atomic:** Files are written via temp files (`0644` + `os.replace`) into `MEDIA_ROOT/{image,sample,jpeg,preview,frame,frame-preview,inline,search}/{md5[:2]}/...`, enabling `immutable` long-term browser/CDN caching.

### 5. In-Process Perceptual Similarity (`pgvector` HNSW)
Legacy Moebooru fans image-similarity queries out to external image-matching daemons. `youjo` computes a 64-bit dHash at ingest, mirrors it into a stored `bit(64)` generated column (`image_hash_bits`), and queries an HNSW `bit_hamming_ops` index inside PostgreSQL—zero extra services to deploy or keep in sync.

### 6. Shared Redis Cache, Connection Pooling & MVCC Safety
- **Granian WSGI + `psycopg_pool`:** Uses Granian's Rust WSGI server with multi-worker, multi-threaded blocking pools and `psycopg_pool` (`prepare_threshold=5`) rather than Django's ASGI threadpool overhead on sync ORM views.
- **MVCC-safe cache invalidation:** `TagDataVersion.bump()`, forum-latest invalidation, moderation-queue invalidation, and dropped PostFrame file deletions are deferred via `transaction.on_commit(...)` so concurrent readers never cache a pre-commit MVCC snapshot or hit 404s on rolled-back transactions.

### 7. Vanilla Frontend & Fail-Closed Security Posture
- **No frontend build pipeline:** All UI interactivity (`main.js`, `browse.js`, `style.css`) is vanilla JS/CSS served with WhiteNoise (`CompressedManifestStaticFilesStorage`) or Nginx `gzip_static`—no Node/Webpack build step required to deploy.
- **Security hardening:** Fail-closed `DEBUG=0` / `SECRET_KEY`; Django PBKDF2 password hashing and dedicated per-user `api_key` tokens (instead of Moebooru's legacy salted-SHA1 `password_hash`); `IpBanMiddleware` positioned ahead of auth/session middleware; DB-backed rate limits across login, `/user/check/`, signup, password reset, and email activation; SSRF host/IP validation (blocking loopback, RFC 1918, link-local, metadata, and IPv6/NAT64 addresses); sandboxed CSP headers on DText previews; and strict JSON/plain-text error content types with `nosniff`.

### 8. Intentional Divergences from Legacy Moebooru
- **Modern credentials only:** Legacy Moebooru salted-SHA1 `password_hash` authentication and client-side password-hash cookies are intentionally omitted in favor of PBKDF2 sessions and per-user API keys.
- **English-only UI:** No multi-locale translation framework or language switcher is bundled.
- **Modern media only:** Legacy Flash (`.swf`) support is omitted in favor of HTML5 `<video>` (MP4/WebM) and modern raster formats (WebP, AVIF, JXL).
- **No external services for search/jobs:** Similarity search runs via PostgreSQL `pgvector` and background jobs run via the built-in `JobTask` table and `manage.py run_worker`.

---

## Management Commands & Testing

| Command | Purpose |
|---|---|
| `python manage.py run_worker [--once]` | Run the dedicated background `JobTask` worker loop (or a single pass) |
| `python manage.py seed_dummy_posts N [--with-media]` | Generate synthetic posts/tags for local testing and benchmarks |
| `python manage.py backfill_image_hashes [--all] [--dry-run]` | Compute/recompute 64-bit perceptual dHashes from stored previews |
| `python manage.py benchmark_ingest [--target-mb 50 --runs 3]` | Benchmark ingestion throughput with per-phase timings |

Run the test suite and JS syntax checks:

```bash
# Full test suite (1,850+ tests across booru_core, booru_media, and booru_ui)
.venv/bin/pytest

# Fast targeted run reusing the test database
.venv/bin/pytest booru_core/tests/test_search.py booru_ui/tests/test_post_changes_audit_fixes.py --reuse-db

# Optional JS syntax check
node --check booru_ui/static/booru_ui/js/main.js booru_ui/static/booru_ui/js/browse.js
```

---

## License

Licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** — see [LICENSE](LICENSE).
A small set of thumbnail status icons from the [Moebooru](https://github.com/moebooru/moebooru) project are included under the ISC license — see [NOTICE](NOTICE).
