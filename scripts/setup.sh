#!/usr/bin/env bash
# Phonos One-Time Setup Script (Linux / macOS)
#
# Creates Python virtualenv (.venv), installs Redis + Docker (optional skip flags),
# installs Phonos + RDKit + BioPython + CLI, initializes .env from .env.example if missing,
# sets up isolated Playground (:5040) & Production (:5041) data folders, and verifies CLI & runtime syntax.
#
# Usage:
#   ./scripts/setup.sh
#   ./scripts/setup.sh --mode production --admin-user admin --admin-password "MyStrongPassword"
#   ./scripts/setup.sh --mode playground --non-interactive [--with-dev] [--skip-redis] [--skip-docker] [--check-update]
#   ./scripts/setup.sh --all-extras --with-gpu   # + GeoIP/quantum Python extras, NVIDIA container toolkit
#
# Everything Phonos uses is co-installed: Python 3.11+ (+ venv), the system libraries RDKit
# needs, Redis, Docker Engine (+ compose), the Python package with its Docker extra, and
# (with --with-gpu) the NVIDIA container toolkit. At the end `phonos deps --ensure` starts
# the Phonos-managed Redis if no usable one is running and prints what is still missing.
#
# Run as your normal user (not via sudo): the script calls sudo itself for Redis/Docker,
# so .venv/.data/.env stay owned by you. Pass --allow-root to override.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE=""
ADMIN_USER=""
ADMIN_PASSWORD=""
LAB_NAME="Phonos Lab"
NON_INTERACTIVE=0
WITH_DEV=0
SKIP_ENV=0
CHECK_UPDATE=0
SKIP_REDIS=0
SKIP_DOCKER=0
ALLOW_ROOT=0
ALL_EXTRAS=0
WITH_GPU=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) MODE="${2:-}"; shift 2 ;;
    --admin-user) ADMIN_USER="${2:-}"; shift 2 ;;
    --admin-password) ADMIN_PASSWORD="${2:-}"; shift 2 ;;
    --lab-name) LAB_NAME="${2:-Phonos Lab}"; shift 2 ;;
    --non-interactive) NON_INTERACTIVE=1; shift ;;
    --with-dev) WITH_DEV=1; shift ;;
    --skip-env) SKIP_ENV=1; shift ;;
    --skip-redis) SKIP_REDIS=1; shift ;;
    --skip-docker) SKIP_DOCKER=1; shift ;;
    --check-update) CHECK_UPDATE=1; shift ;;
    --allow-root) ALLOW_ROOT=1; shift ;;
    --all-extras) ALL_EXTRAS=1; shift ;;
    --with-gpu) WITH_GPU=1; shift ;;
    -h|--help)
      sed -n '2,20p' "$0"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

if [[ $EUID -eq 0 && -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" && "$ALLOW_ROOT" -eq 0 ]]; then
  echo "Error: don't run setup.sh with sudo; it would leave .venv/.data/.env owned by root." >&2
  echo "       Run it as '$SUDO_USER' (it asks for sudo only for Redis/Docker), or pass --allow-root." >&2
  exit 1
fi

echo "===================================================================="
echo "  Phonos — One-Time Setup (Playground :5040 + Production Lab :5041)"
echo "===================================================================="

has_systemd() { [[ -d /run/systemd/system ]] && command -v systemctl >/dev/null 2>&1; }

# Probe sudo once, so users without sudo rights get one clear warning instead of a password
# prompt / "not in sudoers" failure for every privileged step.
CAN_SUDO=""
can_privilege() {
  if [[ -z "$CAN_SUDO" ]]; then
    CAN_SUDO=0
    if [[ $EUID -eq 0 ]]; then
      CAN_SUDO=1
    elif command -v sudo >/dev/null 2>&1; then
      if [[ "$NON_INTERACTIVE" -eq 1 || ! -t 0 ]]; then
        sudo -n true >/dev/null 2>&1 && CAN_SUDO=1
      else
        echo "  [sudo] Administrator rights are needed to install/start system services."
        sudo -v && CAN_SUDO=1
      fi
    fi
    if [[ "$CAN_SUDO" -eq 0 ]]; then
      echo "  Warning: no root/sudo rights available; skipping system package/service steps" >&2
      echo "           (use --skip-redis/--skip-docker to silence, or install them manually)." >&2
    fi
  fi
  [[ "$CAN_SUDO" -eq 1 ]]
}

run_privileged() {
  can_privilege || return 1
  if [[ $EUID -eq 0 ]]; then
    "$@"
  elif [[ "$NON_INTERACTIVE" -eq 1 || ! -t 0 ]]; then
    sudo -n "$@"
  else
    sudo "$@"
  fi
}

APT_UPDATED=0
apt_install() {
  if [[ "$APT_UPDATED" -eq 0 ]]; then
    run_privileged apt-get update -qq || return 1
    APT_UPDATED=1
  fi
  run_privileged apt-get install -y --no-install-recommends "$@"
}

redis_bin() { command -v redis-server 2>/dev/null || command -v valkey-server 2>/dev/null; }
redis_up() {
  { command -v redis-cli >/dev/null 2>&1 && redis-cli ping 2>/dev/null | grep -q PONG; } \
    || { command -v valkey-cli >/dev/null 2>&1 && valkey-cli ping 2>/dev/null | grep -q PONG; }
}

install_redis() {
  echo "[deps] Checking Redis server..."
  if redis_bin >/dev/null; then
    echo "  Redis already installed ($(redis_bin))."
  else
    echo "  Installing Redis..."
    if [[ "$(uname -s)" == "Darwin" ]] && command -v brew >/dev/null 2>&1; then
      brew install redis || echo "  Warning: Homebrew could not install redis." >&2
    elif [[ "$(uname -s)" != "Darwin" ]] && ! can_privilege; then
      :  # warned once by can_privilege
    elif command -v apt-get >/dev/null 2>&1; then
      apt_install redis-server || echo "  Warning: Failed to auto-install redis-server via apt-get." >&2
    elif command -v dnf >/dev/null 2>&1; then
      # Fedora 41+ replaced redis with valkey.
      run_privileged dnf install -y redis || run_privileged dnf install -y valkey \
        || echo "  Warning: Failed to auto-install redis/valkey via dnf." >&2
    elif command -v yum >/dev/null 2>&1; then
      run_privileged yum install -y redis || echo "  Warning: Failed to auto-install redis via yum." >&2
    elif command -v pacman >/dev/null 2>&1; then
      # Arch replaced redis with valkey.
      run_privileged pacman -S --noconfirm --needed valkey || run_privileged pacman -S --noconfirm --needed redis \
        || echo "  Warning: Failed to auto-install valkey/redis via pacman." >&2
    else
      echo "  Warning: No supported package manager found for Redis; Phonos will use in-memory fallback." >&2
    fi
  fi

  # Nothing to start if the install failed; nothing to do (and no sudo prompt) if it already answers.
  redis_bin >/dev/null || return 0
  if redis_up; then
    echo "  Redis is running."
    return 0
  fi
  if [[ "$(uname -s)" == "Darwin" ]] && command -v brew >/dev/null 2>&1; then
    brew services start redis >/dev/null 2>&1 || true
  elif has_systemd; then
    local unit
    for unit in redis-server redis valkey-server valkey; do
      systemctl cat "$unit.service" >/dev/null 2>&1 || continue
      systemctl is-active --quiet "$unit" && break
      run_privileged systemctl enable --now "$unit" >/dev/null 2>&1 || true
      break
    done
  elif command -v service >/dev/null 2>&1; then
    # WSL2 without systemd, SysV-style containers.
    run_privileged service redis-server start >/dev/null 2>&1 \
      || run_privileged service redis start >/dev/null 2>&1 \
      || run_privileged service valkey-server start >/dev/null 2>&1 \
      || run_privileged service valkey start >/dev/null 2>&1 \
      || true
  fi
}

DOCKER_GROUP_ADDED=0
install_docker() {
  echo "[deps] Checking Docker..."
  if command -v docker >/dev/null 2>&1; then
    echo "  Docker already installed ($(docker --version 2>/dev/null || command -v docker))."
  else
    echo "  Installing Docker..."
    if [[ "$(uname -s)" == "Darwin" ]]; then
      # The Docker Desktop cask may prompt for an admin password, which would hang a
      # non-interactive run; the plain 'docker' formula is only a CLI without a daemon.
      if [[ "$NON_INTERACTIVE" -eq 1 || ! -t 0 ]]; then
        echo "  Skipping Docker Desktop install in non-interactive mode (run: brew install --cask docker-desktop)." >&2
      elif command -v brew >/dev/null 2>&1; then
        brew install --cask docker-desktop || brew install --cask docker \
          || echo "  Warning: Homebrew could not install Docker Desktop." >&2
      else
        echo "  Warning: Homebrew not found; install Docker Desktop from https://www.docker.com/products/docker-desktop/" >&2
      fi
    elif ! can_privilege; then
      :  # warned once by can_privilege
    elif command -v apt-get >/dev/null 2>&1; then
      if apt_install docker.io; then
        apt_install docker-compose-v2 >/dev/null 2>&1 || apt_install docker-compose-plugin >/dev/null 2>&1 || true
      else
        echo "  Warning: Failed to auto-install docker.io via apt-get." >&2
      fi
    elif command -v dnf >/dev/null 2>&1; then
      # Fedora: moby-engine is the daemon ('docker' maps to podman-docker on RHEL/Rocky).
      if run_privileged dnf install -y moby-engine; then
        run_privileged dnf install -y docker-compose >/dev/null 2>&1 || true
      else
        echo "  Warning: No Docker engine via dnf; install docker-ce from https://docs.docker.com/engine/install/" >&2
      fi
    elif command -v yum >/dev/null 2>&1; then
      run_privileged yum install -y docker || echo "  Warning: Failed to auto-install docker via yum." >&2
    elif command -v pacman >/dev/null 2>&1; then
      run_privileged pacman -S --noconfirm --needed docker docker-compose || echo "  Warning: Failed to auto-install docker via pacman." >&2
    else
      echo "  Warning: No supported package manager found for Docker; notebooks will use local Python kernel." >&2
    fi
  fi

  command -v docker >/dev/null 2>&1 || {
    [[ "$(uname -s)" == "Darwin" && -d "/Applications/Docker.app" ]] \
      && echo "  Docker Desktop installed: start it once with 'open -a Docker'."
    return 0
  }
  if [[ "$(uname -s)" == "Darwin" ]]; then
    docker info >/dev/null 2>&1 || echo "  Docker daemon not running: start Docker Desktop with 'open -a Docker'."
    return 0
  fi

  # Start the daemon only if it is not already up (no sudo prompt on re-runs).
  if has_systemd; then
    if systemctl cat docker.service >/dev/null 2>&1 && ! systemctl is-active --quiet docker; then
      run_privileged systemctl enable --now docker >/dev/null 2>&1 || true
    fi
  elif command -v service >/dev/null 2>&1 && ! docker info >/dev/null 2>&1; then
    run_privileged service docker start >/dev/null 2>&1 || true
  fi

  # Membership in 'docker' is root-equivalent; root itself needs no group.
  local target_user="${SUDO_USER:-$(id -un)}"
  if [[ "$target_user" != "root" ]] && getent group docker >/dev/null 2>&1 \
      && ! id -nG "$target_user" 2>/dev/null | grep -qw docker; then
    if run_privileged usermod -aG docker "$target_user" >/dev/null 2>&1; then
      DOCKER_GROUP_ADDED=1
      echo "  Added '$target_user' to the 'docker' group (grants root-equivalent access to this machine)."
      echo "  Log out and back in (or run 'newgrp docker') before Docker works without sudo."
    fi
  fi
}

# Shared libraries the RDKit / Mol* rendering wheels load (present on desktops, missing on minimal installs).
install_system_libs() {
  [[ "$(uname -s)" == "Darwin" ]] && return 0
  echo "[deps] Checking system libraries for RDKit..."
  if command -v ldconfig >/dev/null 2>&1 && ldconfig -p 2>/dev/null | grep -q libXrender.so.1 \
      && ldconfig -p 2>/dev/null | grep -q libXext.so.6; then
    echo "  Present."
    return 0
  fi
  can_privilege || return 0
  if command -v apt-get >/dev/null 2>&1; then
    apt_install libxrender1 libxext6 libexpat1 ca-certificates curl || echo "  Warning: could not install X render libraries." >&2
  elif command -v dnf >/dev/null 2>&1; then
    run_privileged dnf install -y libXrender libXext expat ca-certificates curl >/dev/null 2>&1 || true
  elif command -v pacman >/dev/null 2>&1; then
    run_privileged pacman -S --noconfirm --needed libxrender libxext expat >/dev/null 2>&1 || true
  fi
}

# NVIDIA container toolkit so GPU model containers (AlphaFold 3, Boltz-2, Evo 2...) can start.
install_gpu_runtime() {
  echo "[deps] Checking NVIDIA container runtime..."
  if ! command -v nvidia-smi >/dev/null 2>&1; then
    echo "  No NVIDIA driver (nvidia-smi) found; skipping. Install the NVIDIA driver first."
    return 0
  fi
  if ! nvidia-smi >/dev/null 2>&1; then
    echo "  Warning: nvidia-smi fails (often a driver/library mismatch after a driver update: reboot)." >&2
  fi
  if command -v docker >/dev/null 2>&1 && docker info 2>/dev/null | grep -qi 'runtimes:.*nvidia'; then
    echo "  Docker already has the NVIDIA runtime."
    return 0
  fi
  can_privilege || return 0
  if ! command -v nvidia-ctk >/dev/null 2>&1; then
    if command -v apt-get >/dev/null 2>&1; then
      apt_install nvidia-container-toolkit || {
        echo "  Warning: nvidia-container-toolkit is not in your apt sources. Add NVIDIA's repository:" >&2
        echo "           https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html" >&2
        return 0
      }
    elif command -v dnf >/dev/null 2>&1; then
      run_privileged dnf install -y nvidia-container-toolkit || {
        echo "  Warning: add NVIDIA's repository first (see the container-toolkit install guide)." >&2
        return 0
      }
    else
      echo "  Warning: install nvidia-container-toolkit with your package manager (see NVIDIA's install guide)." >&2
      return 0
    fi
  fi
  run_privileged nvidia-ctk runtime configure --runtime=docker >/dev/null 2>&1 \
    && { has_systemd && run_privileged systemctl restart docker >/dev/null 2>&1 || true; } \
    && echo "  NVIDIA runtime configured for Docker."
}

python_ok() {
  command -v python3 >/dev/null 2>&1 || return 1
  python3 -c 'import sys, venv; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

if ! python_ok; then
  echo "Python 3.11+ with venv is required. Attempting package manager install..." >&2
  if [[ "$(uname -s)" == "Darwin" ]] && command -v brew >/dev/null 2>&1; then
    brew install python@3.12 || true
  elif command -v apt-get >/dev/null 2>&1; then
    apt_install python3 python3-venv python3-pip libxrender1 libxext6 || true
  fi
fi

python_ok || { echo "Error: python3 (3.11+) with venv is required." >&2; exit 1; }

install_system_libs
if [[ "$SKIP_REDIS" -eq 0 ]]; then
  install_redis
fi
if [[ "$SKIP_DOCKER" -eq 0 ]]; then
  install_docker
fi
if [[ "$WITH_GPU" -eq 1 && "$SKIP_DOCKER" -eq 0 ]]; then
  install_gpu_runtime
fi

cd "$ROOT"

VENV_DIR=".venv"
if [[ ! -d ".venv" && -d "venv" ]]; then
  VENV_DIR="venv"
fi

if [[ "$SKIP_ENV" -eq 0 && ! -f ".env" && -f ".env.example" ]]; then
  cp .env.example .env
  echo "[env] Created .env from .env.example (standalone mode also auto-manages .data/)."
fi

echo "[1/4] Setting up Python virtual environment ($VENV_DIR)..."
if [[ ! -d "$VENV_DIR" ]]; then
  python3 -m venv "$VENV_DIR"
fi
"$VENV_DIR/bin/pip" install --upgrade pip --quiet
# Extras: Docker SDK always (notebook kernel containers); --all-extras adds GeoIP + quantum.
EXTRAS="docker"
[[ "$ALL_EXTRAS" -eq 1 ]] && EXTRAS="$EXTRAS,geoip,quantum"
[[ "$WITH_DEV" -eq 1 ]] && EXTRAS="$EXTRAS,dev"
"$VENV_DIR/bin/pip" install -e ".[$EXTRAS]" --quiet

echo "[2/4] Initializing isolated Playground sandbox (:5040)..."
"$VENV_DIR/bin/phonos" setup --mode playground

if [[ -z "$MODE" ]]; then
  if [[ "$NON_INTERACTIVE" -eq 1 || ! -t 0 ]]; then
    MODE="both"
  else
    echo ""
    echo "Configure Production Admin account now? (Leave empty to set up in the browser at /setup)"
    read -r -p "Admin username (leave empty to skip): " ADMIN_USER || true
    if [[ -n "$ADMIN_USER" ]]; then
      read -r -s -p "Admin password (min. 8 chars): " ADMIN_PASSWORD || true
      echo ""
    fi
    MODE="both"
  fi
fi

if [[ "$MODE" == "production" || "$MODE" == "both" ]]; then
  echo "[3/4] Initializing Production lab environment (:5041)..."
  if [[ -n "$ADMIN_USER" && -n "$ADMIN_PASSWORD" ]]; then
    "$VENV_DIR/bin/phonos" setup --mode production --lab-name "$LAB_NAME" --admin-user "$ADMIN_USER" --admin-password "$ADMIN_PASSWORD"
  else
    "$VENV_DIR/bin/phonos" setup --mode production --lab-name "$LAB_NAME"
  fi
else
  echo "[3/4] Playground-only setup complete."
fi

echo "[4/4] Verifying Phonos CLI & runtime syntax..."
"$VENV_DIR/bin/python" -m py_compile phonos_app/cli.py phonos_app/launcher.py phonos_app/helpers/updater.py phonos_worker.py
INSTALLED_VER="$("$VENV_DIR/bin/phonos" --version)"
echo "  Verified: $INSTALLED_VER"
if [[ "$SKIP_REDIS" -eq 1 ]]; then
  echo "  Redis:    skipped (--skip-redis)"
fi
if [[ "$SKIP_DOCKER" -eq 1 ]]; then
  echo "  Docker:   skipped (--skip-docker)"
elif command -v docker >/dev/null 2>&1; then
  DOCKER_VER="$(docker --version 2>/dev/null || echo 'installed')"
  if docker info >/dev/null 2>&1; then
    echo "  Docker:   $DOCKER_VER (daemon reachable)"
  elif [[ "$DOCKER_GROUP_ADDED" -eq 1 ]]; then
    echo "  Docker:   $DOCKER_VER (re-login needed for 'docker' group)"
  else
    echo "  Docker:   $DOCKER_VER (daemon not reachable: start it, or check 'docker' group membership)"
  fi
else
  echo "  Docker:   not installed (notebooks use local Python kernel)"
fi

echo ""
echo "[deps] What Phonos found on this machine:"
if [[ "$SKIP_REDIS" -eq 1 ]]; then
  "$VENV_DIR/bin/phonos" deps || true
else
  # Starts the Phonos-managed Redis (Docker container or local redis-server) if none answers.
  "$VENV_DIR/bin/phonos" deps --ensure || true
fi

if [[ "$CHECK_UPDATE" -eq 1 ]]; then
  echo ""
  "$VENV_DIR/bin/phonos" update --check || true
fi

echo ""
echo "Setup complete! Start Phonos with:"
echo "  Playground (Demo, :5040):      $VENV_DIR/bin/phonos playground"
echo "  Production (Clean, :5041):     $VENV_DIR/bin/phonos production"
echo "  Both side by side:             $VENV_DIR/bin/phonos both"
echo "  Manage Lab Accounts:           $VENV_DIR/bin/phonos accounts list"
echo "  Check / List GitHub releases:  $VENV_DIR/bin/phonos update --check | --list"
