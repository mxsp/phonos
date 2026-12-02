#!/usr/bin/env bash
# Install Phonos as a LAN server on a Linux machine with systemd.
#
#   sudo ./deploy/install-server.sh [--dir /opt/phonos] [--user phonos] [--port 5041]
#                                   [--repo https://github.com/mxsp/phonos] [--ref vX.Y.Z] [--https]
#                                   [--upgrade] [--status] [--skip-redis] [--skip-docker] [--skip-torch] [--skip-nvidia]
#
# Installs Redis, Docker, and the newest release tag (or --ref) as a git checkout owned by
# a dedicated user, so that "Automatic updates" in Server Settings can move it to later releases.
# Safe to run again (--upgrade pulls the latest release tag and preserves all data).
# With an NVIDIA GPU and driver present, the NVIDIA Container Toolkit is installed and enabled in Docker so
# GPU models (Model Library) can run; --skip-nvidia leaves Docker as it is.
# Note: unless --skip-docker is given, the service user joins the 'docker' group so notebooks
# can run in containers; that group is root-equivalent on this host.
set -euo pipefail

DIR=/opt/phonos
SERVICE_USER=phonos
PORT=5041
REPO=https://github.com/mxsp/phonos
REF=""
HTTPS=0
STATUS_ONLY=0
UPGRADE_MODE=0
SKIP_REDIS=0
SKIP_DOCKER=0
SKIP_TORCH=0
SKIP_NVIDIA=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) DIR="$2"; shift 2 ;;
    --user) SERVICE_USER="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --repo) REPO="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    --https) HTTPS=1; shift ;;
    --upgrade) UPGRADE_MODE=1; shift ;;
    --status) STATUS_ONLY=1; shift ;;
    --skip-redis) SKIP_REDIS=1; shift ;;
    --skip-docker) SKIP_DOCKER=1; shift ;;
    --skip-torch) SKIP_TORCH=1; shift ;;
    --skip-nvidia) SKIP_NVIDIA=1; shift ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "--port must be a number." >&2; exit 2; }
[[ "$DIR" == /* && "$DIR" != "/" ]] || { echo "--dir must be an absolute path." >&2; exit 2; }

if [[ "$STATUS_ONLY" -eq 1 ]]; then
  echo "==> Phonos service status ($DIR)"
  if command -v systemctl >/dev/null 2>&1; then
    systemctl status phonos --no-pager || true
  fi
  if [[ -x "$DIR/.venv/bin/phonos" ]]; then
    "$DIR/.venv/bin/phonos" --version || true
    "$DIR/.venv/bin/phonos" update --check || true
  fi
  exit 0
fi

[[ $EUID -eq 0 ]] || { echo "Run with sudo." >&2; exit 1; }
# `command -v systemctl` also succeeds on WSL2/containers without systemd as PID 1.
[[ -d /run/systemd/system ]] || { echo "systemd is required (on WSL2 enable it in /etc/wsl.conf, then 'wsl --shutdown')." >&2; exit 1; }

warn() { echo "Warning: $*" >&2; }
have_redis() { command -v redis-server >/dev/null 2>&1 || command -v valkey-server >/dev/null 2>&1; }
# First of the given unit names that exists on this host (prints nothing if none).
first_unit() {
  local u
  for u in "$@"; do
    if systemctl cat "$u.service" >/dev/null 2>&1; then echo "$u"; return 0; fi
  done
  return 1
}
# `systemctl is-active` prints "inactive" AND exits non-zero, so never chain it with ||.
svc_state() {
  if [[ -n "${1:-}" ]] && systemctl is-active --quiet "$1" 2>/dev/null; then echo active; else echo inactive; fi
}

# Core packages are required (abort on failure); Redis/Docker are optional and only installed
# when missing, so hosts with docker-ce (conflicts with docker.io) or an existing Redis keep
# working and --upgrade re-runs never abort on them.
if command -v apt-get >/dev/null; then
  apt-get update -qq
  apt-get install -y --no-install-recommends git python3 python3-venv python3-pip libxrender1 libxext6 libexpat1 ca-certificates curl
  if [[ "$SKIP_REDIS" -eq 0 ]] && ! have_redis; then
    apt-get install -y --no-install-recommends redis-server || warn "could not install redis-server; Phonos will use its in-memory fallback."
  fi
  if [[ "$SKIP_DOCKER" -eq 0 ]] && ! command -v docker >/dev/null 2>&1; then
    if apt-get install -y --no-install-recommends docker.io; then
      apt-get install -y --no-install-recommends docker-compose-v2 >/dev/null 2>&1 \
        || apt-get install -y --no-install-recommends docker-compose-plugin >/dev/null 2>&1 \
        || true
    else
      warn "could not install docker.io; notebooks will use the local Python kernel."
    fi
  fi
elif command -v dnf >/dev/null; then
  dnf install -y git python3 python3-pip expat ca-certificates curl
  if [[ "$SKIP_REDIS" -eq 0 ]] && ! have_redis; then
    # Fedora 41+ replaced redis with valkey.
    dnf install -y redis || dnf install -y valkey || warn "could not install redis/valkey; Phonos will use its in-memory fallback."
  fi
  if [[ "$SKIP_DOCKER" -eq 0 ]] && ! command -v docker >/dev/null 2>&1; then
    # Fedora ships the Docker daemon as moby-engine. On RHEL/Rocky the 'docker' package is
    # podman-docker (no daemon), so do not install that; point at Docker's repo instead.
    dnf install -y moby-engine \
      || warn "no Docker engine package available; install docker-ce from https://docs.docker.com/engine/install/ or pass --skip-docker."
  fi
fi
command -v git >/dev/null || { echo "git is required." >&2; exit 1; }
python3 -c 'import sys, venv; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || { echo "Python 3.11+ with venv is required." >&2; exit 1; }

id -u "$SERVICE_USER" >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin "$SERVICE_USER"
as_user() { runuser -u "$SERVICE_USER" -- "$@"; }

REDIS_UNIT=""
DOCKER_UNIT=""
if [[ "$SKIP_REDIS" -eq 0 ]]; then
  REDIS_UNIT="$(first_unit redis-server redis valkey-server valkey || true)"
  if [[ -n "$REDIS_UNIT" ]]; then
    systemctl enable --now "$REDIS_UNIT" >/dev/null 2>&1 || warn "could not start $REDIS_UNIT.service."
  fi
fi
if [[ "$SKIP_DOCKER" -eq 0 ]]; then
  DOCKER_UNIT="$(first_unit docker || true)"
  if [[ -n "$DOCKER_UNIT" ]]; then
    systemctl enable --now "$DOCKER_UNIT" >/dev/null 2>&1 || warn "could not start docker.service."
  fi
  if getent group docker >/dev/null 2>&1 && ! id -nG "$SERVICE_USER" 2>/dev/null | grep -qw docker; then
    # Root-equivalent: lets the service run notebook containers.
    usermod -aG docker "$SERVICE_USER" && echo "Added '$SERVICE_USER' to the 'docker' group (root-equivalent; needed for notebook containers)." || true
  fi
fi

# --- nvidia toolkit begin
# NVIDIA Container Toolkit: lets Docker pass the GPU into model containers (docker run --gpus all).
# Only when a GPU + driver work on this host and Docker has no NVIDIA runtime yet. Never fails the install.
NVIDIA_STATE="not needed"
install_nvidia_toolkit() {
  local keyring="${PHONOS_NVIDIA_KEYRING:-/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg}"
  local aptlist="${PHONOS_NVIDIA_APT_LIST:-/etc/apt/sources.list.d/nvidia-container-toolkit.list}"
  local rpmrepo="${PHONOS_NVIDIA_RPM_REPO:-/etc/yum.repos.d/nvidia-container-toolkit.repo}"
  local base="https://nvidia.github.io/libnvidia-container"
  if [[ "$SKIP_NVIDIA" -eq 1 ]]; then NVIDIA_STATE="skipped"; return 0; fi
  if [[ "$SKIP_DOCKER" -eq 1 ]] || ! command -v docker >/dev/null 2>&1; then return 0; fi
  if ! command -v nvidia-smi >/dev/null 2>&1 || ! nvidia-smi -L >/dev/null 2>&1; then return 0; fi
  if docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -qi nvidia; then NVIDIA_STATE="already set up"; return 0; fi
  echo "==> NVIDIA GPU found: installing the NVIDIA Container Toolkit for Docker"
  if command -v apt-get >/dev/null; then
    { curl -fsSL "$base/gpgkey" | gpg --dearmor -o "$keyring" \
      && curl -fsSL "$base/stable/deb/nvidia-container-toolkit.list" \
         | sed "s#deb https://#deb [signed-by=$keyring] https://#g" > "$aptlist" \
      && apt-get update -qq && apt-get install -y --no-install-recommends nvidia-container-toolkit; } \
      || { warn "could not install the NVIDIA Container Toolkit; GPU models will not run until it is set up (https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)."; NVIDIA_STATE="failed"; return 0; }
  elif command -v dnf >/dev/null; then
    { curl -fsSL "$base/stable/rpm/nvidia-container-toolkit.repo" -o "$rpmrepo" \
      && dnf install -y nvidia-container-toolkit; } \
      || { warn "could not install the NVIDIA Container Toolkit; GPU models will not run until it is set up."; NVIDIA_STATE="failed"; return 0; }
  else
    warn "no supported package manager for the NVIDIA Container Toolkit; install it by hand to run GPU models."; NVIDIA_STATE="failed"; return 0
  fi
  if nvidia-ctk runtime configure --runtime=docker >/dev/null 2>&1 && systemctl restart docker >/dev/null 2>&1 \
     && docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -qi nvidia; then
    NVIDIA_STATE="enabled"
    echo "NVIDIA Container Toolkit enabled in Docker (Docker was restarted once)."
  else
    warn "installed the NVIDIA Container Toolkit but Docker does not list the nvidia runtime; check 'nvidia-ctk runtime configure --runtime=docker'."
    NVIDIA_STATE="failed"
  fi
}
# --- nvidia toolkit end
install_nvidia_toolkit

if [[ ! -d "$DIR/.git" ]]; then
  mkdir -p "$DIR"
  chown "$SERVICE_USER" "$DIR"
  as_user git clone --quiet "$REPO" "$DIR"
fi

if [[ "$UPGRADE_MODE" -eq 1 && -n "$(as_user git -C "$DIR" status --porcelain --untracked-files=no)" ]]; then
  echo "Refusing --upgrade: local uncommitted changes exist in $DIR." >&2
  exit 1
fi

as_user git -C "$DIR" fetch --quiet --tags origin
if [[ -z "$REF" ]]; then
  # Final releases only: `--sort=-v:refname` ranks v1.2.0-rc1 above v1.2.0, so pre-releases are excluded.
  REF="$(as_user git -C "$DIR" tag --list 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n1 || true)"
fi
[[ -n "$REF" ]] || { echo "No release tag found; pass --ref." >&2; exit 1; }
echo "==> Installing Phonos $REF into $DIR"
as_user git -C "$DIR" checkout --quiet "$REF"

mkdir -p "$DIR/.data" "$DIR/logs" "$DIR/job_outputs"
chown -R "$SERVICE_USER" "$DIR/.data" "$DIR/logs" "$DIR/job_outputs"

[[ -x "$DIR/.venv/bin/python" ]] || as_user python3 -m venv "$DIR/.venv"
as_user "$DIR/.venv/bin/pip" install --quiet --disable-pip-version-check --upgrade pip
# torch (CPU build, ~200 MB) is part of the install for the Model Library tooling; --skip-torch leaves it out.
if [[ "$SKIP_TORCH" -eq 0 ]]; then
  as_user "$DIR/.venv/bin/pip" install --quiet --disable-pip-version-check \
    --extra-index-url https://download.pytorch.org/whl/cpu -e "$DIR[docker,models]" \
    || { warn "could not install torch; continuing without it (pass --skip-torch to silence this)."; \
         as_user "$DIR/.venv/bin/pip" install --quiet --disable-pip-version-check -e "$DIR[docker]"; }
else
  as_user "$DIR/.venv/bin/pip" install --quiet --disable-pip-version-check -e "$DIR[docker]"
fi
as_user "$DIR/.venv/bin/phonos" --version

UNIT=/etc/systemd/system/phonos.service
# Only order after / pull in the services that exist and were not skipped.
UNIT_DEPS=""
[[ -n "$REDIS_UNIT" ]] && UNIT_DEPS+=" $REDIS_UNIT.service"
[[ -n "$DOCKER_UNIT" ]] && UNIT_DEPS+=" $DOCKER_UNIT.service"
EXEC="$DIR/.venv/bin/phonos production --port $PORT --no-browser"
cat > "$UNIT" <<EOF
[Unit]
Description=Phonos LAN server (:$PORT)
After=network-online.target$UNIT_DEPS
Wants=network-online.target$UNIT_DEPS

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

SCHEME="http"
[[ "$HTTPS" -eq 1 ]] && SCHEME="https"
HEALTH_OK=0
for _ in $(seq 1 15); do
  if curl -fsSk -o /dev/null "${SCHEME}://127.0.0.1:${PORT}/" 2>/dev/null; then
    HEALTH_OK=1
    break
  fi
  sleep 1
done

echo ""
if [[ "$HEALTH_OK" -eq 1 ]]; then
  echo "Phonos $REF is running and responding on ${SCHEME}://127.0.0.1:${PORT}."
else
  echo "Phonos $REF service restarted, but health check timed out after 15s."
  echo "Check logs: journalctl -u phonos -n 60 --no-pager"
fi
echo "Addresses and setup info: journalctl -u phonos -n 60 --no-pager"
REDIS_LABEL="$(svc_state "$REDIS_UNIT")"; [[ "$SKIP_REDIS" -eq 1 ]] && REDIS_LABEL="skipped"
DOCKER_LABEL="$(svc_state "$DOCKER_UNIT")"; [[ "$SKIP_DOCKER" -eq 1 ]] && DOCKER_LABEL="skipped"
echo "Services: redis=${REDIS_LABEL}${REDIS_UNIT:+ ($REDIS_UNIT)}, docker=${DOCKER_LABEL}, nvidia-toolkit=${NVIDIA_STATE}"
echo "Open the port in your firewall if needed, e.g.:  ufw allow $PORT/tcp"
echo "Manage versions: Server Settings -> Updates & Instance (or $DIR/.venv/bin/phonos update --list)."
