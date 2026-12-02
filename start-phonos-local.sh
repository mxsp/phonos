#!/usr/bin/env bash
# Start Phonos locally (defaults to Production mode via unified launcher, or Gunicorn if PHONOS_USE_GUNICORN=1).
# Supports shortcuts:
#   ./start-phonos-local.sh --status   # Print version & check GitHub updates
#   ./start-phonos-local.sh --update   # Check & apply latest GitHub release
#   ./start-phonos-local.sh both --local
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PHONOS_DIR="${PHONOS_DIR:-$SCRIPT_DIR}"

cd "$PHONOS_DIR"
mkdir -p logs job_outputs production/user_uploads .data

if [ -f "$PHONOS_DIR/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    source "$PHONOS_DIR/.env"
    set +a
fi

export PYTHONPATH="$PHONOS_DIR:$PHONOS_DIR/production${PYTHONPATH:+:$PYTHONPATH}"

if [ -x "$PHONOS_DIR/.venv/bin/python" ]; then
    PYTHON_BIN="$PHONOS_DIR/.venv/bin/python"
elif [ -x "$PHONOS_DIR/venv/bin/python" ]; then
    PYTHON_BIN="$PHONOS_DIR/venv/bin/python"
else
    PYTHON_BIN="${PHONOS_PYTHON:-$(command -v python3.12 || command -v python3.11 || command -v python3 || true)}"
fi

if [ -z "${PYTHON_BIN:-}" ]; then
    echo "Error: Python 3.11+ not found. Run ./scripts/setup.sh first." >&2
    exit 1
fi

case "${1:-}" in
    --status)
        "$PYTHON_BIN" -m phonos_app.cli --version
        exec "$PYTHON_BIN" -m phonos_app.cli update --check
        ;;
    --update)
        shift
        exec "$PYTHON_BIN" -m phonos_app.cli update --apply "$@"
        ;;
    --releases)
        exec "$PYTHON_BIN" -m phonos_app.cli update --list
        ;;
esac

if [ "${PHONOS_USE_GUNICORN:-0}" = "1" ]; then
    exec "$PYTHON_BIN" -m gunicorn \
        --config gunicorn_config.py \
        --pythonpath "$PHONOS_DIR,$PHONOS_DIR/production" \
        wsgi:application
fi

exec "$PYTHON_BIN" -m phonos_app.launcher "$@"
