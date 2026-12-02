# Phonos Deployment Guide

## How releases reach your server

```
push to main with a new APP_VERSION   (or push a vX.Y.Z tag)
  → .github/workflows/release.yml
      → ci.yml: tests, secret scan, container build, ProteinMPNN model container run
      → Linux binary + SHA256SUMS.txt, container image on ghcr.io
      → GitHub release
  ← your server checks the latest release and installs it (pull-based)
```

Nothing connects **into** your network: an intranet server is not reachable from
GitHub, so it pulls releases itself. No deploy secrets or SSH keys are needed.

## Option A: Linux server with systemd (recommended)

```bash
git clone https://github.com/mxsp/phonos.git
cd phonos
sudo ./deploy/install-server.sh [--https] [--port 5041] [--dir /opt/phonos]
journalctl -u phonos -n 60 --no-pager     # addresses and one-time setup token
```

Then open `/setup`, and under **Server Settings → Updates & Instance** choose
*Automatic updates* (off / notify / install daily). Re-running the script is safe; it
keeps all data (`/opt/phonos/.data`).

The installer also sets up what the Model Library needs: Docker, the CPU build of `torch` (about 200 MB, used by the
tests and tooling; the model containers bring their own), and, **when an NVIDIA GPU and driver are detected**, the
NVIDIA Container Toolkit so GPU models can run. That last step restarts Docker once and only happens if Docker has no
NVIDIA runtime yet. Opt out with `--skip-nvidia`, `--skip-torch` or `--skip-docker`. The NVIDIA driver itself is not
installed by the script.

Update by hand: **Check now → Install update** in the same tab, or
`sudo ./deploy/install-server.sh --ref vX.Y.Z`.

### How an automatic update behaves

* Only the latest published release, only if newer (never a downgrade).
* Refuses to run if the checkout has local changes.
* Installs dependencies; if that fails, the previous version is restored.
* Restarts in place (same process, so systemd keeps tracking it).
* One attempt per day at the chosen hour; the result is shown in the UI and the audit log.
* It runs whatever the repository publishes. Enable it only for a repository you trust,
  and protect `main` and release permissions on GitHub.

Take backups of `.data/` before major upgrades: database changes are not rolled back.

## Option B: Docker Compose

```bash
cp .env.example .env      # set POSTGRES_PASSWORD
docker compose up -d --build
```

Update on the Docker host: `git pull && docker compose up -d --build`.

## Option C: Standalone binary

Download `phonos-linux-x64.tar.gz` and `SHA256SUMS.txt` from GitHub Releases, run
`sha256sum -c SHA256SUMS.txt`, then `./phonos --mode production`. The binary updates
itself from the Updates tab and refuses downloads without a matching checksum.

## Model containers

See [models/README.md](./models/README.md). Worker processes for the queued dashboard
jobs are described in [workers/README.md](./workers/README.md).
