# Phonos Deep Reference: Self-Hosting, Model Containers & API Keys

This technical reference explains how Phonos routes computational biology workloads, manages self-hosted model containers across local and LAN hosts, seals external credentials, issues platform/worker tokens (`pk_`, `mk_`, `pj_`, `wk_`), and tracks data locality across **Playground** and **Production** modes.

---

## 1. Execution Topologies & Dual-Mode Storage

Phonos ships with two completely isolated environments managed by [`phonos_app/launcher.py`](../phonos_app/launcher.py):

| Aspect | Playground (`:5040`) | Production (`:5041`) |
|---|---|---|
| **Purpose** | Pre-seeded local exploration sandbox (`--reset` restores defaults) | Persistent multi-user lab workbench |
| **Database** | SQLite under `.data/playground/` | SQLite standalone, or PostgreSQL 16 via `DATABASE_URL` |
| **Queue / Broker** | In-memory queue fallback (or Redis if detected) | Redis (`REDIS_HOST`:`REDIS_PORT`) + ZeroMQ MRS (`production/mrs.py`) |
| **Access Policy** | Loopback or explicit `--lan` | Private subnets only by default (`PHONOS_LOCALNET_ONLY=1`) |
| **Custom Models (`user_models`)** | Executed in-process against configured HTTP/NIM/BYOM targets | Same — no MRS worker required for Model Library or BYOM jobs |

### Four Execution Planes in Phonos

1. **Self-Hosted Model Containers (`deploy/models/*`)**: HTTP services built and started by [`phonos_app/helpers/model_deploy.py`](../phonos_app/helpers/model_deploy.py) (ports `8101–8140`). Expose `/v1/health/ready` and NVIDIA BioNeMo-compatible API paths directly inside the server or over LAN.
2. **Custom BYOM Endpoints (`/custom-models`)**: Executed via [`phonos_app/helpers/custom_endpoint_runner.py`](../phonos_app/helpers/custom_endpoint_runner.py) over `direct_http`, `nvidia_nim`, `openai_compat`, `huggingface`, or `webhook_bridge`.
3. **External GPU Bridge (`external_job_queue`)**: Asynchronous pull-based queues for firewalled HPC or cloud GPU nodes authenticating outbound HTTPS requests with `wk_` keys ([`api_external_bridge.py`](../phonos_app/routes/api_external_bridge.py), [`api_bridge.py`](../phonos_app/routes/api_bridge.py)).
4. **Redis + ZeroMQ MRS Workers (`deploy/workers/`)**: Classic distributed queue workers with Redis health heartbeats monitored in **Admin → Worker & Execution Oversight (`/admin`)**.

---

## 2. Outbound Provider Credentials Vault

Implemented in [`phonos_app/helpers/model_providers.py`](../phonos_app/helpers/model_providers.py), secrets are encrypted at rest with [`phonos_app/helpers/data_crypto.py`](../phonos_app/helpers/data_crypto.py) / [`production/vault_crypto.py`](../production/vault_crypto.py) and **never returned in plaintext** by web APIs.

### Credential Resolution Order

1. **Per-User BYOK Override** (user's personal encrypted key row in `phonos_model_providers` / user provider settings)
2. **Process Environment Variable** (`NVIDIA_API_KEY`, `HF_TOKEN`, `WOLFRAM_LICENSE`, `IBM_QUANTUM_API_KEY`, etc.)
3. **Instance Admin Vault Key** (configured in **Server Settings → API Keys**)

### Registered Provider Presets (`BIO_PROVIDER_PRESETS`)

| Provider ID | Env Variable | Default Base URL | Auth Type | Notes |
|---|---|---|---|---|
| `nvidia-nim` | `NVIDIA_API_KEY` | `https://health.api.nvidia.com/v1` | Bearer (`nvapi-...`) | Strictly restricted to `*.nvidia.com` hosts so `NVIDIA_API_KEY` is never sent to a self-hosted or LAN endpoint |
| `huggingface` | `HF_TOKEN` | `https://huggingface.co` | Bearer (`hf_...` read) | Required for gated weight repos (`HF_GATED`: `OpenFold/OpenFold3`), verified via `/api/admin/hf/status` |
| `wolfram` | `WOLFRAM_LICENSE` | `http://localhost:5100` | Service key | Powers stateful Wolfram Language notebook cells (`/evaluate-session`) |
| `ibm-cloud` | `IBM_QUANTUM_API_KEY` | `https://quantum.cloud.ibm.com` | IBM IAM + CRN | Powers IBM Quantum Runtime + optional `instance_crn` |

Copilot LLM providers (configured via `.env` or Copilot UI settings) additionally support **keyless local engines** (`Ollama`, `LM Studio`, `vLLM`) alongside `GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `OPENROUTER_API_KEY`.


Keys for public **scientific databases** (NCBI/PubMed, OpenAlex, Semantic Scholar, CORE, openFDA, BioGRID, OMIM, and a contact address for Crossref/Unpaywall) are a separate, optional set under **Copilot settings → Scientific databases**; see [`agent-lab.md`](agent-lab.md).

---

## 3. Inbound Platform & Worker API Key Prefixes

Phonos generates high-entropy (`secrets.token_urlsafe(32)`) platform keys in [`phonos_app/helpers/api_keys.py`](../phonos_app/helpers/api_keys.py) and [`phonos_app/helpers/user_model_crypto.py`](../phonos_app/helpers/user_model_crypto.py). Only **SHA-256 hashes** (`hashlib.sha256`) and an 8-character identification prefix (`key_prefix`) are persisted — full secrets are shown once at creation time.

| Prefix | Scope | Creation Endpoint | Capabilities & Cryptography |
|---|---|---|---|
| **`pk_`** | Public API access | Platform / user API settings | Programmatic REST access |
| **`mk_`** | Model-specific BYOM | `POST /api/user-models/<model_id>/api-keys` | Scoped strictly to one `user_model_id`; configurable `rate_limit_per_minute` (`1–1000`) |
| **`pj_`** | Project-wide access | `POST /api/projects/<project_id>/api-keys` | Scoped to models accessible within `project_id` |
| **`wk_`** | External Worker Bridge | `/api/worker-api-keys` / admin | Pulls pending jobs, sends heartbeats, posts results; supports **AES-256-GCM** encrypted payloads (`PBKDF2-HMAC-SHA256`, 100,000 iterations) and mandatory **HMAC-SHA256** signatures (`X-Timestamp`, `X-Signature`) when `encryption_enabled` is enabled |
| **`ffc_`** | FyreFly Cloud GPU API | `POST /api/admin/fyrefly-cloud/keys` | Authenticates client Phonos instances or programmatic callers (`Authorization: Bearer ffc_<id>_<secret>`) against `/api/cloud/v1/*`, with per-key scopes (`run`, `read`), IP allowlists, model allowlists, total/monthly USD budgets, and zero-downtime key rotation (`/keys/<id>/rotate`) |

---

## 4. Self-Hosted Model Library & Container Lifecycle

Managed through `/api/admin/models*` ([`phonos_app/routes/api_model_library.py`](../phonos_app/routes/api_model_library.py)) and [`phonos_app/helpers/model_deploy.py`](../phonos_app/helpers/model_deploy.py):

### Remote Docker Targets & LAN Auto-Discovery

- **Targets**: Defaults to `local` (`This server`), and accepts remote Docker daemons registered via `POST /api/admin/model-targets` as either:
  - `ssh://user@host` (uses the Phonos service user's SSH keys; streams build context over Docker CLI, zero repo clone required on remote GPU machine)
  - `tcp://host:2375`
- **LAN Port Scan (`POST /api/admin/models/scan`)**: Probes configured LAN hosts (`set_scan_hosts`) across model ports (`8101–8140`) for `/v1/health/ready` servers — automatically detecting both Phonos containers and upstream NVIDIA NIM containers.
- **State Reconciliation (`reconcile_deployments`)**: Inspects Docker containers (`docker inspect`) on refresh to clear stale `"failed"` markers once containers recover to `"running"`, or mark deleted containers `"missing"`.

### How `Use` Wires Both Built-In Routes & Custom Models

When you click **Use** (`POST /api/admin/models/<model_id>/use`) on a deployed or external server:

1. **Custom Model Creation / Update (`_register_custom_model`)**: Creates or reactivates `<Model Name> (self-hosted)` in `user_models` with `endpoint_mode="direct_http"`, `is_public=True`, output format (`pdb`, `cif`, `sdf`, `fasta`, `json`), and the full parameter schema (`INPUTS`) from [`phonos_app/helpers/model_catalog_more.py`](../phonos_app/helpers/model_catalog_more.py). Immediately runnable from **Custom Models** and **New Job**.
2. **Built-In Endpoint Override (`_set_override`)**: Deletes and inserts rows in `phonos_model_endpoint_overrides` with `provider_id="self-hosted"` for every `builtin_id` alias (for example `["boltz2-enhanced", "type-9"]`, `["esmfold-re", "type-0"]`), resetting the in-memory `nim_endpoints` cache.
3. **Health Check Contract**: Built-in `/v1/health/ready` returns HTTP `200` (`{"status": "ready", "device": ...}`) once loaded and HTTP `503` while weights load or if startup errors occurred.

---

## 5. Endpoint Resolution, Prioritization & Data Privacy (`Where models run`)

[`phonos_app/helpers/model_location.py`](../phonos_app/helpers/model_location.py) determines where data actually travels before any job starts and annotates every model dict (`annotate_models`).

### Built-In Endpoint Precedence (`resolve_endpoint`)

1. Process environment override (`ESMFOLD_RE_API_URL`, `ALPHAFOLD2_RE_API_URL`, `DIFFDOCK_API_URL`, `PROTEINMPNN_API_URL`, `EVO2_API_URL`, `BOLTZ2_API_URL`, `RFDIFFUSION_API_URL`, `OPENFOLD3_API_URL`, `MOLMIM_API_URL`, `GENMOL_API_URL`, `MSA_SEARCH_API_URL`).
2. `phonos_model_endpoint_overrides` table (grouping aliases via `ENDPOINT_ALIASES`, e.g., `type-9` <-> `boltz2-enhanced`).
3. Custom `nvidia-nim` provider `base_url` in `phonos_model_providers` (when changed from `https://health.api.nvidia.com/v1`).
4. Default cloud fallback: `https://health.api.nvidia.com/v1<path>`.

### Locality Classification & Job Listing Priority

`_host_kind(url)` classifies target URLs without exposing raw server URLs to non-admin users:

| Classified Kind | UI Badge (`KIND_LABELS`) | Host Matching Rule | Data Leaves Lab? |
|---|---|---|---|
| `local` | `This server` (`local-container`) | `127.0.0.1`, `::1`, `localhost`, `.localhost`, `host.docker.internal`, or single-label Compose hostname | No |
| `lan` | `Lab network` (`lan`) | RFC1918 private IPs (`10.x`, `172.16–31.x`, `192.168.x`), link-local, or `.local` / `.lan` / `.internal` / `.home.arpa` | No |
| `remote` | `External server` (`self-hosted`) | Public host / IP outside NVIDIA cloud | Yes (external endpoint) |
| `nvidia` | `NVIDIA cloud` (`cloud`) | `*.nvidia.com` | Yes (`Data leaves server`) |

`locality_rank` ensures **self-hosted models and local/LAN endpoints appear first** in model selection lists (`New Job`, `Dashboard`, and custom models), ahead of `NVIDIA cloud` entries.

---

## 6. Bring Your Own Model (BYOM) Protocols

Registered models in `/custom-models` execute through [`phonos_app/helpers/custom_endpoint_runner.py`](../phonos_app/helpers/custom_endpoint_runner.py):

| `endpoint_mode` | Behaviour & Authentication |
|---|---|
| `direct_http` | `POST` JSON payload with `auth_type` (`none`, `bearer`, `x-api-key`, `custom_header`) and sealed `upstream_api_key_enc`. Reserved headers (`host`, `cookie`, `content-length`, `transfer-encoding`, `connection`) are stripped. |
| `nvidia_nim` | `POST` to local or cloud NVIDIA NIM endpoint; supports HTTP `202` async NVCF status polling. |
| `openai_compat` | Formats scientific prompts cleanly for `/v1/chat/completions` backends (vLLM, Ollama, LM Studio, OpenRouter). |
| `huggingface` | Calls Hugging Face Inference Endpoints / TGI. |
| `webhook_bridge` | Inserts job row into `external_job_queue` (`status='pending'`) for asynchronous pull/callback completion by a remote `wk_` worker. |

Probe endpoints before publishing a model to your lab:
- `POST /api/user-models/probe-endpoint` (unsaved draft test)
- `POST /api/user-models/<int:model_id>/test-endpoint` (live saved model test)

---

## 7. Worker & Execution Oversight (`GET /api/admin/stats`)

In [`phonos_app/routes/api_admin.py`](../phonos_app/routes/api_admin.py), Worker Oversight synthesizes:

- **`execution_summary`**: Active models, ready count, cloud vs self-hosted vs needs-key split, retired legacy models, inactive aliases, running container deployments, and active `wk_` keys.
- **`model_pools`**: Unified per-model operational status across local containers, LAN servers, remote URLs, MRS Redis queues, and NVIDIA cloud fallback.
- **`stuck_jobs` & `health_issues`**: Actionable flags for stalled jobs (`POST /api/admin/jobs/<job_id>/fail-stuck`), offline model containers, stale MRS worker heartbeats (`POST /api/admin/workers/prune-stale`), and `external_job_queue` backlogs lacking an active `wk_` key.

---

## 8. Phonos Shell (`deploy/shell/`)

Opened via the admin terminal drawer (`Socket.IO /shell` + Docker container image `phonos/shell:1` built automatically from `deploy/shell/Dockerfile`):

- Runs an isolated `alpine:3.20` bash environment with `python3`, `curl`, `jq`, and bash completion.
- Authenticates requests using injected `PHONOS_URL` and short-lived `PHONOS_SHELL_TOKEN` (no static passwords inside container).
- Provides `/usr/local/bin/phonos` inside the shell:
  - `phonos whoami`, `phonos routes [filter]`, `phonos describe <route_name>`
  - `phonos call <route_name> [k=v k:=json ...]`
  - `phonos get|post|put|patch|delete <path> ...` and `phonos download <path> -o <file>`

---

## 9. FyreFly Cloud GPU Pool, Console, OpenAPI v1 & Cost Ledger

Relay servers running with Nebius Cloud credentials (`pip install -e ".[cloud]"`) can operate an on-demand GPU/CPU model pool shared across Phonos labs or external API clients (`phonos_app/routes/api_fyrefly_cloud.py`, `phonos_app/helpers/cloud_pool.py`, `phonos_app/helpers/ffc_ledger.py`):

- **Operator Console & Live Docs**:
  - **`/fyrefly-cloud/console`** — Real-time operator dashboard for active GPU VMs (stop / wake / delete), market pricing, TTFR metrics, customer accounts, `ffc_` API keys & rotation, CSV cost export, invoice reconciliation, and alert acknowledgement.
  - **`/api/cloud/docs`** & **`/api/cloud/v1/openapi.json`** (`phonos_app/helpers/ffc_openapi.py`) — Interactive API reference and OpenAPI 3.1 specification for `/api/cloud/v1/*` (`hello`, `healthz`, `account`, `models`, `models/{model}/warm|hold|price`, `run/{model}/{path}`, `result/{id}`, `usage`, `requests`).
- **GPU-Time Billing & Cost Accounting (`ffc_ledger.py`)**:
  - Requests are billed strictly by actual GPU seconds (`X-FFC-Cost-USD`, `X-FFC-GPU-Seconds`, `X-FFC-Region`, `X-FFC-Compute`), never per job; boot and idle overhead is split proportionally across keys when a VM session closes (`kind: overhead`).
  - Supports `Idempotency-Key` (24 h dedupe), `X-FFC-Client-Tag` (grouped usage attribution), `X-FFC-No-Start: 1`, fair queueing (`X-FFC-Ticket`), per-key/monthly/account USD budgets (`402` on exhaustion), and CSV ledger export (`/api/admin/fyrefly-cloud/costs.csv`).
- **Automatic Self-Healing (`phonos_app/helpers/cloud_health.py`)**:
  - Periodic background tick + `GET /api/cloud/v1/healthz` probe every active model's `/v1/health/ready`, reopen lost forwarders after relay restarts, prune stale VM records, and surface broken worker links before users hit connection errors.

---

## 10. Backend Priority Routing, On-Demand Containers & Dynamic Timeouts

- **Backend Router (`phonos_app/helpers/backend_router.py`)**:
  - Routes eligible models in configurable priority order — defaulting to **`local → FyreFly Cloud GPU → NVIDIA NIM`** (AlphaGenome always remains on Google's API).
  - With `auto_dynamic: true` (default), every model offered by a connected FyreFly Cloud relay appears ready in Phonos and boots a GPU automatically on first job submission (default 3-minute idle window), while admins can pin individual models or set explicit `keep_minutes` holds via `/api/admin/fyrefly-cloud/connection/backends`.
- **On-Demand Model Containers (`phonos_app/helpers/ondemand.py`)**:
  - Allows non-running catalog models to stay listed and start containers automatically on job submission on `local`, a paired Remote Worker, or `fyrefly-cloud`, with configurable idle auto-stop (`/api/admin/model-ondemand`).
- **Curated Model Library Job Cards (`phonos_app/helpers/library_cards.py`)**:
  - Automatically syncs 13 curated catalog models (`omegafold`, `gnina`, `p2rank`, `chai1`, `ligandmpnn`, `admet-ai`, `thermompnn`, `amplify`, `dnabert2`, `reinvent4`, `chemberta`, `esm2`, `foldseek`) into **New Job → Advanced** whenever a connected FyreFly Cloud relay offers them.
- **Adaptive Call Timeouts (`phonos_app/helpers/dynamic_timeout.py`)**:
  - Tracks per-model runtime EMA and peak duration in `lab_settings` (`model_time_stats`) and automatically expands limits up to `COLD_START_S` (45 min) after cold-start timeouts/refusals, preventing premature timeouts during GPU provisioning and weight downloads.
