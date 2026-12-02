#!/usr/bin/env bash
# Portable Gunicorn launcher for Phonos (Linux / macOS).
# Derives the project root automatically; override with PHONOS_DIR or GUNICORN_BIND.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PHONOS_DIR="${PHONOS_DIR:-$SCRIPT_DIR}"
APP_DIR="${PHONOS_APP_DIR:-$PHONOS_DIR}"

cd "$APP_DIR"
mkdir -p logs job_outputs production/user_uploads .data

if [ -f "$PHONOS_DIR/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    source "$PHONOS_DIR/.env"
    set +a
fi

export PYTHONPATH="$APP_DIR:$APP_DIR/production${PYTHONPATH:+:$PYTHONPATH}"

if [ -x "$PHONOS_DIR/.venv/bin/gunicorn" ]; then
    GUNICORN="$PHONOS_DIR/.venv/bin/gunicorn"
elif [ -x "$PHONOS_DIR/venv/bin/gunicorn" ]; then
    GUNICORN="$PHONOS_DIR/venv/bin/gunicorn"
else
    GUNICORN="$(command -v gunicorn || true)"
fi

if [ -z "${GUNICORN:-}" ]; then
    echo "Error: gunicorn not found. Run ./scripts/setup.sh first or start with ./start-phonos-local.sh." >&2
    exit 1
fi

if [ "${1:-}" = "--check" ]; then
    "$GUNICORN" --version
    echo "Phonos Gunicorn launcher ready in $APP_DIR"
    exit 0
fi

exec "$GUNICORN" --config gunicorn_config.py wsgi:application
