#!/usr/bin/env bash
# Install Phonos as a LAN server on a Linux machine with systemd.
#
#   sudo ./deploy/install-server.sh [--dir /opt/phonos] [--user phonos] [--port 5041]
#                                   [--repo https://github.com/mxsp/phonos] [--ref vX.Y.Z] [--https]
#
# Installs the newest release tag (or --ref) as a git checkout owned by a dedicated
# user, so that "Automatic updates" in Server Settings can move it to later releases.
# Safe to run again: it updates the service file and dependencies, keeps all data.
set -euo pipefail

DIR=/opt/phonos
SERVICE_USER=phonos
PORT=5041
REPO=https://github.com/mxsp/phonos
REF=""
HTTPS=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) DIR="$2"; shift 2 ;;
    --user) SERVICE_USER="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --repo) REPO="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    --https) HTTPS=1; shift ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

[[ $EUID -eq 0 ]] || { echo "Run with sudo." >&2; exit 1; }
command -v systemctl >/dev/null || { echo "systemd is required (on WSL2 enable it in /etc/wsl.conf)." >&2; exit 1; }
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "--port must be a number." >&2; exit 2; }
[[ "$DIR" == /* && "$DIR" != "/" ]] || { echo "--dir must be an absolute path." >&2; exit 2; }

if command -v apt-get >/dev/null; then
  apt-get update -qq
  apt-get install -y --no-install-recommends git python3 python3-venv python3-pip libxrender1 libxext6 libexpat1 ca-certificates
fi
command -v git >/dev/null || { echo "git is required." >&2; exit 1; }
python3 -c 'import sys, venv; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || { echo "Python 3.11+ with venv is required." >&2; exit 1; }

id -u "$SERVICE_USER" >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin "$SERVICE_USER"
as_user() { runuser -u "$SERVICE_USER" -- "$@"; }

if [[ ! -d "$DIR/.git" ]]; then
  mkdir -p "$DIR"
  chown "$SERVICE_USER" "$DIR"
  as_user git clone --quiet "$REPO" "$DIR"
fi
as_user git -C "$DIR" fetch --quiet --tags origin
if [[ -z "$REF" ]]; then
  REF="$(as_user git -C "$DIR" tag --list 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n1)"
fi
[[ -n "$REF" ]] || { echo "No release tag found; pass --ref." >&2; exit 1; }
echo "==> Installing Phonos $REF into $DIR"
as_user git -C "$DIR" checkout --quiet "$REF"

[[ -x "$DIR/.venv/bin/python" ]] || as_user python3 -m venv "$DIR/.venv"
as_user "$DIR/.venv/bin/pip" install --quiet --disable-pip-version-check --upgrade pip
as_user "$DIR/.venv/bin/pip" install --quiet --disable-pip-version-check -e "$DIR"

UNIT=/etc/systemd/system/phonos.service
EXEC="$DIR/.venv/bin/phonos production --port $PORT --no-browser"
cat > "$UNIT" <<EOF
[Unit]
Description=Phonos LAN server (:$PORT)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
WorkingDirectory=$DIR
Environment=PYTHONUNBUFFERED=1
Environment=PHONOS_NO_BROWSER=1
Environment=PHONOS_HTTPS=$HTTPS
# No --host: Server Settings -> Network & Access chooses "Local only" or "Expose to LAN".
ExecStart=$EXEC
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --quiet phonos
systemctl restart phonos

echo ""
echo "Phonos $REF is running as the 'phonos' service."
echo "Addresses and the one-time setup token (needed to create the first admin from another computer):"
echo "    journalctl -u phonos -n 60 --no-pager"
echo "Open the port in your firewall if needed, e.g.:  ufw allow $PORT/tcp"
echo "Automatic updates: Server Settings -> Updates & Instance."
