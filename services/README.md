# services/

Everything that runs **next to** the web app instead of inside it: job workers, model
containers, and the scripts that build, deploy and supervise them. The Flask app
(`phonos_app/`, `production/`) never imports from here at runtime; it talks to these over
Redis, HTTP or ZMQ.

```
services/
├── common/              Shared worker code (config, signing/encryption, result queue). One copy.
├── workers/
│   ├── nim/             Hosted NVIDIA NIM workers (Boltz-2, Evo 2, AlphaFold2-RE, ...), one image
│   ├── esmfold/         ESMFold worker (GPU), own image
│   ├── diffdock/        DiffDock worker, own image (+ manual smoke scripts)
│   └── bridge/          phonos_worker.py: client for running YOUR model against Phonos
├── models/              Self-hosted model containers for Server Settings -> Model Library
├── notebook-kernel/     Python kernel image for the Notebook IDE
├── wolfram-service/     Wolfram Language evaluation service
├── hpc-worker/          Outbound-dialing worker for HPC clusters
└── orchestration/       Compose, Kubernetes, systemd units, deploy scripts, launchers
```

| What | Path | Image / entry point |
|---|---|---|
| NIM workers | [`workers/nim`](./workers/nim) | `docker build -f services/workers/nim/Dockerfile --build-arg WORKER=boltz2_worker .` (context: repo root) |
| ESMFold worker | [`workers/esmfold`](./workers/esmfold) | `phonos/esmfold-worker` (context: `services/`) |
| DiffDock worker | [`workers/diffdock`](./workers/diffdock) | `phonos/diffdock-worker` (context: `services/`) |
| Bridge client | [`workers/bridge`](./workers/bridge) | `python services/workers/bridge/phonos_worker.py --api-key ... --model-id ...` |
| Model containers | [`models`](./models) | one image per model, see its README |
| Notebook kernel | [`notebook-kernel`](./notebook-kernel) | `phonos/notebook-kernel:latest` |
| Wolfram service | [`wolfram-service`](./wolfram-service) | `phonos/wolfram-svc:latest`, `POST /evaluate` on :5100 |
| HPC worker | [`hpc-worker`](./hpc-worker) | `phonos/hpc-worker:latest` |
| Deploy and supervise | [`orchestration`](./orchestration) | see its README |

## How the workers fit together

* **NIM workers** call NVIDIA's hosted APIs. They reuse the backend modules in
  `production/` (`config`, `encryption_util`, `node_utils`, ...), which each script adds to
  `sys.path` itself, so `python services/workers/nim/boltz2_worker.py` works from any directory.
  Per-worker settings (`node_config_*.json`) sit next to the script.
* **ESMFold and DiffDock** are self-contained: they only need `services/common/`, which the
  Dockerfiles copy next to `worker.py`. Their build context is `services/` for that reason.
* **Model containers** (`models/`) are plain HTTP servers; they do not use the Redis workers.

## Build the notebook and Wolfram images

```bash
docker compose -f docker-compose.notebook.yml build   # run from the repo root
```

Per-cluster secrets (`services/hpc-worker/.cluster*.env`) are gitignored and provisioned at
deploy time.
