# Phonos — Self-Hosted Molecular Discovery, 3D Structure & Bio-AI Workbench

> [!CAUTION]
> **ACTIVE BETA RELEASE (`v2.0.007`) — STILL IN DEVELOPMENT:** Phonos is still a beta release and has many known issues, rough edges, and breaking changes that are actively being worked on. Expect bugs and incomplete features.

> **Research Use Only (RUO):** Phonos and all computational outputs are strictly for **non-clinical research and educational use** — never for clinical diagnosis, patient treatment, or unvalidated wet-lab synthesis. See [DISCLAIMER.md](./DISCLAIMER.md) and [THIRD_PARTY_LICENSES.md](./THIRD_PARTY_LICENSES.md) (note: upstream NVIDIA MolMIM endpoints are restricted to non-commercial R&D).  
> **License:** Source-available for **non-commercial academic, personal, and research use** under the **Phonos Non-Commercial Source License v1.0** — see [LICENSE](./LICENSE). Copyright (c) 2026 [FyreFlySystems GbR](https://fyreflysystems.de).

**Independent installations.** This repository is for people running Phonos themselves, including with their own licensed NVIDIA NIM endpoints. Operators choose the services they use and are responsible for their agreements and privacy notices. The software license provides no hosted accounts, credentials or model rights. Self-hosting Phonos alone does not guarantee local processing. See [the deployment disclaimer](./DISCLAIMER.md#4-data-protection-and-deployment).

**Phonos** is a local-first, self-hosted computational biology, protein structure prediction, molecular docking, scientific notebook, and Bio-AI orchestration platform engineered for wet/dry laboratories and computational drug discovery teams.

---

Operators can publish their own terms, privacy policy and imprint using the [legal settings and release checklist](./docs/legal-review.md#publish-operator-documents).

## Table of Contents

- [Core Architecture & Platform Highlights](#core-architecture--platform-highlights)
- [Supported Bio-AI Models & Self-Hosted Library](#supported-bio-ai-models--self-hosted-library)
  - [Expanded Runtime Inference Parameters](#expanded-runtime-inference-parameters)
  - [Self-Hosted Prioritization & "Where models run" Privacy Badges](#self-hosted-prioritization--where-models-run-privacy-badges)
- [One-Time Setup & Quick Start](#one-time-setup--quick-start)
- [Run as a LAN Server (`install-server.sh` & Settings)](#run-as-a-lan-server-install-serversh--settings)
- [Remote Workers (Deploy Models onto Other Machines)](#remote-workers-deploy-models-onto-other-machines)
- [API Keys, Encrypted Provider Vault & Key Prefixes](#api-keys-encrypted-provider-vault--key-prefixes)
- [Bring Your Own Model (BYOM) & External Worker Bridge](#bring-your-own-model-byom--external-worker-bridge)
- [Worker & Execution Oversight (`/admin`)](#worker--execution-oversight-admin)
- [Two-Layer Role Architecture, Local Collaboration & Zero-SMTP Workflow](#two-layer-role-architecture-local-collaboration--zero-smtp-workflow)
- [Interactive 3D Viewer, Stateful Notebook, Copilot & Phonos Shell](#interactive-3d-viewer-stateful-notebook-copilot--phonos-shell)
- [CLI Reference (`phonos`) & Configuration](#cli-reference-phonos--configuration)
- [Releases, CI/CD & Pull-Based Auto-Updates](#releases-cicd--pull-based-auto-updates)
- [Documentation Index & Repository Layout](#documentation-index--repository-layout)
- [Security, Legal and Source Distribution](#security-legal-and-source-distribution)

---

## Core Architecture & Platform Highlights

- **Dual Isolated Modes Always Included** (modeled on [Gimel](https://github.com/mxsp/gimel)):
  - **Playground (`:5040`)** — Isolated SQLite sandbox pre-seeded with a folded 3D mini-protein structure (`pLDDT` confidence B-factors) and starter RDKit/3D Python notebook (`--reset` anytime).
  - **Production (`:5041`)** — Clean laboratory database (SQLite out-of-the-box or PostgreSQL 16 + Redis 7 + ZeroMQ MRS broker via Docker Compose), encrypted API key vault, audit logs, and local-network guard (`PHONOS_LOCALNET_ONLY=1`).
- **One-Click Self-Hosted Bio-AI Containers & On-Demand Routing (`Server Settings → Model Library`)** — Detect local CPU/RAM/NVIDIA GPU resources, scan the LAN for existing model servers, or build and launch 28+ containerized open-source models (34 catalog entries) locally, over SSH/TCP, on paired Remote Workers, or dynamically via **FyreFly Cloud GPU** with automatic `local → FyreFly Cloud GPU → NVIDIA` backend priority routing, on-demand boot/idle shutdown, adaptive timeouts, and curated Model Library job cards.
- **Simple vs Advanced Job Wizard & Welcome Research Profile** — Non-specialist users can start from **9 plain-language task cards** with Fast/Standard/High quality presets ([`docs/model-lists-simple-advanced.md`](./docs/model-lists-simple-advanced.md)), while specialists get full parameter forms and per-backend controls; a first-login Welcome Wizard optionally captures research context and UI preferences.
- **Data-Locality Transparency (`Where models run`)** — Every built-in and custom model displays live routing badges (`This server`, `Lab network`, `External server`, `FyreFly Cloud GPU`, or `NVIDIA cloud`) resolved dynamically against active workers, admin overrides, and provider base URLs. Self-hosted models automatically rank ahead of cloud NIM endpoints in job creation dropdowns.
- **Bring Your Own Model (BYOM) & External Worker Bridge (`/custom-models`)** — Register internal endpoints via 5 protocols (`direct_http`, `nvidia_nim`, `openai_compat`, `huggingface`, `webhook_bridge`) with live endpoint probing, encrypted upstream auth headers, AES-256-GCM + HMAC-SHA256 signed pull-worker bridges (`wk_` keys), and 1-click result persistence.
- **FyreFly Cloud GPU Pool, Console & OpenAPI v1 (`/fyrefly-cloud/console`, `/api/cloud/docs`)** — Optional Nebius spot-GPU relay with GPU-time cost ledger, customer accounts & budgets, `ffc_` API keys with rotation, automatic self-healing health checks (`/api/cloud/v1/healthz`), and OpenAPI 3.1 documentation (`/api/cloud/v1/openapi.json`).
- **Zero-SMTP Local Account Manager & Local Collaboration** — Manage accounts purely via `username` + `password` through the browser First-Run Setup Wizard (`/setup`), Admin Panel (`/admin/accounts`), or CLI (`phonos accounts`), combining **4 Global Lab Roles** (`Admin`, `Scientist`, `Operator`, `Viewer`) with per-project RBAC (`Manager`, `Contributor`, `Viewer`), live notifications sidebar, and zero-email local username project invitations.
- **Zero-Docker Stateful Python Notebook, Kernel Console & Rich Output Viewers** — Execute Python (`show_smiles`, `show_structure`, Matplotlib, RDKit, BioPython) in a zero-dependency local Python kernel with live interactive kernel console and seamless upgrade to Docker container isolation, paired with an interactive Mol\* 3D workspace (`pLDDT` coloring, Ångström distance ruler `M`, coordinate export `D`, Copilot snapshot `A`) and rich output views for AlphaGenome, Arc Evo 2, ProteinMPNN, and custom models.
- **Phonos Pandora (`/agent`), Helios, Scientific Teams & Direct Project Chat** — 100+ typed scientific tools powered by local LLMs (`Ollama`, `LM Studio`, `vLLM`) or cloud providers (`Gemini`, `Anthropic`, `OpenAI`, `OpenRouter`, `Groq`), Harness² hindsight verification & deterministic scientific verifier, **Helios** parallel HTML+SVG session visualizer, 3-tier **Hierarchical Scientific Teams** & long-horizon campaigns (shared blackboard, Pareto ledger, hypothesis tree, domain playbooks, park-and-wake), admin LLM allowlists & custom model aliases, real-time **Direct Project Chat** (`@copilot`, image attachments, `Full Window` Team Chat), and an integrated admin Linux shell drawer (`deploy/shell/`).
- **Project Knowledge Graph & One-Click Auto-Map (`POST /api/agent/graph/auto-map`)** — Automatically extract and link project members, notebooks, PDB/mmCIF structures & ligands, FASTA UniProt/Protein/Gene/Organism records, SMILES/ChEMBL/PubChem compounds, PMID/DOI/arXiv papers, job input/output chains, and chat references into an interactive project knowledge graph (with optional LLM semantic enrichment).

---

## Supported Bio-AI Models & Self-Hosted Library

**Server Settings → Model Library** inventories hardware, detects running `/v1/health/ready` containers on the host or LAN, manages gated Hugging Face weight access (`OpenFold/OpenFold3`), and builds/runs container recipes under [`deploy/models/`](./deploy/models/README.md).

| Family | Model | Port | License | GPU Requirement | One-Click Deploy (`deploy/models/`) | Notes |
|---|---|---|---|---|---|---|
| **Structure** | **ESMFold** | `8101` | MIT | Recommended (8 GB+ VRAM) | Yes (`esmfold`) | Single-sequence structure; CPU works for short sequences |
| **Structure** | **ColabFold (AlphaFold2)** | `8108` | MIT + Apache-2.0 code / CC-BY-4.0 weights | Required (16 GB+ VRAM) | Yes (`alphafold2`) | Supports local `Containers → ColabFold / MMseqs2` DB (`:8120`) or opt-in public MSA server |
| **Structure** | **OmegaFold** | `8128` | Apache-2.0 code; weights license not stated upstream (verify) | Recommended (8 GB+ VRAM) | Yes (`omegafold`) | Single-sequence folding without MSAs; CPU supported for short chains |
| **Complexes** | **Boltz-2** | `8103` | MIT (code & weights) | Recommended (16 GB+ VRAM) | Yes (`boltz2`) | Protein–ligand co-folding + affinity estimation |
| **Complexes** | **Chai-1** | `8112` | Apache-2.0 | Required (24 GB+ VRAM) | Yes (`chai1`) | Protein/nucleic-acid/ligand complexes |
| **Complexes** | **OpenFold3** | `8107` | Apache-2.0 (gated HF weights) | Required (40 GB+ VRAM) | Yes (`openfold3`) | Requires `HF_TOKEN` after accepting `OpenFold/OpenFold3` terms |
| **Complexes** | **AlphaFold 3** | `8111` | Apache-2.0 code / GDM terms (non-commercial) | Required (40 GB+ VRAM) | Yes (`alphafold3`) + Containers tab | Runtime download of authorized weights (GCS / custom URL / private HF repo after terms acceptance) or bind-mount `af3.bin.zst` & DBs in Containers |
| **Complexes** | **Protenix** | `8117` | Apache-2.0 | Required (24 GB+ VRAM) | Catalog / External (`Use existing server`) | Connect external Protenix endpoint |
| **Dynamics** | **BioEmu-2** | `8135` | MIT | Required (24 GB+ VRAM, CC 7.5+) | Yes (`bioemu2`) | All-atom biomolecular conformational ensembles & co-folding |
| **Protein Design** | **ProteinMPNN** | `8102` | MIT | Optional (fast on CPU) | Yes (`proteinmpnn`) | Weights shipped with repo (~50 MB) |
| **Protein Design** | **RFdiffusion** | `8106` | BSD-3-Clause | Required (12 GB+ VRAM) | Yes (`rfdiffusion`) | De novo backbone design via contig maps |
| **Protein Design** | **LigandMPNN** | `8114` | MIT | Optional (fast on CPU) | Yes (`ligandmpnn`) | ProteinMPNN that sees ligands, metals and nucleic acids; fix or redesign chains and residues |
| **Protein Design** | **ThermoMPNN** | `8132` | MIT | Optional (CPU friendly) | Yes (`thermompnn`) | Structure-based ΔΔG stability & site-saturation mutagenesis (~46 MB bundled weights) |
| **Protein Design** | **ProtGPT2** | `8118` | MIT / Apache-2.0 (upstream inconsistent, verify) | Optional (CPU friendly) | Yes (`protgpt2`) | Generates novel protein sequences (unconditional) |
| **Single-cell** | **CellGemma** | `8119` | Apache-2.0 | Recommended (20 GB+ VRAM; CPU possible with ~32 GB RAM) | Yes (`cellgemma`) | Predicts transcriptional responses of single cells to drugs, CRISPR knockdowns and cytokines (Google DeepMind, Gemma 4 E4B); interactive **CellGemma Studio** at `/cellgemma` |
| **Docking** | **DiffDock-L** | `8104` | MIT | Recommended (12 GB+ VRAM) | Yes (`diffdock`) | Ligand pose prediction from SMILES, SDF, or MOL2 |
| **Docking** | **GNINA** | `8122` | Apache-2.0 OR GPL-2.0 (image bundles GPL OpenBabel; CNN weights unstated, verify) | Recommended (4 GB+ VRAM) | Yes (`gnina`) | CNN-scored docking requiring 3D `.sdf`/`.mol` ligand input |
| **Docking** | **P2Rank** | `8129` | MIT | None (CPU Java) | Yes (`p2rank`) | Binding-pocket detection in seconds |
| **Docking** | **AutoDock Vina** / **Uni-Mol V2** | `8115` / `8123` | Apache-2.0 / MIT | Optional / Recommended | Catalog / External | Connect external REST servers |
| **Small Molecules** | **ChemBERTa-2** | `8131` | MIT code; no license on the Hugging Face weights page (verify) | Optional (CPU friendly) | Yes (`chemberta`) | Molecular embeddings from SMILES lists (up to 64 lines) |
| **Small Molecules** | **ADMET-AI** | `8124` | MIT | Optional (CPU friendly) | Yes (`admet-ai`) | 41 ADMET & 11 RDKit physicochemical properties + DrugBank percentiles from SMILES/SDF |
| **Small Molecules** | **REINVENT 4** | `8134` | Apache-2.0 | Optional (CPU friendly) | Yes (`reinvent4`) | De novo generation, Mol2Mol optimization, R-group & linker design |
| **Small Molecules** | **GenMol** / **MolMIM** | `8109` / `8110` | NVIDIA Open Model / Proprietary | Recommended / Required | Cloud NIM / External | Cloud NVIDIA NIM (`MolMIM` non-commercial; `GenMol` NGC weights) |
| **Genomics** | **Evo 2 (7B / 1B)** | `8105` | Apache-2.0 (code and weights) | Required (24 GB+ VRAM) | Yes (`evo2`) | DNA/RNA autoregressive sequence generation |
| **Genomics** | **AlphaGenome** | `8121` | Apache-2.0 code / DeepMind Model Terms (non-commercial, HF gated) | Required (24 GB+ VRAM) | Yes (`alphagenome`) + Hosted API | Regulatory tracks & variant effects up to 1 Mb DNA; runs via hosted Google DeepMind API (`ALPHAGENOME_API_KEY`) or self-hosted JAX container (`google/alphagenome-all-folds`) |
| **Genomics** | **DNABERT-2** | `8125` | Apache-2.0 (Hugging Face page declares none; verify) | Optional (CPU supported) | Yes (`dnabert2`) | DNA sequence embeddings |
| **Genomics** | **Nucleotide Transformer v2** | `8126` | CC-BY-NC-SA-4.0 (non-commercial; terms must be accepted before deploy) | Optional (CPU supported) | Yes (`nucleotide-transformer`) | 50M / 100M / 250M / 500M genomic embeddings |
| **Genomics** | **SegmentNT** | `8136` | CC-BY-NC-SA-4.0 (non-commercial; terms must be accepted before deploy) | Recommended (CPU supported for up to 12 kb) | Yes (`segmentnt`) | Per-base annotation of a DNA sequence: genes, exons, UTRs, splice sites, promoters, enhancers |
| **Embeddings / Search** | **ESM-2** / **AMPLIFY** / **ProtT5-XL** | `8113` / `8133` / `8130` | MIT / MIT / MIT + AFL-3.0 | Optional / Optional / Recommended | Yes (`esm2`, `amplify`, `prott5`) | Protein language-model embeddings & zero-shot mutation scoring |
| **Embeddings / Search** | **Foldseek** | `8127` | GPL-3.0 | None (CPU tool) | Yes (`foldseek`) | Fast structural similarity search against PDB (~1 GB auto-fetched) |
| **Embeddings / Search** | **ProstT5** | `8116` | MIT | Recommended (8 GB+ VRAM, ~24 GB RAM) | Yes (`prostt5`) | Sequence ↔ Foldseek 3Di structure tokens, inverse folding, embeddings (~11 GB weights) |

> **How Phonos relates to these models.** Phonos is a launcher for other people's models ("Ollama for biotech"). It does **not** distribute model weights: when an operator asks, the server downloads code and weights from the original upstream source (or the operator mounts them). The operator is responsible for complying with each model's license, citation and attribution duties; Phonos' own license covers only Phonos. Every catalog entry links its original sources (`links.code`, `links.code_license`, `links.weights`, `links.weights_license`, `links.terms`, `links.paper`) plus a `citation` and `notes` (restrictions, gating, dual-use remarks); they appear in `GET /api/admin/models`, the Model Library and the in-app Licenses page. Using the public ColabFold MSA server sends sequences to a third party under its informal fair-use rules (serial single-IP queries, no large-scale runs).
>
> **Model licenses & the terms gate.** Code and weights are licensed separately upstream; the catalog records both (`license_code`, `license_weights`, `commercial_use`, `terms_url`, `requires_acceptance`, `license_verify`, `links`, `citation`, `notes` in `phonos_app/helpers/model_licenses.py`). Models with restrictive terms or no stated weights terms (AlphaFold 3, AlphaGenome, Nucleotide Transformer, GenMol, MolMIM, OmegaFold, GNINA, ChemBERTa-2, DNABERT-2, Uni-Mol) are only deployed after an admin sends `accept_license: true` to `POST /api/admin/models/<id>/deploy` (or the Containers create call); who accepted and when is stored in `phonos_model_license_acceptances` and the audit log. Hugging Face gated models (OpenFold3, AlphaGenome) also verify the linked Hugging Face token and repo access. "Verify" marks upstream licenses that are ambiguous. The full table is on the in-app **Licenses** page and in [THIRD_PARTY_LICENSES.md](./THIRD_PARTY_LICENSES.md).

### Expanded Runtime Inference Parameters

Self-hosted containers and their automatically registered custom-model forms expose full scientific controls (defined in `phonos_app/helpers/model_catalog_more.py` `INPUTS`) rather than bare single-input stubs:

- **Boltz-2 (`boltz2`)**: `sequence`, optional `ligand_smiles`, `recycling_steps` (`1–10`, default `3`), `sampling_steps` (`10–250`, default `50`), `diffusion_samples` (`1–5`, default `1`), and `predict_affinity` (boolean ligand binding affinity toggle).
- **ProteinMPNN (`proteinmpnn`)**: `input_pdb` file picker, `num_seq_per_target` (`1–50`), `sampling_temp` (`0.01–1.0`), `pdb_path_chains` (chain filter e.g. `A B`), `seed` (`0–999999`), `ca_only` (C-alpha weights flag), and `use_soluble_model` (soluble ProteinMPNN weights flag).
- **DiffDock-L (`diffdock`)**: `protein` PDB picker, `ligand` (SMILES/SDF/MOL2 text), `num_poses` (`1–20`), `steps` (`2–100`, reverse diffusion trajectory steps), and `ligand_file_type` (`smiles`, `sdf`, `mol2`, or auto-detect).
- **GNINA (`gnina`)**: `protein` PDB, 3D `ligand` (`.sdf`/`.mol`), `num_poses` (`1–20`), optional `center` (`x, y, z` in Å), and search box `size` (`5–80` Å).
- **Evo 2 (`evo2`)**: `sequence` DNA prompt, `num_tokens` (`1–4096`), `temperature` (`0.01–2.0`), `top_k` (`1–4`), and `top_p` nucleus sampling (`0.05–1.0`).
- **Batch Embeddings (`esm2`, `prott5`, `dnabert2`, `nucleotide-transformer`)**: Single `sequence` field plus optional multi-line `sequences` textarea (`batch` mode in one container call; `chemberta` supports up to 64 SMILES per call).
- **Deploying / Using Library Models (`Use` button)**: Clicking **Use** in **Server Settings → Model Library** immediately registers/activates the `(self-hosted)` custom model AND writes `phonos_model_endpoint_overrides` so built-in endpoints route there (`reconcile_deployments` also syncs stopped/restarted container states with Docker). Remember: custom models work immediately with zero restarts; built-in `/api/*` NIM routes pick up override changes cleanly across restarts or live lookups.

### Self-Hosted Prioritization & `"Where models run"` Privacy Badges

- **Self-Hosted First in Job Listings**: In **New Job**, **Dashboard**, and **Notebook** model dropdowns, local GPU worker models and self-hosted endpoints (built-in overrides, `Server Settings → Endpoints` URLs, and self-hosted `(self-hosted)` / BYOM custom models) are automatically sorted **ahead of cloud NVIDIA NIM models** (`locality_rank`).
- **Live Data-Locality Resolution**: [`phonos_app/helpers/model_location.py`](./phonos_app/helpers/model_location.py) inspects live state in order:
  1. Registered local GPU workers for that model (ZeroMQ / MRS queue on this server).
  2. Live database overrides (`phonos_model_endpoint_overrides`) or custom `nvidia-nim` provider base URLs.
  3. Built-in environment overrides (`ESMFOLD_RE_API_URL`, `BOLTZ2_API_URL`, `DIFFDOCK_API_URL`, etc.) or custom model URLs (`resolve_custom_run_location`).
  4. Default NVIDIA Cloud (`https://health.api.nvidia.com/v1`).
- **Badges Shown Before Submit**: Every model displays a clear privacy badge (`This server` — data stays on host; `Lab network` — stays on LAN/private IP; `External server` — external URL; or `NVIDIA cloud` — `Data leaves server` warning). Endpoint URLs themselves are never leaked to non-admin users.

---

## One-Time Setup & Quick Start

### Option 1: Guided Browser GUI Installer (Easiest — Zero Dependencies)

Launch the local setup wizard (`http://127.0.0.1:8098`) using only Python 3.11+ standard library — checks prerequisites, creates `.venv`, installs RDKit & BioPython, configures your first Admin account, and launches Phonos:

```bash
git clone https://github.com/mxsp/phonos.git
cd phonos
python3 scripts/install-ui.py
```

*(On Windows, double-click `start-windows.bat` or run `python scripts\install-ui.py`.)*

### Option 2: CLI One-Time Setup Script (Linux / macOS / Windows)

**Linux / macOS:**
```bash
git clone https://github.com/mxsp/phonos.git
cd phonos
chmod +x scripts/setup.sh
./scripts/setup.sh
```

**Windows (PowerShell):**
```powershell
git clone https://github.com/mxsp/phonos.git
cd phonos
.\scripts\setup.ps1
```

Then start Phonos:
```bash
.venv/bin/phonos playground                      # Demo sandbox on http://127.0.0.1:5040
.venv/bin/phonos production                      # Clean lab instance on http://127.0.0.1:5041
.venv/bin/phonos both                            # Run Playground (:5040) + Production (:5041) side by side
```

Starting Phonos when it is already running opens the running instance in your browser instead of failing. If another program holds the default port, Phonos picks the next free one and prints the URL; a port you choose with `--port` is never changed silently.

**Self-hosted defaults:** a self-hosted lab (`LOCAL_LAB_MODE=true`, no Stripe key) has no plan caps, no per-user storage quotas and no email verification. Accounts need only a username and password, and project invitations go by username (the invite box suggests matching users). The real limit is the server's disk; admins can switch storage quotas on in **Server Settings → Updates & Instance → Usage & limits**.

### Option 3: Docker Compose (Playground + Production + PostgreSQL + Redis + MRS)

```bash
cp .env.example .env
# Edit .env to set POSTGRES_PASSWORD (SECRET_KEY & ENCRYPTION_KEY auto-persist if left blank)
docker compose up -d --build
```

Services started by [`docker-compose.yml`](./docker-compose.yml):
- `playground` (`http://127.0.0.1:5040/login`) — Pre-seeded SQLite sandbox (`docker logs phonos-playground` prints the demo password).
- `production` (`http://127.0.0.1:5041/setup`) — Clean Production workbench backed by `postgres` (PostgreSQL 16), `redis` (Redis 7), and `mrs` (`production/mrs.py` ZeroMQ job broker).

### Option 4: Linux Standalone Binary (`phonos-linux-x64.tar.gz`)

Download `phonos-linux-x64.tar.gz` and `SHA256SUMS.txt` directly from [GitHub Releases](https://github.com/mxsp/phonos/releases) (or build locally via `./packaging/build-exe.sh`):

```bash
sha256sum -c SHA256SUMS.txt
tar -xzf phonos-linux-x64.tar.gz
./phonos --mode playground     # Sandbox on http://127.0.0.1:5040
./phonos --mode production     # Production Lab on http://127.0.0.1:5041
```

### Option 5: Windows Installer or Portable Folder (`Phonos-Setup-x64.exe` / `phonos-windows-x64.zip`)

Every release on [GitHub Releases](https://github.com/mxsp/phonos/releases) also ships a Windows x64 build that needs no Python install:

- **`Phonos-Setup-x64.exe`** — Installer with Start Menu/Desktop shortcuts, an optional first Production Admin account, an optional private-LAN firewall rule (ports 5040–5041) and an uninstaller. It installs for the current user by default (`%LOCALAPPDATA%\Programs\Phonos`), so in-app updates work without administrator rights.
- **`phonos-windows-x64.zip`** — Portable folder: extract it anywhere and run `Phonos.exe --mode production` (or the `Start-Phonos-*.bat` files).

```powershell
# Check the download against the published checksums
(Get-FileHash .\phonos-windows-x64.zip -Algorithm SHA256).Hash.ToLower()
Select-String phonos-windows-x64.zip .\SHA256SUMS.txt
```

Data lives in `%LOCALAPPDATA%\Phonos\data`, outside the program folder, so updates and reinstalls keep it. Build both locally with `.\packaging\build-exe.ps1` (Inno Setup 6 is needed for the installer).

---

## Run as a LAN Server (`install-server.sh` & Settings)

One machine runs Phonos; everyone else opens it in a browser over the intranet.

### Install on a Linux server (`systemd`)

```bash
git clone https://github.com/mxsp/phonos.git
cd phonos
sudo ./deploy/install-server.sh            # add --https for a self-signed certificate
journalctl -u phonos -n 60 --no-pager      # addresses + one-time setup token
```

`deploy/install-server.sh` installs system prerequisites, Redis/Valkey, Docker (+ NVIDIA Container Toolkit automatically if an NVIDIA GPU/driver is detected and `--skip-nvidia` is omitted), checks out the newest release tag under `/opt/phonos`, and creates the `phonos` systemd service.

### First Admin Setup & Desktop Utility

Open `http://<server-ip>:5041/setup`. On the server console itself no token is needed; from another computer on the LAN, enter the one-time setup token printed on the server console. On desktop hosts you can also reset the admin password or configure API keys locally:

```bash
phonos admin-gui   # Requires Tk (sudo apt install python3-tk)
```

### Server Settings (`/admin/settings`)

| Tab | What it manages |
|---|---|
| **Overview & Health** | Database status, CPU/RAM/disk usage, Redis/worker status, API-key health, LAN URLs |
| **Users** | Add, edit, reset passwords, unlock lockouts, disable accounts, sign out sessions, audit log |
| **Access** | Which models each group of accounts may run (`Everyone`, a lab role, or your own groups) and which are listed first. A rule covers the built-in and the self-hosted version of a model; own groups win over roles, roles over `Everyone`; administrators are never blocked |
| **API Keys** | Encrypted storage & live connection tests for NVIDIA NIM, Hugging Face, Wolfram Engine, and IBM Quantum |
| **Model Library** | Hardware fit detection, container deploy/start/stop/logs/remove (`Use` / `Stop using`), remote SSH/TCP Docker targets, LAN port scanning |
| **Containers** | Large reference database (`ColabFold / MMseqs2` `:8120`) and mounted-weight runtime (`AlphaFold 3` `:8111`) |
| **Endpoints** | Effective runtime URL resolution for every built-in model (Env -> DB Override -> Custom Base URL -> Cloud NIM) + reachability probes |
| **Network & Access** | **Local only** vs **Expose to LAN**, local-network IP guard, self-registration toggle, self-signed HTTPS toggle |
| **Updates & Instance** | Lab name, GitHub Releases check/apply (`mxsp/phonos`), rollback-safe automatic daily updates with an optional pre-release/beta channel, in-place server restart |

Defaults for a new production server: reachable on the LAN (`0.0.0.0`), public non-private IP connections blocked (`PHONOS_LOCALNET_ONLY=1`), self-registration off. CLI flags (`--local`, `--lan`, `--host`) override the UI switch at launch. Phonos sets only essential session/CSRF cookies — zero analytics, zero tracking scripts.

### WSL2 LAN Access

WSL2 runs inside an isolated virtual network. Either enable mirrored networking (`[wsl2]` + `networkingMode=mirrored` in `%UserProfile%\.wslconfig`) or forward the port from an administrator PowerShell and open Windows Firewall:

```powershell
netsh interface portproxy add v4tov4 listenport=5041 listenaddress=0.0.0.0 connectport=5041 connectaddress=<WSL-IP>
```

---

## Remote Workers (Deploy Models onto Other Machines)

A **Remote Worker** turns any other machine with Docker (a GPU workstation, a lab server, a second PC) into a deploy target for the **Model Library**. Phonos keeps running where it is; model containers start on the worker.

**Set up a worker.** The Model Library (**Machines in your network**) shows a one-line command with your server's URL filled in. Run it on the worker machine (needs Docker and Python 3.9+):

```bash
# Linux / macOS
curl -fsSL http://<phonos-host>:5041/api/remote-workers/v1/setup.sh -o phonos-worker.sh && sh phonos-worker.sh setup
```

```powershell
# Windows (PowerShell)
iwr http://<phonos-host>:5041/api/remote-workers/v1/setup.ps1 -OutFile phonos-worker.ps1; powershell -ExecutionPolicy Bypass -File .\phonos-worker.ps1 setup
```

`setup` installs the worker into `~/.phonos-worker` (a private venv), finds Phonos on the LAN and asks to pair. The worker terminal and the Model Library both show a **6-digit code** derived from both CA certificates; an admin approves the request only if the codes match. A request that nobody approves within 10 minutes is renewed with a new code until it is approved or rejected.

**Manage it** with the same script (`phonos-worker.ps1` takes the same commands on Windows):

| Command | What it does |
|---|---|
| `start` · `stop` · `restart` · `status` · `logs [-f]` | Run in the background; `status` shows pairing, process, port and certificate (no secrets) |
| `autostart on\|off` | Start with the machine (systemd / launchd / cron `@reboot`; scheduled task on Windows) |
| `update` | Fetch the latest worker from your Phonos server and restart |
| `tunnel on\|off\|status` | Link over the internet through a Cloudflare Tunnel (see below) |
| `reset` · `uninstall [--purge-models]` | Forget the pairing · remove the worker (`--purge-models` also deletes model containers, weights and images) |

Options: `--server URL`, `--port N` (default `2377`), `--name NAME`, `--foreground`, `--yes`, `--no-lan` (on Windows: `-Server`, `-Port`, `-Name`, …). Everything lives in `~/.phonos-worker` (override with `PHONOS_WORKER_HOME`).

**Security model.**
- After pairing, Phonos drives the worker's Docker over **mutual TLS**. The worker filters the Docker API: only image builds/pulls and `phonos-model-*` containers and volumes labelled `phonos.model` are allowed. Privileged mode, host mounts/network/PID, extra capabilities, devices (except GPUs), `exec` and `prune` are refused.
- Model containers publish on the worker's `127.0.0.1` only. Model traffic always runs through the link: Phonos keeps a local forwarder per deployment (mutual TLS + `CONNECT`), which the worker allows only to running `phonos.model` containers.
- Removing a machine in the Model Library revokes its certificate.

**Over the internet (optional, off by default).** A worker can also link through a **Cloudflare Tunnel**: a quick tunnel needs no account, a named tunnel runs on your own domain (`--tunnel named --tunnel-hostname HOST --tunnel-token TOKEN`). The mutual-TLS session runs end to end inside a WebSocket, so Cloudflare only carries ciphertext. Both sides have to opt in: on the worker, `tunnel on --tunnel quick` (or `named …`) asks you to type `ALLOW` once (recorded; background starts never open a tunnel without it, and `tunnel off` withdraws it), and an admin has to enable **Allow remote workers over the internet** in Phonos (audit-logged). Switching it off refuses tunnel pairing and closes tunnel links at once. The "Where models run" badges mark tunnel workers as *data leaves this network*.

**Where to see them.** Model Library (pairing requests, worker badges and status, workers in the deploy target picker), **Containers → Remote workers** (start / stop / restart / logs / remove) and **Worker & Execution Oversight → Remote Machines**. Details: [deploy/remote-worker/README.md](./deploy/remote-worker/README.md).

---

## API Keys, Encrypted Provider Vault & Key Prefixes

Phonos strictly separates **outbound external provider keys** (encrypted in your local database vault) from **inbound platform/worker keys** (SHA-256 hashed tokens issued by Phonos). For a full cryptographic and operational breakdown, see [docs/self-hosting-and-api-keys.md](./docs/self-hosting-and-api-keys.md).

### Outbound Provider Vault (`Server Settings → API Keys` & Per-User BYOK)

Secrets are sealed using [`phonos_app/helpers/data_crypto.py`](./phonos_app/helpers/data_crypto.py) / [`production/vault_crypto.py`](./production/vault_crypto.py) and never returned in plaintext to the browser. Resolution precedence: **Per-User BYOK Override → Environment Variable → Instance Admin Vault Key**.

| Provider | Env Variable | Example Prefix | Scope & Security Notes |
|---|---|---|---|
| **NVIDIA NIM / BioNeMo** | `NVIDIA_API_KEY` | `nvapi-...` | Powers cloud Boltz-2, OpenFold3, DiffDock, RFdiffusion, ProteinMPNN, Evo 2, GenMol & MolMIM. Sent **exclusively** to `*.nvidia.com` hosts — never leaked to self-hosted or LAN servers. |
| **Google DeepMind AlphaGenome API** | `ALPHAGENOME_API_KEY` | — | Powers hosted AlphaGenome regulatory genomics predictions on `gdmscience.googleapis.com` (non-commercial research only). Sent **exclusively** to `*.googleapis.com` — never leaked to self-hosted containers. |
| **Hugging Face** | `HF_TOKEN` | `hf_...` | Read token used by Model Library to verify & pull gated weights (such as `google/alphagenome-all-folds`, `OpenFold/OpenFold3`, or private AlphaFold 3 weight repos). |
| **Wolfram Engine / Cloud** | `WOLFRAM_LICENSE` | — | Persistent stateful Wolfram notebook evaluations (`http://localhost:5100`). |
| **IBM Cloud / Quantum** | `IBM_QUANTUM_API_KEY` | — | IBM Quantum Runtime execution + optional Instance CRN (`crn:v1:...`). |
| **Discovery Copilot LLMs** | `GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY` | — | Configured in `.env` or Copilot Settings; local **Ollama**, **LM Studio**, and **vLLM** endpoints require no API key. |

### Inbound Platform & External Worker Key Prefixes

Phonos issues typed API tokens (`secrets.token_urlsafe(32)`, stored only as SHA-256 hashes):

| Prefix | Type | Purpose |
|---|---|---|
| `pk_` | **Public API Key** | Programmatic REST access to Phonos API endpoints. |
| `mk_` | **Model-Specific Key** | Scoped to a single custom BYOM model (`/api/user-models/<id>/api-keys`). |
| `pj_` | **Project-Wide Key** | Scoped to all custom models assigned to a project (`/api/projects/<id>/api-keys`). |
| `wk_` | **External Worker Bridge Key** | Authenticates remote GPU workers polling Phonos (`webhook_bridge` or standard built-in external bridge `/api/worker/...`), supporting rate limits, **AES-256-GCM** encrypted payloads, and **HMAC-SHA256** signed headers (`X-Timestamp`, `X-Signature`). |
| `ffc_` | **FyreFly Cloud GPU Key** | Authenticates client Phonos servers or API callers against `/api/cloud/v1/*` (`Authorization: Bearer ffc_<id>_<secret>`), with per-key scopes, model/IP allowlists, USD budgets, and zero-downtime rotation. |

---

## Bring Your Own Model (BYOM) & External Worker Bridge

Register any internal or third-party bio-AI service in **`/custom-models`** across **5 execution protocols** (`phonos_app/helpers/custom_endpoint_runner.py`):

1. **`direct_http`** — Direct synchronous REST JSON call to your microservice (auto-detects and stores `.pdb`, `.cif`, `.sdf`, `.mol2`, `.fasta`, `.csv`, `.json` outputs).
2. **`nvidia_nim`** — Self-hosted NVIDIA BioNeMo NIM container or custom cloud endpoint, including HTTP `202` async NVCF polling.
3. **`openai_compat`** — vLLM, Ollama, LM Studio, or OpenRouter `/v1/chat/completions` scientific model endpoints.
4. **`huggingface`** — Hugging Face Inference Endpoints / TGI.
5. **`webhook_bridge`** — Asynchronous queue (`external_job_queue`) polled securely over HTTPS by external GPU workers using `wk_` keys — ideal for firewalled HPC clusters with no inbound ports.

Test BYOM end-to-end in 10 seconds with the included zero-dependency reference server:

```bash
python3 examples/custom_model_server.py --port 8095
```

Register `http://127.0.0.1:8095/predict` (`direct_http`) in **`/custom-models`** and click **Test Live Endpoint** — or instruct **Discovery Copilot** (`/agent`) to execute it directly.

---

## Worker & Execution Oversight (`/admin`)

The Admin Dashboard (`/admin` -> **Worker & Execution Oversight**, powered by `GET /api/admin/stats`) gives operators an accurate real-time view across every compute backend Phonos uses instead of assuming Redis-only MRS workers:

- **Execution Summary KPIs**: Counts **Ready Models**, **Self-Hosted Models**, **Cloud NIM Models**, **Models Needing Key**, **Running Deployments**, and **Active External Worker Keys (`wk_`)** alongside Redis / In-Memory queue mode.
- **Configured Model Execution Matrix**: Groups active models separately from `retired` legacy entries and `alias` IDs, clearly showing whether each model runs via `Local Container`, `LAN Server`, `Remote Endpoint`, `Local GPU Worker`, `NVIDIA Cloud`, or `Needs API Key`.
- **Health Issue Alerts & One-Click Remediation**: Detects stuck `processing`/`queued` jobs exceeding heartbeat/timeout thresholds, disconnected MRS worker heartbeats, offline deployed containers, and external bridge queue backlogs without active `wk_` keys — with inline **Fail Stuck Job** (`POST /api/admin/jobs/<job_id>/fail-stuck`) and **Prune Stale Workers** (`POST /api/admin/workers/prune-stale`) actions.

---

## Two-Layer Role Architecture, Local Collaboration & Zero-SMTP Workflow

Phonos eliminates mandatory SMTP mail-server setup while maintaining defense-in-depth access control (`Lab Roles × Project Roles`):

| Global Lab Role | Create Top-Level Projects | Compute / Notebook Execution | Project Visibility |
| :--- | :---: | :---: | :--- |
| **Admin** (`admin`) | Yes | Full + Provider Vault + Shell + Updater | Clean personal sidebar by default + **All Lab Projects** (`?scope=all_lab`) override |
| **Scientist** (`scientist` / `staff`) | Yes | Full (built-in + BYOM + notebooks) | Own projects + Default Lab Team + assigned projects |
| **Operator** (`operator` / `worker`) | Assigned projects only | Runs jobs inside Contributor/Manager projects | Default Lab Team + assigned projects |
| **Viewer** (`viewer` / `guest`) | No | **Read-only ceiling** (0 compute/kernels) | Inspects 3D structures, notebooks, and results in shared projects |

- **Zero-Email Local Invitations**: Project managers can invite teammates strictly by **local `username`** (in addition to optional email), receive immediate in-app notifications, and accept or decline invitations from `/dashboard` or `/projects` without configuring SMTP.

---

## Interactive 3D Viewer, Stateful Notebook, Copilot & Phonos Shell

- **[Project research records](./docs/analytics.md#research-records-and-worksheet-snapshots)** — Track samples and experiments, link project resources, review revisions, and reopen saved worksheet snapshots. Pandora can trace related records within a project.
- **[Analytics and worksheets](./docs/analytics.md)** — Open **Tools → Analytics** to explore measurements, segment images or FASTA sequences, and plot molecular tables. Copy a selection to a worksheet or paste a range from Excel to calculate statistics and export results.
- **Mol\* 3D Molecular Workspace & Domain Output Viewers (`static/js/phonos_viewer.js`)**: Renders `.pdb`, `.mmcif`/`.cif`, `.sdf`, and `.mol2` predictions with AlphaFold/ESMFold `pLDDT` confidence coloring, binding-pocket focus, Ångström distance measurements (`M`), structure comparison, coordinate export (`D`), and 1-click snapshot sharing to Pandora (`A`), alongside rich interactive viewers for AlphaGenome regulatory tracks, Arc Evo 2 sequences, ProteinMPNN backbone/sequence runs, and custom model outputs.
- **Stateful Notebook IDE & Kernel Console (`docs/notebook_ide.md`)**: Runs Python scripts and `phonos_lib` (`get_project`, `ModelManager`, `FileManager`) with serialized per-session execution, live interactive kernel console sharing session state, 500-event output buffering across tab reloads, inline 3D molecule rendering, optional Docker sandbox kernels, and Wolfram Language cell evaluation.
- **Phonos Pandora / Discovery Copilot (`docs/agent-lab.md`)**: Right-hand assistant sidebar (`Ctrl+Shift+A`) and full `/agent` lab workspace with 100+ typed tools, RDKit ADMET/QED checks, saturation mutagenesis scanning, admin LLM allowlists & custom model aliases, reversible write audit log, and compare-and-set execution history.
- **Pandora artifacts, Helios, knowledge graph & workflows**: Versioned artifacts with diff inspection (`/api/agent/artifacts/<uid>/diff`); **Helios** (`agent/helios.py`) parallel sandbox-safe HTML5+SVG session visualizer; per-project knowledge graph (built-in + optional Neo4j read-only mirror) with one-click **Auto-Map**; Workflows tab; and a Connections view of LLM, Docker, model containers, graph, and provider-key status.
- **Pandora harness, scientific teams & campaigns (`docs/pandora-harness.md`)**: Deterministic programmatic claim verifier + hindsight reviewer reading each final answer backwards against tool results; persistent global and project-scoped lessons ledger with `scripts/propose_harness.py` / `/api/agent/harness/propose`; 3-tier **Hierarchical Scientific Teams** (`PI → Team Lead → Leaf Subagent`) with shared blackboard, Pareto candidate ledger, branching hypothesis tree, park-and-wake jobs, and on-demand domain playbooks. Ports the portable parts of [Harness²](https://github.com/google-research/harness2).
- **Phonos Shell (`deploy/shell/`)**: Admin-only Alpine Linux terminal drawer built automatically by Docker (`phonos/shell:1`) with bash completion, `curl`, `jq`, and the pre-authenticated `phonos` API CLI (`phonos routes`, `phonos call`, `phonos get/post/put/patch/delete`, `phonos download`).

---

## CLI Reference (`phonos`) & Configuration

Unified entry point (`phonos_app/cli.py`):

```bash
# Servers & setup
phonos setup [--mode playground|production|both] [--reset] [--admin-user ...] [--lab-name ...]
phonos playground [--local|--lan|--host IP] [--port 5040] [--reset] [--https] [--no-browser]
phonos production [--local|--lan|--host IP] [--port 5041] [--https] [--admin-user ...]
phonos serve      [--local|--lan|--host IP] [--port 5041] [--https]
phonos both       [--local|--lan|--host IP] [--playground-port 5040] [--production-port 5041]
phonos install-ui [--port 8098] [--no-browser]
phonos admin-gui  [--mode production|playground]
phonos deps       [--ensure] [--json]        # Inspect Python, packages, Redis, Docker & NVIDIA GPU availability

# Local account administration
phonos accounts list
phonos accounts add alice --role scientist --lab-team-role contributor
phonos accounts passwd alice
phonos accounts role alice admin
phonos accounts team alice manager
phonos accounts enable|disable|unlock alice
phonos accounts delete alice -y

# Pull-based GitHub Release updater
phonos update --check [--json]
phonos update --list
phonos update --apply [--tag vX.Y.Z] [--allow-downgrade]
```

Key environment variables (`.env.example`):
- `SECRET_KEY`, `ENCRYPTION_KEY`: Session signing and AES/Fernet vault keys (auto-generated in `.data/` if blank in standalone mode).
- `PHONOS_MODE`, `PHONOS_BIND_HOST`, `PHONOS_LOCALNET_ONLY` (`1` blocks non-private IPs by default), `PHONOS_TRUST_PROXY`, `PHONOS_HTTPS`, `LOCAL_LAB_MODE`, `ENABLE_2FA` (email verification + login codes; off by default), `ALLOW_PUBLIC_SIGNUP`.
- `PHONOS_PLAN_LIMITS_ENABLED`, `PHONOS_STORAGE_LIMITS_ENABLED`: force plan caps or per-user storage quotas on (`1`) or off (`0`); by default they are off on a self-hosted lab and on for hosted instances. Phonos has no credits: jobs, pipelines and batches are never charged.
- `DATABASE_URL` (PostgreSQL 16 in Docker Compose; SQLite default standalone), `REDIS_HOST`, `REDIS_PORT`.
- `NOTEBOOK_BACKEND` (`auto` prefers Docker container isolation when available and falls back to the local Python kernel).
- `PHONOS_UPDATE_REPO` (default `mxsp/phonos`).

---

## Releases, CI/CD & Pull-Based Auto-Updates

- **CI (`.github/workflows/ci.yml`)**: Runs on every push and pull request — test suites (`pytest`), secret scan, container build, and a real build-and-predict verification of the ProteinMPNN container.
- **Release (`.github/workflows/release.yml`)**: Bump `APP_VERSION` in `phonos_app/version.py` and `version` in `pyproject.toml`, then push to `main` or push a matching `vX.Y.Z` tag. Publishes `phonos-linux-x64.tar.gz`, `phonos-windows-x64.zip`, `Phonos-Setup-x64.exe` and `SHA256SUMS.txt` (covering all three) and pushes container images to `ghcr.io`. The Windows assets come from `.github/workflows/windows-build.yml`, which also runs on pull requests touching packaging or the updater and starts the packaged `Phonos.exe` once as a smoke test.
- **Pull-Based Server Updates**: No inbound access or SSH deploy keys required. **Server Settings → Updates & Instance** checks GitHub Releases (`off`, `notify`, or scheduled daily install) and can optionally include pre-releases/beta builds for testing. Git installs switch cleanly to the release tag (refusing dirty checkouts and rolling back failed installs); binary installs enforce SHA-256 verification. On Windows the new release is staged inside the install folder and a small PowerShell helper swaps it in once Phonos has exited (Windows cannot replace a running program's files), then starts Phonos again; the previous version stays in `.phonos-update\previous`. `phonos update --apply` on Windows stages the release and installs it as soon as every Phonos window is closed. Docker Compose hosts update with `git pull && docker compose up -d --build`.

---

## Documentation Index & Repository Layout

### Deep Technical Documentation (`docs/` & `deploy/`)

- **[Self-Hosting, Model Containers & API Keys Reference](./docs/self-hosting-and-api-keys.md)** — End-to-end architecture, key prefixes, vault precedence, BYOM protocols, container environment flags, and privacy routing.
- **[Deployment & Upgrade Guide](./deploy/DEPLOY.md)** — Systemd LAN installer, firewall ports, TLS/reverse proxy setup, backups, and Docker Compose.
- **[Self-Hosted Model Containers](./deploy/models/README.md)** — Per-model ports, API paths, expanded inference parameters, database mounts, and CPU/GPU verification status.
- **[Reference Database Containers](./deploy/databases/README.md)** — `colabfold` / MMseqs2 local database container setup (`:8120`).
- **[Remote Workers](./deploy/remote-worker/README.md)** — Pair other Docker machines as Model Library deploy targets (LAN or Cloudflare Tunnel), mutual-TLS Docker filter, setup/start scripts.
- **[Distributed GPU Workers Guide](./deploy/workers/README.md)** — Docker Compose & Kubernetes deployment for Redis/ZeroMQ GPU worker nodes.
- **[Phonos Pandora (Discovery Copilot) Architecture](./docs/agent-lab.md)** — Tool registry, streaming contract, page context sanitization, Helios, scientific teams, campaigns, and model access controls.
- **[Pandora Harness, Hindsight & Teams Reference](./docs/pandora-harness.md)** — Backpropagation reviewer, deterministic verifier, lessons ledger, `propose_harness.py`, 3-tier scientific teams, and Helios.
- **[Simple vs Advanced Model Lists](./docs/model-lists-simple-advanced.md)** — Task-driven Simple mode cards, Advanced mode parameter catalog, and backend routing behavior.
- **[Notebook IDE Guide](./docs/notebook_ide.md)** — Kernel lifecycle, interactive kernel console, serialized execution queue, 500-message replay buffer, and Wolfram sessions.
- **[Model I/O Chaining](./docs/model_io.md)** · **[Quantum Integration](./docs/quantum.md)** · **[Permission & Security Model](./docs/PERMISSION_AND_SECURITY_FIXES.md)** · **[Trusted Tester Program](./docs/trusted_tester_program.md)** · **[Architecture Roadmap](./docs/architecture/README.md)** · **Live FyreFly Cloud API Docs** (`/api/cloud/docs` & `/api/cloud/v1/openapi.json` when running).

### Repository Layout

```text
phonos_app/           Flask + Socket.IO web app, RBAC, Notebook kernel, Model Library, FyreFly Cloud & Pandora
  agent/              Phonos Pandora (Harness², hindsight judge, verifier, Helios, scientific teams, campaigns & tools)
  helpers/            Lab accounts, crypto/provider vault, BYOM runner, model catalog/deploy, backend router, FyreFly Cloud ledger/health, updater
  routes/             REST & Socket.IO blueprints (/api/admin, /api/models, /api/user-models, /api/cloud/v1, /api/welcome, /api/shell, ...)
  cli.py              Unified `phonos` CLI (playground, production, both, accounts, setup, update, deps, admin-gui)
  launcher.py         Dual-mode Playground (:5040) & Production (:5041) supervisor
production/           PostgreSQL/SQLite migrations, ZeroMQ MRS broker (`mrs.py`), workers & vault crypto
phonos_lib/           Python helper library for notebooks (`get_project`, `ModelManager`, `FileManager`)
phonos_mcp/           Bundled local MCP servers (RDKit chemistry, scientific statistics & platform tools)
static/ & templates/  Mol* 3D viewer, Notebook IDE, Pandora UI, Simple/Advanced wizard, FyreFly Cloud Console & Admin views
deploy/               LAN installer (`install-server.sh`), 28+ model containers (`models/`), `databases/`, `workers/`, `shell/`
  remote-worker/      Remote Worker setup/control scripts (`phonos-worker.sh`, `phonos-worker.ps1`)
phonos_local_worker.py  Remote Worker process (pairing, filtered Docker API over mutual TLS, tunnel bridge)
examples/             Reference `custom_model_server.py` BYOM HTTP starter
docs/                 Deep technical guides, Pandora harness notes, API key & security references
scripts/              Zero-dependency `install-ui.py` wizard, `setup.sh`, `setup.ps1`, `ci-tests.sh` & `propose_harness.py`
packaging/            PyInstaller spec, Linux binary builder & Windows Inno Setup (`Phonos-Setup-x64.exe`)
tests/                Unit & integration test suites (`pytest`)
```

---

## Security, Legal and Source Distribution

- [License (Phonos Non-Commercial Source License v1.0)](./LICENSE)
- [Research-Use-Only & Biosecurity Disclaimer](./DISCLAIMER.md)
- [Third-Party & Upstream Model Licenses](./THIRD_PARTY_LICENSES.md)
- [Security Policy](./SECURITY.md) · [Contributing Guide](./CONTRIBUTING.md)

> **Tip before pushing to a new public GitHub repository:** If migrating from an older internal Git repository whose commit history contained legacy keys or merged trees, initialize a clean single-commit public history before pushing to `https://github.com/mxsp/phonos`:
> ```bash
> git checkout --orphan oss-release
> git add -A
> git commit -m "Initial public release of Phonos v1.0.0"
> ```
