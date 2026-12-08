# Phonos Remote Worker

A Remote Worker lets the Phonos **Model Library** deploy model containers onto another
machine with Docker: a GPU workstation, a lab server or a second PC. Phonos keeps running
where it is; the containers start on the worker, and Phonos drives them over mutual TLS.

| File | Purpose |
|---|---|
| `phonos-worker.sh` | Setup and control on Linux / macOS |
| `phonos-worker.ps1` | Setup and control on Windows (same commands, `-Option` style flags) |
| `../../phonos_local_worker.py` | The worker process itself (pairing, filtered Docker API, tunnel bridge) |

Phonos serves both scripts with its own URL filled in at
`/api/remote-workers/v1/setup.sh` and `/api/remote-workers/v1/setup.ps1`
(only a plain `scheme://host[:port]` is written into the script).

## Requirements

- Docker on the worker machine (NVIDIA Container Toolkit for GPU models)
- Python 3.9+ (the script creates a private venv with `cryptography` in `~/.phonos-worker`)
- The worker reaches Phonos, and Phonos reaches the worker on TCP `2377` (LAN), or a
  Cloudflare Tunnel (internet, see below)

## Set up

The Model Library (**Machines in your network**) shows these commands for your server:

```bash
# Linux / macOS
curl -fsSL http://<phonos-host>:5041/api/remote-workers/v1/setup.sh -o phonos-worker.sh && sh phonos-worker.sh setup
```

```powershell
# Windows (PowerShell)
iwr http://<phonos-host>:5041/api/remote-workers/v1/setup.ps1 -OutFile phonos-worker.ps1; powershell -ExecutionPolicy Bypass -File .\phonos-worker.ps1 setup
```

`setup` installs the worker, finds Phonos on the LAN (`/api/remote-workers/v1/hello`) and
posts a pairing request. The worker terminal and the Model Library show the same
**6-digit code**, derived from both CA certificates. Approve the request only if the codes
match. A request lives 10 minutes; the worker then posts a new one with a new code and keeps
waiting, and says so plainly when an admin rejects it. After approval it runs in the background.

## Commands

```text
sh phonos-worker.sh setup                  install, pair with Phonos, start in the background
sh phonos-worker.sh start|stop|restart
sh phonos-worker.sh status                 pairing, process, port, certificate (no secrets)
sh phonos-worker.sh logs [-f]
sh phonos-worker.sh autostart on|off       systemd / launchd / cron @reboot (scheduled task on Windows)
sh phonos-worker.sh update                 fetch the latest worker from Phonos and restart
sh phonos-worker.sh tunnel on|off|status   link over the internet through a Cloudflare Tunnel
sh phonos-worker.sh reset                  forget the pairing (pair again with setup)
sh phonos-worker.sh uninstall [--purge-models]   --purge-models also deletes model containers, weights and images
```

Options: `--server URL`, `--port N` (default `2377`), `--name NAME`, `--foreground`, `--yes`,
`--tunnel quick|named`, `--tunnel-hostname HOST`, `--tunnel-token TOKEN`, `--no-lan` / `--lan`.
Everything lives in `~/.phonos-worker` (override with `PHONOS_WORKER_HOME`); a tunnel token is
kept in `worker.conf` (mode `0600`).

## What Phonos may do on the worker

Phonos calls the worker's Docker as `docker --tlsverify -H tcp://<worker>:2377`, so the normal
deploy pipeline works unchanged. The worker filters the Docker API:

- allowed: image builds and pulls, and `phonos-model-*` containers and volumes labelled `phonos.model`
- refused: privileged mode, host mounts, host network / PID, extra capabilities, devices
  (except GPUs), `exec` and `prune`
- containers may publish ports on the worker's `127.0.0.1` only

Model traffic always goes through the link. Phonos keeps a local forwarder per deployment that
opens mutual TLS + `CONNECT` to the model port; the worker allows that only for running
`phonos.model` containers. Heartbeats keep the worker's address current, and removing the
machine in the Model Library revokes its certificate.

## Over the internet (Cloudflare Tunnel)

Off by default, and both sides have to opt in:

1. **Phonos:** an admin enables **Allow remote workers over the internet** in the Model Library
   (audit-logged). Switching it off refuses tunnel / public-address pairing and closes tunnel
   links at once.
2. **Worker:** `sh phonos-worker.sh tunnel on --tunnel quick` (no Cloudflare account) or
   `--tunnel named --tunnel-hostname HOST --tunnel-token TOKEN` (your own domain). It asks you to
   type `ALLOW` once and records that in `internet-consent.json`; background starts never open a
   tunnel without it. `tunnel off` withdraws it. The script offers to download `cloudflared`
   into `~/.phonos-worker/bin` (it asks first).

The mutual-TLS session runs end to end inside a WebSocket (worker bridge on `127.0.0.1`, behind
`cloudflared`), so Cloudflare only carries ciphertext. The "Where models run" badges show tunnel
workers as *data leaves this network*, LAN workers as staying on your network.

## Where to see workers in Phonos

- **Model Library:** pairing requests with their code, worker badges, link and tunnel state, the
  internet opt-in switch, and workers in the deploy target picker
- **Containers → Remote workers:** list, start / stop / restart, logs, remove
- **Worker & Execution Oversight → Remote Machines**

Code: `phonos_app/helpers/remote_workers.py`, `phonos_app/helpers/remote_links.py`,
`phonos_app/routes/api_remote_workers.py`. Tests: `tests/test_remote_workers.py`,
`tests/test_remote_links.py`.
