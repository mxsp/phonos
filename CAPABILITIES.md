# Phonos Capabilities

> Phonos is a self-hosted molecular discovery workbench for computational biology, molecular design, structure analysis, scientific programming, and lab collaboration.

## Executive Summary

Phonos brings protein folding, molecular docking, protein and small-molecule design, genomics models, 3D molecular visualization, Python notebooks, and model orchestration into one browser-based environment. It is designed for local-first, lab-controlled research workflows and can use local GPU workers, lab-network endpoints, external services, or approved cloud providers.

Phonos is an integration and execution workbench, not a substitute for experimental validation. Computational outputs are probabilistic research estimates and must not be used for clinical or diagnostic decisions.

## Core Platform Capabilities

- **Unified project and pipeline workbench** — Organize sequences, PDB/mmCIF/SDF/MOL2 files, discovery jobs, project data, and batch runs, with a **Simple** (9 plain-language task cards with quality presets) and **Advanced** (full model & parameter control) job wizard plus a first-login **Welcome Research Profile** wizard.
- **Interactive 3D molecular & domain output viewers** — Inspect structures with Mol\*, confidence or confidence-like coloring, ligand and pocket focus, distance/contact analysis, side-by-side comparison, publication-style renders, and dedicated rich viewers for AlphaGenome regulatory tracks, Arc Evo 2 sequences, ProteinMPNN backbone/sequence outputs, and custom models.
- **Python notebook IDE & kernel console** — Run Python, Biopython, RDKit, NumPy, pandas, SciPy, and Phonos SDK workflows alongside a live interactive kernel console sharing session state. The local kernel is available without Docker, or work can run in an isolated container kernel.
- **Phonos Pandora (Discovery Copilot), Helios & Project Knowledge Graph Auto-Map** — Use local or cloud language models with scientific tools, Harness² hindsight verification, deterministic scientific claim checks, a persistent lessons ledger, **Helios** (parallel sandbox-safe HTML+SVG session visualizer), 3-tier **Hierarchical Scientific Teams** & long-horizon campaign state (shared blackboard, Pareto candidate ledger, hypothesis tree, playbooks, park-and-wake), the **discovery tool-collection & validation gate** (`discovery_validation`: six-lane disease/aging/safety planning, `PASS | CONDITIONAL | VETO` auditing, `discovery_lead` Team Lead, `validator` subagent), admin LLM allowlists and custom model aliases; click **Auto-Map** in any project's Graph tab to map structures, ligands, sequences, compounds, papers, jobs, notebooks, and team members.
- **Laboratory collaboration, Notifications & Direct Project Chat** — Assign lab and project roles, invite local users, track activity in the live notifications sidebar, and collaborate in real-time project channels supporting reference image uploads/paste/drop with fullscreen lightbox, project file links, `@copilot` AI mentions, an inside-project `Chat | Copilot` switch, and a dedicated `Full Window` Team Chat workspace.
- **Execution oversight & FyreFly Cloud GPU Pool** — Monitor jobs, worker heartbeats, model health, running containers, and failures from the admin dashboard; optionally connect or operate a **FyreFly Cloud** on-demand GPU pool with automatic backend routing (`local → FyreFly Cloud GPU → NVIDIA`), on-demand container boot/idle shutdown, adaptive call timeouts, self-healing health checks, cost ledger, OpenAPI v1 docs (`/api/cloud/docs`), and operator console (`/fyrefly-cloud/console`).
- **Local and LAN operation** — Run a sandbox playground or a production lab, with SQLite or PostgreSQL/Redis-backed Docker deployment options.

## Molecular and Biological AI Capabilities

| Task | Example built-in or catalog integrations | Typical inputs | Generated or analyzed output |
|---|---|---|---|
| Protein structure prediction | ESMFold, AlphaFold2/ColabFold, OmegaFold, Boltz-2, OpenFold3 | FASTA or amino-acid sequence | PDB/mmCIF structure and confidence information |
| Protein, ligand, or nucleic-acid complex prediction | Boltz-2, Chai-1, OpenFold3, AlphaFold3, Protenix, BioEmu-2 | Protein/nucleic sequences and ligand data | Complex structures, conformational ensembles, poses, confidence, and affinity estimates |
| De novo protein backbone design | RFdiffusion | Contig map, motif, or PDB context | Protein backbone candidates |
| Protein sequence design & stability | ProteinMPNN, LigandMPNN, ThermoMPNN | Protein backbone PDB/mmCIF and optional ligand/metal/nucleic context | Redesigned amino-acid sequences, ΔΔG stability & SSM scans |
| Novel protein sequence generation | ProtGPT2 | Optional prompt or generation settings | Generated protein sequences |
| Molecular docking | DiffDock-L, GNINA, Uni-Mol V2, AutoDock Vina | Protein structure plus ligand SMILES/SDF/MOL2 | Docked poses and docking scores |
| Binding-pocket detection | P2Rank | Protein structure | Predicted pocket regions |
| Small-molecule design, ADMET and generation | GenMol, MolMIM, REINVENT 4, ADMET-AI, custom RDKit or generative endpoints | SMILES, target context, or design constraints | Candidate compounds, analogs/linkers, 41 ADMET + physicochemical predictions |
| Molecular representation and property analysis | ChemBERTa-2, RDKit | SMILES or chemical structures | Embeddings, descriptors, similarity, and calculated properties |
| DNA/RNA and genomic modeling | Evo 2, AlphaGenome, custom sequence endpoints | DNA/RNA sequence or genomic variant context | Generated sequences, regulatory predictions, and variant effects |
| Genomics sequence embeddings | DNABERT-2, Nucleotide Transformer | DNA/RNA sequences | Feature vectors for downstream analyses |
| Protein embeddings and structural search | ESM-2, AMPLIFY, ProtT5-XL, ProstT5, Foldseek | Protein sequence or structure | Embeddings, zero-shot mutation scores, structure tokens, and structural matches |
| Single-cell analysis | CellGemma | Single-cell expression and perturbation context | Predicted transcriptional responses |

Availability of individual models depends on upstream licenses, hardware, credentials, weights, and deployment configuration.

## Typical Molecular Discovery Workflow

1. Import or generate a DNA, protein, or small-molecule candidate.
2. Predict protein or complex structure with a folding model.
3. Inspect confidence, interactions, pockets, and conformations in the 3D viewer.
4. Generate or redesign protein sequences or small-molecule candidates.
5. Dock candidate ligands and rank generated poses.
6. Calculate molecular descriptors and downstream metrics in a notebook.
7. Produce reports, tables, figures, code, or molecular artifacts.
8. Share and reproduce project work within the lab environment.

## Bring Your Own Model (BYOM)

Phonos can connect model servers and specialized scientific pipelines through five execution approaches:

1. **Direct HTTP** — Call local or network JSON REST services directly.
2. **NVIDIA NIM** — Connect self-hosted or approved NVIDIA NIM endpoints.
3. **OpenAI-compatible API** — Use vLLM, Ollama, LM Studio, OpenRouter, or compatible services.
4. **Hugging Face** — Connect Inference Endpoints or text-generation backends.
5. **Webhook bridge** — Queue jobs for external GPU workers or HPC clusters without exposing an inbound endpoint.

BYOM is suitable for proprietary in-house models, internal microservices, specialized docking tools, CRISPR tools, and model implementations not included in the built-in catalog.

## CRISPR and Genome-Editing Workflows

Phonos does not currently present a dedicated, bundled CRISPR GPT model. It can nevertheless provide the workbench and integration layer for CRISPR workflows:

- Register guide-generation, guide-ranking, or off-target models through BYOM.
- Use Evo 2 or custom genomics models for sequence generation and genomic context analysis.
- Run guide-selection pipelines in Python notebooks using project files and scientific libraries.
- Execute specialized tools on GPU machines or external workers via the worker bridge.
- Invoke registered CRISPR services from Discovery Copilot or batch workflows.
- Record candidate guides, metadata, model outputs, and analysis artifacts in project spaces.

A CRISPR implementation should provide its own experimentally relevant validation, genome/build context, PAM and species constraints, off-target assessment, and bias or quality controls. These outputs require independent review before experimental use.

## Model Deployment and Infrastructure

- Deploy supported model containers one at a time or on paired GPU workers.
- Use model-library hardware detection and live health checks.
- Route jobs to this server, the lab network, external servers, or approved cloud providers.
- Data-locality labels help operators understand where a selected model executes.
- Use mutual-TLS filtered Docker access for paired remote workers.
- Optionally link remote workers over LAN or an approved tunnel.
- Run as a single process, Docker Compose stack, Linux systemd service, standalone binary, or Windows desktop application.

## Security and Access

- Encrypted provider-key vault for external credentials.
- SHA-256-hashed inbound API and worker tokens.
- Lab roles and project roles for layered access control.
- Local-only/LAN access controls and optional HTTPS.
- Audit information for user and agent-related operations.
- No mandatory SMTP setup for local laboratory accounts.
- Explicit separation between external provider credentials and platform-issued worker/API tokens.

## Recommended Deployment Modes

### Playground

Use `http://127.0.0.1:5040` for demonstrations, isolated evaluation, and pre-seeded examples without mixing work into the production lab database.

### Production Lab

Use `http://127.0.0.1:5041` for controlled research work. Production can use PostgreSQL and Redis, role-based access, an encrypted API vault, worker execution, and persistent project storage.

### Remote Compute

Pair GPU workstations or lab servers to extend available model infrastructure while retaining Phonos as the browser-based control plane.

## Research and Licensing Notice

Phonos is described as an active beta and has a non-commercial source license. Individual third-party model code and model weights may carry separate licenses or usage terms. Operators should verify model license, commercial use, weight-access, and deployment requirements before use.
