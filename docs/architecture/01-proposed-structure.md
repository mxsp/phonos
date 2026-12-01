# 1. Repository structure

The layout after the consolidation: the web app, one tree for everything that runs next to
it, and the rest.

```
phonos/
├── phonos_app/            Flask + Socket.IO application (routes/, helpers/, agent/, launcher)
├── production/            Backend shared by the app and the workers: config, database, MRS
│                          broker (mrs.py, mrs_service/), schedulers, plans, crypto
├── static/  templates/    Served frontend (no build step)
├── services/              Everything that runs NEXT TO the app (see services/README.md)
│   ├── common/              shared worker code (one copy)
│   ├── workers/             nim/ esmfold/ diffdock/ bridge/
│   ├── models/              self-hosted model containers (Model Library)
│   ├── notebook-kernel/ wolfram-service/ hpc-worker/
│   └── orchestration/       compose, Kubernetes, systemd, deploy scripts, launchers
├── packages/              Published clients: sdk/ (phonos_sdk) and cli/ (phonos_cli)
├── packaging/             PyInstaller spec and Windows installer
├── deploy/                Installing the server itself (systemd unit, install-server.sh, DEPLOY.md)
├── phonos_watchdog/       Self-healing supervisor (run as a systemd service)
├── phonos_lib/  config/  examples/  scripts/  tests/  docs/
└── wsgi.py  gunicorn_config.py  Dockerfile  docker-compose*.yml  pyproject.toml
```

## Rules

- **`production/` is the only place workers and the app share code.** Workers add it to
  `sys.path` themselves; the app never imports from `services/`.
- **Self-contained workers use `services/common/`.** Their Docker build context is
  `services/`, so images never contain app code.
- **One Dockerfile per image, next to the code it builds.** Contexts: `services/` for
  esmfold/diffdock, `services/models/` for model containers, the repo root for the NIM image.
- **Worker systemd units** live in `services/orchestration/systemd/` (NIM) and next to the worker
  (`esmfold.service`, `diffdock.service`). The supervisor that watches them stays in
  `phonos_watchdog/`.
- **State and secrets are never tracked:** `.env`, `*.pem`, `node_config.json` identities,
  `services/orchestration/kubernetes/secret.yaml`.

## What changed

| Before | Now |
|---|---|
| `production/*_worker.py`, `node_config_*.json` | `services/workers/nim/` |
| `node1-esm/` | `services/workers/esmfold/` (`worker.py`) |
| `diffdock/` | `services/workers/diffdock/` (`worker.py`) |
| two private copies of `shared/`, `config.py`, `encryption_util.py`, `node_utils.py` | `services/common/` |
| `phonos_worker.py` (repo root) | `services/workers/bridge/` |
| `deploy/models/` | `services/models/` |
| `deploy/workers/`, `setup_new_workers.sh`, `phonos-new-workers.service`, `production/run.py`, `production/kicker.py`, `scripts/utils/deploy_new_workers.py` | `services/orchestration/` |
| `phonos_watchdog/units/phonos-<worker>.service` | `services/orchestration/systemd/` |
| `apps/`, `infrastructure/` (placeholder READMEs for a layout that never happened) | removed |
