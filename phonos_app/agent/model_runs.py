"""Model runs for Pandora: what the models can do, whether they are ready, and running them.

Before this module the agent could only *propose* a job (the user confirmed it in a dialog) or open the
job wizard, and it had to guess what a model accepts.  This module gives it:

* ``model_guide``    – a playbook per model (what it can and cannot do, the exact input syntax, how to read
  its scores, what to run next) joined with the live field definitions and readiness;
* ``design_recipe``  – multi-stage recipes (protein binder, small-molecule pocket, motif scaffold, …) with the
  tool call for every stage and the gates between stages;
* ``check_model_run`` / ``run_model`` / ``run_models`` – validate inputs against the model's own fields and
  the structure (contig ranges, hotspots, chains), then submit through the same path as the UI
  (``routes.api_jobs._handle_job_submission``).  ``run_model`` and ``run_models`` pass the approval gate of the
  permission mode (ask: one click in the chat, auto: no click) and return job ids the agent can wait on;
* ``job_scores``     – one table of the scores of many jobs, ranked, to pick the designs for the next stage.

Execution note: a model without a worker is not offline.  Built-in models run in the Phonos server
(``helpers/inprocess_runner``) against their NIM endpoint – NVIDIA's cloud (needs the NVIDIA key) or a
self-hosted container – so ``worker_count: 0`` is the normal state; ``execution_info`` says what really applies.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

from ..helpers import model_io, rfdiffusion_params
from ..helpers.paths import resolve_file_path
from ..helpers.sequence_text import decode_text, fasta_records as _shared_fasta_records, normalise_text
from .db import load_json
from .tools import (
    ToolContext,
    ToolError,
    ToolSpec,
    _int,
    _job_artifacts,
    _model_def,
    _model_defs,
    _ok,
    _project_id,
    _read_text,
    _require_file,
    _require_job,
    _require_project,
    _schema,
    _text,
    unknown_model,
)

MAX_BATCH = 8
MAX_STRUCTURE_CHARS = 8_000_000
MAX_PDB_ID_BYTES = 8 * 1024 * 1024
PDB_ID = re.compile(r"^[0-9][A-Za-z0-9]{3}$")
CONTIG_PART = re.compile(r"^[A-Z]?\d+(-\d+)?$")
HOTSPOT = re.compile(r"^[A-Z]\d+$")

# ---------------------------------------------------------------------------
# playbooks: what each model is for, in the words an agent needs
# ---------------------------------------------------------------------------
PLAYBOOKS: dict[str, dict[str, Any]] = {
    "type-12": {
        "role": "backbone generator",
        "summary": "RFdiffusion (Institute for Protein Design): a diffusion model that generates NEW protein "
                   "backbones - a binder for a protein target, a scaffold around a fixed motif, or a free monomer.",
        "use_for": [
            "binder to a PROTEIN target: contigs 'A1-119/0 70-100' + hotspot_res on the target",
            "motif scaffolding: keep residues of an existing structure, grow new structure around them "
            "(contigs '20-30/A28-35/20-30')",
            "free monomers / diversifying a backbone (partial_T)",
        ],
        "not_for": [
            "Designing a protein around a SMALL MOLECULE (aspirin, a drug, a cofactor). This endpoint is "
            "protein-only: ligand atoms are not part of the design and are removed. Use the "
            "'small_molecule_binder' recipe (design_recipe) instead.",
            "Producing a sequence. The output backbone carries placeholder residues: always run ProteinMPNN next.",
        ],
        "inputs": "A PDB structure (file_id, workspace_path, source_job_id+source_artifact or pdb_id) plus contigs. "
                  "Waters and ligands are stripped automatically (strip_hetero).",
        "syntax": [
            "contigs: segments separated by '/' or space. 'A1-119' keeps target chain A residues 1-119 fixed; a plain "
            "number or range ('70-100') is NEW designed residues (a range is sampled); '/0' is a chain break.",
            "Binder design: 'A1-119/0 70-100' = fixed target, chain break, a new 70-100 residue chain.",
            "Motif scaffolding: '15-25/A28-31/10-20/A49-52/15-25' = new, motif, new, motif, new in ONE chain.",
            "Residue numbers are the PDB's own numbering and every fixed residue must exist (check_model_run "
            "verifies this against the structure).",
            "hotspot_res: target residues the binder should touch, chain+number, e.g. 'A30,A33,A45'; 3-6 residues, "
            "preferably exposed hydrophobic or aromatic ones, only on a chain that is fixed in the contigs.",
        ],
        "params": [
            "diffusion_steps 1-200 (default 50); num_designs 1-8 (Phonos' limit per job); noise_scale 0.1-2.0 "
            "(default 1.0; 0.5 gives more designable, less varied backbones); partial_T <= diffusion_steps "
            "(only for partial diffusion of the input).",
        ],
        "outputs": "<job>_design_<n>.pdb for every design, <job>_combined.pdb and <job>_input.pdb. Check the chain "
                   "ids of the designed segment with structure_summary before the next stage.",
        "next": ["proteinmpnn"],
        "example": {"custom_params": {"contigs": "A1-119/0 70-100", "hotspot_res": "A30,A33,A45",
                                       "diffusion_steps": 50, "num_designs": 4}},
    },
    "proteinmpnn": {
        "role": "sequence designer",
        "summary": "ProteinMPNN: designs amino-acid sequences that fold into a given backbone.",
        "use_for": ["sequences for RFdiffusion backbones", "redesigning a natural protein's sequence",
                    "increasing solubility (use_soluble_model)"],
        "not_for": [
            "Ligand-aware design: this endpoint sees no ligand, so pocket residues may change. If a pocket must "
            "be kept, patch the native residues back into the FASTA afterwards and validate by co-folding.",
            "Fixing individual positions: only whole chains can be chosen (design_chains).",
        ],
        "inputs": "A backbone PDB (the best RFdiffusion design via source_job_id+source_artifact, or any structure). "
                  "design_chains lists the chains to design, e.g. 'B' for the binder in a target+binder complex.",
        "syntax": ["sampling_temp 0.001-0.999: 0.1 conservative, 0.2-0.3 more varied. Several temperatures can be "
                   "given as '0.1,0.2'.",
                   "num_seq_per_target 1-100 (one job returns them all)."],
        "params": ["use_soluble_model for soluble proteins; ca_only only for C-alpha-only backbones."],
        "outputs": "A .fasta file. The header of a designed sequence typically has score (lower is better), "
                   "global_score and seq_recovery; multi-chain sequences are typically joined with '/' "
                   "(job_scores reads the scores, fasta_chain picks one chain).",
        "next": ["type-9", "openfold3", "esmfold"],
        "example": {"custom_params": {"num_seq_per_target": 8, "sampling_temp": "0.2"}, "design_chains": "B"},
    },
    "type-9": {
        "role": "co-folding validator / affinity ranker",
        "summary": "Boltz-2: predicts the 3D structure of a protein (+ DNA/RNA, + one small-molecule ligand) and "
                   "scores it; with predict_affinity it also estimates binding affinity for ONE ligand.",
        "use_for": ["does this designed sequence fold, and does it hold the ligand where intended?",
                    "protein-ligand complex prediction", "ranking designs or ligands by predicted affinity"],
        "not_for": ["a measurement: scores are model confidence, not experimental binding.",
                    "affinity for more than one ligand or for peptides/proteins as ligands."],
        "inputs": "sequence (protein) or chains=[{sequence, molecule_type, chain_id}, ...] for a complex, plus "
                  "ligand_smiles (preferred, check it with validate_ligand) or ligand_ccd (a PDB component code).",
        "syntax": ["ligand_smiles: a valid SMILES (check with validate_ligand first).",
                   "predict_affinity=true needs exactly one ligand; sampling_steps_affinity/diffusion_samples_affinity "
                   "raise accuracy and cost."],
        "params": ["diffusion_samples 1-5: several samples give a spread you can use for a consensus."],
        "outputs": "<job>.cif (or _model_<i>.cif per sample) and ligand SDFs. Scores sit in the job metadata: "
                   "confidence_scores, ptm_scores, iptm_scores, complex pLDDT and affinities - read them with "
                   "job_scores.",
        "reading_scores": [
            "Rules of thumb: confidence_score >= 0.8 good, 0.6-0.8 doubtful, < 0.6 unreliable.",
            "ipTM (interface): >= 0.8 reliable interface, < 0.6 probably wrong.",
            "Affinity: affinity_pred_value is log10(IC50 in uM) in Boltz-2 - lower is tighter; "
            "probability_binary (0-1) is the binder-vs-decoy score. Only compare values for the SAME target; for "
            "designed proteins they are a ranking signal, not a Kd.",
        ],
        "next": ["diffdock", "type-12"],
        "example": {"sequence": "<protein sequence>", "ligand_smiles": "CC(=O)OC1=CC=CC=C1C(=O)O",
                    "custom_params": {"predict_affinity": True, "diffusion_samples": 3}},
    },
    "openfold3": {
        "role": "structure predictor / second validator",
        "summary": "OpenFold3: AlphaFold3-class structure prediction for proteins, nucleic acids and ligands.",
        "use_for": ["an independent second opinion on a designed sequence or complex"],
        "not_for": ["affinity (it has no affinity head)"],
        "inputs": "sequence (or chains=[...]) and optionally ligand_smiles / ligand_ccd; msa_input optional.",
        "outputs": "A PDB (or mmCIF) per sample; pLDDT in the B-factor column.",
        "next": [],
        "example": {"sequence": "<protein sequence>", "ligand_smiles": "<SMILES>"},
    },
    "esmfold": {
        "role": "fast folding check",
        "summary": "ESMFold: single-sequence structure prediction, seconds per protein, no MSA.",
        "use_for": ["quick designability check of many ProteinMPNN sequences before the expensive co-folding",
                    "pLDDT screen: keep sequences with mean pLDDT >= 80"],
        "not_for": ["ligand complexes", "long proteins (> 1000 residues)"],
        "inputs": "sequence (one protein chain).",
        "outputs": "A PDB; pLDDT in the B-factor column (structure_confidence_plddt reads it).",
        "next": ["type-9"],
        "example": {"sequence": "<protein sequence>"},
    },
    "diffdock": {
        "role": "docking",
        "summary": "DiffDock: blind docking by diffusion - poses of a small molecule on a protein structure, "
                   "ranked by a learned confidence.",
        "use_for": ["where does the ligand bind and in which pose?", "second opinion for a Boltz-2 pose"],
        "not_for": ["binding affinity (the confidence says how plausible the POSE is, not how tight it binds)"],
        "inputs": "A protein PDB (file_id / workspace_path / job artifact / pdb_id) and ligand_smiles. Waters and "
                  "bound ligands are stripped automatically.",
        "syntax": ["num_poses 1-20 (the worker caps it at 20)."],
        "outputs": "<job>_pose_<i>.sdf per pose (+ <job>_docked_ligand.sdf, <job>_protein.pdb). pose_confidence "
                   "in the job metadata.",
        "reading_scores": ["Confidence > 0 high, -1.5..0 moderate, < -1.5 low (DiffDock guideline); it is a "
                           "ranking of poses, not a score you can compare between different proteins."],
        "next": [],
        "example": {"file_id": "<PDB file id>", "ligand_smiles": "<SMILES>", "custom_params": {"num_poses": 10}},
    },
    "molmim": {
        "role": "molecule generator (property optimisation)",
        "summary": "MolMIM: generates molecules around a seed SMILES while optimising a property (QED, logP).",
        "use_for": ["analogs of a hit with better drug-likeness"],
        "inputs": "The seed SMILES, as ligand_smiles or custom_params.smi (no protein or structure).",
        "outputs": ".smi list of generated molecules.",
        "next": ["type-9", "diffdock"],
        "example": {"custom_params": {"smi": "<SMILES>", "num_molecules": 10, "property_name": "QED"}},
    },
    "genmol": {
        "role": "molecule generator (fragment based)",
        "summary": "GenMol: fills masked positions of a SAFE/SMILES template to generate molecules.",
        "use_for": ["scaffold hopping and linker/fragment growing"],
        "inputs": "A plain seed SMILES (ligand_smiles), or custom_params.smiles = a SAFE-style template with a mask, "
                  "e.g. 'C124CN3C1.S3(=O)(=O)CC.C4C#N.[*{20-20}]' (the mask [*{20-20}] is filled with 20 atoms). "
                  "No protein or structure.",
        "outputs": "A JSON list of molecules with scores.",
        "next": ["type-9", "diffdock"],
        "example": {"custom_params": {"smiles": "<template>", "num_molecules": 20, "scoring": "QED"}},
    },
    "alphagenome": {
        "role": "AlphaGenome 2 regulatory genomics predictor",
        "summary": "AlphaGenome 2 (Google DeepMind, api_version='v2' by default): predicts 14+ functional genomic modalities "
                   "(RNA-seq, DNase, ATAC, CAGE, DNA Methylation, single-cell RNA/ATAC, ChIP-histone, TF binding, 5-channel "
                   "splice sites/usage/junctions, 3D contact maps, polyadenylation paQTL) plus E2G input gradients, ISM motif "
                   "attribution, and single-cell autoencoder embeddings across 16 kb to 1 Mb DNA windows.",
        "use_for": ["predicting multi-modal regulatory tracks across one or more biosample conditions (single or composite CURIEs)",
                    "scoring non-coding, methylation, or splice-altering genetic variants (ref vs alt delta + v2 raw variant scorers)",
                    "enhancer-to-gene (E2G) attribution via signed input gradients and calibrated Gaussian enhancer calling",
                    "in-silico mutagenesis (ISM) motif discovery and single-cell expression conditioning / cell encoding",
                    "comparing candidate synthetic regulatory sequences"],
        "not_for": ["protein 3D folding or small-molecule docking"],
        "inputs": "AlphaGenome 2 requires a biosample `condition` (e.g. 'EFO:0002067' K562, 'UBERON:0002107' liver, or "
                  "composite 'UBERON:0000178_CL:0001054' blood CD14+ monocytes; comma-separate up to 8 conditions) OR "
                  "`cell_conditioning_file`/`cell_conditioning_json`. Supports prediction_mode: sequence, interval, variant, "
                  "score_variant, ism, gradients, encode_cells, with model_version ALL_FOLDS or FOLD_1.",
        "outputs": "alphagenome_<job>.json (track arrays, v2 imputation provenance, scores, gradients, embeddings), "
                   "alphagenome_<job>_summary.png (multi-panel figure — open via artifact_from_job), plus optional "
                   "_scores.tsv, _enhancers.bed, _embeddings.tsv, _ism.tsv, _ref.bedGraph, _alt.bedGraph.",
        "next": ["evo2", "cellgemma"],
        "example": {"custom_params": {"api_version": "v2", "model_version": "ALL_FOLDS", "prediction_mode": "variant",
                                      "organism": "HOMO_SAPIENS", "condition": "EFO:0002067",
                                      "variant_str": "chr22:36201698:A>C",
                                      "requested_outputs": "RNA_SEQ,DNASE,ATAC,CAGE,METHYLATION"}},
    },
    "evo2": {
        "role": "DNA/RNA foundation model",
        "summary": "Evo 2 (Arc Institute): long-context DNA/RNA generative and likelihood-scoring foundation model.",
        "use_for": ["generating novel regulatory or coding DNA sequences from a prompt",
                    "zero-shot variant effect / evolutionary fitness scoring",
                    "designing promoters, operons, or CRISPR-adjacent sequence contexts"],
        "not_for": ["protein 3D structure prediction (translate and fold with ESMFold/Boltz-2/OpenFold3 instead)"],
        "inputs": "DNA sequence prompt (ACGT) and generation/scoring parameters (num_tokens, temperature).",
        "outputs": "Generated FASTA/JSON sequences and log-likelihood scores; turn tables/plots into artifacts.",
        "next": ["alphagenome", "esmfold"],
        "example": {"sequence": "ATGCGATCG...", "custom_params": {"num_tokens": 256, "temperature": 0.7}},
    },
    "cellgemma": {
        "role": "single-cell perturbation predictor",
        "summary": "CellGemma: predicts transcriptional / gene-expression responses to genetic or chemical perturbations "
                   "across cell types.",
        "use_for": ["predicting differentially expressed genes after CRISPR knockout/activation or drug treatment",
                    "comparing perturbation signatures across cell contexts before wet-lab validation"],
        "not_for": ["structural binding affinity or experimental measurements (always label outputs as predictions)"],
        "inputs": "Prefer the direct `cellgemma_predict` tool for fast predictions, or submit via `run_model` with "
                  "perturbation + cell context parameters.",
        "outputs": "Predicted gene expression changes (logFC / top perturbed genes); summarize with make_chart / CSV artifact.",
        "next": ["alphagenome"],
        "example": {"custom_params": {"perturbation": "TP53", "cell_type": "K562"}},
    },
    "alphafold2": {
        "role": "MSA-backed monomer structure predictor",
        "summary": "AlphaFold2: high-accuracy single-chain protein structure prediction using evolutionary MSAs.",
        "use_for": ["high-accuracy monomer folding when evolutionary homologs exist",
                    "cross-checking Boltz-2 / OpenFold3 / ESMFold predictions"],
        "not_for": ["small-molecule ligand complexes (use Boltz-2 or OpenFold3)"],
        "inputs": "Protein amino-acid sequence.",
        "outputs": "Ranked PDB structures with per-residue pLDDT in B-factor and PAE metrics; open top PDB via artifact_from_job.",
        "next": ["diffdock"],
        "example": {"sequence": "<protein sequence>"},
    },
    "alphafold2-multimer": {
        "role": "protein-protein complex predictor",
        "summary": "AlphaFold2-Multimer: predicts 3D structures of multi-chain protein complexes with ipTM/pTM interface confidence.",
        "use_for": ["validating protein-protein binder interfaces alongside Boltz-2 / OpenFold3"],
        "not_for": ["small-molecule ligands (use Boltz-2 / OpenFold3)"],
        "inputs": "Multi-chain sequences (chains=[...]).",
        "outputs": "Complex PDB structures + ipTM/pTM scores; open best PDB via artifact_from_job.",
        "next": ["type-12", "proteinmpnn"],
        "example": {"chains": [{"sequence": "<target>", "molecule_type": "protein"}, {"sequence": "<binder>", "molecule_type": "protein"}]},
    },
    "boltz2-enhanced": {
        "role": "advanced co-folding & affinity predictor",
        "summary": "Boltz-2 Enhanced: extended Boltz-2 workflow for protein/nucleic-acid/ligand complexes and binding affinity.",
        "use_for": ["high-accuracy complex prediction and affinity ranking"],
        "inputs": "sequence (or a FASTA file via file_id / workspace_path) or chains=[...] + optional ligand_smiles / ligand_ccd.",
        "outputs": "mmCIF structures, ligand SDFs, confidence/ipTM/affinity metadata.",
        "next": ["diffdock"],
        "example": {"sequence": "<protein sequence>", "ligand_smiles": "<SMILES>", "custom_params": {"predict_affinity": True}},
    },
    "msa-search": {
        "role": "multiple sequence alignment generator",
        "summary": "MSA Search: builds deep multiple sequence alignments (A3M) for downstream structure predictors.",
        "use_for": ["generating reusable MSAs before AlphaFold2, Boltz-2, or OpenFold3 runs"],
        "inputs": "Protein sequence.",
        "outputs": "A3M alignment file usable as msa_input in downstream jobs.",
        "next": ["openfold3", "type-9", "alphafold2"],
        "example": {"sequence": "<protein sequence>"},
    },
    "type-5": {
        "role": "integrated fold + dock pipeline",
        "summary": "Fold+Dock Pipeline: chains structure prediction directly into DiffDock ligand docking.",
        "use_for": ["one-shot structure prediction + blind docking when no experimental PDB exists"],
        "inputs": "Protein sequence + ligand SMILES.",
        "outputs": "Predicted protein PDB + ranked docked ligand SDF poses.",
        "next": ["type-9"],
        "example": {"sequence": "<protein sequence>", "ligand_smiles": "<SMILES>"},
    },
}
# Legacy/alias model ids share curated playbooks
PLAYBOOKS["type-0"] = PLAYBOOKS["esmfold"]
PLAYBOOKS["type-2"] = PLAYBOOKS["alphafold2"]
PLAYBOOKS["type-3"] = PLAYBOOKS["diffdock"]
PLAYBOOKS["type-4"] = PLAYBOOKS["proteinmpnn"]
PLAYBOOKS["type-8"] = PLAYBOOKS["evo2"]

# Curated playbooks for self-hosted Model Library models (callable directly via run_model/run_models once deployed)
PLAYBOOKS.update({
    "ligandmpnn": {
        "role": "ligand-aware sequence designer",
        "summary": "LigandMPNN: designs protein sequences conditioned directly on small-molecule ligands, metal ions, and nucleic acids.",
        "use_for": ["designing enzyme active sites or small-molecule binding pockets without losing ligand contacts",
                    "prefer over ProteinMPNN whenever a bound ligand, cofactor, or metal ion is present in the PDB"],
        "not_for": ["de novo backbone generation (generate backbones with RFdiffusion first)"],
        "inputs": "PDB structure with bound ligand/metal (file_id) plus optional fixed residues, num_seq_per_target, temperature.",
        "reading_scores": ["Lower overall/ligand confidence loss & higher sequence recovery at pocket positions indicate tighter compatibility; always validate by co-folding with Boltz-2/Chai-1/OpenFold3."],
        "next": ["thermompnn", "type-9", "chai1", "openfold3"],
        "example": {"file_id": "<holo PDB file_id>", "custom_params": {"num_seq_per_target": 8, "temperature": 0.1}},
    },
    "thermompnn": {
        "role": "protein stability (ddG) & mutagenesis predictor",
        "summary": "ThermoMPNN: fast structure-based stability (ddG, kcal/mol) predictor and full site-saturation mutagenesis (SSM) scanner.",
        "use_for": ["identifying stabilizing point mutations (negative ddG) in natural or designed proteins",
                    "ranking ProteinMPNN / LigandMPNN candidates for thermostability before wet-lab expression"],
        "not_for": ["predicting binding affinity to small molecules (use Boltz-2 / GNINA)"],
        "inputs": "Protein PDB (file_id) and optional chain/mutations (omit mutations for full-sequence SSM scan).",
        "reading_scores": ["ddG < -0.5 kcal/mol suggests stabilizing mutations (more negative = more stabilizing); ddG > +1.0 kcal/mol is destabilizing."],
        "next": ["esmfold", "omegafold", "type-9"],
        "example": {"file_id": "<PDB file_id>", "custom_params": {"chain": "A"}},
    },
    "bioemu2": {
        "role": "biomolecular conformational ensemble & co-folding sampler",
        "summary": "BioEmu-2 (Microsoft Research): samples all-atom equilibrium conformational ensembles and co-folded complexes (proteins, nucleic acids, ligands).",
        "use_for": ["capturing protein flexibility, cryptic pockets, and multi-state conformational distributions",
                    "all-atom co-folding ensembles when static single-structure predictors miss loop or pocket motion"],
        "not_for": ["fast single-structure screening of 50+ sequences (use ESMFold/OmegaFold first)"],
        "inputs": "sequence (or multi-chain with ':' / additional_chains), optional ligand_smiles / ligand_ccd, mode ('equilibrium'|'structure'), num_samples.",
        "reading_scores": ["Inspect physicality filter pass rate, pairwise RMSD spread across MODEL frames, and cryptic pockets via P2Rank."],
        "next": ["p2rank", "gnina", "diffdock"],
        "example": {"sequence": "<protein sequence>", "custom_params": {"mode": "equilibrium", "num_samples": 8}},
    },
    "chai1": {
        "role": "biomolecular complex predictor",
        "summary": "Chai-1: open-weight multi-modal complex predictor for proteins, DNA/RNA, glycans, and small-molecule ligands.",
        "use_for": ["local self-hosted AlphaFold3-class co-folding and orthogonal cross-validation of Boltz-2 / OpenFold3 complexes",
                    "complexes containing glycans or nucleic acids"],
        "not_for": ["binding affinity regression (pair with Boltz-2 predict_affinity or GNINA)"],
        "inputs": "sequence, optional additional_chains (protein:/dna:/rna:/glycan:) and ligand_smiles.",
        "reading_scores": ["ipTM >= 0.75 and pTM >= 0.75 with low cross-model RMSD (<= 2 A vs Boltz-2) indicate high-confidence complex geometry."],
        "next": ["gnina", "diffdock", "p2rank"],
        "example": {"sequence": "<protein sequence>", "ligand_smiles": "<SMILES>"},
    },
    "alphafold3": {
        "role": "AlphaFold 3 complex predictor",
        "summary": "AlphaFold 3 (self-hosted): high-accuracy joint structure prediction of proteins, DNA, RNA, ions, and small molecules.",
        "use_for": ["gold-standard orthogonal complex structure validation (non-commercial research)"],
        "not_for": ["commercial use (non-commercial license terms apply)"],
        "inputs": "sequence, optional additional_chains, ligand_smiles / ligand_ccd, model_seeds.",
        "reading_scores": ["ranking_score >= 0.8, ipTM >= 0.75, mean pLDDT >= 80."],
        "next": ["p2rank", "gnina", "thermompnn"],
        "example": {"sequence": "<protein sequence>", "ligand_smiles": "<SMILES>"},
    },
    "protenix": {
        "role": "open AlphaFold3-class complex predictor",
        "summary": "Protenix: Apache-2.0 open reproduction of AlphaFold 3 for biomolecular complexes.",
        "use_for": ["commercial-friendly orthogonal validation of biomolecular complexes"],
        "inputs": "sequence + optional ligands / nucleic acids.",
        "next": ["gnina", "p2rank"],
        "example": {"sequence": "<protein sequence>"},
    },
    "omegafold": {
        "role": "fast MSA-free monomer structure predictor",
        "summary": "OmegaFold: single-sequence protein structure prediction without MSAs, ideal as a local drop-in alternative to ESMFold.",
        "use_for": ["fast single-sequence folding of designed proteins, antibodies, or orphan sequences lacking MSAs"],
        "not_for": ["multi-chain or ligand complexes (use Boltz-2 / Chai-1 / OpenFold3)"],
        "inputs": "sequence, optional num_cycle (1-10).",
        "reading_scores": ["Mean pLDDT >= 80 indicates confident monomer fold; compare backbone RMSD <= 2 A to target design."],
        "next": ["thermompnn", "p2rank", "foldseek", "type-9"],
        "example": {"sequence": "<protein sequence>", "custom_params": {"num_cycle": 10}},
    },
    "p2rank": {
        "role": "ligand-binding pocket predictor",
        "summary": "P2Rank: fast CPU random-forest detector of druggable small-molecule binding pockets and 3D box centers on a protein PDB.",
        "use_for": ["finding binding sites and exact (x, y, z) pocket centers BEFORE targeted docking with GNINA",
                    "identifying cryptic pockets across BioEmu-2 conformational ensemble frames"],
        "not_for": ["docking ligands directly (hand pocket coordinates to GNINA or DiffDock)"],
        "inputs": "Protein PDB (file_id).",
        "reading_scores": ["Pocket probability >= 0.5 (score > 10) indicates a strong druggable pocket; pass its center_x,center_y,center_z to GNINA."],
        "next": ["gnina", "diffdock", "type-12"],
        "example": {"file_id": "<PDB file_id>"},
    },
    "gnina": {
        "role": "CNN-scored molecular docking",
        "summary": "GNINA: physics-based docking with convolutional neural network (CNN) pose and affinity scoring.",
        "use_for": ["targeted pocket docking (using P2Rank pocket center) with both Vina kcal/mol and CNNaffinity scores",
                    "orthogonal pose & affinity validation alongside DiffDock and Boltz-2"],
        "not_for": ["raw SMILES without a 3D SDF/MOL ligand file (convert SMILES -> 3D conformer SDF with rdkit_conformers first)"],
        "inputs": "Protein PDB (file_id) + 3D ligand SDF/MOL (file_id) + optional center ('x,y,z') and size (Angstroms).",
        "reading_scores": ["CNNscore > 0.7 indicates plausible pose; higher CNNaffinity (pK units) and more negative Vina affinity (kcal/mol) indicate tighter predicted binding."],
        "next": ["admet-ai", "type-9"],
        "example": {"custom_params": {"protein": "<PDB file_id>", "ligand": "<SDF file_id>", "center": "10.2, 5.4, -3.1", "size": 22}},
    },
    "vina": {
        "role": "physics-based molecular docking",
        "summary": "AutoDock Vina: classic empirical scoring docking engine.",
        "use_for": ["fast physics-based pocket docking and cross-checking ML dockers"],
        "inputs": "Protein structure + 3D ligand + pocket box center/size.",
        "next": ["admet-ai", "type-9"],
        "example": {"custom_params": {"protein": "<PDB file_id>", "ligand": "<SDF file_id>"}},
    },
    "unimol-docking": {
        "role": "deep-learning pocket docking",
        "summary": "Uni-Mol Docking V2: SE(3)-equivariant deep-learning ligand pose predictor.",
        "use_for": ["fast pocket-guided docking"],
        "inputs": "Protein pocket PDB + ligand SMILES/SDF.",
        "next": ["admet-ai", "type-9"],
        "example": {"file_id": "<PDB file_id>", "ligand_smiles": "<SMILES>"},
    },
    "admet-ai": {
        "role": "ADMET, toxicity & DrugBank percentile predictor",
        "summary": "ADMET-AI (Chemprop v2): predicts 41 ADMET endpoints (hERG, AMES, DILI, BBB, CYP, solubility, clearance) + 11 RDKit descriptors + DrugBank percentiles.",
        "use_for": ["triaging generated molecules from REINVENT 4 / GenMol / MolMIM BEFORE expensive docking or synthesis",
                    "comparing toxicity and PK liabilities across a hit-to-lead SAR series (up to 128 molecules per call)"],
        "not_for": ["target binding potency (pair with GNINA / DiffDock / Boltz-2)"],
        "inputs": "smiles (one per line, optionally 'SMILES name') OR ligand_file (.sdf/.smi project file_id).",
        "reading_scores": ["Flag hERG / AMES / DILI / ClinTox probabilities > 0.5; check QED, Lipinski violations, PAINS/BRENK alerts, and DrugBank percentiles."],
        "next": ["gnina", "diffdock", "type-9"],
        "example": {"custom_params": {"smiles": "CC(=O)Oc1ccccc1C(=O)O aspirin\nCN1C=NC2=C1C(=O)N(C(=O)N2C)C caffeine"}},
    },
    "reinvent4": {
        "role": "multi-mode small-molecule generator",
        "summary": "REINVENT 4 (AstraZeneca): local CPU/GPU generator supporting de novo, Mol2Mol analog optimization, LibInvent R-group decoration, and LinkInvent fragment linking.",
        "use_for": ["self-hosted molecule generation, scaffold decoration, fragment linking, and analog expansion around a hit SMILES",
                    "local alternative to GenMol / MolMIM with zero cloud API keys"],
        "not_for": ["3D pocket-conditioned docking (chain outputs into ADMET-AI -> GNINA / Boltz-2)"],
        "inputs": "mode ('denovo'|'mol2mol'|'libinvent'|'linkinvent'), optional smiles / scaffold / warheads, num_molecules.",
        "reading_scores": ["Filter unique valid SMILES with ADMET-AI + rdkit_alerts/rdkit_similarity before docking."],
        "next": ["admet-ai", "gnina", "diffdock", "type-9"],
        "example": {"custom_params": {"mode": "mol2mol", "smiles": "CC(=O)Oc1ccccc1C(=O)O", "num_molecules": 32}},
    },
    "amplify": {
        "role": "protein language model embeddings & zero-shot mutation scorer",
        "summary": "AMPLIFY (120M/350M): fast CPU/GPU protein LM for mean embeddings, zero-shot mutation LLR scoring, beneficial variant scans, and sequence perplexity.",
        "use_for": ["zero-shot evolutionary fitness / beneficial mutation scanning (mode='mutate') without needing a 3D structure",
                    "ranking naturalness/perplexity of designed sequences (mode='score') or clustering families (mode='embeddings')"],
        "not_for": ["3D structural stability ddG (pair with ThermoMPNN when a PDB is available)"],
        "inputs": "sequence (or batch sequences), mode ('embeddings'|'mutate'|'score'), optional mutations (e.g. 'M1V, K2R'), top_k.",
        "reading_scores": ["Positive mutation LLR (log P(mut) - log P(wt) > 0) suggests evolutionarily favored substitutions; lower perplexity = more protein-like."],
        "next": ["esmfold", "omegafold", "thermompnn", "type-9"],
        "example": {"sequence": "<protein sequence>", "custom_params": {"mode": "mutate", "top_k": 10}},
    },
    "esm2": {
        "role": "protein sequence embeddings",
        "summary": "ESM-2: Meta protein language-model mean-pooled embeddings for clustering, similarity, and ML features.",
        "use_for": ["embedding protein families or designed libraries for downstream clustering/classification in Python"],
        "inputs": "sequence or batch sequences (one per line).",
        "next": ["amplify", "esmfold"],
        "example": {"sequence": "<protein sequence>"},
    },
    "prott5": {
        "role": "ProtT5-XL protein embeddings",
        "summary": "ProtT5-XL: Rostlab encoder embeddings for protein functional annotation and similarity.",
        "use_for": ["high-dimensional protein embeddings complementary to ESM-2 / AMPLIFY"],
        "inputs": "sequence or batch sequences.",
        "next": ["foldseek", "esmfold"],
        "example": {"sequence": "<protein sequence>"},
    },
    "prostt5": {
        "role": "sequence <-> 3Di structure-token translator & inverse folder",
        "summary": "ProstT5: translates protein amino-acid sequences directly into Foldseek 3Di structural tokens (and inverse-folds 3Di -> AA).",
        "use_for": ["ultra-fast Foldseek remote homology searches directly from sequence WITHOUT running a 3D fold first",
                    "3Di-based inverse folding and structure-aware embeddings"],
        "inputs": "sequence + translation direction / mode.",
        "next": ["foldseek", "esmfold", "omegafold"],
        "example": {"sequence": "<protein sequence>"},
    },
    "foldseek": {
        "role": "fast 3D structural homology search",
        "summary": "Foldseek: ultra-fast 3D structural alignment and remote homolog search across PDB / AlphaFold DB.",
        "use_for": ["finding structural homologs, fold novelty checks for de novo RFdiffusion designs, and remote functional annotation"],
        "inputs": "Protein PDB (file_id) or 3Di tokens from ProstT5.",
        "reading_scores": ["TM-score >= 0.5 indicates same fold; low TM-score (< 0.4) confirms genuine fold novelty for de novo designs."],
        "next": ["esm2", "alphafold2", "proteinmpnn"],
        "example": {"file_id": "<PDB file_id>"},
    },
    "chemberta": {
        "role": "small-molecule SMILES embeddings",
        "summary": "ChemBERTa-2: fast chemical language-model embeddings from SMILES for clustering, diversity, and QSAR.",
        "use_for": ["embedding up to 64 molecules per call for chemical space clustering or similarity analysis"],
        "inputs": "smiles (one per line, up to 64).",
        "next": ["admet-ai", "reinvent4"],
        "example": {"custom_params": {"smiles": "CC(=O)Oc1ccccc1C(=O)O\nCN1C=NC2=C1C(=O)N(C(=O)N2C)C"}},
    },
    "dnabert2": {
        "role": "DNA language-model embeddings",
        "summary": "DNABERT-2 (117M): fast BPE-tokenized DNA sequence embeddings for regulatory element clustering and classification.",
        "use_for": ["embedding DNA sequences/promoters/enhancers locally on CPU/GPU"],
        "inputs": "sequence or batch DNA sequences (up to 16).",
        "next": ["alphagenome", "evo2"],
        "example": {"sequence": "ATGGCGTACGTTAGC"},
    },
    "nucleotide-transformer": {
        "role": "multi-species genomic embeddings",
        "summary": "Nucleotide Transformer v2: multi-species genomic LM embeddings (non-commercial research).",
        "use_for": ["cross-species genomic sequence embeddings and promoter/enhancer feature extraction"],
        "inputs": "sequence or batch DNA sequences.",
        "next": ["alphagenome", "evo2"],
        "example": {"sequence": "ATGGCGTACGTTAGC"},
    },
    "segmentnt": {
        "role": "per-base DNA annotation",
        "summary": "SegmentNT: labels every base of a DNA sequence with 14 genomic elements (gene, exon, intron, UTRs, splice "
                   "sites, promoters, enhancers, CTCF sites, polyA signals) as probabilities plus called segments (non-commercial research).",
        "use_for": ["finding exons, splice sites and regulatory elements in a gene region before variant or design work"],
        "inputs": "one DNA sequence of A, C, G, T (no N), up to 12,000 bases on CPU and 30,000 on a GPU; optional threshold and min_length.",
        "next": ["alphagenome", "evo2"],
        "example": {"sequence": "ATGGCGTACGTTAGC"},
    },
    "protgpt2": {
        "role": "de novo protein sequence generator",
        "summary": "ProtGPT2: autoregressive protein language model generating novel natural-like protein sequences.",
        "use_for": ["unconditioned or prompt-conditioned de novo protein sequence generation before folding with ESMFold/OmegaFold"],
        "inputs": "optional seed prompt + num_sequences / max_length.",
        "next": ["amplify", "esmfold", "omegafold", "foldseek"],
        "example": {"custom_params": {"prompt": "MKT", "num_sequences": 5}},
    },
})

# What to run when a recipe's preferred model is switched off or not deployed on this installation.
FALLBACKS: dict[str, tuple[str, ...]] = {
    "esmfold": ("omegafold", "openfold3", "type-9", "chai1"),
    "omegafold": ("esmfold", "openfold3", "type-9", "chai1"),
    "openfold3": ("type-9", "chai1", "alphafold3", "bioemu2"),
    "type-9": ("openfold3", "chai1", "alphafold3", "bioemu2"),
    "chai1": ("type-9", "openfold3", "alphafold3", "bioemu2"),
    "alphafold3": ("type-9", "openfold3", "chai1"),
    "bioemu2": ("type-9", "chai1", "openfold3"),
    "proteinmpnn": ("ligandmpnn",),
    "ligandmpnn": ("proteinmpnn",),
    "diffdock": ("gnina", "type-9", "type-5"),
    "gnina": ("diffdock", "type-9"),
    "genmol": ("reinvent4", "molmim"),
    "molmim": ("reinvent4", "genmol"),
    "reinvent4": ("genmol", "molmim"),
    "thermompnn": ("amplify", "proteinmpnn"),
    "amplify": ("thermompnn", "esm2"),
    "esm2": ("amplify", "prott5"),
    "prostt5": ("esmfold", "omegafold"),
    "dnabert2": ("nucleotide-transformer", "evo2"),
}

# Legacy id aliases (old NIM "-re" ids and retired type-N ids) resolve to the canonical playbooks.
for _legacy, _canon in (
    ("type-0", "esmfold"), ("esmfold-re", "esmfold"),
    ("type-2", "alphafold2"), ("alphafold2-re", "alphafold2"), ("alphafold2-re-multimer", "alphafold2"),
    ("type-3", "diffdock"), ("diffdock-re", "diffdock"),
    ("type-4", "proteinmpnn"), ("proteinmpnn-re", "proteinmpnn"),
):
    if _canon in PLAYBOOKS:
        PLAYBOOKS.setdefault(_legacy, PLAYBOOKS[_canon])

for _legacy, _canon in (
    ("type-0", "esmfold"), ("esmfold-re", "esmfold"),
    ("type-2", "alphafold2"), ("alphafold2-re", "alphafold2"), ("alphafold2-re-multimer", "alphafold2"),
    ("type-3", "diffdock"), ("diffdock-re", "diffdock"),
    ("type-4", "proteinmpnn"), ("proteinmpnn-re", "proteinmpnn"),
):
    if _canon in FALLBACKS:
        FALLBACKS.setdefault(_legacy, FALLBACKS[_canon])


RECIPES: dict[str, dict[str, Any]] = {
    "protein_binder": {
        "title": "De novo binder to a protein target",
        "when": "The target is a protein (or a protein region) and you want a new protein that binds it.",
        "stages": [
            {"id": "target", "do": "Get the target structure (database_import pdb / alphafold_entry), pick the epitope "
                                    "with structure_summary and structure_contacts, choose 3-6 hotspot residues.",
             "tools": ["pdb_entry", "database_import", "structure_summary", "structure_contacts"]},
            {"id": "backbones", "model": "type-12",
             "do": "check_model_run then run_model: contigs '<target range>/0 70-100', hotspot_res, num_designs 8, "
                   "diffusion_steps 50. Wait with wait_for_job.",
             "gate": "Designs are plausible if the binder chain is compact and touches the hotspots "
                     "(structure_contacts)."},
            {"id": "sequences", "model": "proteinmpnn",
             "do": "run_models over the best designs: source_job_id + source_artifact '<job>_design_<i>.pdb', "
                   "design_chains = the binder chain, num_seq_per_target 8, sampling_temp 0.2.",
             "gate": "Keep sequences with the best (lowest) score per design."},
            {"id": "screen", "model": "esmfold",
             "do": "Optional fast screen: run_models with the binder sequences (source_job_id of the MPNN job, "
                   "fasta_chain = binder chain). Keep mean pLDDT >= 80."},
            {"id": "validate", "model": "type-9",
             "do": "run_models: co-fold target + binder (chains=[target, binder]). Rank with job_scores by iptm.",
             "gate": "ipTM >= 0.7 and binder RMSD to the RFdiffusion design <= 2 A (structure_compare)."},
            {"id": "report", "do": "Table of the top 3-5 designs (job ids, scores), caveats, and the experimental "
                                    "validation they still need. journal_add the decision."},
        ],
    },
    "small_molecule_binder": {
        "title": "A protein that binds a small molecule (for example aspirin)",
        "when": "The partner is a small molecule. The NIM RFdiffusion cannot condition on a ligand, so the pocket "
                "has to come from a natural template and be re-validated by co-folding.",
        "stages": [
            {"id": "ligand", "do": "validate_ligand on the SMILES; pubchem_compound for the record; keep the SMILES for "
                                   "every later stage.", "tools": ["validate_ligand", "pubchem_compound"]},
            {"id": "template", "do": "Find ligand-bound structures: pdb_search '<ligand name>', pdb_entry, "
                                     "database_import. Pick the best resolution, list the ligand with "
                                     "structure_ligands and the pocket with structure_contacts (these are the pocket "
                                     "residues to preserve).",
             "tools": ["pdb_search", "pdb_entry", "database_import", "structure_ligands", "structure_contacts"]},
            {"id": "route", "do": "Choose A or B and say which: "
                                   "A) redesign the natural scaffold: proteinmpnn on the template chain "
                                   "(ligand stripped) with num_seq_per_target 16-32, sampling_temp 0.2-0.3, then patch "
                                   "the native pocket residues back into each sequence (python or ws_edit). "
                                   "B) new scaffolds around the pocket: type-12 motif scaffolding that keeps the pocket "
                                   "residues as motif segments (contigs like '20-40/A28-31/10-20/A49-52/20-40'), then "
                                   "proteinmpnn, then patch the motif residues back."},
            {"id": "validate", "model": "type-9",
             "do": "run_models: sequence + ligand_smiles, predict_affinity true, diffusion_samples 3. job_scores by "
                   "iptm.",
             "gate": "Complex confidence >= 0.8, ligand ipTM >= 0.7, backbone RMSD to the design <= 2 A and the "
                     "ligand sits in the intended pocket (structure_contacts: pocket residues within 4 A, no clashes)."},
            {"id": "pose_check", "model": "diffdock",
             "do": "Dock the ligand into the best 3-5 predicted protein structures (the Boltz-2 output). Agreement "
                   "with the Boltz-2 pose within 2 A is a consensus."},
            {"id": "report", "do": "Rank, say plainly these are predictions, and what an assay would need "
                                    "(expression, ITC/SPR/thermal shift with the ligand)."},
        ],
    },
    "motif_scaffold": {
        "title": "Scaffold a functional motif",
        "when": "A few residues (active site, epitope, binding loop) must be kept in a new protein.",
        "stages": [
            {"id": "motif", "do": "Import the structure, list the motif residues (structure_contacts, "
                                  "structure_summary) and write the contigs."},
            {"id": "backbones", "model": "type-12", "do": "contigs '<new>/<motif>/<new>', num_designs 8."},
            {"id": "sequences", "model": "proteinmpnn", "do": "Design sequences, then patch the motif residues back."},
            {"id": "validate", "model": "esmfold",
             "do": "Fold the sequences; keep pLDDT >= 80 and motif RMSD <= 1 A (structure_compare) to the original."},
        ],
    },
    "sequence_redesign": {
        "title": "Redesign the sequence of a known structure",
        "when": "Improve solubility or stability or diversify a sequence while keeping the fold.",
        "stages": [
            {"id": "design", "model": "proteinmpnn", "do": "num_seq_per_target 16, use_soluble_model if wanted."},
            {"id": "screen", "model": "esmfold", "do": "Fold every sequence; keep pLDDT >= 80."},
            {"id": "compare", "do": "structure_compare each prediction with the original (RMSD <= 2 A)."},
        ],
    },
    "ligand_screening": {
        "title": "Find or improve a ligand for a known protein",
        "when": "The protein is fixed and the molecule is open.",
        "stages": [
            {"id": "generate", "model": "genmol", "do": "Or molmim from a hit's SMILES: 20-50 candidates."},
            {"id": "filter", "do": "admet_lipinski_profile; drop molecules outside drug-like ranges; "
                                   "molecule_similarity to the seed."},
            {"id": "dock", "model": "diffdock", "do": "run_models over the shortlist (ligand_smiles each)."},
            {"id": "affinity", "model": "type-9",
             "do": "run_models with predict_affinity true for the best poses; job_scores by affinity."},
        ],
    },
    "structure_validation": {
        "title": "Validate a predicted or designed structure",
        "when": "You have a sequence and want to know if it folds and is consistent across predictors.",
        "stages": [
            {"id": "fold", "model": "esmfold", "do": "Quick pLDDT."},
            {"id": "cofold", "model": "type-9", "do": "Boltz-2 (with the ligand if there is one)."},
            {"id": "second", "model": "openfold3", "do": "Independent second prediction."},
            {"id": "compare", "do": "structure_compare between the predictions; agreement within 2 A is a good sign."},
            {"id": "visualize", "do": "Open the best structure in the side frame with artifact_from_job and record scores in journal_add / graph_upsert."},
        ],
    },
    "genomic_variant_effect": {
        "title": "Regulatory genomics & variant effect analysis",
        "when": "Evaluating a promoter, enhancer, non-coding variant, or splice site across functional genomics modalities.",
        "stages": [
            {"id": "context", "do": "Delegate parallel subagents: ensembl_lookup / clinvar_search for locus & variant records + paper_search for prior functional studies.",
             "tools": ["delegate_parallel", "ensembl_lookup", "clinvar_search", "paper_search"]},
            {"id": "predict", "model": "alphagenome",
             "do": "check_model_run then run_model on alphagenome (AlphaGenome 2 v2 default; pass condition CURIE(s) and mode: variant, interval, gradients, ism, sequence, or encode_cells). Wait with wait_for_job."},
            {"id": "visualize", "do": "Open alphagenome_<job>_summary.png directly with artifact_from_job and summarize peak modalities/deltas, imputation provenance, or called enhancers in a Markdown/CSV artifact."},
            {"id": "persist", "do": "Record locus/variant relationships in graph_upsert and conclusions in journal_add."},
        ],
    },
    "perturbation_analysis": {
        "title": "Single-cell perturbation & pathway response",
        "when": "Predicting transcriptional responses to a gene knockout/activation or compound perturbation.",
        "stages": [
            {"id": "background", "do": "Delegate parallel subagents: opentargets_search / reactome_lookup / string_interactions for pathway context + literature.",
             "tools": ["delegate_parallel", "opentargets_search", "reactome_lookup", "string_interactions"]},
            {"id": "predict", "model": "cellgemma",
             "do": "Run cellgemma_predict (or run_model cellgemma) for the target perturbation and cell context."},
            {"id": "visualize", "do": "Turn top up/down-regulated genes into a CSV artifact + SVG bar chart via make_chart."},
            {"id": "persist", "do": "Link perturbation -> target genes/pathways in graph_upsert with prediction caveats, and log in journal_add."},
        ],
    },
    "dna_sequence_design": {
        "title": "Generative DNA / regulatory sequence design",
        "when": "Generating or optimizing DNA sequences with Evo 2 and verifying regulatory activity with AlphaGenome 2.",
        "stages": [
            {"id": "generate", "model": "evo2",
             "do": "check_model_run then run_model on evo2 with the seed DNA sequence; wait with wait_for_job."},
            {"id": "screen", "model": "alphagenome",
             "do": "Evaluate top generated candidates on alphagenome (v2 sequence Ref vs Alt comparison) to inspect predicted RNA-seq/DNase/ATAC/CAGE/Methylation tracks."},
            {"id": "visualize", "do": "Create a comparison table + open summary plots via artifact_from_job / make_chart; persist candidates via graph_upsert."},
        ],
    },
    "ligand_aware_design": {
        "title": "Ligand-aware pocket & enzyme sequence design",
        "when": "Redesigning or stabilizing a protein around a bound small molecule, cofactor, or metal ion.",
        "stages": [
            {"id": "pocket", "model": "p2rank",
             "do": "Identify druggable binding pockets on the target PDB (or use structure_ligands + structure_contacts if holo)."},
            {"id": "design", "model": "ligandmpnn",
             "do": "Run ligandmpnn directly on the holo PDB (preserving ligand/metal contacts); falls back to proteinmpnn + fasta_patch if not deployed."},
            {"id": "stability", "model": "thermompnn",
             "do": "Score stability (ddG) of top designed backbones/mutations (or zero-shot fitness via amplify)."},
            {"id": "cofold", "model": "type-9",
             "do": "Co-fold top sequences with ligand_smiles (predict_affinity=true) and rank via job_scores (ipTM, confidence, affinity)."},
            {"id": "dock_check", "model": "gnina",
             "do": "Orthogonal pose & affinity check with GNINA (or diffdock) at the pocket center; confirm <= 2 A consensus RMSD."},
        ],
    },
    "stability_optimization": {
        "title": "Protein thermostability & fitness engineering",
        "when": "Finding stabilizing point mutations or improving expression/fitness of an existing or designed protein.",
        "stages": [
            {"id": "structure_scan", "model": "thermompnn",
             "do": "Run full site-saturation mutagenesis (SSM) on the protein PDB to find mutations with ddG < -0.5 kcal/mol."},
            {"id": "evolutionary_scan", "model": "amplify",
             "do": "Cross-check top candidates with AMPLIFY zero-shot mutation LLR (mode='mutate') to avoid evolutionarily deleterious substitutions."},
            {"id": "refold", "model": "esmfold",
             "do": "Refold combined multi-mutant candidates (or use omegafold / type-9) and verify pLDDT >= 85 and backbone RMSD <= 1.5 A via structure_compare."},
            {"id": "report", "do": "Deliver ranked mutation table CSV + 3D structure artifact and record winning variants in journal_add / graph_upsert."},
        ],
    },
    "hit_to_lead_admet": {
        "title": "Small-molecule hit-to-lead optimization with ADMET triage",
        "when": "Expanding a hit compound into safe, drug-like analogs with predicted target affinity.",
        "stages": [
            {"id": "generate", "model": "reinvent4",
             "do": "Generate 30-60 analogs (Mol2Mol / LibInvent / LinkInvent) or use genmol / molmim around the seed SMILES."},
            {"id": "admet", "model": "admet-ai",
             "do": "Score all candidates in one batch with ADMET-AI (41 ADMET endpoints + DrugBank percentiles + PAINS/BRENK); filter out hERG/AMES/DILI flags."},
            {"id": "pocket", "model": "p2rank",
             "do": "Locate the receptor binding pocket center (x, y, z) on the target PDB."},
            {"id": "dock", "model": "gnina",
             "do": "Dock filtered top candidates (convert SMILES -> 3D SDF via rdkit_conformers for GNINA, or use diffdock directly from SMILES)."},
            {"id": "affinity", "model": "type-9",
             "do": "Co-fold top docked hits with Boltz-2 (predict_affinity=true) and rank by consensus CNNaffinity + Boltz-2 affinity via job_scores."},
        ],
    },
    "conformational_ensemble": {
        "title": "Conformational ensemble & cryptic pocket discovery",
        "when": "Investigating protein flexibility, allostery, or cryptic ligand pockets missed by static crystal structures.",
        "stages": [
            {"id": "sample", "model": "bioemu2",
             "do": "Sample an all-atom equilibrium conformational ensemble (mode='equilibrium', num_samples=16-32) with physicality filtering."},
            {"id": "pockets", "model": "p2rank",
             "do": "Run P2Rank across representative ensemble frames to detect transient / cryptic pockets absent in the static apo structure."},
            {"id": "dock", "model": "gnina",
             "do": "Dock candidate ligands into the open-pocket ensemble frame (or diffdock / type-9) and compare binding geometry."},
        ],
    },
    "protein_homolog_search": {
        "title": "Structure-based remote homology & fold novelty check",
        "when": "Annotating an uncharacterized sequence or checking whether a de novo design has structural homologs.",
        "stages": [
            {"id": "tokenize_or_fold", "model": "prostt5",
             "do": "Translate sequence directly to Foldseek 3Di tokens (fast) or fold 3D structure with esmfold / omegafold."},
            {"id": "search", "model": "foldseek",
             "do": "Search structural databases for remote homologs (TM-score >= 0.5 = shared fold; < 0.4 = novel fold)."},
            {"id": "embed", "model": "esm2",
             "do": "Optional: embed hits with esm2 / amplify for family clustering and functional transfer analysis."},
        ],
    },
    "regulatory_enhancer_mapping": {
        "title": "AlphaGenome 2 enhancer-to-gene, motif & perturbation mapping",
        "when": "Mapping cis-regulatory enhancers controlling a gene, discovering TF motifs, and predicting downstream transcriptional impact.",
        "stages": [
            {"id": "locus", "do": "Resolve target Ensembl gene ID and disease variants with ensembl_lookup / clinvar_search + literature.",
             "tools": ["delegate_parallel", "ensembl_lookup", "clinvar_search", "paper_search"]},
            {"id": "e2g", "model": "alphagenome",
             "do": "Run AlphaGenome 2 prediction_mode='gradients' on the target Ensembl gene_id + relevant biosample condition(s) to call candidate enhancers (_enhancers.bed)."},
            {"id": "motif_and_var", "model": "alphagenome",
             "do": "Run prediction_mode='ism' over the top enhancer summit and/or prediction_mode='variant' on candidate variants with RNA_SEQ,DNASE,ATAC,CAGE,METHYLATION."},
            {"id": "perturbation", "model": "cellgemma",
             "do": "Predict downstream single-cell transcriptional response to perturbing the target gene via cellgemma_predict (or design CRISPRi guides with crispr_*)."},
            {"id": "report", "do": "Surface AlphaGenome 2 summary PNGs & BED/TSV tables via artifact_from_job and persist enhancer -> gene -> pathway links in graph_upsert."},
        ],
    },
}


# ---------------------------------------------------------------------------
# readiness: what "online" means for a model
# ---------------------------------------------------------------------------
def _nvidia_key_state(ctx: ToolContext) -> bool:
    try:
        from ..helpers.model_providers import resolve_nvidia_api_key

        return bool(resolve_nvidia_api_key(user_id=ctx.user_id, db=ctx.db))
    except Exception:  # noqa: BLE001 - never break a turn over a status line
        try:
            ctx.db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return bool(os.environ.get("NVIDIA_API_KEY"))


def _alphagenome_key_state(ctx: ToolContext) -> bool:
    try:
        from ..helpers.model_providers import resolve_alphagenome_api_key

        return bool(resolve_alphagenome_api_key(user_id=ctx.user_id, db=ctx.db))
    except Exception:  # noqa: BLE001
        try:
            ctx.db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return bool(os.environ.get("ALPHAGENOME_API_KEY") or os.environ.get("ALPHA_GENOME_API_KEY"))


def _provider_key_info(ctx: ToolContext, provider_id: str) -> dict:
    """Masked key status for a provider (presence/source/health only; never key material)."""
    try:
        from ..helpers.model_providers import provider_key_status

        return provider_key_status(ctx.db, provider_id, user_id=ctx.user_id)
    except Exception:  # noqa: BLE001
        try:
            ctx.db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {"has_key": False, "key_source": "none", "key_hint": "", "working": None, "status": "unknown"}


def _endpoint_for(model_id: str) -> tuple[str, str]:
    """``(kind, host)``: where a built-in model's requests go – ``nvidia_cloud``, ``google_cloud``, ``self_hosted`` or ``unknown``."""
    if model_id == "alphagenome":
        try:
            from production.alphagenome_worker import current_alphagenome_api_url, is_google_alphagenome_url

            url = current_alphagenome_api_url()
            host = re.sub(r"^https?://", "", url).split("/")[0]
            return ("google_cloud" if is_google_alphagenome_url(url) else "self_hosted"), host
        except Exception:  # noqa: BLE001
            return "google_cloud", "gdmscience.googleapis.com"
    try:
        from ..helpers.nim_endpoints import is_nvidia_url, live_nim_url
        from ..helpers.worker_runtime import NIM_ENDPOINT_MAP, NIM_ENDPOINT_URLS

        key = NIM_ENDPOINT_MAP.get(model_id)
        if not key:
            return "unknown", ""
        url = live_nim_url((model_id,), "", NIM_ENDPOINT_URLS[key])
        host = re.sub(r"^https?://", "", url).split("/")[0]
        return ("nvidia_cloud" if is_nvidia_url(url) else "self_hosted"), host
    except Exception:  # noqa: BLE001
        return "unknown", ""


def _access(ctx: ToolContext):
    """This user's model access rules (read once per tool context); None when they cannot be read at all."""
    from ..helpers import model_access

    cached = ctx.__dict__.get("_model_access")
    if cached is None:
        try:
            cached = model_access.Access(ctx.db, ctx.user_id)
        except Exception:  # noqa: BLE001 - the submission path checks again and refuses
            return None
        ctx.__dict__["_model_access"] = cached
    return cached


def execution_info(ctx: ToolContext, model: dict, *, key_present: bool | None = None) -> dict:
    """How (and whether) a built-in model can run right now.

    ``model`` should already carry the runtime fields from ``apply_runtime_status_to_models``.
    A model with no worker runs inside the Phonos server against its NIM endpoint, so a missing worker is
    reported as ``mode: in_process`` and only a missing key / inactive model makes it not ready.
    """
    model_id = str(model.get("id") or "")
    name = model.get("short_name") or model.get("name") or model_id
    workers = int(model.get("worker_count") or 0)
    # The submission path accepts a model when the admin switches (model_overrides) say active+visible and the
    # catalog says available; worker_count is not part of that decision.
    switched_on = True
    try:
        from model_overrides import get_model_state

        switched_on = all(get_model_state(ctx.db, model_id))
    except Exception:  # noqa: BLE001 - fall back to the catalog flags
        switched_on = model.get("is_active") is not False
        try:
            ctx.db.rollback()
        except Exception:  # noqa: BLE001
            pass
    active = switched_on and not bool(model.get("retired")) and bool(model.get("available", True))
    kind, host = _endpoint_for(model_id)
    info: dict[str, Any] = {
        "mode": "unavailable", "endpoint": kind, "endpoint_host": host, "workers": workers,
        "worker_runtime_status": model.get("runtime_status"), "ready": False, "note": "",
    }
    access = _access(ctx)
    if access is not None and not access.allowed(model_id):
        info["note"] = (f"a lab administrator has not enabled {name} for this user. Do not work around it; use a "
                        "model that is ready or tell the user to ask an administrator.")
        return info
    if not active:
        reason = model.get("offline_reason") or "the model is switched off or retired"
        info["note"] = f"{name} is not active: {reason}."
        if model.get("replacement"):
            info["note"] += f" Replacement: {model['replacement']}."
        return info
    if workers <= 0:
        # A self-hosted model needs a running deployment or an explicitly configured URL,
        # even when its config still says is_active: True (e.g. CellGemma with no container).
        try:
            from ..helpers.model_deploy import deployment_for_builtin, deployment_running
            from ..helpers.model_location import has_configured_endpoint, resolve_run_location

            location = resolve_run_location(dict(model, worker_count=0))
            if str((location or {}).get("kind") or "") in ("local-container", "lan", "self-hosted"):
                deployment = deployment_for_builtin(ctx.db, model_id)
                if not (deployment_running(deployment) or has_configured_endpoint(model_id)):
                    info["note"] = (
                        f"{name} is self-hosted but no deployment is running and no endpoint is configured."
                    )
                    return info
        except Exception:  # noqa: BLE001 - a readiness probe must never break a turn
            try:
                ctx.db.rollback()
            except Exception:  # noqa: BLE001
                pass
    try:
        from ..helpers.inprocess_runner import RUNNERS, should_run_in_process

        in_process = model_id in RUNNERS and should_run_in_process(model_id)
    except Exception:  # noqa: BLE001
        in_process = False
    if workers > 0:
        info["mode"] = "worker"
    elif model.get("runtime_managed"):
        info["note"] = f"{name} is runtime-managed: it only runs while a worker for it is online, and none is."
        return info
    elif in_process:
        info["mode"] = "in_process"
    else:
        info["note"] = (f"{name} has no live worker and the server cannot run it itself "
                        "(PHONOS_INPROCESS_JOBS is off or no runner exists); a job would wait for a worker.")
        return info
    if kind == "nvidia_cloud":
        kstatus = _provider_key_info(ctx, "nvidia-nim")
        has_key = _nvidia_key_state(ctx) if key_present is None else key_present
        info["has_key"] = has_key
        info["key_source"] = kstatus.get("key_source")
        info["key_hint"] = kstatus.get("key_hint")
        info["working"] = kstatus.get("working")
        info["key_status"] = kstatus.get("status")
        if not has_key:
            info["note"] = ("It calls NVIDIA's cloud NIM and no NVIDIA API key is configured "
                            "(Server Settings -> API keys); every NVIDIA-hosted model fails the same way.")
            return info
        if kstatus.get("working") is False:
            info["note"] = ("NVIDIA NIM key is configured but its last connection test failed; re-test it in "
                            "Server Settings -> API keys before relying on this model.")
    elif kind == "google_cloud":
        kstatus = _provider_key_info(ctx, "alphagenome")
        has_ag_key = _alphagenome_key_state(ctx)
        info["has_key"] = has_ag_key
        info["key_source"] = kstatus.get("key_source")
        info["key_hint"] = kstatus.get("key_hint")
        info["working"] = kstatus.get("working")
        info["key_status"] = kstatus.get("status")
        if not has_ag_key:
            info["note"] = ("It calls Google DeepMind's AlphaGenome 2 API and no AlphaGenome API key is configured "
                            "(Server Settings -> API keys), or deploy the self-hosted container in Model Library.")
            return info
        if kstatus.get("working") is False:
            info["note"] = ("AlphaGenome 2 key is configured but its last connection test failed; re-test it in "
                            "Server Settings -> API keys or deploy the self-hosted container.")
    info["ready"] = True
    where = {
        "nvidia_cloud": "NVIDIA's cloud NIM",
        "google_cloud": "Google DeepMind's AlphaGenome 2 API",
        "self_hosted": f"the self-hosted endpoint at {host}" if host else "the self-hosted container",
    }.get(kind, "its endpoint")
    info["note"] = (f"Runs on a worker and calls {where}." if info["mode"] == "worker" else
                    f"No worker is needed: the Phonos server runs the job itself and calls {where}. "
                    "worker_count 0 is normal here.")
    return info


def fleet_rows(ctx: ToolContext) -> list[dict]:
    """Every built-in model with its readiness (one runtime lookup for all)."""
    from ..helpers.worker_runtime import apply_runtime_status_to_models

    try:
        models = apply_runtime_status_to_models(_model_defs())
    except Exception:  # noqa: BLE001 - Redis down: fall back to the catalog
        models = _model_defs()
    key = None
    rows = []
    for item in models:
        if item.get("retired"):
            continue
        if key is None and _endpoint_for(str(item.get("id")))[0] == "nvidia_cloud":
            key = _nvidia_key_state(ctx)
        rows.append({"model": item, "exec": execution_info(ctx, item, key_present=key)})
    access = _access(ctx)
    if access is not None and access.active:
        rows.sort(key=lambda row: access.rank(row["model"].get("id")))
        for row in rows:
            row["preferred"] = access.rank(row["model"].get("id")) == 0
    return rows


def fleet_block(ctx: ToolContext) -> str:
    """Live, actionable Model Fleet section for the system prompt (built-in + deployed Model Library + Custom BYOM)."""
    try:
        rows = fleet_rows(ctx)
    except Exception:  # noqa: BLE001
        return ""
    lines = [
        "Model fleet (live). 'ready' = a job submitted right now will run (built-in models run in the server "
        "without workers; worker_count 0 is normal). Both built-in AND deployed Model Library / custom BYOM models "
        "run directly via model_guide -> check_model_run -> run_model / run_models (up to 8 parallel):",
    ]
    ready_lines: list[str] = []
    unready_lines: list[str] = []
    for row in rows:
        item, state = row["model"], row["exec"]
        if not state["ready"] and item.get("is_active") is False and not item.get("available", True):
            continue  # hidden placeholder models are not worth a line
        mid = str(item.get("id") or "")
        play = PLAYBOOKS.get(mid, {})
        role = play.get("role") or str(item.get("task") or "").replace("_", " ")
        if state["ready"]:
            loc_tag = f"{state['mode']}, {state['endpoint']}" if state.get("endpoint") else state["mode"]
            pref = "; preferred by this lab, choose it over equivalents" if row.get("preferred") else ""
            label = item.get("short_name") or item.get("name") or mid
            ready_lines.append(f"- {mid} {label}: {role}; ready ({loc_tag}){pref}")
        else:
            short_reason = (state.get("note") or "unavailable").split(".")[0]
            label = item.get("short_name") or item.get("name") or mid
            unready_lines.append(f"- {mid} {label}: {role}; NOT READY ({short_reason})")

    # Surface active deployed self-hosted Model Library & Custom BYOM models as first-class runnable entries
    deployed_lib_ids: set[str] = set()
    try:
        from . import model_tools

        customs = model_tools.accessible_custom_models(ctx, include_inactive=False)
        for m in customs[:18]:
            lid = str(m.get("library_id") or "").strip().lower()
            aid = str(m.get("agent_model_id") or m.get("model_id") or m.get("id") or "")
            mname = str(m.get("model_name") or m.get("name") or aid)
            runs_kind = str((m.get("runs_on") or {}).get("kind") or m.get("endpoint_mode") or "custom")
            play = PLAYBOOKS.get(lid, {})
            role = play.get("role") or (m.get("model_description") or "custom bio-model")[:80]
            if lid:
                deployed_lib_ids.add(lid)
                ready_lines.append(f"- {lid} {mname} ({aid}): {role}; ready ({runs_kind}, self-hosted library)")
            else:
                ready_lines.append(f"- {aid} ({mname}): {role}; ready ({runs_kind}, custom BYOM)")
    except Exception:  # noqa: BLE001
        pass

    try:
        from ..helpers.model_providers import provider_key_status

        key_bits = []
        for pid, label in (("nvidia-nim", "NVIDIA NIM"), ("alphagenome", "AlphaGenome 2")):
            st = provider_key_status(ctx.db, pid, user_id=ctx.user_id)
            hint = f", hint {st['key_hint']}" if st.get("key_hint") else ""
            key_bits.append(f"{label}: {st.get('status')} (source={st.get('key_source')}{hint})")
        lines.append("Provider key health (presence/source/masked hint only; never print or request keys): "
                     + "; ".join(key_bits) + ".")
    except Exception:  # noqa: BLE001
        pass

    lines.extend(ready_lines)
    if unready_lines:
        lines.append("Built-in models not currently ready:")
        lines.extend(unready_lines[:10])

    # Surface deployed containers & deployable Model Library models grouped by category
    try:
        from ..helpers import model_catalog as cat
        from ..helpers import model_deploy as dep

        entries = cat.public_catalog()
        deployments = dep.list_deployments(ctx.db)
        deployed_names: list[str] = []
        by_cat: dict[str, list[str]] = {}
        for entry in entries:
            eid = str(entry.get("id") or "")
            rec = deployments.get(eid)
            if rec and rec.get("status") not in ("failed", "missing"):
                deployed_names.append(f"{eid} ({entry.get('name')}: {rec.get('status')})")
            elif entry.get("deployable") and eid not in deployed_lib_ids and not (entry.get("builtin_ids") or []):
                cname = str(entry.get("category") or "other")
                by_cat.setdefault(cname, []).append(eid)
        if deployed_names:
            lines.append("Deployed local Model Library containers: " + ", ".join(deployed_names[:20]) + ".")
        if by_cat:
            grouped = "; ".join(f"{c}: {', '.join(ids[:6])}" for c, ids in sorted(by_cat.items()))
            lines.append(
                f"Deployable Model Library ({len(entries)} catalog models; call recommend_model / list_model_library / "
                f"model_guide; admins can deploy via deploy_library_model): {grouped}."
            )
    except Exception:  # noqa: BLE001
        pass

    return "\n".join(lines) + "\n" if len(lines) > 1 else ""


# ---------------------------------------------------------------------------
# model_guide / design_recipe
# ---------------------------------------------------------------------------
def _field_view(field: dict) -> dict:
    view = {"name": field.get("name"), "type": field.get("type"), "required": bool(field.get("required")),
            "default": field.get("default"), "help": field.get("help")}
    if field.get("min") is not None or field.get("max") is not None:
        view["min"], view["max"] = field.get("min"), field.get("max")
    options = [o.get("value") for o in (field.get("options") or []) if isinstance(o, dict)]
    if options:
        view["options"] = options[:30]
    return view


def model_guide(ctx: ToolContext, args: dict) -> dict:
    query = str(args.get("model_id") or "").strip()
    if not query:
        rows = fleet_rows(ctx)
        lib_models = []
        try:
            from ..helpers import model_catalog as cat
            from ..helpers import model_deploy as dep

            deployments = dep.list_deployments(ctx.db)
            for entry in cat.public_catalog():
                eid = str(entry.get("id") or "")
                rec = deployments.get(eid)
                lib_models.append({
                    "id": eid,
                    "name": entry.get("name"),
                    "category": entry.get("category"),
                    "task": entry.get("task"),
                    "deployable": bool(entry.get("deployable")),
                    "deployed": bool(rec and rec.get("status") not in ("failed", "missing")),
                    "deployment_status": (rec or {}).get("status"),
                    "builtin_ids": entry.get("builtin_ids") or [],
                })
        except Exception:  # noqa: BLE001
            pass
        return _ok("Model fleet (built-in/cloud + self-hosted Model Library). Call model_guide with a model_id for the playbook.", models=[
            {"id": r["model"].get("id"), "name": r["model"].get("short_name") or r["model"].get("name"),
             "task": r["model"].get("task"), "role": PLAYBOOKS.get(str(r["model"].get("id")), {}).get("role"),
             "ready": r["exec"]["ready"], "mode": r["exec"]["mode"], "note": r["exec"]["note"]}
            for r in rows if r["model"].get("is_active") is not False or r["exec"]["ready"]
        ], model_library=lib_models, recipes=sorted(RECIPES))
    model = _model_def(query)
    if not model:
        # Check the self-hosted Model Library catalog (all local/cloud catalog models)
        try:
            from ..helpers import model_catalog as cat
            from ..helpers import model_deploy as dep
            from . import model_tools

            entry = model_tools.resolve_library_model(query)
            if entry:
                eid = str(entry.get("id") or "")
                rec = dep.list_deployments(ctx.db).get(eid)
                spec = cat.RUN_SPECS.get(eid) or {}
                custom_match = model_tools.resolve_custom_model(ctx, eid, include_inactive=False)
                is_deployed = bool((rec and rec.get("status") not in ("failed", "missing")) or custom_match)
                schema_fields = [_field_view(f) for f in (spec.get("schema") or []) if isinstance(f, dict)]
                play = PLAYBOOKS.get(eid) or {
                    "summary": entry.get("description") or entry.get("task") or entry.get("name"),
                    "notes": entry.get("status_note") or "",
                }
                related = sorted(name for name, recipe in RECIPES.items()
                                 if re.search(r"(?<![\w-])" + re.escape(eid) + r"(?![\w-])", json.dumps(recipe)))
                runnable_id = (custom_match or {}).get("agent_model_id") or (entry.get("builtin_ids") or [None])[0]
                return _ok(
                    f"Model Library guide for {entry.get('name')} ({eid}): "
                    + (f"ready via run_model(model_id='{eid}')" if is_deployed
                       else ("deployable locally" if entry.get("deployable") else "cloud / catalog entry")),
                    model={"id": eid, "name": entry.get("name"), "category": entry.get("category"),
                           "task": entry.get("task"), "builtin_ids": entry.get("builtin_ids") or [],
                           "runnable_as": runnable_id if is_deployed else None,
                           "deployable": bool(entry.get("deployable")), "gpu": entry.get("gpu"),
                           "min_vram_gb": entry.get("min_vram_gb"), "commercial_use": entry.get("commercial_use"),
                           "output_format": spec.get("output")},
                    readiness={"ready": is_deployed, "deployed": is_deployed, "status": (rec or {}).get("status"),
                               "note": entry.get("status_note") or ""},
                    playbook=play,
                    fields=schema_fields,
                    recipes=related,
                    run_with=(f"check_model_run / run_model / run_models with model_id='{eid}' (or '{runnable_id}')"
                              if is_deployed else "Admin can deploy locally with get_library_model -> deploy_library_model"),
                )
        except Exception:  # noqa: BLE001
            pass
        # Check accessible Custom / BYOM models
        try:
            from . import model_tools

            custom = model_tools.resolve_custom_model(ctx, query, include_inactive=True)
            if custom:
                label_name = custom.get("model_name") or custom.get("name") or query
                label_id = custom.get("agent_model_id") or custom.get("model_id") or custom.get("id")
                lib_id = custom.get("library_id")
                play = PLAYBOOKS.get(str(lib_id or "")) or {"summary": custom.get("model_description") or label_name}
                fields = [_field_view(f) for f in (custom.get("input_schema") or []) if isinstance(f, dict)]
                return _ok(
                    f"Custom/self-hosted model guide for {label_name} ({label_id}).",
                    model=model_tools.public_custom_model(custom),
                    readiness={"ready": bool(custom.get("is_active")), "runs_on": custom.get("runs_on")},
                    playbook=play,
                    fields=fields,
                    run_with=f"check_model_run / run_model / run_models with model_id='{label_id}'",
                )
        except Exception:  # noqa: BLE001
            pass
        raise ToolError(unknown_model(query))
    from ..helpers.worker_runtime import apply_runtime_status_to_models

    enriched = apply_runtime_status_to_models([model])[0]
    state = execution_info(ctx, enriched)
    play = PLAYBOOKS.get(str(model.get("id")), {})
    fields = [_field_view(f) for f in model.get("custom_fields") or [] if isinstance(f, dict)]
    accepted = list(model_io.MODEL_INPUT_KINDS.get(model.get("id"), ()))
    related = sorted(name for name, recipe in RECIPES.items()
                     if re.search(r"(?<![\w-])" + re.escape(str(model.get("id"))) + r"(?![\w-])", json.dumps(recipe)))
    return _ok(
        f"Guide for {model.get('short_name') or model.get('name')}: {'ready' if state['ready'] else 'NOT READY - ' + state['note']}",
        model={"id": model.get("id"), "name": model.get("name"), "task": model.get("task"),
               "input_modes": model.get("input_modes"), "accepts": accepted,
               "output_extension": model.get("output_extension")},
        readiness=state,
        playbook=play or {"summary": model.get("description"),
                          "note": "No curated playbook for this model; use the fields below and check_model_run."},
        fields=fields,
        recipes=related,
        run_with="check_model_run (validate) then run_model (submit)",
    )


def design_recipe(ctx: ToolContext, args: dict) -> dict:
    name = str(args.get("recipe") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not name:
        return _ok("Recipes: " + ", ".join(sorted(RECIPES)) + ".",
                   recipes=[{"id": k, "title": v["title"], "when": v["when"]} for k, v in RECIPES.items()])
    recipe = RECIPES.get(name)
    if not recipe:
        close = [k for k in RECIPES if name in k or k in name]
        raise ToolError(f"Unknown recipe '{name}'. Available: {', '.join(sorted(RECIPES))}."
                        + (f" Closest: {', '.join(close)}." if close else ""))
    rows = {r["model"].get("id"): r["exec"] for r in fleet_rows(ctx)}
    # Also include active deployed self-hosted Model Library models so recipes using them show ready=True!
    custom_ready: dict[str, str] = {}
    try:
        from . import model_tools

        for cm in model_tools.accessible_custom_models(ctx, include_inactive=False):
            lid = str(cm.get("library_id") or "").strip().lower()
            if lid:
                custom_ready[lid] = cm["agent_model_id"]
    except Exception:  # noqa: BLE001
        pass

    def _is_ready(mid: str) -> bool:
        return bool(rows.get(mid, {}).get("ready") or mid in custom_ready)

    stages = []
    for index, stage in enumerate(recipe["stages"], 1):
        entry = {"step": index, **stage}
        mid = stage.get("model")
        if mid:
            if rows.get(mid, {}).get("ready"):
                entry["ready"] = True
            elif mid in custom_ready:
                entry["ready"] = True
                entry["runnable_as"] = custom_ready[mid]
            else:
                state = rows.get(mid)
                entry["ready"] = False
                entry["blocked_by"] = (
                    state["note"] if state else f"{mid} is not deployed in the Model Library yet (admin can deploy via deploy_library_model)."
                )
                alternative = next((m for m in FALLBACKS.get(mid, ()) if _is_ready(m)), "")
                if alternative:
                    entry["use_instead"] = alternative
                    if alternative in custom_ready:
                        entry["use_instead_runnable_as"] = custom_ready[alternative]
        stages.append(entry)
    return _ok(f"Recipe '{name}': {recipe['title']}.", recipe=name, title=recipe["title"], when=recipe["when"],
               stages=stages,
               how_to_run=["update_plan with these stages first", "model_guide for each model before its first use",
                           "run_model / run_models (works for built-in AND deployed Model Library models), wait_for_job, job_scores to rank",
                           "journal_add the decision after every gate"])


# ---------------------------------------------------------------------------
# structure helpers
# ---------------------------------------------------------------------------
def pdb_inventory(text: str) -> dict:
    """Chains with their residue numbers, hetero residue names and water count (first model only)."""
    chains: dict[str, set[int]] = {}
    hetero: dict[str, int] = {}
    waters = 0
    for line in text.splitlines():
        record = line[:6].strip()
        if record == "ENDMDL":
            break
        if record not in ("ATOM", "HETATM") or len(line) < 26:
            continue
        resname = line[17:20].strip()
        chain = (line[21:22] or " ").strip() or "_"
        try:
            number = int(line[22:26])
        except ValueError:
            continue
        if record == "ATOM":
            chains.setdefault(chain, set()).add(number)
        elif resname in ("HOH", "WAT", "DOD"):
            waters += 1
        else:
            hetero[resname] = hetero.get(resname, 0) + 1
    return {"chains": chains, "hetero": hetero, "waters": waters}


def clean_pdb(text: str, *, keep_chains: set[str] | None = None, strip_hetero: bool = True) -> str:
    """The first model's ATOM records (and, unless stripped, HETATM), one altloc, optionally some chains."""
    out: list[str] = []
    for line in text.splitlines():
        record = line[:6].strip()
        if record == "ENDMDL":
            break
        if record == "ATOM" or (record == "HETATM" and not strip_hetero):
            if len(line) > 16 and line[16] not in (" ", "A", "1"):
                continue  # keep only the first alternate location
            if keep_chains and (line[21:22] or " ").strip() not in keep_chains:
                continue
            out.append(line)
        elif record == "TER" and not keep_chains:
            out.append(line)
    out.append("END")
    return "\n".join(out) + "\n"


def _chain_set(raw: Any) -> set[str]:
    if isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        parts = re.split(r"[,\s;]+", str(raw or ""))
    return {p.strip() for p in parts if p and p.strip()}


def _range_text(numbers: set[int]) -> str:
    ordered = sorted(numbers)
    if not ordered:
        return "none"
    runs, start, prev = [], ordered[0], ordered[0]
    for n in ordered[1:]:
        if n != prev + 1:
            runs.append((start, prev))
            start = n
        prev = n
    runs.append((start, prev))
    return ",".join(f"{a}-{b}" if a != b else str(a) for a, b in runs[:12]) + ("…" if len(runs) > 12 else "")


def check_contigs(contigs: str, hotspots: list[str], inventory: dict) -> tuple[list[str], list[str], dict]:
    """Validate RFdiffusion contigs and hotspots against the structure: ``(errors, warnings, summary)``."""
    errors: list[str] = []
    warnings: list[str] = []
    chains: dict[str, set[int]] = inventory["chains"]
    fixed_chains: set[str] = set()
    fixed_total = designed_min = designed_max = 0
    parts = [p for p in re.split(r"[/\s]+", str(contigs or "").strip()) if p]
    if not parts:
        return ["contigs is empty. Example: 'A1-119/0 70-100'."], warnings, {}
    for part in parts:
        if not CONTIG_PART.match(part):
            errors.append(f"contig segment '{part}' is not valid. Use 'A10-40' (fixed), '70-100' (new, length range), "
                          "'50' (new, exact) or '0' (chain break).")
            continue
        if part == "0":
            continue
        if part[0].isalpha():
            chain = part[0]
            body = part[1:]
            low, _, high = body.partition("-")
            first, last = int(low), int(high or low)
            if last < first:
                errors.append(f"'{part}' runs backwards.")
                continue
            if chain not in chains:
                errors.append(f"'{part}': chain {chain} is not in the structure (chains: "
                              f"{', '.join(sorted(chains)) or 'none'}).")
                continue
            fixed_chains.add(chain)
            missing = [n for n in range(first, last + 1) if n not in chains[chain]]
            if missing:
                errors.append(f"'{part}': residues {_range_text(set(missing))} do not exist in chain {chain} "
                              f"(it has {_range_text(chains[chain])}; keep each fixed segment inside one "
                              "continuous run, e.g. split at the gap or trim the target with keep_chains).")
                continue
            fixed_total += last - first + 1
        else:
            low, _, high = part.partition("-")
            lo, hi = int(low), int(high or low)
            if hi < lo:
                errors.append(f"'{part}' runs backwards.")
                continue
            designed_min += lo
            designed_max += hi
    if not errors and designed_max == 0:
        errors.append("The contigs design nothing: add a new segment such as '70-100'.")
    if designed_max and designed_max < 20:
        warnings.append(f"Only up to {designed_max} designed residues; diffusion works best for 40 or more.")
    if designed_max > 250:
        warnings.append(f"Up to {designed_max} designed residues is large and slow.")
    for spot in hotspots:
        if not HOTSPOT.match(spot):
            errors.append(f"hotspot '{spot}' is not valid; use chain+number such as 'A30'.")
            continue
        chain, number = spot[0], int(spot[1:])
        if chain not in chains or number not in chains[chain]:
            errors.append(f"hotspot {spot} does not exist in the structure.")
        elif chain not in fixed_chains:
            errors.append(f"hotspot {spot} is on chain {chain}, which the contigs do not keep fixed.")
    if not hotspots and fixed_total and designed_max:
        warnings.append("No hotspot_res: the binder may land anywhere on the target. Hotspots on the intended "
                        "interface usually help a lot.")
    return errors, warnings, {"fixed_residues": fixed_total, "designed_residues": f"{designed_min}-{designed_max}",
                              "fixed_chains": sorted(fixed_chains)}


# ---------------------------------------------------------------------------
# input resolution
# ---------------------------------------------------------------------------
def _fetch_rcsb(pdb_id: str, ctx: ToolContext) -> str:
    if not PDB_ID.match(pdb_id):
        raise ToolError(f"'{pdb_id}' is not a PDB id (four characters such as 1OXR).")
    if not (ctx.extras or {}).get("web_enabled", True):
        raise ToolError("Web access is switched off; import the entry first with database_import "
                        "and pass file_id or workspace_path.")
    url = f"https://files.rcsb.org/download/{pdb_id.upper()}.pdb"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "phonos-copilot/2.0"}),
                                    timeout=20) as response:
            data = response.read(MAX_PDB_ID_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ToolError(f"RCSB has no PDB file for {pdb_id} (HTTP {exc.code}).") from exc
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"RCSB could not be reached: {exc}") from exc
    if len(data) > MAX_PDB_ID_BYTES:
        raise ToolError("The PDB file is larger than 8 MB.")
    return data.decode("utf-8", "replace")


def _workspace_text(ctx: ToolContext, path: str) -> str:
    from . import workspace
    from .cowork_tools import _owner

    try:
        data, clean = workspace.read_bytes(_owner(ctx), str(path))
    except workspace.WorkspaceError as exc:
        raise ToolError(str(exc)) from exc
    if len(data) > MAX_STRUCTURE_CHARS:
        raise ToolError(f"{clean} is larger than {MAX_STRUCTURE_CHARS:,} bytes.")
    if b"\x00" in data[:4096]:
        raise ToolError(f"{clean} is a binary file.")
    return data.decode("utf-8", "replace")


def _artifact_text(ctx: ToolContext, job_ref: str, artifact: str, limit: int = MAX_STRUCTURE_CHARS) -> tuple[str, str]:
    job = _require_job(ctx, job_ref)
    project = _require_project(ctx, job.get("project_id"))
    items = _job_artifacts(project, job)
    if not items:
        raise ToolError(f"Job {job_ref} has no output files yet (status {job.get('status')}).")
    wanted = str(artifact or "").strip()
    chosen = None
    if wanted:
        chosen = next((a for a in items if a["name"] == wanted), None)
        if chosen is None:
            matches = [a for a in items if wanted.lower() in a["name"].lower()]
            if len(matches) == 1:
                chosen = matches[0]
            elif matches:
                raise ToolError(f"'{wanted}' matches several files: {', '.join(m['name'] for m in matches[:8])}.")
        if chosen is None:
            raise ToolError(f"Job {job_ref} has no file '{wanted}'. Files: {', '.join(a['name'] for a in items[:12])}.")
    else:
        pdbs = [a for a in items if a["name"].lower().endswith((".pdb", ".cif", ".mmcif"))]
        chosen = (pdbs or items)[0]
    text, truncated = _read_text(chosen["path"], limit)
    if truncated:
        raise ToolError(f"{chosen['name']} is larger than {limit:,} characters.")
    return text, chosen["name"]


def _as_pdb(text: str) -> str:
    """PDB text for a structure that may be mmCIF (Boltz-2, Chai-1 and AlphaFold write .cif).

    The structure tools read PDB columns, so an mmCIF that was passed through came back as "no ATOM records"
    (2026-12-18: DiffDock on a Boltz-2 result, 601 valid ATOM rows). Text that is not mmCIF, or cannot be converted
    (PDB has one column for the chain id), is returned unchanged.
    """
    if "_atom_site." not in text:
        return text
    try:
        from io import StringIO

        from Bio.PDB import MMCIFParser, PDBIO

        structure = MMCIFParser(QUIET=True).get_structure("input", StringIO(text))
        if any(len(chain.id) > 1 for chain in structure.get_chains()):
            return text
        buffer = StringIO()
        writer = PDBIO()
        writer.set_structure(structure)
        writer.save(buffer)
        pdb = buffer.getvalue()
        return pdb if any(line.startswith(("ATOM", "HETATM")) for line in pdb.splitlines()) else text
    except Exception:  # noqa: BLE001 - the caller reports what is wrong with the original text
        return text


def _structure_input(ctx: ToolContext, args: dict) -> tuple[str, str, str]:
    """``(pdb_text, label, pdb_id)`` from one of the structure sources (mmCIF is converted to PDB)."""
    text, label, pdb_id = _structure_source(ctx, args)
    return _as_pdb(text), label, pdb_id


def _structure_source(ctx: ToolContext, args: dict) -> tuple[str, str, str]:
    """``(text, label, pdb_id)`` exactly as stored: PDB or mmCIF."""
    sources = [k for k in ("file_id", "workspace_path", "source_job_id", "pdb_id", "structure")
               if args.get(k) not in (None, "")]
    if len(sources) > 1:
        raise ToolError("Give exactly one structure source; got " + ", ".join(sources) + ".")
    if args.get("file_id") not in (None, ""):
        row = _require_file(ctx, _int(args.get("file_id")))
        path = resolve_file_path(row.get("path") or "")
        if not path:
            raise ToolError("The selected file is not available on disk.")
        text, truncated = _read_text(path, MAX_STRUCTURE_CHARS)
        if truncated:
            raise ToolError("The structure file is too large.")
        return text, f"file #{row.get('id')} {row.get('name')}", ""
    if args.get("workspace_path"):
        return _workspace_text(ctx, str(args["workspace_path"])), f"workspace {args['workspace_path']}", ""
    if args.get("source_job_id"):
        text, name = _artifact_text(ctx, str(args["source_job_id"]), str(args.get("source_artifact") or ""))
        return text, f"job {args['source_job_id']} {name}", ""
    if args.get("pdb_id"):
        pid = str(args["pdb_id"]).strip().upper()
        return _fetch_rcsb(pid, ctx), f"RCSB {pid}", pid
    if args.get("structure"):
        return str(args["structure"])[:MAX_STRUCTURE_CHARS], "inline structure", ""
    raise ToolError("This model needs a structure. Pass file_id, workspace_path, source_job_id (+source_artifact) "
                    "or pdb_id.")


def fasta_records(text: str) -> list[dict]:
    """Records of a (m)FASTA: ``{"header", "sequence"}``; sequences may contain '/' chain separators.

    Same reader as the job endpoint (``helpers.sequence_text``): byte-order mark, ``\\r`` / ``\\r\\n`` line ends, ``;``
    comment lines, blank lines and wrapped (multi-line) records are handled, and a text without any ``>`` line is one
    record with an empty header.
    """
    return [{"header": head, "sequence": seq} for head, seq in _shared_fasta_records(text)]


def designed_records(records: list[dict]) -> list[dict]:
    """ProteinMPNN writes the input sequence first; drop it when the others are 'sample=' designs."""
    designed = [r for r in records if "sample=" in r["header"]]
    return designed or records


def _sequence_input(ctx: ToolContext, args: dict) -> tuple[str, list[dict] | None, str]:
    """``(sequence, chains, label)`` for a sequence model."""
    chains = args.get("chains") if isinstance(args.get("chains"), list) else None
    sequence = str(args.get("sequence") or "").strip()
    label = "sequence"
    if args.get("source_job_id") and not sequence:
        text, name = _artifact_text(ctx, str(args["source_job_id"]), str(args.get("source_artifact") or ""), 2_000_000)
        records = designed_records(fasta_records(text))
        if not records:
            raise ToolError(f"{name} contains no FASTA records.")
        index = _int(args.get("sequence_index"), default=1) or 1
        if not 1 <= index <= len(records):
            raise ToolError(f"sequence_index {index} is out of range; {name} has {len(records)} designed sequence(s).")
        sequence = records[index - 1]["sequence"]
        label = f"{name} sequence {index}"
    if not sequence and (args.get("file_id") not in (None, "") or args.get("workspace_path")):
        # A FASTA / plain-sequence file of the project or the Pandora workspace.
        if args.get("file_id") not in (None, ""):
            row = _require_file(ctx, _int(args.get("file_id")))
            path = resolve_file_path(row.get("path") or "")
            if not path:
                raise ToolError("The selected file is not available on disk.")
            try:
                with open(path, "rb") as handle:
                    raw_bytes = handle.read(2_000_001)
            except OSError:
                raise ToolError("The selected file could not be read.")
            if len(raw_bytes) > 2_000_000:
                raise ToolError(f"{row.get('name')} is too large to read as a sequence file.")
            text = decode_text(raw_bytes)[0]
            name = f"file #{row.get('id')} {row.get('name')}"
        else:
            text, name = _workspace_text(ctx, str(args["workspace_path"])), f"workspace {args['workspace_path']}"
        if re.search(r"^(ATOM  |HETATM|data_)", text, re.M):
            raise ToolError(f"{name} is a structure file, not a sequence; this model needs a FASTA or a plain sequence.")
        text = normalise_text(text).strip()
        if not text:
            raise ToolError(f"{name} is empty.")
        records = fasta_records(text)
        if not records:
            raise ToolError(f"{name} contains no sequence.")
        index = _int(args.get("sequence_index"), default=1) or 1
        if not 1 <= index <= len(records):
            raise ToolError(f"sequence_index {index} is out of range; {name} has {len(records)} record(s).")
        sequence = records[index - 1]["sequence"]
        label = name if len(records) == 1 else f"{name} record {index}/{len(records)}"
    sequence = normalise_text(sequence).strip()
    if sequence.startswith((">", ";")):
        records = fasta_records(sequence)
        if not records:
            raise ToolError("The FASTA input contains no sequence.")
        sequence = records[0]["sequence"]
    sequence = "".join(sequence.split())
    if "/" in sequence or ":" in sequence:
        pieces = [p for p in re.split(r"[/:]", sequence) if p]
        pick = _int(args.get("fasta_chain"), default=None)
        if pick is not None:
            if not 1 <= pick <= len(pieces):
                raise ToolError(f"fasta_chain {pick} is out of range; the sequence has {len(pieces)} chain(s).")
            sequence = pieces[pick - 1]
        elif chains is None and len(pieces) >= 2:
            chains = [{"sequence": p, "molecule_type": "protein", "chain_id": chr(65 + i)}
                      for i, p in enumerate(pieces)]
            sequence = pieces[0]
        elif len(pieces) >= 1:
            sequence = pieces[0]
    if chains:
        norm = []
        for i, chain in enumerate(chains):
            if not isinstance(chain, dict) or not str(chain.get("sequence") or "").strip():
                raise ToolError(f"chains[{i}] needs a 'sequence'.")
            norm.append({"sequence": "".join(str(chain["sequence"]).split()),
                         "molecule_type": str(chain.get("molecule_type") or "protein").lower(),
                         "chain_id": str(chain.get("chain_id") or chr(65 + i))[:4]})
        chains = norm
        if not sequence:
            sequence = norm[0]["sequence"]
    if not sequence:
        raise ToolError("This model needs a sequence. Pass sequence, chains, or source_job_id (a FASTA output).")
    return sequence, chains, label


# ---------------------------------------------------------------------------
# parameters
# ---------------------------------------------------------------------------
def validate_params(model: dict, params: dict, *, supplied: set[str]) -> tuple[dict, list[str], list[str]]:
    """Check ``params`` against the model's custom fields: ``(clean, errors, warnings)``.

    ``supplied`` names fields the harness fills itself (file inputs); the submission path silently drops
    keys that are not declared fields, so those are reported here instead of vanishing.
    """
    fields = {f.get("name"): f for f in model.get("custom_fields") or [] if isinstance(f, dict)}
    clean: dict[str, Any] = {}
    errors: list[str] = []
    warnings: list[str] = []
    for key, value in params.items():
        field = fields.get(key)
        if field is None:
            if key in ("chains", "input_pdb_content"):
                clean[key] = value
            else:
                warnings.append(f"'{key}' is not a field of {model.get('short_name') or model.get('name')} and "
                                f"would be ignored (fields: {', '.join(sorted(map(str, fields)))}).")
            continue
        kind = str(field.get("type") or "text")
        try:
            if kind in ("range", "number"):
                number = float(value)
                if field.get("min") is not None and number < float(field["min"]):
                    errors.append(f"{key}={value} is below the minimum {field['min']}.")
                    continue
                if field.get("max") is not None and number > float(field["max"]):
                    errors.append(f"{key}={value} is above the maximum {field['max']}.")
                    continue
                keep_float = isinstance(field.get("default"), float) or isinstance(value, float) and not float(value).is_integer()
                clean[key] = number if keep_float else int(number)
            elif kind == "checkbox":
                clean[key] = value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
            elif kind == "select":
                options = [str(o.get("value")) for o in field.get("options") or [] if isinstance(o, dict)]
                if options and str(value) not in options:
                    errors.append(f"{key}='{value}' is not one of: {', '.join(options)}.")
                    continue
                clean[key] = value
            elif kind == "multiselect":
                clean[key] = value if isinstance(value, list) else [v for v in re.split(r"[,\s]+", str(value)) if v]
            else:
                clean[key] = value if isinstance(value, (str, int, float, bool, list, dict)) else str(value)
        except (TypeError, ValueError):
            errors.append(f"{key}={value!r} is not a valid {kind}.")
    for name, field in fields.items():
        if field.get("required") and field.get("default") is None and name not in clean and name not in supplied:
            errors.append(f"required field '{name}' is missing ({field.get('help') or field.get('label') or ''}).".replace(" ()", ""))
    return clean, errors, warnings


# ---------------------------------------------------------------------------
# preparing a run
# ---------------------------------------------------------------------------
def _model_ready(ctx: ToolContext, model: dict) -> dict:
    from ..helpers.worker_runtime import apply_runtime_status_to_models

    try:
        enriched = apply_runtime_status_to_models([model])[0]
    except Exception:  # noqa: BLE001
        enriched = model
    state = execution_info(ctx, enriched)
    if not state["ready"]:
        raise ToolError(f"{model.get('short_name') or model.get('name')} cannot run now: {state['note']}",
                        kind="unavailable")
    return state


_MASK = re.compile(r"\[\*\{(\d+)-(\d+)\}\]")


def _is_generator(modes: set) -> bool:
    """A model whose only input is a molecule (MolMIM, GenMol): no protein sequence, no structure."""
    return "smiles" in modes and not ({"sequence", "pdb", "file"} & modes)


def _seed_field(model: dict) -> tuple[str, str]:
    """``(field, alias)``: where this generator reads its seed (MolMIM ``smi``, GenMol ``smiles``)."""
    names = {f.get("name") for f in model.get("custom_fields") or [] if isinstance(f, dict)}
    return ("smi", "smiles") if "smi" in names else ("smiles", "smi")


def _check_seed(model_id: str, seed: str) -> str | None:
    """Why ``seed`` cannot be sent to a molecule generator, or ``None`` when it can.

    GenMol also takes a SAFE-style template with a mask such as ``[*{20-20}]``, which is not valid SMILES,
    so a mask is checked on its own instead of with RDKit.
    """
    if not seed:
        return "a seed SMILES is required (ligand_smiles, or custom_params." + ("smi" if model_id == "molmim" else "smiles") + ")."
    if len(seed.split()) != 1:
        return "pass one SMILES without spaces or line breaks."
    if "[*{" in seed:
        if model_id != "genmol":
            return "masked templates like [*{20-20}] are GenMol-only; MolMIM needs a plain seed SMILES."
        masks = list(_MASK.finditer(seed))
        if not masks or "[*{" in _MASK.sub("", seed):
            return "the mask must look like [*{20-20}] (a number range inside [*{ }])."
        if any(int(m.group(1)) > int(m.group(2)) or int(m.group(2)) > 200 for m in masks):
            return "mask sizes run from low to high and stay at 200 atoms or fewer, e.g. [*{10-20}]."
        return None
    try:
        from rdkit import Chem  # type: ignore

        valid = Chem.MolFromSmiles(seed) is not None
    except Exception:  # noqa: BLE001 - RDKit is optional here
        valid = model_io.looks_like_smiles(seed, trusted=True)
    return None if valid else f"'{seed[:60]}' is not a valid SMILES (check it with validate_ligand)."


def _prepare_custom_run(ctx: ToolContext, item: dict, args: dict) -> dict:
    """Validate and prepare a run against a deployed Model Library container or custom BYOM endpoint."""
    from . import model_tools

    canonical_model = item["agent_model_id"]
    name_label = item["model_name"]
    access = _access(ctx)
    if access is not None and not access.allowed(canonical_model):
        raise ToolError(
            f"A lab administrator has not enabled {name_label} ({canonical_model}) for this user.",
            kind="unavailable",
        )
    if not item.get("is_active"):
        raise ToolError(f"Custom/self-hosted model '{name_label}' ({canonical_model}) is currently inactive.", kind="unavailable")
    if item["endpoint_mode"] != "webhook_bridge" and not item.get("has_endpoint_url"):
        raise ToolError(
            f"Custom model '{name_label}' has no endpoint URL configured. Set a worker_endpoint_url in Custom Models first.",
            kind="unavailable",
        )

    project = _require_project(ctx, _project_id(ctx, args))
    schema = [f for f in (item.get("input_schema") or []) if isinstance(f, dict) and f.get("name")]
    schema_by_name = {f["name"]: f for f in schema}

    raw_inputs: dict[str, Any] = {}
    if isinstance(args.get("custom_params"), dict):
        raw_inputs.update(args["custom_params"])
    if isinstance(args.get("inputs"), dict):
        raw_inputs.update(args["inputs"])
    inputs: dict[str, Any] = {str(k): v for k, v in list(raw_inputs.items())[:50]}

    # Map convenient top-level shorthands onto schema fields
    seq_arg = str(args.get("sequence") or "").strip()
    if seq_arg:
        if seq_arg.startswith(">"):
            recs = fasta_records(seq_arg)
            if recs:
                seq_arg = recs[0]["sequence"]
        seq_field = next(
            (f["name"] for f in schema if f.get("type") == "sequence" or f["name"] in ("sequence", "prompt")),
            "sequence",
        )
        inputs.setdefault(seq_field, seq_arg)
    elif args.get("source_job_id") and any(f.get("type") == "sequence" for f in schema):
        # Allow feeding a FASTA output directly into a sequence custom model (e.g. ESM-2, AMPLIFY, OmegaFold, Chai-1)
        try:
            text, _aname = _artifact_text(ctx, str(args["source_job_id"]), str(args.get("source_artifact") or ""), 2_000_000)
            recs = designed_records(fasta_records(text))
            if recs:
                idx = _int(args.get("sequence_index"), default=1) or 1
                if 1 <= idx <= len(recs):
                    seq_field = next((f["name"] for f in schema if f.get("type") == "sequence"), "sequence")
                    inputs.setdefault(seq_field, recs[idx - 1]["sequence"])
        except ToolError:
            pass

    lig_arg = _text(args.get("ligand_smiles") or args.get("smiles"), 4000)
    if lig_arg:
        lig_field = next(
            (f["name"] for f in schema if f.get("type") == "smiles" or f["name"] in ("ligand_smiles", "smiles", "ligand")),
            None,
        )
        if lig_field:
            inputs.setdefault(lig_field, lig_arg)

    if args.get("ligand_ccd") and "ligand_ccd" in schema_by_name:
        inputs.setdefault("ligand_ccd", str(args["ligand_ccd"])[:80])

    # Map top-level file_id or workspace_path onto the first file field (if not already populated)
    top_fid = args.get("file_id")
    if top_fid in (None, "") and args.get("workspace_path"):
        ws_basename = os.path.basename(str(args["workspace_path"]).strip())
        matched = model_tools._match_project_file_by_name(ctx, project["id"], ws_basename)
        if matched:
            top_fid = int(matched["id"])
    if top_fid not in (None, ""):
        file_fields = [f["name"] for f in schema if str(f.get("type") or "").lower() == "file"]
        if file_fields and file_fields[0] not in inputs:
            inputs[file_fields[0]] = top_fid

    # Also allow pdb_id/workspace_path/source_job_id to populate textarea PDB fields (e.g. input_pdb, protein)
    if any(args.get(k) not in (None, "") for k in ("workspace_path", "source_job_id", "pdb_id", "structure")):
        pdb_text_field = next(
            (f["name"] for f in schema if str(f.get("type") or "").lower() in ("textarea", "text")
             and f["name"] in ("input_pdb", "protein", "pdb", "structure")),
            None,
        )
        if pdb_text_field and not inputs.get(pdb_text_field):
            text, _lbl, _pid = _structure_input(ctx, args)
            inputs[pdb_text_field] = text

    errors: list[str] = []
    warnings: list[str] = []
    used_files: list[dict] = []
    for field in schema:
        fname = field["name"]
        ftype = str(field.get("type") or "text").lower()
        val = inputs.get(fname)
        if val in (None, ""):
            if field.get("default") is not None and field.get("default") != "":
                inputs[fname] = field["default"]
                val = inputs[fname]
            elif field.get("required"):
                label = field.get("label") or fname
                if ftype == "file" and (args.get("source_job_id") or args.get("workspace_path")):
                    errors.append(
                        f"required file field '{fname}' ({label}) needs an integer project file_id; "
                        "promote the job/workspace file first with ws_import_job_output or save_artifact_to_project."
                    )
                else:
                    errors.append(f"required field '{fname}' ({label}, type={ftype}) is missing.")
                continue
        if ftype == "file" and val not in (None, ""):
            fid = None
            try:
                fid = int(val)
            except (TypeError, ValueError):
                matched = model_tools._match_project_file_by_name(ctx, project["id"], str(val))
                if matched:
                    fid = int(matched["id"])
                    inputs[fname] = fid
            if fid is None:
                errors.append(
                    f"field '{fname}' expects an integer project file_id (got {val!r}); use list_files or ws_import_job_output."
                )
                continue
            try:
                frow = _require_file(ctx, fid)
            except ToolError as exc:
                errors.append(str(exc))
                continue
            if int(frow["project_id"]) != int(project["id"]):
                errors.append(f"file #{fid} belongs to another project; pick a file in project #{project['id']}.")
                continue
            resolved_path = resolve_file_path(frow.get("path") or "") or frow.get("path")
            if not resolved_path or not os.path.isfile(resolved_path):
                errors.append(f"file #{fid} ('{frow.get('name')}') is not available on disk.")
                continue
            exts = [str(e).lower() for e in (field.get("extensions") or []) if e]
            fext = os.path.splitext(str(frow.get("name") or ""))[1].lower()
            if exts and fext and fext not in exts:
                errors.append(f"field '{fname}' expects {', '.join(exts)}, got '{frow.get('name')}' ({fext}).")
                continue
            used_files.append({"id": fid, "name": frow.get("name"), "role": fname})
        elif ftype == "select" and val not in (None, ""):
            opts = [str(o.get("value") if isinstance(o, dict) else o) for o in (field.get("options") or [])]
            if opts and str(val) not in opts:
                errors.append(f"{fname}='{val}' must be one of: {', '.join(opts)}.")
        elif ftype in ("number", "range") and val not in (None, ""):
            try:
                num = float(val)
                if field.get("min") is not None and num < float(field["min"]):
                    errors.append(f"{fname}={val} is below minimum {field['min']}.")
                elif field.get("max") is not None and num > float(field["max"]):
                    errors.append(f"{fname}={val} is above maximum {field['max']}.")
            except (TypeError, ValueError):
                errors.append(f"{fname}={val!r} is not a valid number.")

    for key in list(inputs.keys()):
        if schema_by_name and key not in schema_by_name:
            warnings.append(f"'{key}' is not declared in {name_label}'s input_schema (fields: {', '.join(sorted(schema_by_name))}).")

    if errors:
        raise ToolError("Not submitted - fix these first: " + " ".join(f"({i}) {e}" for i, e in enumerate(errors, 1)),
                        kind="invalid_args")

    runs_on = item.get("runs_on") or {}
    job_name = _text(args.get("name"), 120) or f"{name_label} run"
    preview = {
        "model": canonical_model,
        "model_name": name_label,
        "library_id": item.get("library_id"),
        "project": project["name"],
        "execution": item["endpoint_mode"],
        "endpoint": runs_on.get("kind") or item["endpoint_mode"],
        "runs_on": runs_on,
        "files": used_files,
        "params": {k: (f"<{len(v)} chars>" if isinstance(v, str) and len(v) > 160 else v) for k, v in inputs.items()},
    }
    return {
        "is_custom": True,
        "custom_item": item,
        "model": {"id": canonical_model, "name": name_label},
        "project": project,
        "payload": {"model": canonical_model, "name": job_name, "input_data": inputs},
        "preview": preview,
        "warnings": warnings,
    }


def _submit_custom(ctx: ToolContext, prepared: dict) -> dict:
    """Submit a prepared custom BYOM or self-hosted Model Library job directly into Phonos."""
    import uuid as _uuid
    from datetime import datetime as _dt, timezone as _tz
    from ..helpers.custom_endpoint_runner import ensure_byom_schema, execute_custom_model_job_async
    from . import model_tools

    item = prepared["custom_item"]
    custom_db_id = int(item["id"])
    canonical_model = item["agent_model_id"]
    from ..helpers.model_access import denied_message

    denied = denied_message(ctx.db, ctx.user_id, canonical_model, str(item.get("model_name") or canonical_model))
    if denied:
        raise ToolError(denied, kind="forbidden")
    project_id = int(prepared["project"]["id"])
    jname = str(prepared["payload"]["name"])[:120]
    inputs = dict(prepared["payload"]["input_data"])
    mdict = model_tools._runner_row(item)

    ensure_byom_schema(ctx.db)
    job_id = str(_uuid.uuid4())
    job_payload = {
        "job_id": job_id,
        "model_id": custom_db_id,
        "model_name": mdict.get("model_name"),
        "input_data": inputs,
        "created_at": _dt.now(_tz.utc).isoformat(),
    }
    try:
        from encryption_util import encrypt as _enc

        job_data_blob = _enc(json.dumps(job_payload).encode("utf-8"))
    except Exception:  # noqa: BLE001
        job_data_blob = json.dumps(job_payload).encode("utf-8")

    cur = ctx.db.execute(
        "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, cost, job_data, created_at) "
        "VALUES (%s, %s, %s, %s, %s, 'queued', 0, %s, CURRENT_TIMESTAMP) RETURNING id",
        (job_id, project_id, ctx.user_id, jname, canonical_model, job_data_blob),
    )
    jf = cur.fetchone()
    job_db_id = int((jf["id"] if isinstance(jf, dict) or hasattr(jf, "keys") else jf[0]) if jf else cur.lastrowid)
    ctx.db.execute(
        "INSERT INTO external_job_queue (job_id, user_model_id, status, created_at) VALUES (%s, %s, 'pending', CURRENT_TIMESTAMP)",
        (job_db_id, custom_db_id),
    )
    ctx.db.commit()

    endpoint_url = str(mdict.get("worker_endpoint_url") or "").strip()
    endpoint_mode = str(mdict.get("endpoint_mode") or ("direct_http" if endpoint_url else "webhook_bridge")).strip().lower()
    dispatched_direct = bool(endpoint_url and endpoint_mode in ("direct_http", "nvidia_nim", "openai_compat", "huggingface"))
    if dispatched_direct:
        from ..app import app as _flask_app, socketio as _sio

        execute_custom_model_job_async(
            app=_flask_app,
            socketio=_sio,
            job_id=job_id,
            job_db_id=job_db_id,
            project_id=project_id,
            user_id=ctx.user_id,
            model_row=mdict,
            input_data=inputs,
        )
    return {
        "job_id": job_id,
        "name": jname,
        "model": canonical_model,
        "model_name": mdict.get("model_name") or canonical_model,
        "status": "running" if dispatched_direct else "queued",
        "project_id": project_id,
        "cost": 0,
    }


def prepare_run(ctx: ToolContext, args: dict) -> dict:
    """Resolve and validate one run (built-in, deployed Model Library, or custom BYOM).

    Returns ``{"model", "payload", "preview", "warnings"}`` or raises ToolError.
    """
    raw_model_id = str(args.get("model_id") or "").strip()
    model = _model_def(raw_model_id)
    if not model:
        # Seamless support for deployed self-hosted Model Library containers and Custom BYOM endpoints
        from . import model_tools

        custom_item = model_tools.resolve_custom_model(ctx, raw_model_id, include_inactive=True)
        if custom_item is not None:
            return _prepare_custom_run(ctx, custom_item, args)
        lib_entry = model_tools.resolve_library_model(raw_model_id)
        if lib_entry is not None:
            # If the library entry maps to an active built-in model, route transparently to it
            for bid in lib_entry.get("builtin_ids") or []:
                cand = _model_def(bid)
                if cand and cand.get("is_active") is not False and not cand.get("retired"):
                    model = cand
                    break
            if not model:
                ready_alts = []
                try:
                    ready_by_id = {r["model"].get("id"): r["exec"]["ready"] for r in fleet_rows(ctx)}
                    for alt in FALLBACKS.get(lib_entry["id"], ()):
                        if ready_by_id.get(alt):
                            ready_alts.append(alt)
                except Exception:  # noqa: BLE001
                    pass
                alt_hint = f" Ready alternatives right now: {', '.join(ready_alts)}." if ready_alts else ""
                dep_hint = (
                    " An administrator can deploy it locally with get_library_model -> deploy_library_model."
                    if lib_entry.get("deployable") else ""
                )
                raise ToolError(
                    f"{lib_entry['name']} ({lib_entry['id']}) is in the Model Library but is not deployed yet.{dep_hint}{alt_hint}",
                    kind="unavailable",
                )
        else:
            raise ToolError(unknown_model(raw_model_id))
    model_id = str(model.get("id"))
    short = model.get("short_name") or model.get("name") or model_id
    state = _model_ready(ctx, model)
    project = _require_project(ctx, _project_id(ctx, args))
    modes = set(model.get("input_modes") or [])
    generator = _is_generator(modes)
    raw = args.get("custom_params")
    params: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    if isinstance(args.get("inputs"), dict):
        for k, v in args["inputs"].items():
            params.setdefault(k, v)
    warnings: list[str] = []
    errors: list[str] = []
    payload: dict[str, Any] = {"model": model_id, "custom_params": params}
    preview: dict[str, Any] = {"model": model_id, "model_name": short, "project": project["name"],
                               "execution": state["mode"], "endpoint": state["endpoint"]}
    supplied: set[str] = set()
    wants_structure = (
        (bool({"pdb", "file"} & modes) and "sequence" not in modes)
        or model_id in ("type-12", "proteinmpnn", "diffdock", "type-3", "type-4")
    )

    ligand = _text(args.get("ligand_smiles"), 4000)
    if ligand and not generator:  # a generator's seed is checked in its own branch (it may be a masked template)
        ok_smiles = True
        try:
            from rdkit import Chem  # type: ignore

            ok_smiles = Chem.MolFromSmiles(ligand) is not None
        except Exception:  # noqa: BLE001 - RDKit is optional here
            ok_smiles = model_io.looks_like_smiles(ligand, trusted=True)
        if not ok_smiles:
            errors.append(f"ligand_smiles '{ligand[:60]}' is not a valid SMILES (check it with validate_ligand).")

    if model_id == "alphagenome":
        # AlphaGenome 2 supports 7 modes: sequence (DNA), interval, variant, score_variant, ism, gradients, encode_cells
        seq_raw = str(args.get("sequence") or "").strip()
        if seq_raw.startswith(">"):
            recs = fasta_records(seq_raw)
            seq_raw = recs[0]["sequence"] if recs else ""
        seq_clean = "".join(seq_raw.split()).upper()
        pmode = str(params.get("prediction_mode") or params.get("mode") or "").strip().lower()
        if not pmode:
            if params.get("variant_str") or params.get("variant_position"):
                pmode = "variant"
            elif params.get("gene_id"):
                pmode = "gradients"
            elif params.get("ism_interval"):
                pmode = "ism"
            elif (params.get("cell_conditioning_file") or params.get("cell_conditioning_json")) and not seq_clean and not params.get("interval_str") and not params.get("chromosome"):
                pmode = "encode_cells"
            elif params.get("interval_str") or params.get("chromosome"):
                pmode = "interval"
            else:
                pmode = "sequence"
        params["prediction_mode"] = pmode
        params.setdefault("api_version", "v2")
        if pmode == "encode_cells" and args.get("file_id") not in (None, "") and not params.get("cell_conditioning_file"):
            params["cell_conditioning_file"] = str(args["file_id"])
        if pmode == "sequence":
            if not seq_clean:
                errors.append("AlphaGenome sequence mode requires a DNA sequence (ACGTN).")
            else:
                ok_dna, dna_err = model_io_validate(seq_clean, "dna")
                if not ok_dna:
                    errors.append(dna_err)
            alt_seq = str(params.get("alt_sequence") or "").strip()
            if alt_seq:
                if alt_seq.startswith(">"):
                    arecs = fasta_records(alt_seq)
                    alt_seq = arecs[0]["sequence"] if arecs else ""
                ok_alt, alt_err = model_io_validate("".join(alt_seq.split()).upper(), "dna")
                if not ok_alt:
                    errors.append(f"alt_sequence: {alt_err}")
        elif pmode in ("variant", "score_variant"):
            if not (params.get("variant_str") or (params.get("chromosome") and params.get("variant_position") is not None)):
                errors.append("AlphaGenome variant mode needs variant_str (e.g. 'chr22:36201698:A>C') or chromosome + variant_position.")
        elif pmode in ("interval", "ism"):
            if not (params.get("interval_str") or params.get("chromosome") or params.get("ism_interval") or params.get("variant_str")):
                errors.append(f"AlphaGenome {pmode} mode needs interval_str (e.g. 'chr22:36193506-36209890') or chromosome + coordinates.")
        elif pmode == "gradients":
            if not params.get("gene_id"):
                errors.append("AlphaGenome gradients mode needs gene_id (Ensembl ID, e.g. 'ENSG00000141510').")
        elif pmode == "encode_cells":
            if not (params.get("cell_conditioning_file") or params.get("cell_conditioning_json")):
                errors.append("AlphaGenome encode_cells mode needs cell_conditioning_file (project file_id) or cell_conditioning_json.")
        payload["input_type"] = "sequence"
        payload["sequence"] = seq_clean
        preview["input"] = {
            "mode": pmode,
            "api_version": params.get("api_version", "v2"),
            "condition": params.get("condition") or "(default K562/Liver)",
            "length": len(seq_clean) if seq_clean else None,
        }
    elif model_id == "cellgemma":
        # Perturbation model: no sequence required
        if not (params.get("perturbation") or params.get("drug") or params.get("gene")):
            errors.append("CellGemma requires custom_params.perturbation (gene or compound name; or use cellgemma_predict for fast synchronous queries).")
        payload["input_type"] = "perturbation"
        payload["sequence"] = ""
        preview["input"] = {
            "perturbation": params.get("perturbation") or params.get("drug") or params.get("gene"),
            "cell_type": params.get("cell_type") or params.get("cell_line"),
        }
    elif generator:
        field, alias = _seed_field(model)
        seed = ""
        for candidate in (params.get(field), params.get(alias), ligand, args.get("smiles"), args.get("smi"),
                          args.get("sequence")):  # models often pass the seed as ``sequence``
            seed = _text(candidate, 4000)
            if seed:
                break
        params.pop(alias, None)
        problem = _check_seed(model_id, seed)
        if problem:
            errors.append(f"{short}: {problem}")
        if args.get("ligand_ccd"):
            errors.append(f"{short} takes no ligand besides its seed SMILES.")
        params[field] = seed
        payload["sequence"] = seed  # the web form submits a seed the same way (input_type 'sequence')
        preview["input"] = {"source": "seed SMILES", "smiles": seed[:200]}
    elif wants_structure:
        text, label, pdb_id = _structure_input(ctx, args)
        inventory = pdb_inventory(text)
        if not inventory["chains"]:
            raise ToolError(f"{label} has no ATOM records; it is not a usable PDB structure.")
        strip = args.get("strip_hetero")
        strip = True if strip is None else bool(strip)
        keep = _chain_set(args.get("keep_chains")) or None
        if keep and not keep <= set(inventory["chains"]):
            raise ToolError(f"keep_chains {sorted(keep)} not all in the structure (chains: "
                            f"{', '.join(sorted(inventory['chains']))}).")
        cleaned = clean_pdb(text, keep_chains=keep, strip_hetero=strip)
        inventory = pdb_inventory(cleaned)
        preview["structure"] = {"source": label, "chains": {c: _range_text(n) for c, n in sorted(inventory["chains"].items())},
                                "residues": sum(len(n) for n in inventory["chains"].values()),
                                "stripped_hetero": sorted(pdb_inventory(text)["hetero"]) if strip else []}
        payload.update({"input_type": "pdb_content", "pdb_content": cleaned, "pdb_id": pdb_id})
        if model_id == "type-12":
            contigs = str(params.get("contigs") or args.get("contigs") or "").strip()
            hotspots = rfdiffusion_params.parse_hotspots(params.get("hotspot_res") or args.get("hotspot_res"))
            if not contigs:
                errors.append("contigs is required. Binder example: 'A1-119/0 70-100'.")
            else:
                c_err, c_warn, summary = check_contigs(contigs, hotspots, inventory)
                errors += c_err
                warnings += c_warn
                preview["contigs"] = {"contigs": contigs, "hotspot_res": hotspots, **summary}
            params["contigs"] = contigs
            if hotspots:
                params["hotspot_res"] = ",".join(hotspots)
            supplied |= {"input_pdb", "pdb_id"}
            params["input_pdb_content"] = cleaned
        elif model_id == "proteinmpnn":
            chains = _chain_set(args.get("design_chains"))
            if chains:
                if not chains <= set(inventory["chains"]):
                    errors.append(f"design_chains {sorted(chains)} not in the structure (chains: "
                                  f"{', '.join(sorted(inventory['chains']))}).")
                params["pdb_path_chains"] = ",".join(sorted(chains))
            params["input_pdb"] = cleaned
            supplied.add("input_pdb")
            if "sampling_temp" in params:
                temps = [t for t in re.split(r"[,\s]+", str(params["sampling_temp"])) if t]
                try:
                    if not temps or any(not 0.0 < float(t) < 1.0 for t in temps):
                        raise ValueError
                except ValueError:
                    errors.append("sampling_temp must be numbers between 0 and 1 (e.g. '0.1' or '0.1,0.2').")
                params["sampling_temp"] = ",".join(temps)
        elif model_id in ("diffdock", "type-3"):
            if not ligand and not params.get("ligand"):
                errors.append("DiffDock needs ligand_smiles (the molecule to dock).")
            if ligand:
                params["ligand"] = ligand
            params.setdefault("ligand_file_type", "smiles")
            if "ligand_input_type" in {f.get("name") for f in model.get("custom_fields") or []}:
                params["ligand_input_type"] = "smiles"
            supplied |= {"protein", "ligand", "ligand_file_type", "protein_file", "protein_input_type"}
    else:
        sequence, chains, label = _sequence_input(ctx, args)
        kind = "dna" if model_id in ("evo2", "type-8") else "protein"
        valid, err = model_io_validate(sequence, kind)
        if not valid and not chains:
            errors.append(err)
        payload["sequence"] = sequence
        preview["input"] = {"source": label, "length": len(sequence), "sequence_type": kind}
        if chains:
            params["chains"] = chains
            preview["input"]["chains"] = [{"id": c["chain_id"], "length": len(c["sequence"])} for c in chains]
        if ligand:
            if model_id in ("type-9", "openfold3", "boltz2-enhanced", "type-5", "chai1", "alphafold3"):
                params["ligand_smiles"] = ligand
                if model_id == "type-5":
                    params.setdefault("ligand", ligand)
                    params.setdefault("ligand_file_type", "smiles")
                else:
                    params.setdefault("ligand_input_type", "smiles")
            else:
                errors.append(f"{short} takes no ligand.")
        if args.get("ligand_ccd"):
            params["ligand_ccd"] = str(args["ligand_ccd"])[:5].upper()
            params["ligand_input_type"] = "ccd"
        if params.get("predict_affinity") and not (ligand or args.get("ligand_ccd")):
            errors.append("predict_affinity needs a ligand (ligand_smiles).")

    if ligand:
        preview["ligand_smiles"] = ligand
    clean, p_err, p_warn = validate_params(model, params, supplied=supplied)
    errors += p_err
    warnings += p_warn
    # Keys the harness wrote itself must survive the field whitelist of the submission path.
    for key in ("input_pdb_content", "chains"):
        if key in params:
            clean[key] = params[key]
    for key in ("input_pdb", "pdb_path_chains", "ligand", "ligand_file_type", "contigs", "hotspot_res", "ligand_smiles", "ligand_input_type"):
        if key in params and key in {f.get("name") for f in model.get("custom_fields") or []}:
            clean[key] = params[key]
    payload["custom_params"] = clean
    payload["name"] = _text(args.get("name"), 120) or f"{short} run"
    preview["params"] = {k: v for k, v in clean.items() if k not in ("input_pdb_content", "input_pdb", "chains")}
    if errors:
        raise ToolError("Not submitted - fix these first: " + " ".join(f"({i}) {e}" for i, e in enumerate(errors, 1)),
                        kind="invalid_args")
    return {"model": model, "project": project, "payload": payload, "preview": preview, "warnings": warnings}


def model_io_validate(sequence: str, kind: str) -> tuple[bool, str]:
    from ..helpers import sequence_utils

    return sequence_utils.validate_sequence(sequence, kind)


def check_model_run(ctx: ToolContext, args: dict) -> dict:
    prepared = prepare_run(ctx, args)
    return _ok(f"Valid: {prepared['preview']['model_name']} in \"{prepared['project']['name']}\"; nothing was "
               "submitted. Call run_model with the same arguments to run it.",
               preview=prepared["preview"], warnings=prepared["warnings"])


# ---------------------------------------------------------------------------
# submitting
# ---------------------------------------------------------------------------
def _submit(ctx: ToolContext, prepared: dict) -> dict:
    """Send one prepared run through the UI's submission path (built-in or custom/library); returns the job summary."""
    if prepared.get("is_custom"):
        return _submit_custom(ctx, prepared)
    from flask import has_request_context, session
    from flask import has_app_context

    from ..routes.api_jobs import _handle_job_submission

    project_id = int(prepared["project"]["id"])

    def call():
        return _handle_job_submission(project_id, dict(prepared["payload"]), user_id=ctx.user_id)

    if has_request_context():
        response = call()
    else:
        # A Pandora turn runs in a background thread with no request. The submission path (audit log, role
        # lookup) reads the session and request, so give it a request of its own for this user.
        from ..app import app as flask_app

        username = str((ctx.user or {}).get("username") or (ctx.extras or {}).get("username") or "")
        with flask_app.test_request_context("/api/agent/model-run", method="POST",
                                           environ_base={"REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": "phonos-copilot"}):
            session["user_id"] = ctx.user_id
            if username:
                session["username"] = username
            response = call()
    flask_response, status = (response if isinstance(response, tuple) else (response, getattr(response, "status_code", 200)))
    data = flask_response.get_json(silent=True) or {}
    if status >= 400 or data.get("status") == "error":
        raise ToolError(f"The platform rejected the job: {data.get('message') or 'unknown error'} (HTTP {status}).",
                        kind="unavailable" if status >= 500 else "invalid_args")
    if not data.get("job_id"):
        raise ToolError("The job was accepted but no job id came back.")
    return {"job_id": data.get("job_id"), "name": data.get("name"), "model": data.get("model"),
            "status": data.get("status"), "project_id": data.get("project_id"), "cost": data.get("cost")}


def run_model(ctx: ToolContext, args: dict) -> dict:
    prepared = prepare_run(ctx, args)
    job = _submit(ctx, prepared)
    return _ok(f"Submitted {prepared['preview']['model_name']} as job {job['job_id']} ({job.get('status')}). "
               "Next: wait_for_job with this job_id, then job_scores / summarize_job_result.",
               job=job, preview=prepared["preview"], warnings=prepared["warnings"],
               client_action={"type": "job_started", "job_id": job["job_id"], "project_id": job.get("project_id"),
                              "summary": f"Started {job.get('name') or job['job_id']}"})


def run_models(ctx: ToolContext, args: dict) -> dict:
    runs = args.get("runs")
    if not isinstance(runs, list) or not runs:
        raise ToolError("runs must be a non-empty list of run_model argument objects.")
    if len(runs) > MAX_BATCH:
        raise ToolError(f"At most {MAX_BATCH} runs per call; split the list.")
    base = {k: v for k, v in args.items() if k != "runs"}
    prepared: list[dict] = []
    problems: list[str] = []
    for index, item in enumerate(runs, 1):
        if not isinstance(item, dict):
            problems.append(f"run {index}: must be an object.")
            continue
        try:
            prepared.append(prepare_run(ctx, {**base, **item}))
        except ToolError as exc:
            problems.append(f"run {index}: {exc}")
    if problems:  # nothing is submitted unless every run is valid
        raise ToolError("No run was submitted. " + " | ".join(problems), kind="invalid_args")
    jobs, failed = [], []
    for index, item in enumerate(prepared, 1):
        try:
            jobs.append({"run": index, **_submit(ctx, item)})
        except ToolError as exc:
            failed.append({"run": index, "error": str(exc)})
    ids = [j["job_id"] for j in jobs]
    summary = f"Submitted {len(jobs)} of {len(prepared)} job(s)."
    if ids:
        summary += " Next: wait_for_job with job_ids to wait for all of them."
    return {"ok": bool(jobs), "summary": summary, "jobs": jobs, "job_ids": ids, "failed": failed,
            "warnings": [w for item in prepared for w in item["warnings"]][:12]}


# ---------------------------------------------------------------------------
# patching designed sequences (keep a pocket or motif)
# ---------------------------------------------------------------------------
def _positions(raw: Any) -> list[int]:
    """``"28-31, 49"`` or ``[28, 29]`` -> ``[28, 29, 30, 31, 49]``."""
    numbers: list[int] = []
    for part in (raw if isinstance(raw, (list, tuple)) else re.split(r"[,\s;]+", str(raw or ""))):
        text = str(part).strip()
        if not text:
            continue
        match = re.fullmatch(r"(-?\d+)(?:-(\d+))?", text)
        if not match:
            raise ToolError(f"'{text}' is not a residue number or range (use e.g. '28-31,49').")
        first = int(match.group(1))
        last = int(match.group(2) or first)
        if last < first or last - first > 2000:
            raise ToolError(f"'{text}' is not a usable range.")
        numbers.extend(range(first, last + 1))
    return numbers


def chain_residues(text: str, chain: str) -> list[tuple[int, str]]:
    """``[(residue number, one-letter code)]`` of a chain in file order (first model, ATOM records)."""
    seen: list[tuple[int, str]] = []
    last = None
    for line in text.splitlines():
        record = line[:6].strip()
        if record == "ENDMDL":
            break
        if record != "ATOM" or len(line) < 27 or (line[21:22] or " ").strip() != chain:
            continue
        key = (line[22:26], line[26:27])
        if key == last:
            continue
        last = key
        letter = model_io._residue_letter(line[17:20].strip()) or "X"
        try:
            seen.append((int(line[22:26]), letter))
        except ValueError:
            continue
    return seen


def fasta_patch(ctx: ToolContext, args: dict) -> dict:
    """Copy fixed residues (a pocket, a motif) into designed sequences."""
    pool: list[dict] = []
    if isinstance(args.get("sequences"), list):
        pool = [{"label": f"sequence {i}", "sequence": "".join(str(s).split())}
                for i, s in enumerate(args["sequences"], 1) if str(s).strip()]
    elif args.get("source_job_id"):
        text, name = _artifact_text(ctx, str(args["source_job_id"]), str(args.get("source_artifact") or ""), 2_000_000)
        pool = [{"label": r["header"][:80], "sequence": r["sequence"]} for r in designed_records(fasta_records(text))]
        if not pool:
            raise ToolError(f"{name} contains no FASTA records.")
    elif args.get("fasta_path"):
        pool = [{"label": r["header"][:80], "sequence": r["sequence"]}
                for r in designed_records(fasta_records(_workspace_text(ctx, str(args["fasta_path"]))))]
    if not pool:
        raise ToolError("Pass sequences, or source_job_id (+source_artifact) / fasta_path of a FASTA file.")
    pick = _int(args.get("fasta_chain"), default=None)

    fixes: dict[int, str] = {}
    fixed = args.get("fixed")
    if isinstance(fixed, str):
        fixed = dict(item.split("=", 1) for item in re.split(r"[,\s;]+", fixed) if "=" in item)
    if isinstance(fixed, dict):
        for key, letter in fixed.items():
            if not str(key).isdigit() or not re.fullmatch(r"[A-Za-z]", str(letter)):
                raise ToolError(f"fixed entries look like {{'28': 'F'}}: got {key!r}: {letter!r}.")
            fixes[int(key)] = str(letter).upper()
    source = ""
    template = {k[9:]: v for k, v in args.items() if k.startswith("template_") and v not in (None, "")}
    if template.get("positions") or any(k in template for k in ("file_id", "workspace_path", "source_job_id", "pdb_id")):
        text, label, _ = _structure_input(ctx, {k: v for k, v in template.items() if k != "chain" and k != "positions"})
        chains = pdb_inventory(text)["chains"]
        chain = str(template.get("chain") or (sorted(chains)[0] if chains else "")).strip()
        residues = chain_residues(text, chain)
        if not residues:
            raise ToolError(f"{label} has no chain '{chain}' (chains: {', '.join(sorted(chains)) or 'none'}).")
        index_of = {number: (i, letter) for i, (number, letter) in enumerate(residues, 1)}
        wanted = _positions(template.get("positions"))
        if not wanted:
            raise ToolError("template_positions is required with a template structure, e.g. '28-31,49-52'.")
        missing = [n for n in wanted if n not in index_of]
        if missing:
            raise ToolError(f"Residues {_range_text(set(missing))} are not in chain {chain} of {label} "
                            f"(it has {_range_text(set(index_of))}).")
        for number in wanted:
            index, letter = index_of[number]
            fixes[index] = letter
        source = f"{label} chain {chain}, residues {_range_text(set(wanted))}"
    if not fixes:
        raise ToolError("Nothing to patch: pass fixed={'28': 'F', ...} or a template structure with "
                        "template_positions.")

    out, changed_total = [], 0
    for item in pool[:200]:
        pieces = item["sequence"].split("/")
        target = (pick - 1) if pick else (0 if len(pieces) == 1 else None)
        if target is None:
            raise ToolError("The sequences have several chains ('A/B'): pass fasta_chain to say which one to patch.")
        if not 0 <= target < len(pieces):
            raise ToolError(f"fasta_chain {pick} is out of range; the sequence has {len(pieces)} chain(s).")
        chars = list(pieces[target])
        too_far = [i for i in fixes if i > len(chars) or i < 1]
        if too_far:
            raise ToolError(f"Position(s) {_range_text(set(too_far))} are outside the {len(chars)}-residue chain "
                            f"of {item['label']!r}; the template numbering does not match this design.")
        changed = 0
        for index, letter in fixes.items():
            if chars[index - 1] != letter:
                chars[index - 1] = letter
                changed += 1
        pieces[target] = "".join(chars)
        changed_total += changed
        out.append({"label": item["label"], "sequence": "/".join(pieces), "changed": changed})
    saved = ""
    if args.get("save_as"):
        from . import workspace
        from .cowork_tools import _owner

        text = "".join(f">patched_{i} {row['label']}\n{row['sequence']}\n" for i, row in enumerate(out, 1))
        try:
            saved = workspace.write_text(ctx.db, _owner(ctx), str(args["save_as"]), text, chat_id=ctx.chat_id)["path"]
        except workspace.WorkspaceError as exc:
            raise ToolError(str(exc)) from exc
    return _ok(f"Patched {len(out)} sequence(s) at {len(fixes)} position(s); {changed_total} residue(s) changed"
               + (f"; saved to {saved}" if saved else "") + ". Pass each sequence to run_models "
               "(sequence=...; for a 'A/B' complex use chains).",
               sequences=out, positions=len(fixes), source=source or "fixed residues", saved=saved or None)


# ---------------------------------------------------------------------------
# scoring
# ---------------------------------------------------------------------------
def _first_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, (list, tuple)):
        for item in value:
            found = _first_number(item)
            if found is not None:
                return found
    return None


def _best(value: Any, *, high: bool = True) -> float | None:
    numbers = [n for n in (_first_number(v) for v in (value if isinstance(value, (list, tuple)) else [value]))
               if n is not None]
    return (max(numbers) if high else min(numbers)) if numbers else None


def _affinity_values(raw: Any) -> dict:
    """Pull affinity_pred_value / probability_binary out of Boltz-2's nested ``affinities``."""
    found: dict[str, float] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                lowered = str(key).lower()
                if lowered.startswith("affinity_pred_value") and "affinity" not in found:
                    number = _first_number(value)
                    if number is not None:
                        found["affinity"] = number
                elif lowered.startswith("affinity_probability_binary") or lowered == "probability_binary":
                    number = _first_number(value)
                    if number is not None:
                        found.setdefault("binder_probability", number)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(raw)
    return found


def _fasta_scores(text: str) -> dict:
    scores, recovery = [], []
    for record in designed_records(fasta_records(text)):
        header = record["header"]
        match = re.search(r"(?:^|[ ,])score=([-\d.eE]+)", header)
        if match:
            try:
                scores.append(float(match.group(1)))
            except ValueError:
                pass
        match = re.search(r"seq_recovery=([-\d.eE]+)", header)
        if match:
            try:
                recovery.append(float(match.group(1)))
            except ValueError:
                pass
    out: dict[str, Any] = {}
    if scores:
        out["sequences"] = len(scores)
        out["best_mpnn_score"] = min(scores)
    if recovery:
        out["best_seq_recovery"] = max(recovery)
    return out


def _extract_json_metrics(raw: dict, metrics: dict[str, Any]) -> None:
    """Pull quantitative metrics from AlphaGenome 2, ThermoMPNN, GNINA, P2Rank, ADMET-AI, AMPLIFY, BioEmu-2, Evo 2, REINVENT 4."""
    if not isinstance(raw, dict):
        return
    # AlphaGenome 2 / v1 metrics
    ag = raw.get("alphagenome_output") if isinstance(raw.get("alphagenome_output"), dict) else raw
    vs = ag.get("variant_scores") or ag.get("interval_scores")
    if isinstance(vs, dict) and isinstance(vs.get("rows"), list) and vs["rows"]:
        top_row = vs["rows"][0]
        if isinstance(top_row, dict):
            q = _first_number(top_row.get("quantile_score"))
            r = _first_number(top_row.get("raw_score"))
            if q is not None:
                metrics.setdefault("top_quantile_score", round(q, 4))
            if r is not None:
                metrics.setdefault("top_raw_score", round(r, 4))
    ve = ag.get("variant_effects")
    if isinstance(ve, dict) and ve:
        deltas = [_first_number(v.get("max_abs_diff")) for v in ve.values() if isinstance(v, dict)]
        deltas = [d for d in deltas if d is not None]
        if deltas:
            metrics.setdefault("max_track_delta", round(max(deltas), 4))
    grad = ag.get("gradients")
    if isinstance(grad, dict) and grad.get("enhancers_above_threshold") is not None:
        metrics.setdefault("enhancers_called", int(grad["enhancers_above_threshold"]))
    emb = ag.get("cell_embeddings")
    if isinstance(emb, dict) and emb.get("num_cells"):
        metrics.setdefault("cells_encoded", int(emb["num_cells"]))

    # ThermoMPNN (ddG kcal/mol — lower/more negative is more stabilizing)
    muts = raw.get("mutations") or raw.get("top_stabilizing")
    if isinstance(muts, list) and muts and isinstance(muts[0], dict):
        ddgs = [_first_number(m.get("ddg") if m.get("ddg") is not None else m.get("ddG")) for m in muts if isinstance(m, dict)]
        ddgs = [d for d in ddgs if d is not None]
        if ddgs:
            metrics.setdefault("best_ddg", round(min(ddgs), 4))
            metrics.setdefault("stabilizing_count", sum(1 for d in ddgs if d <= -0.5))
        llrs = [_first_number(m.get("llr") if m.get("llr") is not None else m.get("score")) for m in muts if isinstance(m, dict) and ("llr" in m or "log_likelihood_ratio" in m)]
        if llrs:
            metrics.setdefault("best_mutation_llr", round(max(llrs), 4))
    best_ddg = _first_number(raw.get("best_ddg"))
    if best_ddg is not None:
        metrics.setdefault("best_ddg", round(best_ddg, 4))

    # AMPLIFY zero-shot fitness / perplexity
    for lk in ("best_mutation_llr", "top_llr"):
        lv = _first_number(raw.get(lk))
        if lv is not None:
            metrics.setdefault("best_mutation_llr", round(lv, 4))
    perp = _first_number(raw.get("perplexity") or raw.get("mean_perplexity"))
    if perp is not None:
        metrics.setdefault("perplexity", round(perp, 4))

    # GNINA / Vina docking
    poses = raw.get("poses") or raw.get("scores")
    if isinstance(poses, list) and poses and isinstance(poses[0], dict):
        cnn_s = [_first_number(p.get("cnn_score") or p.get("CNNscore")) for p in poses if isinstance(p, dict)]
        cnn_s = [v for v in cnn_s if v is not None]
        if cnn_s:
            metrics.setdefault("cnn_score", round(max(cnn_s), 4))
        cnn_a = [_first_number(p.get("cnn_affinity") or p.get("CNNaffinity")) for p in poses if isinstance(p, dict)]
        cnn_a = [v for v in cnn_a if v is not None]
        if cnn_a:
            metrics.setdefault("cnn_affinity", round(max(cnn_a), 4))
        vina = [_first_number(p.get("vina_affinity") or p.get("minimizedAffinity") or p.get("affinity")) for p in poses if isinstance(p, dict)]
        vina = [v for v in vina if v is not None]
        if vina:
            metrics.setdefault("vina_affinity", round(min(vina), 4))

    # P2Rank pockets
    pockets = raw.get("pockets")
    if isinstance(pockets, list) and pockets and isinstance(pockets[0], dict):
        ps = _first_number(pockets[0].get("score"))
        pp = _first_number(pockets[0].get("probability"))
        if ps is not None:
            metrics.setdefault("top_pocket_score", round(ps, 4))
        if pp is not None:
            metrics.setdefault("top_pocket_probability", round(pp, 4))

    # BioEmu-2 ensembles
    if raw.get("num_conformations") is not None or raw.get("num_samples") is not None:
        nc = _first_number(raw.get("num_conformations") if raw.get("num_conformations") is not None else raw.get("num_samples"))
        if nc is not None:
            metrics.setdefault("conformations", int(nc))
    pr = _first_number(raw.get("physicality_pass_rate"))
    if pr is not None:
        metrics.setdefault("physicality_pass_rate", round(pr, 4))

    # ADMET-AI / molecule generators (REINVENT 4, MolMIM, GenMol)
    mols = raw.get("molecules") or raw.get("predictions") or raw.get("results")
    if isinstance(mols, list) and mols and isinstance(mols[0], dict):
        qeds = [_first_number(m.get("QED") if m.get("QED") is not None else m.get("qed") or m.get("score")) for m in mols if isinstance(m, dict)]
        qeds = [q for q in qeds if q is not None and 0.0 <= q <= 1.0]
        if qeds:
            metrics.setdefault("best_qed", round(max(qeds), 4))
        metrics.setdefault("molecules_generated", len(mols))

    # Evo 2
    ll = _first_number(raw.get("log_likelihood") or raw.get("mean_log_prob"))
    if ll is not None:
        metrics.setdefault("log_likelihood", round(ll, 4))


def job_metrics(ctx: ToolContext, job: dict) -> dict:
    policy = load_json(job.get("policy"), {})
    policy = policy if isinstance(policy, dict) else {}
    msg_meta = load_json(job.get("message"), {})
    msg_meta = msg_meta if isinstance(msg_meta, dict) else {}
    combined = {**msg_meta, **policy}
    metrics: dict[str, Any] = {}
    confidence = _best(combined.get("confidence_scores") or combined.get("confidence_score") or combined.get("ranking_score"))
    if confidence is not None:
        metrics["confidence"] = round(confidence, 4)
    iptm = _best(combined.get("iptm_scores") or combined.get("iptm_score") or combined.get("iptm"))
    if iptm is not None:
        metrics["iptm"] = round(iptm, 4)
    ptm = _best(combined.get("ptm_scores") or combined.get("ptm_score") or combined.get("ptm"))
    if ptm is not None:
        metrics["ptm"] = round(ptm, 4)
    plddt = _best(combined.get("complex_plddt_scores") or combined.get("complex_plddt") or combined.get("plddt_avg") or combined.get("mean_plddt"))
    if plddt is not None:
        metrics["plddt"] = round(plddt * (100 if plddt <= 1.0 else 1), 2)
    pose = _best(combined.get("pose_confidence") or combined.get("best_confidence"))
    if pose is not None:
        metrics["pose_confidence"] = round(pose, 4)
    metrics.update({k: round(v, 4) for k, v in _affinity_values(combined.get("affinities")).items()})
    _extract_json_metrics(combined, metrics)

    # For completed jobs, also inspect FASTA / JSON artifacts when policy didn't already carry the key metric
    if str(job.get("status")).lower() in ("completed", "complete"):
        model_str = str(job.get("model") or "")
        try:
            project = _require_project(ctx, job.get("project_id"))
            arts = _job_artifacts(project, job)
            if model_str == "proteinmpnn" or (not metrics and any(a["name"].lower().endswith((".fasta", ".fa", ".faa")) for a in arts)):
                fastas = [a for a in arts if a["name"].lower().endswith((".fasta", ".fa", ".faa"))]
                if fastas:
                    text, _ = _read_text(fastas[0]["path"], 2_000_000)
                    metrics.update(_fasta_scores(text))
            if not metrics:
                jsons = [a for a in arts if a["name"].lower().endswith(".json")]
                if jsons and jsons[0].get("size", 0) <= 4_000_000:
                    text, _ = _read_text(jsons[0]["path"], 2_000_000)
                    parsed = load_json(text, None)
                    if isinstance(parsed, dict):
                        _extract_json_metrics(parsed, metrics)
        except ToolError:
            pass
    return metrics


RANK_KEYS = {
    "confidence": True, "iptm": True, "ptm": True, "plddt": True, "pose_confidence": True,
    "binder_probability": True, "affinity": False, "best_mpnn_score": False, "best_seq_recovery": True,
    "best_ddg": False, "best_mutation_llr": True, "perplexity": False,
    "cnn_score": True, "cnn_affinity": True, "vina_affinity": False,
    "top_pocket_score": True, "top_pocket_probability": True,
    "top_quantile_score": True, "top_raw_score": True, "max_track_delta": True, "enhancers_called": True,
    "best_qed": True, "log_likelihood": True, "conformations": True, "physicality_pass_rate": True,
}
AUTO_RANK = (
    "iptm", "confidence", "plddt", "pose_confidence", "cnn_affinity", "cnn_score", "vina_affinity",
    "best_ddg", "best_mpnn_score", "best_mutation_llr", "top_pocket_score",
    "top_quantile_score", "top_raw_score", "max_track_delta", "best_qed", "log_likelihood",
)


def job_scores(ctx: ToolContext, args: dict) -> dict:
    ids = args.get("job_ids")
    if isinstance(ids, str):
        ids = [p for p in re.split(r"[,\s]+", ids) if p]
    if not isinstance(ids, list) or not ids:
        raise ToolError("Pass job_ids (a list of job ids).")
    if len(ids) > 60:
        raise ToolError("At most 60 jobs per call.")
    rank_by = str(args.get("rank_by") or "").strip().lower()
    if rank_by and rank_by not in RANK_KEYS:
        raise ToolError(f"rank_by must be one of: {', '.join(RANK_KEYS)}.")
    rows, problems = [], []
    for ref in ids:
        try:
            job = _require_job(ctx, str(ref))
        except ToolError as exc:
            problems.append({"job_id": str(ref), "error": str(exc)})
            continue
        rows.append({"job_id": job.get("job_id"), "name": job.get("name"), "model": job.get("model"),
                     "status": job.get("status"), "metrics": job_metrics(ctx, job)})
    key = rank_by or next((k for k in AUTO_RANK if any(k in r["metrics"] for r in rows)), "")
    if key:
        high = RANK_KEYS[key]
        have = [r for r in rows if key in r["metrics"]]
        have.sort(key=lambda r: r["metrics"][key], reverse=high)
        rest = [r for r in rows if key not in r["metrics"]]
        rows = have + rest
        for position, row in enumerate(have, 1):
            row["rank"] = position
    top = _int(args.get("top"), default=None)
    if top:
        rows = rows[:max(1, top)]
    pending = [r["job_id"] for r in rows if str(r["status"]).lower() not in ("completed", "complete")]
    summary = f"Scored {len(rows)} job(s)" + (f", ranked by {key} ({'higher' if RANK_KEYS[key] else 'lower'} is better)"
                                               if key else ", no common metric yet")
    if pending:
        summary += f"; {len(pending)} not finished"
    return _ok(summary + ".", ranked_by=key or None, rows=rows, not_finished=pending, errors=problems)


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------
_RUN_ARGS = {
    "model_id": {
        "type": "string",
        "description": "Any built-in model id (type-12, proteinmpnn, type-9, openfold3, diffdock, alphagenome, evo2, molmim, genmol, cellgemma), "
                       "deployed Model Library id (ligandmpnn, thermompnn, bioemu2, chai1, alphafold3, omegafold, p2rank, gnina, admet-ai, reinvent4, amplify, esm2, foldseek, prostt5, chemberta, dnabert2), "
                       "or custom BYOM id (user-model-<id>).",
    },
    "project_id": {"type": "integer"},
    "name": {"type": "string"},
    "sequence": {"type": "string", "description": "Protein or DNA sequence / FASTA (omit for coordinate-mode AlphaGenome 2, CellGemma, or structure-only models)."},
    "chains": {"type": "array", "items": {"type": "object"},
               "description": "Complex: [{sequence, molecule_type, chain_id}, ...] (Boltz-2, OpenFold3)."},
    "file_id": {"type": "integer", "description": "A project file: PDB/SDF/H5AD for design, docking, stability, pocket or cell-conditioning models; a FASTA / plain-sequence file for sequence models (Boltz-2, ESMFold, ...; use sequence_index to pick a record)."},
    "workspace_path": {"type": "string", "description": "A file of the Pandora workspace."},
    "source_job_id": {"type": "string", "description": "Use an output file of this job as input."},
    "source_artifact": {"type": "string", "description": "File name (or unique part, e.g. 'design_2') in that job."},
    "sequence_index": {"type": "integer", "description": "Which designed sequence of a FASTA output (1-based, default 1)."},
    "fasta_chain": {"type": "integer", "description": "Chain of a 'A/B' multi-chain sequence to use (1-based)."},
    "pdb_id": {"type": "string", "description": "Fetch this entry from RCSB (e.g. 1OXR)."},
    "keep_chains": {"type": "string", "description": "Keep only these chains of the structure, e.g. 'A'."},
    "design_chains": {"type": "string", "description": "ProteinMPNN: chains to design, e.g. 'B'."},
    "strip_hetero": {"type": "boolean", "description": "Remove waters/ligands from the structure (default true)."},
    "ligand_smiles": {"type": "string"},
    "ligand_ccd": {"type": "string"},
    "custom_params": {"type": "object", "description": "The model's own fields (see model_guide), e.g. contigs, hotspot_res, variant_str, condition, mode."},
    "inputs": {"type": "object", "description": "Alias for custom_params (convenient for deployed Model Library / custom BYOM schemas)."},
}

MODEL_RUN_SPECS: list[ToolSpec] = [
    ToolSpec(
        "model_guide",
        "Playbook, exact input schema, score interpretation, chaining advice, and live readiness for ANY Phonos bio model "
        "(built-in cloud/local, all 34 Model Library models, and custom BYOM endpoints). Call before the first run of a "
        "model; without model_id it lists the full fleet and all multi-stage recipes.",
        _schema({"model_id": {"type": "string"}}), model_guide, "Run",
    ),
    ToolSpec(
        "design_recipe",
        "Multi-stage scientific campaign plan with live readiness, local/library fallbacks, and quantitative stage gates: "
        "protein_binder, small_molecule_binder, ligand_aware_design, motif_scaffold, sequence_redesign, stability_optimization, "
        "ligand_screening, hit_to_lead_admet, conformational_ensemble, structure_validation, protein_homolog_search, "
        "genomic_variant_effect, regulatory_enhancer_mapping, perturbation_analysis, dna_sequence_design. Without recipe it lists them.",
        _schema({"recipe": {"type": "string"}}), design_recipe, "Run",
    ),
    ToolSpec(
        "check_model_run",
        "Validate a model run WITHOUT submitting it (works for built-in, deployed Model Library, and custom BYOM models): "
        "checks readiness, structure chains, RFdiffusion contigs/hotspots, DNA vs protein alphabet, file_ids, parameter ranges, "
        "and SMILES. Same arguments as run_model.",
        _schema(_RUN_ARGS, ["model_id"]), check_model_run, "Run",
    ),
    ToolSpec(
        "run_model",
        "Run ANY ready Phonos bio model directly (built-in: RFdiffusion, ProteinMPNN, Boltz-2, DiffDock, OpenFold3, AlphaGenome 2, "
        "Evo 2, MolMIM, GenMol, CellGemma; deployed Model Library: LigandMPNN, ThermoMPNN, BioEmu-2, Chai-1, AlphaFold 3, OmegaFold, "
        "P2Rank, GNINA, ADMET-AI, REINVENT 4, AMPLIFY, ESM-2, Foldseek, ProstT5, ChemBERTa-2, DNABERT-2; or Custom BYOM user-model-<id>). "
        "Validates first, submits through Phonos's job path, and returns job_id for wait_for_job and job_scores.",
        _schema(_RUN_ARGS, ["model_id"]), run_model, "Run", approval=True, mutates=True,
    ),
    ToolSpec(
        "run_models",
        "Submit up to 8 runs in ONE step (fan-out across built-in OR deployed Model Library / BYOM models): shared arguments at "
        "top level, per-run overrides in runs[] (e.g. 8 LigandMPNN/Boltz-2/GNINA/AlphaGenome runs). Validates all before submitting "
        "any; returns job_ids for wait_for_job and job_scores.",
        _schema({**_RUN_ARGS, "runs": {"type": "array", "items": {"type": "object"},
                                       "description": "Per-run overrides of the top-level arguments."}},
                ["model_id", "runs"]),
        run_models, "Run", approval=True, mutates=True,
    ),
    ToolSpec(
        "fasta_patch",
        "Copy fixed residues into designed sequences - e.g. put a binding pocket or motif back after ProteinMPNN, "
        "which cannot fix positions. Sequences come from a FASTA output (source_job_id + source_artifact), a "
        "workspace FASTA (fasta_path) or a list; the residues from fixed={'28':'F'} or from a structure "
        "(template_file_id / template_workspace_path / template_source_job_id / template_pdb_id, template_chain, "
        "template_positions in the structure's numbering, e.g. '28-31,49-52'). Needs the same chain length and order "
        "as the template. save_as writes a FASTA into the workspace.",
        _schema({"sequences": {"type": "array", "items": {"type": "string"}},
                 "source_job_id": {"type": "string"}, "source_artifact": {"type": "string"},
                 "fasta_path": {"type": "string"}, "fasta_chain": {"type": "integer"},
                 "fixed": {"type": "object"},
                 "template_file_id": {"type": "integer"}, "template_workspace_path": {"type": "string"},
                 "template_source_job_id": {"type": "string"}, "template_source_artifact": {"type": "string"},
                 "template_pdb_id": {"type": "string"}, "template_chain": {"type": "string"},
                 "template_positions": {"type": "string"}, "save_as": {"type": "string"}}),
        fasta_patch, "Run", mutates=True,
    ),
    ToolSpec(
        "job_scores",
        "Unified score & ranking table across many jobs: Boltz-2/Chai-1/AlphaFold3 confidence, pTM, ipTM, pLDDT, affinity; "
        "DiffDock & GNINA pose/CNN/Vina scores; ProteinMPNN/LigandMPNN score & recovery; ThermoMPNN ddG; AMPLIFY mutation LLR; "
        "P2Rank pocket score; AlphaGenome 2 raw/quantile scores, track deltas & enhancers; ADMET-AI/REINVENT/GenMol QED; Evo 2 likelihood.",
        _schema({"job_ids": {"type": "array", "items": {"type": "string"}},
                 "rank_by": {"type": "string", "enum": list(RANK_KEYS)},
                 "top": {"type": "integer"}}, ["job_ids"]),
        job_scores, "Run",
    ),
]
