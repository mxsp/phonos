"""Model runs for Copilot: what the models can do, whether they are ready, and running them.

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
        "next": ["proteinmpnn-re"],
        "example": {"custom_params": {"contigs": "A1-119/0 70-100", "hotspot_res": "A30,A33,A45",
                                       "diffusion_steps": 50, "num_designs": 4}},
    },
    "proteinmpnn-re": {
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
        "next": ["type-9", "openfold3", "esmfold-re"],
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
        "next": ["diffdock-re", "type-12"],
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
    "esmfold-re": {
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
    "diffdock-re": {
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
        "next": ["type-9", "diffdock-re"],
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
        "next": ["type-9", "diffdock-re"],
        "example": {"custom_params": {"smiles": "<template>", "num_molecules": 20, "scoring": "QED"}},
    },
    "alphagenome": {
        "role": "regulatory genomics predictor",
        "summary": "AlphaGenome (Google DeepMind): predicts functional genomic tracks (RNA-seq, DNase, ATAC, CAGE, "
                   "ChIP-histone, TF binding, splicing, contact maps) and variant effects across 16 kb to 1 Mb DNA windows.",
        "use_for": ["predicting regulatory tracks over a promoter, enhancer, or locus",
                    "scoring non-coding or splice-altering genetic variants (ref vs alt delta)",
                    "comparing candidate synthetic regulatory sequences"],
        "not_for": ["protein 3D folding or small-molecule docking"],
        "inputs": "DNA sequence (sequence mode) or genomic interval/variant coordinates (interval/variant mode); check "
                  "exact fields below.",
        "outputs": "alphagenome_<job>.json (track arrays/summaries) and alphagenome_<job>_summary.png (multi-track "
                   "figure — open directly in the side frame with artifact_from_job!).",
        "next": ["evo2", "cellgemma"],
        "example": {"custom_params": {"mode": "sequence", "organism": "human"}},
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
        "next": ["alphagenome", "esmfold-re"],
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
    "alphafold2-re": {
        "role": "MSA-backed monomer structure predictor",
        "summary": "AlphaFold2: high-accuracy single-chain protein structure prediction using evolutionary MSAs.",
        "use_for": ["high-accuracy monomer folding when evolutionary homologs exist",
                    "cross-checking Boltz-2 / OpenFold3 / ESMFold predictions"],
        "not_for": ["small-molecule ligand complexes (use Boltz-2 or OpenFold3)"],
        "inputs": "Protein amino-acid sequence.",
        "outputs": "Ranked PDB structures with per-residue pLDDT in B-factor and PAE metrics; open top PDB via artifact_from_job.",
        "next": ["diffdock-re", "type-6"],
        "example": {"sequence": "<protein sequence>"},
    },
    "alphafold2-re-multimer": {
        "role": "protein-protein complex predictor",
        "summary": "AlphaFold2-Multimer: predicts 3D structures of multi-chain protein complexes with ipTM/pTM interface confidence.",
        "use_for": ["validating protein-protein binder interfaces alongside Boltz-2 / OpenFold3"],
        "not_for": ["small-molecule ligands (use Boltz-2 / OpenFold3)"],
        "inputs": "Multi-chain sequences (chains=[...]).",
        "outputs": "Complex PDB structures + ipTM/pTM scores; open best PDB via artifact_from_job.",
        "next": ["type-12", "proteinmpnn-re"],
        "example": {"chains": [{"sequence": "<target>", "molecule_type": "protein"}, {"sequence": "<binder>", "molecule_type": "protein"}]},
    },
    "boltz2-enhanced": {
        "role": "advanced co-folding & affinity predictor",
        "summary": "Boltz-2 Enhanced: extended Boltz-2 workflow for protein/nucleic-acid/ligand complexes and binding affinity.",
        "use_for": ["high-accuracy complex prediction and affinity ranking"],
        "inputs": "sequence or chains=[...] + optional ligand_smiles / ligand_ccd.",
        "outputs": "mmCIF structures, ligand SDFs, confidence/ipTM/affinity metadata.",
        "next": ["diffdock-re"],
        "example": {"sequence": "<protein sequence>", "ligand_smiles": "<SMILES>", "custom_params": {"predict_affinity": True}},
    },
    "type-6": {
        "role": "metal binding site predictor",
        "summary": "Metal3D: predicts 3D metal-ion binding sites and coordination probabilities on a protein structure.",
        "use_for": ["locating Zn/Fe/Mg/Ca/Cu coordination pockets on natural or designed proteins"],
        "inputs": "Protein PDB structure (file_id, workspace_path, source_job_id+source_artifact, or pdb_id).",
        "outputs": "Predicted metal coordinates/cube density and annotated PDB.",
        "next": ["proteinmpnn-re"],
        "example": {"pdb_id": "1CA2"},
    },
    "msa-search": {
        "role": "multiple sequence alignment generator",
        "summary": "MSA Search: builds deep multiple sequence alignments (A3M) for downstream structure predictors.",
        "use_for": ["generating reusable MSAs before AlphaFold2, Boltz-2, or OpenFold3 runs"],
        "inputs": "Protein sequence.",
        "outputs": "A3M alignment file usable as msa_input in downstream jobs.",
        "next": ["openfold3", "type-9", "alphafold2-re"],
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
PLAYBOOKS["type-0"] = PLAYBOOKS["esmfold-re"]
PLAYBOOKS["type-2"] = PLAYBOOKS["alphafold2-re"]
PLAYBOOKS["type-3"] = PLAYBOOKS["diffdock-re"]
PLAYBOOKS["type-4"] = PLAYBOOKS["proteinmpnn-re"]
PLAYBOOKS["type-8"] = PLAYBOOKS["evo2"]

# What to run when a recipe's model is switched off on this installation.
FALLBACKS: dict[str, tuple[str, ...]] = {
    "esmfold-re": ("openfold3", "type-9"),
    "openfold3": ("type-9",),
    "type-9": ("openfold3",),
    "genmol": ("molmim",),
    "molmim": ("genmol",),
}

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
            {"id": "sequences", "model": "proteinmpnn-re",
             "do": "run_models over the best designs: source_job_id + source_artifact '<job>_design_<i>.pdb', "
                   "design_chains = the binder chain, num_seq_per_target 8, sampling_temp 0.2.",
             "gate": "Keep sequences with the best (lowest) score per design."},
            {"id": "screen", "model": "esmfold-re",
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
                                   "A) redesign the natural scaffold: proteinmpnn-re on the template chain "
                                   "(ligand stripped) with num_seq_per_target 16-32, sampling_temp 0.2-0.3, then patch "
                                   "the native pocket residues back into each sequence (python or ws_edit). "
                                   "B) new scaffolds around the pocket: type-12 motif scaffolding that keeps the pocket "
                                   "residues as motif segments (contigs like '20-40/A28-31/10-20/A49-52/20-40'), then "
                                   "proteinmpnn-re, then patch the motif residues back."},
            {"id": "validate", "model": "type-9",
             "do": "run_models: sequence + ligand_smiles, predict_affinity true, diffusion_samples 3. job_scores by "
                   "iptm.",
             "gate": "Complex confidence >= 0.8, ligand ipTM >= 0.7, backbone RMSD to the design <= 2 A and the "
                     "ligand sits in the intended pocket (structure_contacts: pocket residues within 4 A, no clashes)."},
            {"id": "pose_check", "model": "diffdock-re",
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
            {"id": "sequences", "model": "proteinmpnn-re", "do": "Design sequences, then patch the motif residues back."},
            {"id": "validate", "model": "esmfold-re",
             "do": "Fold the sequences; keep pLDDT >= 80 and motif RMSD <= 1 A (structure_compare) to the original."},
        ],
    },
    "sequence_redesign": {
        "title": "Redesign the sequence of a known structure",
        "when": "Improve solubility or stability or diversify a sequence while keeping the fold.",
        "stages": [
            {"id": "design", "model": "proteinmpnn-re", "do": "num_seq_per_target 16, use_soluble_model if wanted."},
            {"id": "screen", "model": "esmfold-re", "do": "Fold every sequence; keep pLDDT >= 80."},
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
            {"id": "dock", "model": "diffdock-re", "do": "run_models over the shortlist (ligand_smiles each)."},
            {"id": "affinity", "model": "type-9",
             "do": "run_models with predict_affinity true for the best poses; job_scores by affinity."},
        ],
    },
    "structure_validation": {
        "title": "Validate a predicted or designed structure",
        "when": "You have a sequence and want to know if it folds and is consistent across predictors.",
        "stages": [
            {"id": "fold", "model": "esmfold-re", "do": "Quick pLDDT."},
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
             "do": "check_model_run then run_model on alphagenome (sequence, interval, or variant mode). Wait with wait_for_job."},
            {"id": "visualize", "do": "Open alphagenome_<job>_summary.png directly with artifact_from_job and summarize peak modalities/deltas in a Markdown/CSV artifact."},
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
        "when": "Generating or optimizing DNA sequences with Evo 2 and verifying regulatory activity.",
        "stages": [
            {"id": "generate", "model": "evo2",
             "do": "check_model_run then run_model on evo2 with the seed DNA sequence; wait with wait_for_job."},
            {"id": "screen", "model": "alphagenome",
             "do": "Evaluate top generated candidates on alphagenome to inspect predicted RNA-seq/DNase/ATAC/CAGE tracks."},
            {"id": "visualize", "do": "Create a comparison table + open summary plots via artifact_from_job / make_chart; persist candidates via graph_upsert."},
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


def _endpoint_for(model_id: str) -> tuple[str, str]:
    """``(kind, host)``: where a built-in model's requests go – ``nvidia_cloud``, ``self_hosted`` or ``unknown``."""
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
        has_key = _nvidia_key_state(ctx) if key_present is None else key_present
        info["has_key"] = has_key
        if not has_key:
            info["note"] = ("It calls NVIDIA's cloud NIM and no NVIDIA API key is configured "
                            "(Server Settings -> API keys); every NVIDIA-hosted model fails the same way.")
            return info
    info["ready"] = True
    where = {"nvidia_cloud": "NVIDIA's cloud NIM", "self_hosted": f"the self-hosted NIM at {host}"}.get(kind, "its endpoint")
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
    """A compact "Model fleet" section for the system prompt (built-in/cloud + local Model Library + BYOM)."""
    try:
        rows = fleet_rows(ctx)
    except Exception:  # noqa: BLE001
        return ""
    lines = ["Model fleet (live). 'ready' = a job submitted now will run; built-in models run in the server "
             "without workers. Use model_guide, then run_model / run_models:"]
    for row in rows:
        item, state = row["model"], row["exec"]
        if not state["ready"] and item.get("is_active") is False and not item.get("available", True):
            continue  # hidden placeholder models are not worth a line
        play = PLAYBOOKS.get(str(item.get("id")), {})
        role = play.get("role") or str(item.get("task") or "").replace("_", " ")
        flag = "ready" if state["ready"] else "NOT READY"
        lines.append(f"- {item.get('id')} {item.get('short_name') or item.get('name')}: {role}; "
                     f"{flag} ({state['mode']}{', ' + state['endpoint'] if state['ready'] else ''})"
                     + ("; preferred by this lab, choose it over equivalents" if row.get("preferred") and state["ready"] else ""))

    # Also surface deployed local Model Library containers & total catalog availability
    try:
        from ..helpers import model_catalog as cat
        from ..helpers import model_deploy as dep

        entries = cat.public_catalog()
        deployments = dep.list_deployments(ctx.db)
        deployed_names: list[str] = []
        other_local_ids: list[str] = []
        for entry in entries:
            eid = str(entry.get("id") or "")
            rec = deployments.get(eid)
            if rec and rec.get("status") not in ("failed", "missing"):
                deployed_names.append(f"{eid} ({entry.get('name')}: {rec.get('status')})")
            elif entry.get("deployable") and not (entry.get("builtin_ids") or []):
                other_local_ids.append(eid)
        if deployed_names:
            lines.append("Deployed local Model Library containers: " + ", ".join(deployed_names[:20]) + ".")
        if other_local_ids:
            lines.append(f"Self-hosted Model Library ({len(entries)} catalog models; deployable local-only models "
                         f"include: {', '.join(other_local_ids[:16])}). Inspect with list_model_library / model_guide.")
    except Exception:  # noqa: BLE001
        pass

    # Also surface accessible Custom / BYOM models
    try:
        from . import model_tools

        customs = model_tools.accessible_custom_models(ctx, include_inactive=False)
        if customs:
            summary = ", ".join(f"{m.get('slug') or m.get('id')} ({m.get('name')})" for m in customs[:12])
            lines.append(f"Custom / BYOM models (run via propose_custom_model_job): {summary}.")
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
        # Check the self-hosted Model Library catalog (all 29 local/cloud catalog models)
        try:
            from ..helpers import model_catalog as cat
            from ..helpers import model_deploy as dep

            qlow = query.lower()
            entry = next(
                (e for e in cat.public_catalog()
                 if str(e.get("id") or "").lower() == qlow or str(e.get("name") or "").lower() == qlow),
                None,
            )
            if entry:
                eid = str(entry.get("id") or "")
                rec = dep.list_deployments(ctx.db).get(eid)
                spec = cat.RUN_SPECS.get(eid) or {}
                is_deployed = bool(rec and rec.get("status") not in ("failed", "missing"))
                return _ok(
                    f"Model Library guide for {entry.get('name')} ({eid}): "
                    + (f"deployed ({rec.get('status')})" if is_deployed else ("deployable locally" if entry.get("deployable") else "cloud / catalog entry")),
                    model={"id": eid, "name": entry.get("name"), "category": entry.get("category"),
                           "task": entry.get("task"), "builtin_ids": entry.get("builtin_ids") or [],
                           "deployable": bool(entry.get("deployable")), "gpu": entry.get("gpu"),
                           "vram_gb": entry.get("vram_gb"), "commercial_use": entry.get("commercial_use")},
                    readiness={"deployed": is_deployed, "status": (rec or {}).get("status"),
                               "note": entry.get("status_note") or ""},
                    playbook={"summary": entry.get("description") or entry.get("task") or entry.get("name"),
                              "inputs": spec.get("inputs") or spec.get("input"),
                              "output": spec.get("output"),
                              "notes": entry.get("status_note") or ""},
                    run_with=("list_custom_models / propose_custom_model_job (or run_model if linked to a builtin_id)"
                              if is_deployed else "Admin can deploy locally with deploy_library_model (check get_library_model first)"),
                )
        except Exception:  # noqa: BLE001
            pass
        # Check accessible Custom / BYOM models
        try:
            from . import model_tools

            custom = model_tools.find_custom_model(ctx, query)
            if custom:
                return _ok(
                    f"Custom BYOM model guide for {custom.get('name')} ({custom.get('slug') or custom.get('id')}).",
                    model=custom,
                    run_with="get_custom_model to inspect exact input schema, then propose_custom_model_job",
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
    stages = []
    for index, stage in enumerate(recipe["stages"], 1):
        entry = {"step": index, **stage}
        if stage.get("model"):
            state = rows.get(stage["model"])
            entry["ready"] = bool(state and state["ready"])
            if not entry["ready"]:
                entry["blocked_by"] = state["note"] if state else "the model is not in this installation"
                alternative = next((m for m in FALLBACKS.get(stage["model"], ()) if rows.get(m, {}).get("ready")), "")
                if alternative:
                    entry["use_instead"] = alternative
        stages.append(entry)
    return _ok(f"Recipe '{name}': {recipe['title']}.", recipe=name, title=recipe["title"], when=recipe["when"],
               stages=stages,
               how_to_run=["update_plan with these stages first", "model_guide for each model before its first use",
                           "run_models for fan-out, wait_for_job with job_ids, job_scores to choose",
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


def _structure_input(ctx: ToolContext, args: dict) -> tuple[str, str, str]:
    """``(pdb_text, label, pdb_id)`` from one of the structure sources."""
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
    """Records of a (m)FASTA: ``{"header", "sequence"}``; sequences may contain '/' chain separators."""
    records: list[dict] = []
    header, parts = None, []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(">"):
            if header is not None:
                records.append({"header": header, "sequence": "".join(parts)})
            header, parts = line[1:].strip(), []
        elif line and header is not None:
            parts.append(line)
    if header is not None:
        records.append({"header": header, "sequence": "".join(parts)})
    return records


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
    if sequence.startswith(">"):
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


def prepare_run(ctx: ToolContext, args: dict) -> dict:
    """Resolve and validate one run. Returns ``{"model", "payload", "preview", "warnings"}`` or raises ToolError."""
    model = _model_def(str(args.get("model_id") or ""))
    if not model:
        raise ToolError(unknown_model(args.get("model_id")))
    model_id = str(model.get("id"))
    short = model.get("short_name") or model.get("name") or model_id
    state = _model_ready(ctx, model)
    project = _require_project(ctx, _project_id(ctx, args))
    modes = set(model.get("input_modes") or [])
    generator = _is_generator(modes)
    raw = args.get("custom_params")
    params: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    warnings: list[str] = []
    errors: list[str] = []
    payload: dict[str, Any] = {"model": model_id, "custom_params": params}
    preview: dict[str, Any] = {"model": model_id, "model_name": short, "project": project["name"],
                               "execution": state["mode"], "endpoint": state["endpoint"]}
    supplied: set[str] = set()
    wants_structure = bool({"pdb", "file"} & modes) and "sequence" not in modes or model_id in (
        "type-12", "proteinmpnn-re", "diffdock-re", "type-3", "type-4")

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

    if generator:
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
        elif model_id == "proteinmpnn-re":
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
        elif model_id in ("diffdock-re", "type-3"):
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
        kind = "protein"
        valid, err = model_io_validate(sequence, kind)
        if not valid and not chains:
            errors.append(err)
        payload["sequence"] = sequence
        preview["input"] = {"source": label, "length": len(sequence)}
        if chains:
            params["chains"] = chains
            preview["input"]["chains"] = [{"id": c["chain_id"], "length": len(c["sequence"])} for c in chains]
        if ligand:
            if model_id in ("type-9", "openfold3", "boltz2-enhanced"):
                params["ligand_smiles"] = ligand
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
    for key in ("input_pdb", "pdb_path_chains", "ligand", "ligand_file_type", "contigs", "hotspot_res"):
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
    """Send one prepared run through the UI's submission path; returns the job summary."""
    from flask import has_request_context, session
    from flask import has_app_context

    from ..routes.api_jobs import _handle_job_submission

    project_id = int(prepared["project"]["id"])

    def call():
        return _handle_job_submission(project_id, dict(prepared["payload"]), user_id=ctx.user_id)

    if has_request_context():
        response = call()
    else:
        # A Copilot turn runs in a background thread with no request. The submission path (audit log, role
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


def job_metrics(ctx: ToolContext, job: dict) -> dict:
    policy = load_json(job.get("policy"), {})
    policy = policy if isinstance(policy, dict) else {}
    metrics: dict[str, Any] = {}
    confidence = _best(policy.get("confidence_scores") or policy.get("confidence_score"))
    if confidence is not None:
        metrics["confidence"] = round(confidence, 4)
    iptm = _best(policy.get("iptm_scores") or policy.get("iptm_score"))
    if iptm is not None:
        metrics["iptm"] = round(iptm, 4)
    ptm = _best(policy.get("ptm_scores") or policy.get("ptm_score"))
    if ptm is not None:
        metrics["ptm"] = round(ptm, 4)
    plddt = _best(policy.get("complex_plddt_scores") or policy.get("complex_plddt") or policy.get("plddt_avg"))
    if plddt is not None:
        metrics["plddt"] = round(plddt * (100 if plddt <= 1.0 else 1), 2)
    pose = _best(policy.get("pose_confidence") or policy.get("best_confidence"))
    if pose is not None:
        metrics["pose_confidence"] = round(pose, 4)
    metrics.update({k: round(v, 4) for k, v in _affinity_values(policy.get("affinities")).items()})
    if str(job.get("model")) == "proteinmpnn-re" and str(job.get("status")).lower() in ("completed", "complete"):
        try:
            project = _require_project(ctx, job.get("project_id"))
            fastas = [a for a in _job_artifacts(project, job) if a["name"].lower().endswith((".fasta", ".fa", ".faa"))]
            if fastas:
                text, _ = _read_text(fastas[0]["path"], 2_000_000)
                metrics.update(_fasta_scores(text))
        except ToolError:
            pass
    return metrics


RANK_KEYS = {"confidence": True, "iptm": True, "ptm": True, "plddt": True, "pose_confidence": True,
             "binder_probability": True, "affinity": False, "best_mpnn_score": False, "best_seq_recovery": True}
AUTO_RANK = ("iptm", "confidence", "plddt", "pose_confidence", "best_mpnn_score")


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
    "model_id": {"type": "string", "description": "Model id from model_guide/list_models, e.g. type-12, proteinmpnn-re, type-9."},
    "project_id": {"type": "integer"},
    "name": {"type": "string"},
    "sequence": {"type": "string", "description": "Protein sequence or FASTA (sequence models)."},
    "chains": {"type": "array", "items": {"type": "object"},
               "description": "Complex: [{sequence, molecule_type, chain_id}, ...] (Boltz-2, OpenFold3)."},
    "file_id": {"type": "integer", "description": "A project file (structure for design/docking models)."},
    "workspace_path": {"type": "string", "description": "A file of the Copilot workspace."},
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
    "custom_params": {"type": "object", "description": "The model's own fields (see model_guide), e.g. contigs, hotspot_res."},
}

MODEL_RUN_SPECS: list[ToolSpec] = [
    ToolSpec(
        "model_guide",
        "How to use a bio model well: what it can and cannot do, exact input syntax (contigs, hotspots, SMILES), "
        "its fields with ranges, how to read its scores, what to run next, and whether it is ready right now "
        "(built-in models run in the server without workers). Call it before the first run of a model; without "
        "model_id it lists the fleet and the recipes.",
        _schema({"model_id": {"type": "string"}}), model_guide, "Run",
    ),
    ToolSpec(
        "design_recipe",
        "Multi-stage plan for a design task with the model and gate of every stage: protein_binder, "
        "small_molecule_binder, motif_scaffold, sequence_redesign, ligand_screening, structure_validation. "
        "Without recipe it lists them. Use it with update_plan before a complex design.",
        _schema({"recipe": {"type": "string"}}), design_recipe, "Run",
    ),
    ToolSpec(
        "check_model_run",
        "Validate a model run WITHOUT submitting it: model readiness, structure chains, RFdiffusion contigs and "
        "hotspots against the structure, parameter ranges, SMILES. Returns what would be sent. Same arguments as "
        "run_model.",
        _schema(_RUN_ARGS, ["model_id"]), check_model_run, "Run",
    ),
    ToolSpec(
        "run_model",
        "Run a bio model for real (RFdiffusion, ProteinMPNN, Boltz-2, DiffDock, OpenFold3, ESMFold, MolMIM, "
        "GenMol, ...). Validates first, then submits through the normal job path; the user approves it in the "
        "chat unless permission is auto. Pass structures and sequences by reference (file_id, workspace_path, "
        "source_job_id + source_artifact, pdb_id) - never paste a PDB. Returns the job id: continue with "
        "wait_for_job.",
        _schema(_RUN_ARGS, ["model_id"]), run_model, "Run", approval=True, mutates=True,
    ),
    ToolSpec(
        "run_models",
        "Submit up to 8 runs in ONE approved step (fan-out): shared arguments at top level, per-run arguments in "
        "runs[] (e.g. 8 ProteinMPNN jobs for 8 designs, or Boltz-2 for each sequence). Every run is validated "
        "first; if one is invalid nothing is submitted. Returns job_ids for wait_for_job and job_scores.",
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
        "Score table for many jobs: Boltz-2 confidence / pTM / ipTM / pLDDT / affinity, DiffDock pose confidence, "
        "ProteinMPNN score and recovery, ranked (auto: iptm, confidence, pLDDT, pose confidence). Use it to "
        "choose which designs go to the next stage.",
        _schema({"job_ids": {"type": "array", "items": {"type": "string"}},
                 "rank_by": {"type": "string", "enum": list(RANK_KEYS)},
                 "top": {"type": "integer"}}, ["job_ids"]),
        job_scores, "Run",
    ),
]
