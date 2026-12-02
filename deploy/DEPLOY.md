# Phonos Deployment Guide

This guide covers deploying, securing, backing up, and updating a Phonos Laboratory Server (`production` `:5041` and/or `playground` `:5040`). For deep configuration of self-hosted bio-AI containers and API keys, see [../docs/self-hosting-and-api-keys.md](../docs/self-hosting-and-api-keys.md).

---

## How Releases Reach Your Server (Pull-Based)

```text
push to main with new APP_VERSION (or push a vX.Y.Z tag)
  → .github/workflows/release.yml
      → ci.yml: tests, secret scan, container build, ProteinMPNN live test
      → Linux binary + SHA256SUMS.txt + GHCR container image
      → GitHub Release (mxsp/phonos)
  ← your server checks & applies verified updates itself (pull-based)
```

Nothing connects **into** your firewall: intranet lab servers pull signed releases outward from GitHub with zero SSH deploy keys or inbound webhooks required.

---

## Option A: Linux Server with `systemd` (Recommended for Labs)

```bash
git clone https://github.com/mxsp/phonos.git
cd phonos
sudo ./deploy/install-server.sh [--https] [--port 5041] [--dir /opt/phonos]
journalctl -u phonos -n 60 --no-pager     # shows bound addresses & one-time setup token
```

### Supported `install-server.sh` Flags

| Flag | Purpose |
|---|---|
| `--dir /opt/phonos` | Target git checkout & `.data/` directory |
| `--user phonos` | Dedicated system service account (added to `docker` group unless `--skip-docker`) |
| `--port 5041` | HTTP/HTTPS listening port |
| `--repo <url>` / `--ref vX.Y.Z` | Custom fork or pinned release tag |
| `--https` | Serve over TLS using an auto-generated self-signed certificate |
| `--upgrade` | Cleanly update an existing installation (aborts if local tracked edits exist) |
| `--status` | Inspect systemd status, installed version, and latest release |
| `--skip-redis` / `--skip-docker` / `--skip-torch` / `--skip-nvidia` | Skip optional host package/toolkit setup |

When an NVIDIA GPU and driver are present (`nvidia-smi`), `install-server.sh` automatically configures **NVIDIA Container Toolkit** for Docker so GPU model containers (`--gpus all`) work immediately. Re-running the installer is idempotent and preserves `/opt/phonos/.data/`.

### How Automatic Daily Updates Behave

Enable or configure updates in **Server Settings → Updates & Instance** (`off`, `notify`, or `install daily at HH:00`), or run `phonos update --check` / `phonos update --apply`:

- Applies only newer published releases (unless `--tag ... --allow-downgrade` is passed manually).
- Refuses git upgrades if uncommitted edits exist in the repo checkout.
- Reinstalls dependencies and rolls back automatically if dependency installation fails.
- Enforces `SHA256SUMS.txt` digest checks on standalone binary upgrades.
- Restarts in place under `systemd` (`systemctl status phonos` stays valid).

> **Important:** Database schema migrations are forward-only. Back up `.data/` (and PostgreSQL dumps if using external DB) before major version upgrades.

---

## Option B: Docker Compose (Playground + Production + PostgreSQL + Redis + MRS)

```bash
cp .env.example .env      # Set POSTGRES_PASSWORD (SECRET_KEY / ENCRYPTION_KEY auto-persist if blank)
docker compose up -d --build
```

Run subsets independently:

```bash
docker compose up -d playground                     # Only Playground sandbox (:5040)
docker compose up -d postgres redis mrs production  # Only Production stack (:5041)
```

Update on Docker hosts:

```bash
git pull && docker compose up -d --build
```

---

## Option C: Standalone Linux Binary

Download `phonos-linux-x64.tar.gz` and `SHA256SUMS.txt` from [GitHub Releases](https://github.com/mxsp/phonos/releases):

```bash
sha256sum -c SHA256SUMS.txt
tar -xzf phonos-linux-x64.tar.gz
./phonos --mode production --lan --port 5041
```

---

## Network Ports & Firewall Planning

| Port | Service | Exposure Default | Notes |
|---|---|---|---|
| `5040` | Phonos Playground | Local / LAN | Pre-seeded demo sandbox |
| `5041` | Phonos Production | LAN (`PHONOS_LOCALNET_ONLY=1`) | Main lab server UI & API |
| `8101–8131` | Self-Hosted Model Containers | `127.0.0.1` (or LAN opt-in) | Unauthenticated HTTP inference containers (`--label phonos.model=<id>`) |
| `8120` | ColabFold Reference DB | `127.0.0.1` (or LAN opt-in) | Large MMseqs2 / PDB MSA search server |
| `6379` | Redis / Valkey | Localhost | Internal job queues & MRS health hashes |
| `5555` / `5556` | ZeroMQ MRS Broker | Localhost / Private network | Broker ↔ GPU worker transport (if running external MRS workers) |

### Reverse Proxy & HTTPS

- Built-in `--https` generates a self-signed certificate suitable for direct LAN testing.
- Behind Nginx, Caddy, or Traefik with TLS termination: set `PHONOS_TRUST_PROXY=1` in `.env` (and ensure proxy forwards `X-Forwarded-For` / `X-Forwarded-Proto` + WebSocket upgrades for Socket.IO `/socket.io` and `/shell`). Keep `PHONOS_LOCALNET_ONLY=1` unless you explicitly intend to expose Phonos outside private subnets.

---

## Pre-Flight & Post-Deploy Checklist

1. Run `.venv/bin/phonos deps --ensure` to verify Python packages, Redis, Docker daemon access, and `nvidia-smi` GPU visibility.
2. Complete first-admin setup at `/setup` (or seed via `--admin-user` / `--admin-password`).
3. Visit **Server Settings → API Keys** to test optional NVIDIA NIM / Hugging Face / Wolfram / IBM Quantum credentials.
4. Visit **Server Settings → Model Library** to deploy or attach self-hosted containers, and verify badges in **Server Settings → Endpoints**.
5. Check **Admin Dashboard → Worker & Execution Oversight (`/admin`)** to confirm green status across ready models and queue health.

---

## Related Guides

- [Self-Hosted Model Containers (`deploy/models/README.md`)](./models/README.md)
- [Distributed MRS GPU Workers (`deploy/workers/README.md`)](./workers/README.md)
- [Reference Database Containers (`deploy/databases/README.md`)](./databases/README.md)
- [Deep Technical Reference: Self-Hosting & API Keys (`docs/self-hosting-and-api-keys.md`)](../docs/self-hosting-and-api-keys.md)
