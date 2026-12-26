#!/usr/bin/env bash
# Run youjo. Prefers Granian (Rust ASGI runner); falls back to Uvicorn.
set -euo pipefail
cd "$(dirname "$0")"

if [[ -x .venv/bin/python ]]; then
  VENV=".venv/bin"
else
  VENV="."
fi

# Local overrides (DEBUG, SECRET_KEY, HOST, PORT, TRUSTED_PROXY_CIDRS,
# …): a .env in the project root is loaded when present (see
# .env.example). Defaults are fail-closed: DEBUG off, host loopback.
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
WORKERS="${WORKERS:-$(nproc)}"
THREADS="${THREADS:-4}"

# The job-task worker only runs in the actual server (management commands
# must not spawn it — see JOB_TASK_WORKER_ENABLED in config/settings.py).
# For multi-worker production deployments, prefer running a single dedicated
# worker (`python manage.py run_worker`) with JOB_TASK_WORKER_ENABLED=0 here.
export JOB_TASK_WORKER_ENABLED="${JOB_TASK_WORKER_ENABLED:-1}"

if command -v "$VENV/granian" > /dev/null 2>&1 || command -v granian > /dev/null 2>&1; then
  echo "starting granian WSGI (workers=$WORKERS, blocking_threads=$THREADS) on $HOST:$PORT"
  exec "$VENV/granian" "config.wsgi:application" \
    --interface wsgi \
    --host "$HOST" --port "$PORT" \
    --workers "$WORKERS" \
    --blocking-threads "$THREADS"
else
  echo "granian not found — falling back to uvicorn (ASGI)"
  exec "$VENV/uvicorn" config.asgi:application \
    --host "$HOST" --port "$PORT" \
    --workers "$WORKERS"
fi
