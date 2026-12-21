# Phonos Self-Hosted Model Containers

Docker recipes for open-source and bring-your-own-weights bio-AI models (`deploy/models/`). Phonos builds, deploys, monitors, and connects them from **Server Settings → Model Library**, either on this server (`local`) or on any reachable Docker machine (`ssh://user@host` or `tcp://host:2375`).

Each deployable model lives in its own folder (`Dockerfile` + `server.py`) sharing `common/phonos_server.py`. Inside every container, the HTTP server listens on port `8000` and exposes the **exact same path and payload/response shape** as NVIDIA's BioNeMo NIM API, including `/v1/health/ready` readiness probing (`200` when loaded, `503` while weights load).

---

## Manual Build & Run Example

```bash
cd deploy/models
docker build -f esmfold/Dockerfile --build-arg DEVICE=cpu -t phonos/model-esmfold .
docker run -d \
  --memory 6g --memory-swap 6g --oom-score-adj 500 --restart no \
  -p 8101:8000 \
  -v phonos-model-esmfold-cache:/cache \
  --label phonos.model=esmfold \
  phonos/model-esmfold
curl http://localhost:8101/v1/health/ready
```

- Pass `--build-arg DEVICE=cuda` and `docker run --gpus all` for GPU acceleration (requires NVIDIA Container Toolkit).
- Weights are stored in persistent `/cache` Docker volumes (`phonos-model-<id>-cache`), downloaded once on first startup.
- **Always give a manual container a memory limit** (`--memory` with the same `--memory-swap`). Without one a large
  model can use all of the machine's RAM and freeze it. See *Memory safety* below.
- **Security:** Model containers have **no authentication**. Phonos binds local deployments to `127.0.0.1` unless **Expose to LAN** is enabled. Only expose containers on trusted private laboratory networks.

---

## Quick Start: `phonos-model` (Chai-1, AlphaFold2 / ColabFold and every other recipe here)

One script for a laptop, a GPU server and a rented cloud GPU. It needs only Docker (plus the NVIDIA Container Toolkit for
a GPU). It picks CPU or GPU by asking Docker, picks the right PyTorch wheel (**cu128 for Blackwell**, compute capability
10+, e.g. RTX 50xx / RTX PRO 6000 / B200; cu124 otherwise), builds or pulls the image, starts it with the same safety
flags Phonos uses (memory limit, `--restart no`, weights in a named volume), waits until the model is loaded and tells you
the URL. Phonos does not have to be installed.

```bash
cd deploy/models
./phonos-model up chai1                          # Chai-1: complexes of protein / DNA / RNA / ligands (GPU, >= 24 GB VRAM)
./phonos-model up alphafold2 --msa colabfold     # AlphaFold2 via ColabFold with the public MSA server (see below)
./phonos-model test alphafold2 --msa colabfold   # real ubiquitin prediction + quality check (pLDDT >= 80 or it fails)
./phonos-model test chai1                        # real ubiquitin prediction, pTM >= 0.5
./phonos-model status | logs <model> | down <model>
```

API after `up` (the NVIDIA-BioNeMo-compatible shape Phonos uses): `POST http://127.0.0.1:8112/biology/chaidiscovery/chai1/predict`
and `POST http://127.0.0.1:8108/biology/deepmind/alphafold2`; health at `/v1/health/ready` (503 while weights load). In
Phonos add the URL as a custom endpoint, or let Model Library deploy the same recipe for you.
`docker compose` works too (`docker-compose.yml`: `chai1`, `alphafold2`, and with `--profile gpu` `chai1-gpu`,
`alphafold2-gpu`; `TORCH_CUDA=cu128 DEVICE=cuda`).

### Cloud GPU (a rented VM, Nebius or anything with Docker + NVIDIA driver)

```bash
# 1. on the VM, once: Docker + NVIDIA Container Toolkit (Nebius "ubuntu24.04 + nvidia" images already have both)
# 2. from your machine; the build runs on the VM, nothing but the recipe folder is sent
./phonos-model up chai1 --host ssh://ubuntu@<vm-ip> --memory 0
ssh -N -L 8112:127.0.0.1:8112 ubuntu@<vm-ip>      # the script prints this; then ./phonos-model test chai1 --port 8112
./phonos-model down chai1 --host ssh://ubuntu@<vm-ip>   # and DELETE THE VM: a stopped VM still bills for its disk
```

A cloud GPU costs money while it builds. Build once, push, and pull everywhere else (a pull takes 1-3 minutes, a build
10-20):

```bash
docker login ghcr.io
./phonos-model up chai1 && ./phonos-model push chai1 --registry ghcr.io/<org>        # -> ghcr.io/<org>/phonos-model-chai1:cu128
./phonos-model up chai1 --registry ghcr.io/<org> --host ssh://ubuntu@<vm-ip>         # pulls, builds only if missing
```

The same `<registry>/phonos-model-<id>:<tag>` convention is what the Phonos Model Library and the FyreFly Cloud pool use
(`PHONOS_MODEL_REGISTRY` / `NEBIUS_IMAGE_REGISTRY`, tag `cu128`), so one push also speeds up every pool GPU. The
`Model images` workflow (`.github/workflows/models-images.yml`) builds and pushes them on request.

### AlphaFold2 and the MSA question (why a result can be "wrong but green")

AlphaFold2 accuracy comes from the multiple sequence alignment. The container supports three sources:

| Source | How | Notes |
|---|---|---|
| Public ColabFold server | `--msa colabfold` (container default) or `"msa_mode": "colabfold"` per request | Fast, no database to host. **The sequence leaves your machine**; get consent for private sequences. |
| Your own ColabFold database | `--msa-url http://<db-container>:8000` (see `deploy/databases/colabfold`) | Stays on your network; single chains only; several hundred GB. |
| None | `--msa none` or `"msa_mode": "none"` | Single sequence: mean pLDDT around 40 for a typical protein. Works, but is not AlphaFold2 quality. |

The answer always carries `"msa_mode"` (`colabfold_server` / `local_database` / `single_sequence`), so a single-sequence
run is never mistaken for a full one. A container started without any MSA setting uses a single sequence, which is what
made an AlphaFold2 job on the FyreFly Cloud GPU return pLDDT 37 on 2026-12-18; the cloud pool and the Phonos form now pass
the choice per request.

### Keeping the recipes buildable

Both recipes pin what used to float (`COLABFOLD_REF` commit and `JAX_VERSION` for AlphaFold2; `chai_lab` and
`CHAI_TORCH_VERSION` for Chai-1) and run an import check as the last build step, so a broken dependency fails the build
and not the first request of a paid GPU. To update: change the pin, `./phonos-model build <model> --no-cache`, run
`./phonos-model test <model>`, and only then deploy.

---

## Memory Safety (`phonos_app/helpers/resource_guard.py`)

Large models (CellGemma loads about 16 GB of weights) used to start without any memory limit and with
`--restart unless-stopped`: on a desktop PC that could use all RAM, freeze the machine, and do it again after every
reboot. Phonos now protects the host in four layers:

1. **Plan before download.** Phonos keeps a reserve for the system (25 % of RAM, at least 2 GB, at most 8 GB;
   `PHONOS_RESERVED_MEMORY_GB` overrides it) and refuses a model whose RAM need does not fit in the rest, or in what
   running model containers leave of it, with a message that says why. The deploy dialog can set an explicit limit
   (still capped by the host).
2. **Safe run flags.** Every model container gets `--memory` = `--memory-swap` (a hard limit and no swap
   thrashing), `--oom-score-adj 500` (the kernel stops the model first), a PID limit, one CPU core left free and
   `--restart no`. Docker never starts it by itself; Phonos starts it when Phonos starts only if it is in
   **autostart** (see *Explicit start* below). If a model runs out of memory, only its container stops.
3. **Startup hardening.** When Phonos starts, containers created by older versions are fixed in place: no automatic
   restart, a memory limit within the budget, no extra swap.
4. **Watchdog** (every 15 s). When the machine gets low on memory, the model or Copilot sandbox container using the
   most memory is stopped. Model containers that keep crashing are stopped and taken off automatic restart. Recent
   actions are listed at `GET /api/admin/containers/guard` and in the containers list.

`PHONOS_MEMORY_GUARD=0` turns layers 3 and 4 off. Model servers also check their own limit (`require_memory` and
`require_disk` in `common/phonos_server.py`): CellGemma reports "needs about 18 GB, this container may use only
…" instead of being killed. On CPU it now loads in **bfloat16** (about 18 GB instead of 34 GB in float32;
`CELLGEMMA_CPU_DTYPE=float32` restores the old behaviour).

## Hardware Safety (CPU instruction sets, GPU compute capability)

A native library that runs an instruction the CPU does not have kills the whole container (exit 132, SIGILL) in the
middle of a request. CellGemma did exactly that on a Xeon E5-2660 v2 (AVX only): Intel MKL picked its AVX-512 `sCos`
kernel. Every model container now protects itself in `common/phonos_server.py`, before any weights are loaded:

1. **Cap to the CPU.** CPUs below AVX2 get `MKL_ENABLE_INSTRUCTIONS=SSE4_2`; AVX2 and AVX-512 machines keep full speed.
   An explicit `MKL_ENABLE_INSTRUCTIONS` set by the operator is never overridden.
2. **Self-test in a child process.** Rotary cos/sin, softmax, norms, activations, bf16/fp32 matmul, attention,
   sampling and FFT run at several sizes. If the child dies, the server retries with stricter settings (MKL, oneDNN and
   ATen capped to the baseline) and runs in compatibility mode (slower, but stable). If nothing works, `/v1/health/ready`
   returns a readable error ("deploy on a machine with AVX2 or on an NVIDIA GPU") instead of a crash on the first request.
3. **GPU containers check their GPU.** A container started with `--gpus all` must see an NVIDIA GPU, and if the model
   declares `min_compute_capability` in the catalog (Evo 2, OpenFold3 and AlphaFold 3: 8.0, Ampere or later) the best GPU
   must reach it (`PHONOS_MIN_COMPUTE_CAPABILITY`). A local deploy is refused before the image is built; remote targets
   are checked inside the container.
4. **Tracebacks for native crashes.** `faulthandler` is on, so a crash leaves a Python traceback in `docker logs`.

`GET /v1/health/ready` reports what the container found under `hardware` (`device`, `cpu.isa`, `cpu.canary`, `gpu[]`),
the deploy log prints it, and a container that stopped with a known code (132 illegal CPU instruction, 137 out of
memory, 139 segmentation fault, ...) shows the reason as `exit_reason` in the Containers view. Containers built before
this change need a redeploy (rebuild) to pick it up.

**A PC that already crashes at boot** (a model container from an older Phonos version starting automatically):

```bash
docker update --restart no phonos-model-cellgemma
docker stop phonos-model-cellgemma
```

Then start Phonos once (it hardens the rest), and redeploy the model so it gets the new limits. On Windows with
Docker Desktop, the WSL 2 VM's size can also be capped in `%UserProfile%\.wslconfig` (`[wsl2]` `memory=12GB`).

---

## Explicit Start (`phonos_app/helpers/autostart.py`)

Nothing of Phonos runs unless someone started it or put it in autostart:

- Every container Phonos creates (databases, model servers, Phonos Shell, the Copilot sandbox and browser) has
  Docker restart policy `no`. After a reboot nothing of Phonos runs until Phonos itself is started.
- **Autostart** is a per-container switch: *Start with Phonos* when creating a container or deploying a model, and
  an *Autostart: on/off* button on the Containers and Model Library pages. When Phonos starts, it starts exactly
  those containers (memory guard permitting). Phonos' own Redis is part of Phonos and starts with it.
- Nothing is deployed, built or downloaded automatically. The launcher's dependency auto-fix starts only autostart
  containers and never re-deploys a missing model. The Copilot sandbox and browser images are built only when an
  admin presses **Prepare** in Copilot → Settings.
- The Copilot sandbox and browser containers are stopped when Phonos exits (and leftovers when it starts).
- On the first start after updating, older containers are migrated: Docker's restart policy is turned off;
  databases that had one stay in autostart, model servers do not.

---

## Container Catalog, Ports & API Paths

| Folder / ID | Model | Default Port | NIM-Compatible API Path | License | GPU Tier (VRAM / RAM) | Notes |
|---|---|---|---|---|---|---|
| `esmfold` | **ESMFold** | `8101` | `/biology/meta/esmfold` | MIT | Recommended (8 GB / 16 GB) | Single-sequence structure; CPU works for short sequences |
| `proteinmpnn` | **ProteinMPNN** | `8102` | `/biology/ipd/proteinmpnn/predict` | MIT | Optional (0 GB / 4 GB) | Weights bundled (~50 MB); fast on CPU |
| `boltz2` | **Boltz-2** | `8103` | `/biology/mit/boltz2/predict` | MIT | Recommended (16 GB / 32 GB) | Complex co-folding + optional ligand binding affinity |
| `diffdock` | **DiffDock-L** | `8104` | `/biology/mit/diffdock` | MIT | Recommended (12 GB / 16 GB) | Built on `rbgcsail/diffdock`; accepts SMILES / SDF / MOL2. Rebuilds PyTorch with cu128 for Blackwell; CPU build works for opt-in FyreFly Cloud CPU routing (`cpu_models: ["diffdock"]`). |
| `evo2` | **Arc Evo 2** | `8105` | `/biology/arc/evo2-40b/generate` | Apache-2.0 | Required (24 GB / 32 GB) | DNA/RNA sequence generation (`1B` / `7B` / `40B`); GPU required (`evo2_40b` needs FP8 / multi-GPU) |
| `rfdiffusion` | **RFdiffusion** | `8106` | `/biology/ipd/rfdiffusion/generate` | BSD-3-Clause | Required (12 GB / 16 GB) | De novo backbone design via contig maps |
| `openfold3` | **OpenFold3** | `8107` | `/biology/openfold/openfold3/predict` | Apache-2.0 (gated weights) | Required (40 GB / 64 GB) | Needs `HF_TOKEN` after accepting `OpenFold/OpenFold3` terms on Hugging Face |
| `alphafold2` | **ColabFold (AlphaFold2)** | `8108` | `/biology/deepmind/alphafold2` | MIT + Apache-2.0 / CC-BY-4.0 | Required (16 GB / 32 GB) | Uses local ColabFold DB (`:8120`), opt-in public server, or single-sequence fallback. Several chains (`sequences`, up to 6) run AlphaFold-Multimer; JAX CUDA 12 supports Blackwell GPUs. |
| `alphafold3` | **AlphaFold 3** | `8111` | `/biology/deepmind/alphafold3/predict` | Apache-2.0 code / DeepMind weights terms (non-commercial; terms must be accepted) | Required (40 GB / 64 GB) | Deployable from **Model Library** (runtime download of authorized GCS / custom URL / private HF weights after terms acceptance) OR bind-mount weights & DBs under **Containers** |
| `chai1` | **Chai-1** | `8112` | `/biology/chaidiscovery/chai1/predict` | Apache-2.0 | Required (24 GB / 32 GB) | Biomolecular complex prediction (proteins, nucleic acids, ligands); PyTorch is built for the selected CUDA wheel (cu128 for Blackwell). |
| `bioemu2` | **BioEmu-2** | `8135` | `/biology/microsoft/bioemu2/sample` | MIT | Required (24 GB / 32 GB, CC 7.5+) | All-atom biomolecular conformational ensembles & co-folding (proteins, complexes, DNA/RNA, ligands); single-sequence local by default, optional local ColabFold DB or public MSA server |
| `esm2` | **ESM-2** | `8113` | `/biology/meta/esm2/embeddings` | MIT | Optional (0 GB / 8 GB) | Variants `8M` to `3B` (default `esm2_t33_650M_UR50D`) |
| `amplify` | **AMPLIFY** | `8133` | `/biology/chandar/amplify/predict` | MIT | Optional (0 GB / 4 GB) | Modern pLM (`120M` / `350M`): embeddings, zero-shot mutation scoring & pseudo-log-likelihood; native PyTorch SDPA on CPU/CUDA |
| `gnina` | **GNINA** | `8122` | `/biology/gnina/dock` | Apache-2.0 OR GPL-2.0 (GPL OpenBabel in image; weights unstated, verify) | Recommended (4 GB / 8 GB) | CNN-scored docking; requires 3D `.sdf`/`.mol` ligand input |
| `dnabert2` | **DNABERT-2** | `8125` | `/biology/magics/dnabert2/embeddings` | Apache-2.0 | Optional (0 GB / 8 GB) | Triton disabled so it runs cleanly on CPU as well |
| `nucleotide-transformer` | **Nucleotide Transformer v2** | `8126` | `/biology/instadeep/nucleotide-transformer/embeddings` | CC-BY-NC-SA-4.0 (terms must be accepted) | Optional (0 GB / 8 GB) | Non-commercial; `50M`, `100M`, `250M`, or `500M` variants |
| `segmentnt` | **SegmentNT** | `8136` | `/biology/instadeep/segmentnt/segment` | CC-BY-NC-SA-4.0 (terms must be accepted) | Recommended (8 GB / 12 GB) | Per-base DNA annotation (14 genomic elements) with called segments |
| `foldseek` | **Foldseek** | `8127` | `/biology/steineggerlab/foldseek/search` | GPL-3.0 | None (0 GB / 8 GB CPU) | Downloads ~1 GB PDB search database on first start |
| `omegafold` | **OmegaFold** | `8128` | `/biology/helixon/omegafold/predict` | Apache-2.0 code; weights unstated (verify) | Recommended (8 GB / 16 GB) | Single-sequence structure prediction without MSAs |
| `p2rank` | **P2Rank** | `8129` | `/biology/rdk/p2rank/predict` | MIT | None (0 GB / 4 GB CPU) | Java random-forest binding-pocket predictor |
| `prott5` | **ProtT5-XL** | `8130` | `/biology/rostlab/prott5/embeddings` | MIT code / AFL-3.0 weights | Recommended (8 GB / 16 GB) | Half-precision protein language-model encoder embeddings |
| `chemberta` | **ChemBERTa-2** | `8131` | `/biology/deepchem/chemberta/embeddings` | MIT | Optional (0 GB / 4 GB) | Molecule SMILES embeddings |
| `admet-ai` | **ADMET-AI** | `8124` | `/biology/swansonk14/admet-ai/predict` | MIT | Optional (0 GB / 4 GB) | Predicts 41 ADMET & 11 RDKit physicochemical properties + DrugBank percentiles from SMILES or SDF/MOL files |
| `reinvent4` | **REINVENT 4** | `8134` | `/biology/astrazeneca/reinvent4/generate` | Apache-2.0 | Optional (0 GB / 4 GB) | De novo molecule generation, Mol2Mol analog optimization, LibInvent R-group decoration & LinkInvent linker design (Zenodo Apache-2.0 priors) |
| `ligandmpnn` | **LigandMPNN** | `8114` | `/biology/ipd/ligandmpnn/predict` | MIT | Optional (0 GB / 4 GB) | Ligand-, metal- and nucleic-acid-aware sequence design; three checkpoints (~25 MB) fetched on first start |
| `thermompnn` | **ThermoMPNN** | `8132` | `/biology/kuhlman/thermompnn/predict` | MIT | Optional (0 GB / 4 GB) | Structure-based protein stability (ΔΔG) & site-saturation mutagenesis from PDB or mmCIF structures; bundled weights (~46 MB) |
| `prostt5` | **ProstT5** | `8116` | `/biology/rostlab/prostt5/translate` | MIT | Recommended (8 GB / 24 GB) | Sequence to 3Di tokens, inverse folding, embeddings; ~11 GB checkpoint |
| `protgpt2` | **ProtGPT2** | `8118` | `/biology/nferruz/protgpt2/generate` | MIT / Apache-2.0 (upstream inconsistent, verify) | Optional (0 GB / 12 GB) | Generates novel protein sequences; ~3.1 GB weights |
| `cellgemma` | **CellGemma** | `8119` | `/biology/google/cellgemma/predict` | Apache-2.0 | Recommended (20 GB VRAM; CPU needs ~32 GB RAM) | Predicts single-cell transcriptional responses to drugs, CRISPR knockdowns and cytokines (Gemma 4 E4B + per-dataset decoders, ~16 GB download). Interactive page: **CellGemma Studio** (`/cellgemma`, app switcher); without the Model Library it uses `PHONOS_CELLGEMMA_URL` |
| `alphagenome` | **AlphaGenome** | `8121` | `/biology/deepmind/alphagenome/predict` | Apache-2.0 code / AlphaGenome Model Terms (non-commercial, HF gated) | Required (24 GB / 32 GB) | Official Google DeepMind JAX stack (`alphagenome_research` + gated `google/alphagenome-all-folds`); also usable via hosted API (`ALPHAGENOME_API_KEY`) |

---

## Licenses

Every image carries OCI labels (`org.opencontainers.image.licenses`, `.source`, plus `io.phonos.license.*` for the model's code license, weights license, commercial-use flag and terms URL). `org.opencontainers.image.licenses` lists the upstream code license **and** `LicenseRef-Phonos-NC-1.0` (the Phonos server wrapper). Weights are downloaded or mounted at runtime and keep their own terms: see [THIRD_PARTY_LICENSES.md](../../THIRD_PARTY_LICENSES.md). The `gnina` image is built on an image that bundles GPL OpenBabel and the `foldseek` image contains a GPL-3.0 binary; both run as separate processes behind HTTP and Phonos links no GPL code. Restricted models (`alphafold3`, `nucleotide-transformer`) are refused until an admin accepts their terms.

## Deploy-Time Container Options (`OPTIONS`)

**Server Settings → Model Library** validates these options per model and injects them as container environment variables (`phonos_app/helpers/model_catalog_more.py`):

| Model | Option | Env Variable | Default | Notes |
|---|---|---|---|---|
| `esmfold` | Trunk chunk size | `PHONOS_ESMFOLD_CHUNK` | `64` | Choices: `16`, `32`, `64`, `128` (lower = less VRAM, slower) |
| `esmfold` | Max sequence length | `PHONOS_ESMFOLD_MAXLEN` | `1024` | Range: `100–2048` residues |
| `boltz2` | Public ColabFold MSA server | `PHONOS_BOLTZ_MSA_SERVER` | `0` (`False`) | **Sends protein sequences to `api.colabfold.com` when `1`** |
| `bioemu2` | Local ColabFold DB URL | `PHONOS_MSA_URL` | `""` | Optional local MMseqs2 DB (`http://host.docker.internal:8120`); keeps sequences local |
| `bioemu2` | Public ColabFold MSA server | `PHONOS_BIOEMU2_MSA_SERVER` | `0` (`False`) | Ignored when `PHONOS_MSA_URL` or custom `a3m_file` is set; **sends sequences to `api.colabfold.com` when `1`** |
| `bioemu2` | Inference precision | `PHONOS_BIOEMU2_PRECISION` | `bf16-mixed` | Choices: `bf16-mixed`, `32-true` |
| `evo2` | Model size | `PHONOS_EVO2_MODEL` | `evo2_7b` | Choices: `evo2_1b_base` (~2.5 GB), `evo2_7b` (~15 GB), `evo2_40b` (~80 GB, FP8 / multi-GPU) |
| `esm2` | Model size | `PHONOS_ESM2_MODEL` | `esm2_t33_650M_UR50D` | `esm2_t6_8M`, `t12_35M`, `t30_150M`, `t33_650M`, `t36_3B` |
| `amplify` | Model size | `PHONOS_AMPLIFY_MODEL` | `chandar-lab/AMPLIFY_120M` | `chandar-lab/AMPLIFY_120M` (~480 MB) or `chandar-lab/AMPLIFY_350M` (~1.4 GB) |
| `alphafold2` | Local ColabFold DB URL | `PHONOS_MSA_URL` | `""` | e.g. `http://host.docker.internal:8120` or `http://<host>:8120` |
| `alphafold2` | Public ColabFold MSA server | `PHONOS_COLABFOLD_MSA_SERVER` | `0` (`False`) | Ignored when `PHONOS_MSA_URL` is set; **sends sequences out** |
| `alphafold2` | Models / Recycles | `PHONOS_AF2_MODELS` / `PHONOS_AF2_RECYCLES` | `1` / `3` | `1–5` models, `0–12` recycles |
| `nucleotide-transformer` | Model size | `PHONOS_NT_MODEL` | `nucleotide-transformer-v2-100m-multi-species` | `50m`, `100m`, `250m`, or `500m` |
| `segmentnt` | Checkpoint | `PHONOS_SEGNT_MODEL` | `segment_nt` | `segment_nt`, `segment_nt_multi_species`, or `segment_nt_30kb` |

---

## Expanded Inference Parameters (`INPUTS`)

When Phonos activates a self-hosted container via **Use**, the custom model form exposes rich scientific runtime parameters (`phonos_app/helpers/model_catalog_more.py`):

- **`boltz2`**: `sequence`, optional `ligand_smiles`, `recycling_steps` (`1–10`, default `3`), `sampling_steps` (`10–250`, default `50`), `diffusion_samples` (`1–5`, default `1`), `predict_affinity` (boolean).
- **`proteinmpnn`**: `input_pdb`, `num_seq_per_target` (`1–50`, default `4`), `sampling_temp` (`0.01–1.0`, default `0.1`), `pdb_path_chains`, `seed` (`0–999999`, default `37`), `ca_only` (bool), `use_soluble_model` (bool).
- **`diffdock`**: `protein` (PDB), `ligand`, `num_poses` (`1–20`, default `5`), `steps` (`2–100`, default `20`), `ligand_file_type` (`""` auto / `smiles` / `sdf` / `mol2`).
- **`gnina`**: `protein` (PDB), `ligand` (3D `.sdf`/`.mol`), `num_poses` (`1–20`, default `5`), optional `center` (`x, y, z` in Å), `size` (`5–80` Å, default `25`).
- **`evo2`**: `sequence`, `num_tokens` (`1–4096`, default `100`), `temperature` (`0.01–2.0`, default `0.7`), `top_k` (`1–4`, default `3`), `top_p` (`0.05–1.0`, default `0.95`).
- **`esm2`, `prott5`, `dnabert2`, `nucleotide-transformer`**: `sequence` plus optional multi-line `sequences` textarea for batch embedding in a single call.
- **`rfdiffusion`**: `contigs` (`100-100` or `A1-30/0 70-70`), `num_designs` (`1–4`), optional `input_pdb`.
- **`foldseek`**: `structure` (PDB), `max_hits` (`1–100`, default `25`).
- **`alphagenome`**: `prediction_mode` (`sequence` | `interval` | `variant`), `sequence` (auto-padded to `16384`/`131072`/`524288`/`1048576` bp), `organism` (`HOMO_SAPIENS` | `MUS_MUSCULUS`), `sequence_length`, `requested_outputs` (`RNA_SEQ`, `CAGE`, `PROCAP`, `DNASE`, `ATAC`, `CHIP_HISTONE`, `CHIP_TF`, `SPLICE_SITES`, `SPLICE_SITE_USAGE`, `SPLICE_JUNCTIONS`, `CONTACT_MAPS`), optional `ontology_terms`, and genomic coordinates (`chromosome`, `interval_start`, `interval_end`, `variant_position`, `reference_bases`, `alternate_bases`).
- **`alphafold3`**: `sequence`, optional `ligand_smiles`, optional `ligand_ccd` (e.g. `ATP`, `HEM`), `model_seeds`, `run_data_pipeline` (boolean; requires mounted genetic databases when enabled).
- **`admet-ai`**: `smiles` (one `SMILES` or `SMILES name` per line, up to 128), optional `ligand_file` (`.sdf`/`.mol`/`.smi`, overrides `smiles` when selected), `include_physchem` (bool, default `true`), `include_drugbank_percentiles` (bool, default `true`), optional `atc_code` (WHO ATC class), `property_group` (`all` | `physchem` | `absorption` | `distribution` | `metabolism` | `excretion` | `toxicity`).
- **`thermompnn`**: `input_pdb` (PDB or mmCIF structure), optional `chain`, optional `mutations` (e.g. `A15V, K42E`; blank = full SSM), optional `positions` (e.g. `12, 15-20, 42`), `exclude_cysteine` (bool), `top_k` (`1–200`, default `20`), `include_all_mutations` (bool).
- **`amplify`**: `sequence`, optional batch `sequences` (up to 32), `mode` (`embeddings` | `mutate` | `score`), optional 1-based `mutations` (`M1V, K2R`; blank = full zero-shot scan), `top_k` (`1–100`, default `10`).
- **`reinvent4`**: `mode` (`de_novo` | `mol2mol` | `libinvent` | `linkinvent`), optional `smiles` seeds (required for conditioned modes), `num_molecules` (`1–200`, default `20`), `sample_strategy` (`multinomial` | `beamsearch`), `temperature` (`0.1–2.5`), `unique_molecules` (bool), `randomize_smiles` (bool), `seed`.
- **`bioemu2`**: `sequence` (`:`-delimited multi-chain proteins), optional `additional_chains` (`protein:`, `dna:`, `rna:` lines), optional `ligand_smiles` & `ligand_ccd` (e.g. `ATP, MG`), `mode` (`equilibrium` | `structure`), `num_samples` (`1–64`, default `8`), `num_steps` (`10–200`, default `50`), `sampler` (`edm` | `edm_gd` | `edm_fk` | `edm_fkc`), `physicality_filter` (`high_quality` | `high_quality_per_residue` | `no_violations` | `no_filter`), optional `a3m_file`, `seed`.

---

## Activation (`Use`), Prioritization & `"Where models run"`

- Clicking **Use** (on either a Phonos-deployed container or a discovered `Use existing server` URL) immediately registers/updates the `(self-hosted)` custom model in **Custom Models** and sets `phonos_model_endpoint_overrides` for any matching built-in model IDs.
- Self-hosted models and custom self-hosted entries are prioritized ahead of `NVIDIA cloud` entries in job dropdowns via [`phonos_app/helpers/model_location.py`](../../phonos_app/helpers/model_location.py).
- **Where models run** badges update automatically to `This server` (`127.0.0.1` / `localhost` / single-label service host) or `Lab network` (private LAN IP), rather than showing `NVIDIA cloud`.
- **Container Reconciliation**: Refreshing **Model Library** reconciles stored deployment records against live `docker inspect` state (`reconcile_deployments`), automatically clearing stale `"failed"` markers when a container is back `"running"` or marking missing containers appropriately.

---

## Models Needing External Reference Databases

| Model | Requirement | How to Configure |
|---|---|---|
| `alphafold2` | MSAs (single-sequence accuracy drops sharply — crambin ~42 mean pLDDT without MSAs) | Build **Containers → ColabFold / MMseqs2 databases** (`deploy/databases/`, `:8120`), tick **Expose to LAN**, and set `PHONOS_MSA_URL` to `http://host.docker.internal:8120` (same machine) or `http://<host>:8120`. |
| `alphafold3` | Google DeepMind weights + optional ~630 GB databases | Deploy via **Model Library** (`gcs_official`, `custom_url`, or private `huggingface` repo after DeepMind authorization at https://forms.gle/svvpY4u2jsHEwWYS6) or mount `/root/models` (`af3.bin.zst`) and `/root/public_databases` read-only in **Server Settings → Containers → AlphaFold 3**. |
| `boltz2` | Optional MSAs | Enable `PHONOS_BOLTZ_MSA_SERVER=1` during deploy (**note:** sends protein sequences to `api.colabfold.com`). |
| `bioemu2` | Optional MSAs | Runs local single-sequence or uploaded `a3m_file` by default; point `PHONOS_MSA_URL` at a local ColabFold DB (`:8120`) or enable `PHONOS_BIOEMU2_MSA_SERVER=1` (**note:** sends protein sequences to `api.colabfold.com`). |
| `foldseek` | PDB search index | Downloaded automatically into `/cache` on first container start (~1 GB). |

> **Container networking reminder:** Inside a container, `127.0.0.1` refers to the container itself. Use `host.docker.internal` (or the host's LAN IP) to reach another service or database container on the same machine.

---

## Verification Status (2026-12)

Request/response translation across every `server.py` is tested with models stubbed in `tests/test_model_containers.py`, and output formats are validated against Phonos file persistence in `tests/test_model_library_more.py`.

| Built & Verified on CPU with Real Requests | Untested Live Builds (GPU / Large Checkpoints Needed Locally) |
|---|---|
| ChemBERTa-2, ADMET-AI, ThermoMPNN, AMPLIFY, REINVENT 4, BioEmu-2 (short peptides/complexes via PyTorch TriMul fallback; GPU CC 7.5+ for full proteins), P2Rank, OmegaFold, AlphaFold2 (ColabFold, no-MSA mode), Foldseek, DNABERT-2, GNINA, ESMFold, Boltz-2, ProteinMPNN (CI) | Chai-1, RFdiffusion, OpenFold3, Evo 2, DiffDock, ProtT5, Nucleotide Transformer, ESM-2 (shares ProtT5/DNABERT-2 adapter pattern) |

If a GPU model fails to boot on its first build, inspect live container output under **Server Settings → Model Library → Logs** (`docker logs`).
