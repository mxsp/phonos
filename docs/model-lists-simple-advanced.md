# Model Lists: Simple vs Advanced Mode

Reference for how Phonos exposes bio-AI models across **Simple** (task-driven) and **Advanced** (model-driven) job submission modes, derived directly from `production/config.py` (built-in cards), `phonos_app/helpers/model_catalog.py` + `model_catalog_more.py` (34 catalog entries / 28+ deployable container recipes), `phonos_app/helpers/backend_router.py`, `phonos_app/helpers/library_cards.py`, `phonos_app/helpers/cloud_pool.py`, and `static/js/simple_tasks.js`.

> **Note:** "Frontier default" picks below represent Phonos's current recommended default model per task based on published capabilities, not an internal benchmark suite. Changing a default or fallback order is a single-line edit in `static/js/simple_tasks.js`.

## 1. Rules for the two modes

| | **Simple** | **Advanced** |
|---|---|---|
| Audience | biotech people who do not tune models | people who know what a recycling step is |
| Entry point | a **task** in plain words ("Predict a protein's 3D structure") | a **model** by name |
| Model choice | automatic: one frontier default + silent fallbacks | all models of the task, incl. older ones |
| Inputs shown | 1–4 per task, plain labels, examples prefilled | every input the model takes, grouped (Input / Sampling / Output / Expert) |
| Tuning | one **Quality** preset (Fast / Standard / High) where it matters | every number, with range and default |
| Where it runs | automatic (provider order below); small "runs on" chip only | a per-job picker: Local / FyreFly Cloud GPU / NVIDIA, plus cost hint |
| Retired / offline models | hidden | shown greyed, with reason and replacement |
| Files | upload or pick a project file in the same form; never "switch to Advanced" | same |

Provider order for "auto" (already in `backend_router.py`): **local → FyreFly Cloud GPU → NVIDIA NIM**.
AlphaGenome is excluded from routing: it always goes to Google's API.

**Every model the relay offers is set to "boot on job".** `backend_router.boot_on_job()` runs in the backend
router tick: each offered model without an explicit mode or a pinned backend becomes `dynamic` (a GPU is rented and
the model deployed when the first job arrives, deleted again after 3 minutes idle). An admin can still pin a model
to local/NVIDIA or set `deployed`/`off`, and `auto_dynamic: false` switches the policy off for the server.

**A model FyreFly Cloud boots on the first job is a normal picker card.** It is not "offline" while no GPU
runs: `backend_router.cloud_ready()` counts an explicit *dynamic*/*deployed* mode or a forwarder route for a
model the relay offers, `mark_available()` keeps it `available`/`is_active` after the runtime pass, and the
CellGemma hide-unless-running rule is skipped for it (`routes/api_cellgemma.is_running`). Submitting to such a
card is how the GPU starts, and it is deleted again after the 3-minute idle window.

## 2. Availability matrix: every model, every provider

NIM = NVIDIA-hosted API (needs the NVIDIA key). Google = Google DeepMind API or Google weights.
FyreFly = rentable on FyreFly Cloud (catalog entry with a container recipe, ≤300 GB disk, fits an H100/Blackwell,
not AlphaFold 3). "Hopper only" = the recipe is not Blackwell-ready yet, so the pool can use only H100/H200.
Local = deployable from Model Library on your own Docker host.

### Structure from a sequence
| Model | NIM | Google | FyreFly | Local | Status / notes |
|---|---|---|---|---|---|
| **Boltz-2** (`type-9`) | yes, active | – | yes | yes | MIT. Only model here with predicted **binding affinity**. |
| **OpenFold3** (`openfold3`) | yes, active | – | yes (40 GB VRAM) | yes (gated HF weights) | Apache-2.0. AlphaFold 3-class; proteins, DNA/RNA, ligands. |
| **Chai-1** (`chai1`) | – | – | yes (Blackwell-ready) | yes | Apache-2.0. Complexes with proteins, nucleic acids, glycans and ligands. |
| **AlphaFold 3** (Google DeepMind) | – | weights on request | **no** (databases too large) | yes | Apache-2.0 code, non-commercial weights. Local only. |
| **AlphaFold2 / ColabFold** (`alphafold2`) | retired NVIDIA endpoint | (DeepMind origin) | yes (Blackwell-ready) | yes | Single chains or multimer via `A:B` chains / `sequences`; self-hosted or FyreFly Cloud. |
| **ESMFold** (`esmfold`) | retired NVIDIA endpoint | – | yes | yes | MIT. Fast, no MSA; self-hosted or FyreFly Cloud. |
| OmegaFold | – | – | yes | yes | Apache-2.0. No MSA. |
| Protenix | – | – | no recipe | catalog only | Run it yourself, "Use existing server". |
| Boltz2-Enhanced (`boltz2-enhanced`) | inactive | – | – | – | Superseded by `type-9`. |

### Docking, pockets, metals
| Model | NIM | Google | FyreFly | Local | Status / notes |
|---|---|---|---|---|---|
| **DiffDock-L** (`diffdock`) | retired NVIDIA endpoint | – | yes GPU (Blackwell-ready), optional CPU | yes | MIT. Needs a protein structure + ligand; SMILES is passed natively on self-hosted/FyreFly. |
| GNINA | – | – | yes, Hopper only | yes | Needs a **3D** ligand (SDF), optional box centre. |
| P2Rank | – | – | yes (CPU) | yes | Pocket finding, seconds per structure. |
| AutoDock Vina, Uni-Mol Docking | – | – | no recipe | catalog only | |
| DiffDock v1 (`type-3`), Metal3D (`type-6`) | inactive | – | – | – | `type-3` replaced by `diffdock`; Metal3D has no replacement. |
| **Fold + Dock pipeline** (`type-5`) | yes, active | – | – | – | Sequence + ligand in, docked pose out. |

### Protein design
| Model | NIM | Google | FyreFly | Local | Status / notes |
|---|---|---|---|---|---|
| **RFdiffusion** (`type-12`) | yes, active | – | yes, Hopper only | yes | New backbones, binder design with hotspots. |
| **ProteinMPNN** (`proteinmpnn`) | retired NVIDIA endpoint | – | yes | yes | Sequences for a backbone. MIT; self-hosted or FyreFly Cloud. |
| LigandMPNN | – | – | yes | yes | Sees ligands, metals, nucleic acids. |
| ProtGPT2 | – | – | yes | yes | Free-running protein sequence generation. |
| ProstT5 | – | – | yes | yes | Sequence ↔ Foldseek 3Di tokens, embeddings. |

### Small molecules
| Model | NIM | Google | FyreFly | Local | Status / notes |
|---|---|---|---|---|---|
| **MolMIM** | yes, active | – | **no recipe** | – | Optimise a molecule for QED / plogP. NIM only. |
| **GenMol** | yes, active | – | **no recipe** | – | Fragment-based generation. NIM only. |
| ChemBERTa-2 | – | – | yes (CPU) | yes | Molecule embeddings. |

### DNA / RNA and cells
| Model | NIM | Google | FyreFly | Local | Status / notes |
|---|---|---|---|---|---|
| **Evo 2** (`evo2`) | yes, active (40B endpoint) | – | yes (**7B** container) | yes (7B) | Different size per backend; say so in the UI. Needs compute capability ≥ 8.0. |
| **AlphaGenome** | – | **yes, Google API** (non-commercial) | recipe exists, **never routed** | yes (gated HF weights, 24 GB+) | Variant effect, tracks up to 1 Mb. |
| **CellGemma** | – | **yes, Google weights** (Apache-2.0, Gemma E4B) | yes | yes (20 GB+ VRAM, ~16 GB download) | No hosted API anywhere: must run on local or FyreFly. Research use only. |
| DNABERT-2, Nucleotide Transformer v2 | – | – | yes | yes | Embeddings. NT v2 is non-commercial. |

### Embeddings, search, alignment
| Model | NIM | Google | FyreFly | Local | Status / notes |
|---|---|---|---|---|---|
| ESM-2, ProtT5 | – | – | yes | yes | Protein embeddings (batch up to 16). |
| Foldseek | – | – | yes (CPU) | yes | Structure similarity search, GPL-3.0. |
| MSA Search (`msa-search`) | inactive | – | – | – | Offline. |

**Google Gemini** is in Phonos only as a Copilot LLM (Agent Lab), never as a task model. Google's other bio models
(for example TxGemma or MedGemma) are **not in this repository**; I did not check whether they would fit.

## 3. Simple mode: shipped task cards (`static/js/simple_tasks.js`)

Simple mode renders nine plain-language task cards from `static/js/simple_tasks.js` (data and pure helpers, verified by `tests/test_simple_tasks.py`). Each task picks one frontier default, falls back automatically when unavailable, collects minimal plain-language inputs with a **Fast / Standard / High** quality preset where relevant (`Standard` matches the model's own default), and submits the same `/submit_job` payload as Advanced mode:

| # | Task card (plain words) | Frontier default | Silent fallbacks | Inputs shown | Notes / hidden defaults |
|---|---|---|---|---|---|
| 1 | **Predict a protein's 3D structure** (`fold`) | Boltz-2 (`type-9`) | OpenFold3 | Sequence (paste, FASTA, UniProt ID), Quality | Fast 2/25/1 · Standard 3/50/1 · High 5/100/3 (recycles / sampling steps / samples) |
| 2 | **Predict how a drug binds a protein** (`bind`) | Boltz-2 (`type-9`, returns binding affinity) | Chai-1 → OpenFold3 (no affinity) | Protein sequence, Ligand (SMILES), Estimate binding strength toggle, Quality | Affinity steps 200, affinity samples 5 |
| 3 | **Dock a molecule into a known structure** (`dock`) | DiffDock-L (`diffdock`) | — | Project protein structure file, Ligand (SMILES/SDF/MOL2), Quality | Fast 10 poses / 12 steps · Standard 10 / 18 · High 20 / 24 |
| 4 | **Design a protein binder** (`binder`) | RFdiffusion (`type-12`) | — | Target structure file, optional chain & hotspots, binder length, designs (1–4) | Automatically builds target contig map (e.g. `A1-150/0 80-80`); 50 steps, noise 1.0 |
| 5 | **Design sequences for a structure** (`mpnn`) | ProteinMPNN (`proteinmpnn`) | LigandMPNN (if ligands/metals present) | Structure file, number of sequences (4) | Temperature 0.1, all chains, random seed |
| 6 | **Design or improve small molecules** (`molecules`) | MolMIM (NIM) | GenMol (expects fragment mask) | Starting SMILES, count (10), Goal: drug-likeness (QED) or lipophilicity (plogP) | CMA-ES, min similarity 0.3, 10 iterations, 30 particles |
| 7 | **Generate DNA** (`dna`) | Arc Evo 2 (`evo2`: NIM 40B; FyreFly/local 7B) | — | DNA prompt, length in bases, Creativity (Low/Med/High → temp 0.3/0.7/1.0) | `top_k: 3`, random seed |
| 8 | **What does this DNA variant do?** (`variant`) | AlphaGenome (Google API) | — | Variant `chr:pos:ref>alt`, Organism, Tissue (defaults to All tissues) | 100 kb window, RNA-seq + DNase + ATAC + CAGE + variant scorers |
| 9 | **How does a cell respond to a drug or gene knockdown?** (`cell`) | CellGemma (FyreFly GPU or local) | — | Perturbation type, Drug or gene, Cell context, Concentration, control cell | Shown when CellGemma is running or on-demand; temp 0, 2048 tokens, top 50 genes |

**Kept in Advanced mode:** embeddings (`ESM-2`, `AMPLIFY`, `ProtT5`, `ProstT5`, `ChemBERTa-2`, `DNABERT-2`, `Nucleotide Transformer v2`), `ADMET-AI`, `ThermoMPNN`, `REINVENT 4`, `BioEmu-2`, `Foldseek`, `P2Rank`, `GNINA`, `ProtGPT2`, `AlphaFold2/Multimer`, `OmegaFold`, and AlphaGenome ISM/gradient modes. When connected to **FyreFly Cloud**, `phonos_app/helpers/library_cards.py` automatically surfaces 12 curated Model Library models (`omegafold`, `gnina`, `p2rank`, `ligandmpnn`, `admet-ai`, `thermompnn`, `amplify`, `dnabert2`, `reinvent4`, `chemberta`, `esm2`, `foldseek`); `chai1`, `alphafold2`, `diffdock`, `proteinmpnn` and `esmfold` use their built-in cards as normal **New Job → Advanced** cards that boot on demand on first submission.

## 4. Advanced mode list: every model, every input

Group each model's form as **Input · Sampling · Output · Expert**. Names are the real field names from the code.

### Structure and complexes
- **Boltz-2** `type-9`: Input: molecule_type (protein/dna/rna), cyclic, ligand_input_type (none/smiles/ccd), ligand_smiles, ligand_ccd, predict_affinity. Sampling: recycling_steps, sampling_steps, diffusion_samples, step_scale, sampling_steps_affinity, diffusion_samples_affinity. Expert: without_potentials, write_full_pae, affinity_mw_correction. (Self-hosted adds seed.)
- **OpenFold3**: molecule_type, msa_input, msa_format (a3m/csv), ligand_input_type, ligand_smiles, ligand_ccd; diffusion_samples; output_format (pdb/cif).
- **Chai-1** (`chai1`) / **AlphaFold 3** (local only): sequence, ligand SMILES; AF3 adds ligand CCD code and `run_data_pipeline` (HMMER MSA search, needs mounted databases).
- **AlphaFold2** (`alphafold2`) (FyreFly/local; NIM retired; multimer supported): sequence (`A:B` for complexes, up to 6 chains); built-in form also had databases, algorithm, e_value, iterations, num_predictions_per_model, template_searcher, max_msa_sequences, relax_prediction, structure_models_to_relax.
- **ESMFold** (`esmfold`): sequence; num_recycles, return_representations (legacy NIM form). **OmegaFold**: sequence.
- **Boltz2-Enhanced** fields (inactive) to fold into Boltz-2 Expert if wanted: temperature, noise_scale, use_template, confidence_threshold, bond/symmetry constraints, ensemble_prediction + ensemble_size.

### Docking and pockets
- **DiffDock-L** `diffdock`: protein (file), ligand, ligand_file_type (sdf/smiles/mol2); num_poses, time_divisions, steps; save_trajectory, is_staged, no_final_step_noise.
- **GNINA**: protein (PDB), ligand (3D SDF/MOL), num_poses; center (x,y,z), size (Å).
- **P2Rank**: structure. **Foldseek**: query structure, max_hits.
- **Fold+Dock** `type-5`: sequence; ligand_input_type, ligand / ligand_file; num_recycles, samples_per_complex.

### Design
- **RFdiffusion**: contigs, input_pdb or pdb_id, hotspot_res, num_designs, diffusion_steps, noise_scale, partial_T.
- **ProteinMPNN** `proteinmpnn`: input_pdb, pdb_path_chains; num_seq_per_target, sampling_temp, seed; ca_only, use_soluble_model, degraded_batch; pssm_multi, pssm_threshold, pssm_bias_flag.
- **LigandMPNN**: input_pdb, model_type (ligand/protein/soluble), chains_to_design, redesigned_residues, num_seq_per_target, temperature, seed.
- **ProtGPT2**: num_sequences, max_tokens, top_k, repetition_penalty, temperature, seed. **ProstT5**: sequence, mode (aa2fold / fold2aa / embedding), num_sequences.

### Small molecules
- **MolMIM**: smi; num_molecules, algorithm (CMA-ES/SGA/Greedy/Random), property_name (QED/plogp), minimize, min_similarity, iterations, particles.
- **GenMol**: smiles (with fragment mask); num_molecules, scoring (QED/LogP), temperature, noise, step_size, unique.
- **ChemBERTa-2**: smiles, one per line, up to 64.

### DNA, genomics, cells
- **Evo 2**: sequence, num_tokens (≤4096 self-hosted), temperature, top_k, top_p, random_seed; enable_sampled_probs, enable_logits, enable_elapsed_ms_per_token.
- **AlphaGenome**: prediction_mode (variant / score_variant / interval / sequence / ism / gradients), api_version, organism, sequence_length (16 kb–1 Mb), variant_str, interval_str, alt_sequence, requested_outputs (14 modalities), ontology_terms, strand; scorers: run_variant_scorers, variant_scorers, observed_only, run_interval_scorers; ISM: ism_interval, ism_width, ism_scorer; gradients: gene_id, gradient_output, zoom_bp.
- **CellGemma**: dataset (13 decoders), perturbation_type (drug / CRISPR / cytokine / clinical / other), drug_name, drug_smiles, concentration, drug2_*, target_gene, treatment, perturbation_text, control_file or control_expression, cell_idx; temperature, max_new_tokens, seed, top_n.
- **DNABERT-2, Nucleotide Transformer v2, ESM-2, ProtT5**: sequence or batch (up to 16 per call).

## 5. Known Notes & Operational Caveats

1. **Backend differences for Evo 2**: NVIDIA NIM runs `evo2_40b`, whereas FyreFly Cloud / self-hosted defaults to `evo2_7b` — the UI "runs on" badge indicates the active backend.
2. **NIM-only small-molecule generators**: `MolMIM` and `GenMol` have no self-hosted container recipes and require an NVIDIA API key (`REINVENT 4` is the self-hosted / FyreFly Cloud generative alternative in Advanced mode). GenMol expects a masked fragment SMILES for best results.
3. **Hopper vs Blackwell GPU compatibility**: `RFdiffusion`, `DiffDock-L`, `Chai-1`, `AlphaFold2`, `GNINA`, `Foldseek`, `P2Rank`, and `AlphaGenome` recipes target Hopper-compatible CUDA stacks; verify GPU compute capability when configuring pool allowlists.
4. **Non-commercial / research-only terms**: `AlphaFold 3`, `AlphaGenome`, `Nucleotide Transformer v2`, `MolMIM`, and `CellGemma` carry upstream research or non-commercial restrictions (see [`THIRD_PARTY_LICENSES.md`](../THIRD_PARTY_LICENSES.md)).
5. **Default parameter alignment**: Some built-in NIM forms and self-hosted Model Library recipes still carry minor per-backend default differences (e.g., Evo 2 `top_p`, ProteinMPNN default sequence count, AlphaGenome default window/outputs).
6. **Tests**: `tests/test_simple_tasks.py` verifies every Simple-mode task resolves a valid model, sends only supported parameters, and keeps quality presets within allowed ranges; `tests/test_ondemand.py` and `tests/test_fyrefly_cloud.py` cover dynamic routing and library cards.
