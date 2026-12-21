"""Additional Model Library entries, model families and per-model deploy options.

Imported at the end of ``model_catalog`` (``extend(CATALOG, RUN_SPECS)``). Entries without a
container recipe are "catalog only": Phonos shows the facts and a link to the code, and an admin
can run the server elsewhere and connect it with "Use existing server".

Licenses are summarised from the upstream repositories and model cards; check the model card
before commercial use (marked "check" where code and weights differ).
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

CATEGORIES = {
    "structure": "Structure prediction",
    "complex": "Complexes & co-folding",
    "dynamics": "Ensembles & dynamics",
    "design": "Protein design",
    "docking": "Docking & pockets",
    "molecules": "Small molecules",
    "genomics": "DNA / RNA",
    "embeddings": "Embeddings & search",
    "cells": "Single-cell & perturbation",
}

CATEGORY_OF = {
    "esmfold": "structure", "alphafold2": "structure", "omegafold": "structure",
    "openfold3": "complex", "alphafold3": "complex", "boltz2": "complex", "chai1": "complex", "protenix": "complex",
    "bioemu2": "dynamics",
    "proteinmpnn": "design", "rfdiffusion": "design", "ligandmpnn": "design", "protgpt2": "design", "thermompnn": "design",
    "diffdock": "docking", "vina": "docking", "gnina": "docking", "unimol-docking": "docking", "p2rank": "docking",
    "genmol": "molecules", "molmim": "molecules", "chemberta": "molecules", "admet-ai": "molecules", "reinvent4": "molecules",
    "evo2": "genomics", "dnabert2": "genomics", "nucleotide-transformer": "genomics", "segmentnt": "genomics", "alphagenome": "genomics",
    "esm2": "embeddings", "prott5": "embeddings", "prostt5": "embeddings", "foldseek": "embeddings", "amplify": "embeddings",
    "cellgemma": "cells",
}

# Models whose weights are hosted on Hugging Face: the Model Library links to the repo so the license,
# model card and (for gated repos) the terms can be read and accepted there.
HF_REPOS = {
    "esmfold": "facebook/esmfold_v1", "esm2": "facebook/esm2_t33_650M_UR50D",
    "evo2": "arcinstitute/evo2_7b", "openfold3": "OpenFold/OpenFold3",
    "prott5": "Rostlab/prot_t5_xl_half_uniref50-enc", "chemberta": "DeepChem/ChemBERTa-77M-MTR",
    "dnabert2": "zhihan1996/DNABERT-2-117M",
    "nucleotide-transformer": "InstaDeepAI/nucleotide-transformer-v2-100m-multi-species",
    "segmentnt": "InstaDeepAI/segment_nt",
    "prostt5": "Rostlab/ProstT5", "protgpt2": "nferruz/ProtGPT2", "cellgemma": "google/cellgemma-e4b",
    "alphagenome": "google/alphagenome-all-folds", "amplify": "chandar-lab/AMPLIFY_120M",
    "bioemu2": "microsoft/bioemu2",
}

_URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+(/[A-Za-z0-9._~/\-]*)?(\?[A-Za-z0-9._~=&%+\-:/]*)?$")
_HF_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")

# Gated weights on Hugging Face: a read token plus accepting the model's terms (helpers/hf_access.py).
HF_GATED = {
    "openfold3": "OpenFold/OpenFold3",
    "alphagenome": "google/alphagenome-all-folds",
}


def _entry(id: str, name: str, task: str, port: int, license: str, weights: str, code: str, *, gpu: str = "optional",
           vram: int = 0, ram: int = 8, disk: int = 8, cpu: str = "", deployable: bool = False, open_: bool = True,
           note: str = "", api_path: str = "", cpu_ram: int = 0, gpu_host_ram: int = 0,
           cloud_gpu_ram: int = 0, recommended_gpu_ram: int = 0,
           builtin_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    d: Dict[str, Any] = {
        "id": id, "name": name, "task": task, "builtin_ids": list(builtin_ids or []), "api_path": api_path, "default_port": port,
        "license": license, "weights": weights, "code": code, "gpu": gpu, "min_vram_gb": vram, "min_ram_gb": ram,
        "cpu_note": cpu, "disk_gb": disk, "deployable": deployable,
    }
    if not open_:
        d["open"] = False
    if cpu_ram:  # host RAM on CPU when it differs from min_ram_gb (resource_guard plans container limits from it)
        d["cpu_ram_gb"] = cpu_ram
    if gpu_host_ram:
        d["gpu_host_ram_gb"] = gpu_host_ram
    if cloud_gpu_ram:
        d["cloud_gpu_ram_gb"] = cloud_gpu_ram
    if recommended_gpu_ram:
        d["recommended_gpu_ram_gb"] = recommended_gpu_ram
    if note:
        d["status_note"] = note
    return d


NEW_MODELS: List[Dict[str, Any]] = [
    _entry("esm2", "ESM-2 embeddings", "Protein language-model embeddings (one vector per sequence)", 8113, "MIT",
           "huggingface.co/facebook/esm2_* (8M to 3B parameters; the 650M model is ~2.5 GB)",
           "github.com/facebookresearch/esm", disk=10, cpu="Fine on CPU up to the 650M model.",
           deployable=True, api_path="/biology/meta/esm2/embeddings"),
    _entry("amplify", "AMPLIFY", "Protein language model embeddings, zero-shot mutation scoring & fitness (120M / 350M)", 8133,
           "MIT", "huggingface.co/chandar-lab/AMPLIFY_120M (~480 MB) or AMPLIFY_350M (~1.4 GB)",
           "github.com/chandar-lab/AMPLIFY", ram=4, disk=6,
           cpu="Fast on CPU for 120M (~480 MB) and usable for 350M (~1.4 GB) via native PyTorch SDPA.",
           deployable=True, api_path="/biology/chandar/amplify/predict"),
    _entry("chai1", "Chai-1", "Biomolecular complex structure (proteins, nucleic acids, ligands)", 8112, "Apache-2.0",
           "Downloaded by chai_lab on first run (~5 GB)", "github.com/chaidiscovery/chai-lab",
           gpu="required", vram=24, ram=32, disk=30, cpu="Not supported on CPU.", deployable=True,
           cloud_gpu_ram=64, recommended_gpu_ram=64,
           api_path="/biology/chaidiscovery/chai1/predict", builtin_ids=["chai1"]),
    _entry("bioemu2", "BioEmu-2", "All-atom biomolecular conformational ensembles & co-folding (proteins, complexes, ligands, nucleic acids)", 8135,
           "MIT", "huggingface.co/microsoft/bioemu2 (~2.05 GB bioemu2-preview checkpoint)",
           "github.com/microsoft/bioemu2", gpu="required", vram=24, ram=32, disk=35,
           cpu="Requires an NVIDIA GPU (CC 7.5+, 24+ GB VRAM) for full proteins & complexes; short peptides run on CPU via built-in PyTorch TriangleMultiplication fallback.",
           deployable=True, api_path="/biology/microsoft/bioemu2/sample",
           note="Microsoft Research open-weight equilibrium ensemble & co-folding model (arXiv:2611.27924). "
                "Runs single-sequence locally by default; enable a local ColabFold DB or public MSA server in deploy options for full accuracy."),
    _entry("protenix", "Protenix", "Biomolecular complex structure (AlphaFold 3 reproduction)", 8117, "Apache-2.0",
           "Downloaded by protenix on first run (~1.5 GB), optional MSA databases", "github.com/bytedance/Protenix",
           gpu="required", vram=24, ram=32, disk=30, cpu="Not supported on CPU.",
           note="Catalog only for now. Run it yourself and connect it with “Use existing server”."),
    _entry("omegafold", "OmegaFold", "Protein structure from a single sequence (no MSA)", 8128,
           "Apache-2.0 (check the weights' terms upstream)", "Downloaded on first run (~3.2 GB)",
           "github.com/HeliXonProtein/OmegaFold", gpu="recommended", vram=8, ram=16, disk=8,
           cpu="CPU works for short sequences.", deployable=True, api_path="/biology/helixon/omegafold/predict"),
    _entry("vina", "AutoDock Vina", "Classic physics-based molecular docking", 8115, "Apache-2.0",
           "No weights (scoring function)", "github.com/ccsb-scripps/AutoDock-Vina", ram=4, disk=3,
           cpu="CPU only; uses all cores.", note="Catalog only for now."),
    _entry("gnina", "GNINA", "Docking with CNN scoring", 8122, "Apache-2.0 / GPL-2.0 (dual)",
           "CNN models are included in the release", "github.com/gnina/gnina", gpu="recommended", vram=4, ram=8, disk=6,
           cpu="CPU works; CNN scoring is slower.", deployable=True, api_path="/biology/gnina/dock"),
    _entry("unimol-docking", "Uni-Mol Docking V2", "Deep-learning pocket docking", 8123, "MIT",
           "Docking checkpoint (~600 MB)", "github.com/deepmodeling/Uni-Mol", gpu="recommended", vram=8, ram=16,
           disk=10, cpu="CPU possible but slow.", note="Catalog only for now."),
    _entry("p2rank", "P2Rank", "Ligand-binding pocket prediction from a structure", 8129, "MIT",
           "No weights (bundled random-forest models)", "github.com/rdk/p2rank", ram=4, disk=2,
           cpu="CPU only; seconds per structure.", deployable=True, api_path="/biology/rdk/p2rank/predict"),
    _entry("foldseek", "Foldseek", "Fast structure similarity search", 8127, "GPL-3.0",
           "No weights; structure databases (PDB ~1 GB, AFDB up to TBs)", "github.com/steineggerlab/foldseek",
           ram=8, disk=10, cpu="CPU tool.", deployable=True, api_path="/biology/steineggerlab/foldseek/search"),
    _entry("prott5", "ProtT5 embeddings", "Protein language-model embeddings (ProtT5-XL)", 8130, "MIT (check model card)",
           "huggingface.co/Rostlab/prot_t5_xl_uniref50 (~5 GB)", "github.com/agemagician/ProtTrans",
           gpu="recommended", vram=8, ram=16, disk=12, cpu="Slow on CPU.",
           deployable=True, api_path="/biology/rostlab/prott5/embeddings"),
    _entry("chemberta", "ChemBERTa-2", "Molecule embeddings from SMILES", 8131, "MIT",
           "huggingface.co/DeepChem/ChemBERTa-77M-MTR (~350 MB)", "huggingface.co/DeepChem", ram=4, disk=4,
           cpu="Fine on CPU.", deployable=True, api_path="/biology/deepchem/chemberta/embeddings"),
    _entry("admet-ai", "ADMET-AI", "Predict 41 ADMET & 11 physicochemical properties with DrugBank percentiles", 8124,
           "MIT", "Bundled Chemprop v2 ensembles & DrugBank reference (~55 MB inside admet-ai)",
           "github.com/swansonk14/admet_ai", ram=4, disk=6,
           cpu="Fast on CPU (seconds per batch via Chemprop v2).", deployable=True,
           api_path="/biology/swansonk14/admet-ai/predict"),
    _entry("reinvent4", "REINVENT 4", "De novo molecule generation, Mol2Mol optimization, R-group & linker design", 8134,
           "Apache-2.0", "Zenodo public priors (~24 MB de novo prior at startup; ~80–95 MB Mol2Mol/LibInvent/LinkInvent on demand)",
           "github.com/MolecularAI/REINVENT4", ram=4, disk=6,
           cpu="Fast on CPU for sampling (seconds per batch); GPU accelerates large batches.", deployable=True,
           api_path="/biology/astrazeneca/reinvent4/generate"),
    _entry("dnabert2", "DNABERT-2", "DNA language-model embeddings", 8125, "Apache-2.0",
           "huggingface.co/zhihan1996/DNABERT-2-117M (~470 MB)", "github.com/MAGICS-LAB/DNABERT_2", ram=8, disk=5,
           cpu="Works on CPU.", deployable=True, api_path="/biology/magics/dnabert2/embeddings"),
    _entry("nucleotide-transformer", "Nucleotide Transformer v2", "Genomic language-model embeddings", 8126,
           "CC-BY-NC-SA-4.0 (non-commercial)", "huggingface.co/InstaDeepAI/nucleotide-transformer-v2-* (50M to 500M)",
           "github.com/instadeepai/nucleotide-transformer", ram=8, disk=6, cpu="Small variants work on CPU.",
           open_=False, deployable=True, api_path="/biology/instadeep/nucleotide-transformer/embeddings",
           note="Non-commercial license: check the model card before use."),
    _entry("segmentnt", "SegmentNT", "Annotate every base of a DNA sequence: genes, exons, UTRs, splice sites, promoters, enhancers",
           8136, "CC-BY-NC-SA-4.0 (non-commercial)", "huggingface.co/InstaDeepAI/segment_nt (~2 GB)",
           "github.com/instadeepai/nucleotide-transformer", gpu="recommended", vram=8, ram=12, disk=8,
           cpu="Works on CPU (measured: 7 s for 4 kb and 20 s for 12 kb after a 70 s model load); up to 12 kb on CPU, 30 kb on a GPU (not tested).",
           open_=False, deployable=True, api_path="/biology/instadeep/segmentnt/segment",
           note="Non-commercial license: check the model card before use."),
    _entry("ligandmpnn", "LigandMPNN", "Sequence design for a backbone that sees ligands, metals and nucleic acids", 8114,
           "MIT", "Three checkpoints (~25 MB) from files.ipd.uw.edu, downloaded on first run",
           "github.com/dauparas/LigandMPNN", ram=4, disk=6, cpu="Fast on CPU (seconds per design).",
           deployable=True, api_path="/biology/ipd/ligandmpnn/predict"),
    _entry("thermompnn", "ThermoMPNN", "Structure-based protein stability (ddG) & site-saturation mutagenesis", 8132,
           "MIT", "Bundled in github.com/Kuhlman-Lab/ThermoMPNN (~46 MB: thermoMPNN_default.pt + ProteinMPNN backbone)",
           "github.com/Kuhlman-Lab/ThermoMPNN", ram=4, disk=4,
           cpu="Fast on CPU (seconds for full site-saturation mutagenesis).",
           deployable=True, api_path="/biology/kuhlman/thermompnn/predict"),
    _entry("prostt5", "ProstT5", "Protein sequence to Foldseek 3Di structure tokens, inverse folding and embeddings", 8116,
           "MIT", "huggingface.co/Rostlab/ProstT5 (~11 GB checkpoint)", "github.com/mheinzinger/ProstT5",
           gpu="recommended", vram=8, ram=24, disk=30,
           cpu="Runs on CPU in full precision, slowly; loading the 11 GB checkpoint needs about 24 GB RAM.",
           deployable=True, api_path="/biology/rostlab/prostt5/translate",
           note="Pairs with Foldseek: the 3Di strings it predicts are Foldseek's structure alphabet."),
    _entry("protgpt2", "ProtGPT2", "Generate novel protein sequences with a protein language model", 8118,
           "MIT / Apache-2.0 (upstream is inconsistent)", "huggingface.co/nferruz/ProtGPT2 (~3.1 GB)", "huggingface.co/nferruz/ProtGPT2",
           ram=12, disk=10, cpu="Runs on CPU, a few seconds per sequence.",
           deployable=True, api_path="/biology/nferruz/protgpt2/generate"),
    _entry("cellgemma", "CellGemma", "Predict single-cell transcriptional responses to drugs, knockdowns and cytokines",
           8119, "Apache-2.0", "huggingface.co/google/cellgemma-e4b (Gemma 4 E4B, ~16 GB, plus 13 dataset decoders)",
           "huggingface.co/spaces/google/cellgemma", gpu="recommended", vram=20, ram=24, disk=40,
           cpu="Runs on CPU in bfloat16 (about 18 GB RAM, 20 GB container limit), slowly: minutes per prediction.",
           deployable=True, api_path="/biology/google/cellgemma/predict", cpu_ram=20, gpu_host_ram=8,
           # The built-in "cellgemma" card (classic job) runs the deployment and is listed only while the
           # container answers ready (routes/api_files.get_available_models): no "(self-hosted)" duplicate.
           builtin_ids=["cellgemma"],
           note="Research use only. Predictions are model outputs for hypothesis generation, not measurements."),
    _entry("alphagenome", "AlphaGenome", "Regulatory genomics tracks & variant effect prediction up to 1 Mb DNA", 8121,
           "Apache-2.0 code; AlphaGenome Model Terms of Use (non-commercial, HF gated)",
           "huggingface.co/google/alphagenome-all-folds (gated, ~2.5 GB JAX checkpoint)",
           "github.com/google-deepmind/alphagenome_research", gpu="required", vram=24, ram=32, disk=35,
           cpu="Needs an NVIDIA GPU (24+ GB VRAM recommended for JAX inference; 16 kb windows use less VRAM than 1 Mb).",
           deployable=True, open_=False, api_path="/biology/deepmind/alphagenome/predict", builtin_ids=["alphagenome"],
           note="Official Google DeepMind JAX stack (alphagenome_research) with gated Hugging Face weights (google/alphagenome-all-folds). "
                "Non-commercial research use only. Also available via the hosted Google DeepMind AlphaGenome API (Server Settings → API Keys)."),
]

_DEMO = "MKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQ"


def _field(name: str, label: str, kind: str = "text", required: bool = True, default: Any = None) -> Dict[str, Any]:
    out = {"name": name, "label": label, "type": kind, "required": required}
    if default is not None:
        out["default"] = default
    return out


def _in(name: str, label: str, kind: str = "text", required: bool = True, default: Any = None, **extra: Any) -> Dict[str, Any]:
    out = _field(name, label, kind, required, default)
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


_SEQ_HELP = "Amino-acid letters only. A pasted FASTA record is accepted (first record is used)."
_DNA_HELP = "A, C, G, T/U and N. A pasted FASTA record is accepted (first record is used)."
_LIG = _in("ligand_smiles", "Ligand (optional)", "smiles", False, placeholder="e.g. CC(=O)Oc1ccccc1C(=O)O",
           help="SMILES of one small molecule to place in the complex. Leave empty for the protein alone.")


def _protein(label="Protein sequence"):
    return _in("sequence", label, "sequence", True, _DEMO, help=_SEQ_HELP, placeholder="MKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQ")


def _pdb_file(name="protein", label="Protein structure", required=True, extensions=None):
    return _in(name, label, "file", required, extensions=extensions or [".pdb"],
               help="Pick a PDB file from this project. Upload one first if the list is empty.")


# Input forms shown for every deployable model (type: sequence | smiles | file | number | text | textarea | select).
# ``file`` fields are turned into the file's text on the server before the container is called.
INPUTS: Dict[str, List[Dict[str, Any]]] = {
    "esmfold": [_protein()],
    "omegafold": [
        _protein(),
        _in("num_cycle", "Recycling iterations", "number", False, "10", min=1, max=10, step=1,
            help="Geoformer recycling cycles (1-10, default 10)."),
        _in("model", "Model weights", "select", False, "1",
            options=[{"value": "1", "label": "Model 1 (standard)"}, {"value": "2", "label": "Model 2"}],
            help="OmegaFold checkpoint selection."),
    ],
    "alphafold2": [
        _protein(),
        _in("sequences", "Multimer chains (optional)", "textarea", False, rows=3,
            placeholder="Optional: one protein chain per line for AlphaFold-Multimer (up to 6 chains).",
            help="Leave empty for monomer prediction, or paste multiple chains (one per line) to run AlphaFold2-Multimer."),
        _in("msa_source", "MSA source", "select", False, "colabfold",
            options=[
                {"value": "auto", "label": "Server default (on FyreFly Cloud: no MSA)"},
                {"value": "colabfold", "label": "Public ColabFold MSA server (best accuracy)",
                 "notice": "Your protein sequence will be sent to the public ColabFold MSA server (api.colabfold.com), a third party outside FyreFly, to build the alignment that makes AlphaFold2 accurate. Do not use this option for confidential or unpublished sequences: choose 'None: single sequence' instead (faster, much less accurate). The result file records which source was used."},
                {"value": "none", "label": "None: single sequence (fast, much less accurate)"},
            ],
            help="The MSA is the main quality lever of AlphaFold2. The public ColabFold server (default) sends the "
                 "sequence to api.colabfold.com, a third party; pick None to keep it on this server."),
        _in("num_recycles", "Recycling iterations", "number", False, "3", min=0, max=12, step=1),
        _in("num_models", "Models to run", "number", False, "1", min=1, max=5, step=1),
    ],
    "esm2": [
        _protein(),
        _in("sequences", "Batch sequences (optional)", "textarea", False, rows=4,
            placeholder="Optional: one sequence per line to embed multiple proteins at once.",
            help="When provided, embeds every line cleanly in one container call."),
    ],
    "amplify": [
        _protein(),
        _in("mode", "Task", "select", False, "embeddings",
            options=[
                {"value": "embeddings", "label": "Embeddings (mean-pooled protein vector)"},
                {"value": "mutate", "label": "Zero-shot mutation scoring & beneficial scan"},
                {"value": "score", "label": "Sequence pseudo-log-likelihood & perplexity"},
            ],
            help="Choose mean embeddings, zero-shot mutation log-likelihood ratios, or sequence naturalness scoring."),
        _in("sequences", "Batch sequences (optional)", "textarea", False, rows=4,
            placeholder="Optional: one protein sequence per line (used in Embeddings or Score modes, up to 32).",
            help="When provided, embeds or scores every sequence in one container call."),
        _in("mutations", "Point mutations (optional, Mutate mode)", "text", False,
            placeholder="e.g. M1V, K2R (1-based; leave empty for full-sequence scan)",
            help="Score specific 1-based substitutions (log P(mut) - log P(wt)). Leave empty to rank top beneficial mutations."),
        _in("top_k", "Top beneficial suggestions (Mutate mode)", "number", False, "10", min=1, max=100, step=1,
            help="Number of top-ranked variants (with full mutant sequences for refolding) to return."),
    ],
    "prott5": [
        _protein(),
        _in("sequences", "Batch sequences (optional)", "textarea", False, rows=4,
            placeholder="Optional: one sequence per line to embed multiple proteins at once.",
            help="When provided, embeds every line cleanly in one container call."),
    ],
    "boltz2": [
        _protein(),
        _LIG,
        _in("recycling_steps", "Recycling steps", "number", False, "3", min=1, max=10, step=1,
            help="Trunk refinement iterations (default 3). Higher values improve accuracy at extra runtime."),
        _in("sampling_steps", "Sampling diffusion steps", "number", False, "50", min=10, max=250, step=5,
            help="Denoising diffusion steps (default 50). Fewer steps run faster; more steps refine coordinates."),
        _in("diffusion_samples", "Diffusion samples", "number", False, "1", min=1, max=5, step=1,
            help="Independent structure models to sample and rank."),
        _in("predict_affinity", "Binding affinity", "boolean", False, False,
            checkbox_label="Predict ligand binding affinity",
            help="Estimated when a Ligand SMILES is provided."),
    ],
    "chai1": [
        _protein(),
        _in("additional_chains", "Additional chains (optional)", "textarea", False, rows=3,
            placeholder="protein:MKTAYIAK...\ndna:ACGTACGT\nrna:AUGCAUGC",
            help="One extra chain per line prefixed with protein:, dna:, rna:, or glycan:."),
        _LIG,
        _in("num_trunk_recycles", "Trunk recycles", "number", False, "3", min=1, max=10, step=1),
        _in("num_diffn_timesteps", "Diffusion timesteps", "number", False, "200", min=10, max=400, step=10),
        _in("seed", "Random seed", "number", False, "42", min=0, max=999999, step=1),
    ],
    "bioemu2": [
        _in("sequence", "Protein sequence", "sequence", True, "NLYIQWLKDGGPSSGRPPPS",
            help=_SEQ_HELP + " Separate multiple protein chains with ':'.",
            placeholder="NLYIQWLKDGGPSSGRPPPS"),
        _in("additional_chains", "Additional chains (optional)", "textarea", False, rows=3,
            placeholder="protein:MKTAYIAK...\ndna:ACGTACGT\nrna:AUGCAUGC",
            help="One extra chain per line prefixed with protein:, dna:, or rna: (up to 12 total polymer chains)."),
        _in("ligand_smiles", "Ligand SMILES (optional)", "smiles", False,
            placeholder="e.g. CC(=O)Oc1ccccc1C(=O)O",
            help="One or more small-molecule SMILES (comma or newline separated) to co-fold with the ensemble."),
        _in("ligand_ccd", "Ligand CCD codes (optional)", "text", False, "",
            placeholder="e.g. ATP, MG, HEM",
            help="Optional PDB Chemical Component Dictionary codes (e.g. ATP, MG, ZN, HEM)."),
        _in("mode", "Sampling mode", "select", False, "equilibrium",
            options=[
                {"value": "equilibrium", "label": "Equilibrium ensemble (conformational Boltzmann distribution)"},
                {"value": "structure", "label": "Structure prediction (folded complex conformations)"},
            ],
            help="Equilibrium samples conformational diversity; Structure targets folded static states."),
        _in("num_samples", "Ensemble conformations", "number", False, "8", min=1, max=64, step=1,
            help="Number of all-atom conformations to sample (returned as a multi-MODEL PDB)."),
        _in("num_steps", "Denoising steps", "number", False, "50", min=10, max=200, step=5,
            help="Diffusion denoising steps (50 default; higher improves physicality at extra runtime)."),
        _in("sampler", "Diffusion sampler preset", "select", False, "edm",
            options=[
                {"value": "edm", "label": "EDM (default stochastic / ODE sampler)"},
                {"value": "edm_gd", "label": "EDM + gradient guidance"},
                {"value": "edm_fk", "label": "EDM + Feynman-Kac steering"},
                {"value": "edm_fkc", "label": "EDM + Feynman-Kac corrected steering"},
            ],
            help="BioEmu-2 sampler preset from bioemu2.sampling.sampler_from_preset."),
        _in("physicality_filter", "Physicality filter", "select", False, "high_quality",
            options=[
                {"value": "high_quality", "label": "High quality (clashes, bonds, chirality, secondary structure)"},
                {"value": "high_quality_per_residue", "label": "High quality per-residue"},
                {"value": "no_violations", "label": "No steric/bond violations"},
                {"value": "no_filter", "label": "No filter (keep all raw frames)"},
            ],
            help="Filters sampled conformations with BioEmu-2's check_physicality (falls back to all frames if none pass)."),
        _in("a3m_file", "Custom MSA (.a3m, optional)", "file", False, extensions=[".a3m"],
            help="Optional precomputed A3M alignment from this project (for a single unique protein sequence). Overrides MSA lookup."),
        _in("seed", "Random seed", "number", False, "42", min=0, max=999999, step=1,
            help="Reproducible RNG seed for sampling."),
    ],
    "openfold3": [
        _protein(),
        _LIG,
        _in("ligand_ccd", "Ligand CCD code (optional)", "text", False, "", placeholder="e.g. ATP, HEM, MG",
            help="Optional PDB Chemical Component Dictionary code(s), comma-separated."),
        _in("diffusion_samples", "Diffusion samples", "number", False, "1", min=1, max=5, step=1,
            help="Independent structure models to sample (1-5)."),
    ],
    "alphafold3": [
        _protein(),
        _in("additional_chains", "Additional chains (optional)", "textarea", False, rows=3,
            placeholder="protein:MKTAYIAK...\ndna:ACGTACGT\nrna:AUGCAUGC",
            help="One extra chain per line prefixed with protein:, dna:, or rna: (or separate protein chains with ':')."),
        _LIG,
        _in("ligand_ccd", "Ligand CCD code (optional)", "text", False, "", placeholder="e.g. ATP, HEM, MG",
            help="Optional PDB Chemical Component Dictionary code instead of (or in addition to) SMILES."),
        _in("model_seeds", "Model seeds (optional)", "text", False, "1", placeholder="e.g. 1 or 1, 2, 3",
            help="One or more non-negative integer seeds (comma-separated, up to 10)."),
        _in("run_data_pipeline", "Run genetic MSA data pipeline", "boolean", False, False,
            checkbox_label="Run HMMER / Jackhmmer MSA search (requires mounted genetic databases)",
            help="Leave unchecked for MSA-free inference when only model weights are present."),
    ],
    "proteinmpnn": [
        _pdb_file("input_pdb", "Backbone structure"),
        _in("num_seq_per_target", "Sequences to design", "number", False, "4", min=1, max=50, step=1,
            help="How many different sequences to propose for the backbone."),
        _in("sampling_temp", "Sampling temperature", "number", False, "0.1", min=0.01, max=1.0, step=0.05,
            help="Low (0.1) stays close to the best sequence; higher is more diverse."),
        _in("pdb_path_chains", "Target chain IDs (optional)", "text", False, placeholder="e.g. A B",
            help="Space- or comma-separated chain IDs to redesign. Leave empty to design all chains."),
        _in("seed", "Random seed", "number", False, "37", min=0, max=999999, step=1,
            help="Reproducible RNG seed for sampling."),
        _in("ca_only", "C-alpha backbone only", "boolean", False, False,
            checkbox_label="Use C-alpha only ProteinMPNN weights"),
        _in("use_soluble_model", "Soluble model weights", "boolean", False, False,
            checkbox_label="Use soluble ProteinMPNN weights"),
    ],
    "diffdock": [
        _pdb_file(),
        _in("ligand", "Ligand", "textarea", True, "CC(=O)Oc1ccccc1C(=O)O", rows=3,
            help="SMILES, or paste SDF/MOL2 text.", placeholder="SMILES or SDF"),
        _in("num_poses", "Poses", "number", False, "5", min=1, max=20, step=1, help="Poses to return, best first."),
        _in("steps", "Diffusion steps", "number", False, "20", min=2, max=100, step=1,
            help="Reverse diffusion trajectory steps (default 20)."),
        _in("ligand_file_type", "Ligand format override (optional)", "select", False, "",
            options=[{"value": "smiles", "label": "SMILES"}, {"value": "sdf", "label": "SDF"}, {"value": "mol2", "label": "MOL2"}],
            help="Leave blank to auto-detect from ligand content."),
    ],
    "gnina": [
        _pdb_file(),
        _in("ligand", "Ligand (3D)", "file", True, extensions=[".sdf", ".mol"],
            help="A 3D SDF/MOL file from this project (SMILES alone is not enough for GNINA)."),
        _in("num_poses", "Poses", "number", False, "5", min=1, max=20, step=1, help="Poses to return, best first."),
        _in("center", "Binding-site centre (optional)", "text", False, placeholder="x, y, z in Å",
            help="Leave empty to search the whole protein (blind docking, slower and less precise)."),
        _in("size", "Search box edge (Å)", "number", False, "25", min=5, max=80, step=1,
            help="Only used together with a centre."),
        _in("exhaustiveness", "Search exhaustiveness", "number", False, "8", min=1, max=64, step=1,
            help="Monte Carlo search exhaustiveness (default 8)."),
        _in("cnn_scoring", "CNN scoring mode", "select", False, "rescore",
            options=[
                {"value": "rescore", "label": "Rescore (default)"},
                {"value": "refinement", "label": "Refinement"},
                {"value": "all", "label": "All"},
                {"value": "none", "label": "None (Vina only)"},
            ],
            help="How GNINA applies its CNN scoring function."),
    ],
    "evo2": [
        _in("sequence", "DNA prompt", "sequence", True, "ATGGCGTAC", help=_DNA_HELP, placeholder="ATGGCGTAC"),
        _in("num_tokens", "Bases to generate", "number", False, "100", min=1, max=4096, step=1),
        _in("temperature", "Temperature", "number", False, "0.7", min=0.01, max=2, step=0.05,
            help="Higher gives more varied sequences."),
        _in("top_k", "Top-k", "number", False, "3", min=0, max=6, step=1,
            help="Sample from the k most likely bases (0 = disabled)."),
        _in("top_p", "Top-p (nucleus sampling)", "number", False, "0.95", min=0.0, max=1.0, step=0.05,
            help="Cumulative probability cutoff (0 = disabled)."),
        _in("random_seed", "Random seed (optional)", "text", False, "",
            placeholder="Optional integer seed"),
    ],
    "dnabert2": [
        _in("sequence", "DNA sequence", "sequence", True, "ATGGCGTACGTTAGC", help=_DNA_HELP),
        _in("sequences", "Batch DNA sequences (optional)", "textarea", False, rows=4,
            placeholder="Optional: one DNA sequence per line to embed multiple sequences at once.",
            help="When provided, embeds every sequence line in one call (up to 16 sequences)."),
    ],
    "nucleotide-transformer": [
        _in("sequence", "DNA sequence", "sequence", True, "ATGGCGTACGTTAGC", help=_DNA_HELP),
        _in("sequences", "Batch DNA sequences (optional)", "textarea", False, rows=4,
            placeholder="Optional: one DNA sequence per line to embed multiple sequences at once.",
            help="When provided, embeds every sequence line in one call (up to 16 sequences)."),
    ],
    "segmentnt": [
        _in("sequence", "DNA sequence", "sequence", True, "ATGGCGTACGTTAGC",
            help="A, C, G and T/U only; N bases are not supported. A pasted FASTA record is accepted (first record is used). "
                 "Up to 12,000 bases on CPU, 30,000 on a GPU."),
        _in("threshold", "Probability threshold", "number", False, "0.5", min=0.05, max=0.95, step=0.05,
            help="A base belongs to an element when the model's probability is at or above this value."),
        _in("min_length", "Minimum segment length (bases)", "number", False, "1", min=1, max=10000, step=1,
            help="Shorter runs are dropped. Splice sites are only 1-2 bases long, so keep 1 unless you want to hide them."),
    ],
    "chemberta": [
        _in("smiles", "Molecules (SMILES)", "textarea", True, "CC(=O)Oc1ccccc1C(=O)O", rows=5,
            placeholder="one SMILES per line", help="One molecule per line, up to 64."),
    ],
    "admet-ai": [
        _in("smiles", "Molecules (SMILES)", "textarea", False,
            "CC(=O)Oc1ccccc1C(=O)O aspirin\nCN1C=NC2=C1C(=O)N(C(=O)N2C)C caffeine", rows=5,
            placeholder="one SMILES (or 'SMILES name') per line",
            help="One SMILES per line (optionally followed by a name), up to 128 molecules."),
        _in("ligand_file", "Ligand file (optional, overrides SMILES)", "file", False,
            extensions=[".sdf", ".mol", ".smi", ".smiles"],
            help="Optional SDF, MOL, or SMI file from this project (e.g. DiffDock or GNINA poses). "
                 "When selected, overrides the SMILES box above."),
        _in("include_physchem", "Physicochemical descriptors", "boolean", False, True,
            checkbox_label="Include 11 RDKit physicochemical & structural-alert properties",
            help="Computes MW, logP, QED, TPSA, HBD/HBA, Lipinski, and PAINS/BRENK/NIH alerts."),
        _in("include_drugbank_percentiles", "DrugBank percentiles", "boolean", False, True,
            checkbox_label="Include percentile ranks vs DrugBank approved drugs",
            help="Benchmarks each predicted endpoint against FDA/DrugBank approved drugs."),
        _in("atc_code", "DrugBank ATC reference class (optional)", "select", False, "",
            options=[
                {"value": "alimentary tract and metabolism", "label": "A — Alimentary tract & metabolism"},
                {"value": "blood and blood forming organs", "label": "B — Blood & blood forming organs"},
                {"value": "cardiovascular system", "label": "C — Cardiovascular system"},
                {"value": "dermatologicals", "label": "D — Dermatologicals"},
                {"value": "genito urinary system and sex hormones", "label": "G — Genito-urinary & sex hormones"},
                {"value": "systemic hormonal preparations, excl. sex hormones and insulins", "label": "H — Systemic hormonal preparations"},
                {"value": "antiinfectives for systemic use", "label": "J — Antiinfectives for systemic use"},
                {"value": "antineoplastic and immunomodulating agents", "label": "L — Antineoplastic & immunomodulating"},
                {"value": "musculo-skeletal system", "label": "M — Musculo-skeletal system"},
                {"value": "nervous system", "label": "N — Nervous system (CNS)"},
                {"value": "antiparasitic products, insecticides and repellents", "label": "P — Antiparasitic products"},
                {"value": "respiratory system", "label": "R — Respiratory system"},
                {"value": "sensory organs", "label": "S — Sensory organs"},
                {"value": "various", "label": "V — Various"},
            ],
            help="Optional WHO ATC class to narrow the DrugBank percentile reference set. Leave blank for all approved drugs."),
        _in("property_group", "Property group", "select", False, "all",
            options=[
                {"value": "all", "label": "All endpoints (41 ADMET + 11 physicochemical)"},
                {"value": "physchem", "label": "Physicochemical & alerts only"},
                {"value": "absorption", "label": "Absorption (HIA, Caco-2, solubility, P-gp)"},
                {"value": "distribution", "label": "Distribution (BBB, PPBR, VDss)"},
                {"value": "metabolism", "label": "Metabolism (CYP inhibition & substrates)"},
                {"value": "excretion", "label": "Excretion (half-life, clearance)"},
                {"value": "toxicity", "label": "Toxicity (hERG, AMES, DILI, ClinTox, Tox21)"},
            ],
            help="Filter the returned endpoint groups (key summary metrics are always included)."),
    ],
    "reinvent4": [
        _in("mode", "Design mode", "select", True, "de_novo",
            options=[
                {"value": "de_novo", "label": "De novo generation (no seed needed)"},
                {"value": "mol2mol", "label": "Mol2Mol analog optimization (seed SMILES)"},
                {"value": "libinvent", "label": "LibInvent R-group decoration (scaffold with [*])"},
                {"value": "linkinvent", "label": "LinkInvent linker design (warhead1|warhead2 with [*])"},
            ],
            help="Selects the AstraZeneca Apache-2.0 prior (de_novo downloads ~24 MB at startup; others fetch on first use)."),
        _in("smiles", "Seed SMILES / scaffolds / warheads (optional for de novo)", "textarea", False, "", rows=3,
            placeholder="e.g. CC(=O)Oc1ccccc1C(=O)O (Mol2Mol) or [*:0]c1ccc([*:1])cc1 (LibInvent) or Oc1cncc(*)c1|*c1ccoc1 (LinkInvent)",
            help="One seed per line (up to 16). Required for Mol2Mol, LibInvent and LinkInvent; ignored in De novo mode."),
        _in("num_molecules", "Molecules to generate", "number", False, "20", min=1, max=200, step=1,
            help="Number of molecules to sample (per seed in conditioned modes)."),
        _in("sample_strategy", "Sampling strategy (Mol2Mol)", "select", False, "multinomial",
            options=[
                {"value": "multinomial", "label": "Multinomial (diverse sampling)"},
                {"value": "beamsearch", "label": "Beam search (deterministic top likelihood, Mol2Mol only)"},
            ],
            help="Beam search is only supported in Mol2Mol mode."),
        _in("temperature", "Temperature", "number", False, "1.0", min=0.1, max=2.5, step=0.05,
            help="Controls sampling diversity in multinomial mode (1.0 = default)."),
        _in("unique_molecules", "Unique canonical SMILES", "boolean", False, True,
            checkbox_label="Deduplicate and canonicalize generated molecules"),
        _in("randomize_smiles", "Randomize SMILES", "boolean", False, True,
            checkbox_label="Randomize SMILES atom order for greater structural diversity"),
        _in("seed", "Random seed", "number", False, "42", min=0, max=999999, step=1,
            help="Reproducible RNG seed."),
    ],
    "rfdiffusion": [
        _in("contigs", "Contig map", "text", True, "100-100", placeholder="100-100",
            help="Length range of the new chain, e.g. 100-100. To keep part of an input structure: A1-30/0 70-70."),
        _in("num_designs", "Designs", "number", False, "1", min=1, max=8, step=1),
        _pdb_file("input_pdb", "Input structure (optional)", False),
        _in("hotspot_res", "Hotspot residues (optional)", "text", False, placeholder="e.g. A50, A51",
            help="Target binder contact residues on the input structure (loads binder checkpoint)."),
        _in("diffusion_steps", "Diffusion steps", "number", False, "50", min=1, max=200, step=1),
        _in("noise_scale", "Noise scale", "number", False, "1.0", min=0.0, max=2.0, step=0.1),
        _in("partial_T", "Partial diffusion steps (optional)", "text", False, "",
            placeholder="Optional integer (1-diffusion_steps)"),
    ],
    "ligandmpnn": [
        _pdb_file("input_pdb", "Backbone structure"),
        _in("model_type", "Model", "select", False, "ligand_mpnn",
            options=[{"value": "ligand_mpnn", "label": "LigandMPNN (sees ligands, metals, nucleic acids)"},
                     {"value": "protein_mpnn", "label": "ProteinMPNN (protein only)"},
                     {"value": "soluble_mpnn", "label": "SolubleMPNN (soluble proteins)"}],
            help="LigandMPNN uses the HETATM ligands, metals and nucleotides in the file as design context."),
        _in("num_seq_per_target", "Sequences to design", "number", False, "4", min=1, max=50, step=1,
            help="How many different sequences to propose for the backbone."),
        _in("temperature", "Sampling temperature", "number", False, "0.1", min=0.01, max=1.0, step=0.05,
            help="Low (0.1) stays close to the most likely sequence; higher is more diverse."),
        _in("chains_to_design", "Chains to redesign (optional)", "text", False, placeholder="e.g. A B",
            help="Space- or comma-separated chain IDs. Leave empty to design all chains."),
        _in("redesigned_residues", "Residues to redesign (optional)", "text", False, placeholder="e.g. A12 A13 A27",
            help="Only these positions change and everything else stays fixed. Leave empty to redesign whole chains."),
        _in("fixed_residues", "Fixed residues (optional)", "text", False, placeholder="e.g. A10 A11",
            help="Keep these specific positions fixed while redesigning the rest."),
        _in("omit_AA", "Omit amino acids (optional)", "text", False, placeholder="e.g. C or CM",
            help="One-letter amino acid codes to disallow during sampling."),
        _in("seed", "Random seed", "number", False, "37", min=1, max=999999, step=1,
            help="Reproducible RNG seed for sampling."),
    ],
    "thermompnn": [
        _pdb_file("input_pdb", "Protein structure (PDB or mmCIF)", True, extensions=[".pdb", ".cif", ".mmcif"]),
        _in("chain", "Target chain (optional)", "text", False, placeholder="e.g. A",
            help="Chain ID to mutate. Leave blank to use the first protein chain."),
        _in("mutations", "Point mutations (optional, leave blank for full SSM)", "textarea", False, rows=3,
            placeholder="e.g. A15V, K42E (or A:A15V)",
            help="Specific point mutations using PDB residue numbering. Leave empty to run full site-saturation mutagenesis."),
        _in("positions", "Positions to saturate (optional)", "text", False, placeholder="e.g. 12, 15-20, 42",
            help="PDB residue numbers or ranges to saturate when no explicit mutations are listed."),
        _in("exclude_cysteine", "Exclude Cysteine", "boolean", False, False,
            checkbox_label="Exclude mutations to Cysteine (C) from top stabilizing picks",
            help="Avoids introducing unpaired cysteines in stabilizing recommendations."),
        _in("top_k", "Top stabilizing variants", "number", False, "20", min=1, max=200, step=1,
            help="Number of top stabilizing variants (negative ddG, with full mutant sequences) to highlight."),
        _in("include_all_mutations", "Include full flat mutation list", "boolean", False, False,
            checkbox_label="Include flat per-mutation table in SSM mode",
            help="The compact per-position 20-AA ddG matrix is always returned; enable this for every mutation row."),
    ],
    "prostt5": [
        _in("sequence", "Sequence", "sequence", True, _DEMO,
            help="Amino acids for Sequence → 3Di and Embedding; a 3Di string (20 letters) for Inverse folding.",
            placeholder="MKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQ"),
        _in("mode", "Task", "select", False, "aa2fold",
            options=[{"value": "aa2fold", "label": "Sequence → 3Di structure tokens"},
                     {"value": "fold2aa", "label": "Inverse folding: 3Di → sequences"},
                     {"value": "embedding", "label": "Embedding (one vector)"}],
            help="3Di is the structure alphabet Foldseek searches with."),
        _in("num_sequences", "Sequences to generate", "number", False, "3", min=1, max=8, step=1,
            help="Only used by Inverse folding."),
    ],
    "cellgemma": [
        _in("dataset", "Dataset / cell context", "select", False, "tahoe",
            options=[{"value": v, "label": l} for v, l in (
                ("tahoe", "Tahoe-100M (drugs, cancer cell lines)"), ("k562", "K562 CRISPRi (Replogle)"),
                ("hepg2", "HepG2 CRISPRi (Nadig)"), ("jurkat", "Jurkat CRISPRi (Nadig)"), ("rpe1", "RPE1 CRISPRi (Replogle)"),
                ("l1000", "L1000 (drugs)"), ("sciplex", "sci-Plex (drugs)"), ("emeraldbay", "Emerald Bay (drugs)"),
                ("norman", "Norman (combinatorial CRISPRa)"), ("vcc", "Virtual Cell Challenge"),
                ("parse", "Parse (cytokines, PBMC)"), ("dong", "Dong (cytokines)"), ("tisch", "TISCH (clinical)"))],
            help="Selects the expression decoder and the dataset-wide mean prediction the model was trained with."),
        _in("perturbation_type", "Perturbation", "select", False, "drug",
            options=[{"value": "drug", "label": "Drug (name, SMILES, concentration)"},
                     {"value": "crispr", "label": "CRISPR knockdown (gene)"},
                     {"value": "cytokine", "label": "Cytokine (gene)"},
                     {"value": "other", "label": "Other (free text, e.g. a clinical treatment)"}]),
        _in("drug_name", "Drug name", "text", False, "Panobinostat"),
        _in("smiles", "Drug SMILES", "smiles", False, "Cc1[nH]c2ccccc2c1CCNCc1ccc(/C=C/C(=O)NO)cc1"),
        _in("concentration", "Concentration", "text", False, "0.5 uM", help="With units, e.g. 0.5 uM."),
        _in("gene", "Gene (knockdown or cytokine)", "text", False, placeholder="e.g. MYC"),
        _in("description", "Description (Other)", "textarea", False),
        _in("cell_index", "Sample control cell", "number", False, "0", min=0, max=100000, step=1,
            help="A control cell from the model repository's sample (Tahoe and K562 only)."),
        _in("control_expression", "Your control cell (optional)", "textarea", False,
            help="One 'GENE value' per line: log1p-normalised pseudobulk expression, HGNC symbols. "
                 "Overrides the sample cell.", placeholder="GAPDH 5.12\nACTB 4.87"),
        _in("temperature", "Temperature", "number", False, "0", min=0, max=1.5, step=0.05,
            help="0 = greedy (the Space's default); the model card recommends 0.7."),
        _in("max_new_tokens", "Maximum output tokens", "number", False, "1024", min=32, max=8192, step=32),
    ],
    "protgpt2": [
        _in("num_sequences", "Sequences", "number", False, "3", min=1, max=10, step=1,
            help="How many new protein sequences to generate."),
        _in("max_tokens", "Maximum length (tokens)", "number", False, "100", min=10, max=512, step=10,
            help="A token is about four residues, so 100 tokens is roughly 400 residues at most."),
        _in("top_k", "Top-k", "number", False, "950", min=1, max=5000, step=10,
            help="Sample from the k most likely tokens (the model card uses 950)."),
        _in("repetition_penalty", "Repetition penalty", "number", False, "1.2", min=1.0, max=2.0, step=0.05,
            help="Above 1 discourages repeats; 1.2 is the model card's value."),
        _in("temperature", "Temperature", "number", False, "1.0", min=0.1, max=2.0, step=0.05,
            help="Higher gives more varied sequences."),
        _in("seed", "Random seed (optional)", "number", False, "1", min=0, max=999999, step=1,
            help="Set for reproducible output."),
    ],
    "p2rank": [_pdb_file()],
    "foldseek": [
        _pdb_file("structure", "Query structure"),
        _in("max_hits", "Maximum hits", "number", False, "25", min=1, max=100, step=1),
    ],
    "alphagenome": [
        _in("prediction_mode", "Prediction mode", "select", True, "sequence",
            options=[{"value": "sequence", "label": "DNA sequence prediction"},
                     {"value": "interval", "label": "Reference genomic interval"},
                     {"value": "variant", "label": "Variant effect prediction (Ref vs Alt)"}],
            help="Sequence mode predicts directly from pasted DNA; interval/variant modes score genomic coordinates."),
        _in("sequence", "DNA sequence (sequence mode)", "sequence", False, "ATGGCGTACGTTAGC",
            help=_DNA_HELP + " Automatically centered and N-padded to the selected context window."),
        _in("variant_str", "Variant (chr:pos:ref>alt, variant mode)", "text", False, "", placeholder="e.g. chr22:36201698:A>C",
            help="Standard AlphaGenome Variant string (auto-centers the context interval when interval_str is empty)."),
        _in("interval_str", "Genomic interval (chr:start-end[:strand])", "text", False, "", placeholder="e.g. chr22:35677410-36725986:+",
            help="0-based half-open interval; resized cleanly to the selected context window."),
        _in("organism", "Organism", "select", False, "HOMO_SAPIENS",
            options=[{"value": "HOMO_SAPIENS", "label": "Human (Homo sapiens, hg38)"},
                     {"value": "MUS_MUSCULUS", "label": "Mouse (Mus musculus, mm10)"}]),
        _in("sequence_length", "Context window length (bp)", "select", False, "16384",
            options=[{"value": "16384", "label": "16 kb (16,384 bp)"},
                     {"value": "131072", "label": "100 kb (131,072 bp)"},
                     {"value": "524288", "label": "500 kb (524,288 bp)"},
                     {"value": "1048576", "label": "1 Mb (1,048,576 bp)"}]),
        _in("requested_outputs", "Output modalities (comma-separated)", "text", False, "RNA_SEQ,DNASE",
            placeholder="RNA_SEQ,DNASE,ATAC,CAGE,SPLICE_SITES,SPLICE_JUNCTIONS,CONTACT_MAPS",
            help="Modalities: ATAC, CAGE, DNASE, RNA_SEQ, CHIP_HISTONE, CHIP_TF, SPLICE_SITES, SPLICE_SITE_USAGE, SPLICE_JUNCTIONS, CONTACT_MAPS, PROCAP."),
        _in("ontology_terms", "Tissue / cell-type ontology CURIEs (optional)", "text", False, "",
            placeholder="e.g. UBERON:0001157, EFO:0002067"),
        _in("strand", "Strand filter", "select", False, "all",
            options=[{"value": "all", "label": "All strands"},
                     {"value": "+", "label": "Plus (+)"},
                     {"value": "-", "label": "Minus (-)"},
                     {"value": ".", "label": "Unstranded (.)"}]),
    ],
}


NEW_RUN_SPECS: Dict[str, Dict[str, Any]] = {
    "esm2": {
        "output": "json", "result_path": "", "runtime_s": 120,
        "schema": [_field("sequence", "Protein sequence", "textarea", default=_DEMO)],
    },
    "amplify": {
        "output": "json", "result_path": "", "runtime_s": 120,
        "schema": [_field("sequence", "Protein sequence", "textarea", default=_DEMO)],
    },
    "prott5": {
        "output": "json", "result_path": "", "runtime_s": 180,
        "schema": [_field("sequence", "Protein sequence", "textarea", default=_DEMO)],
    },
    "chemberta": {
        "output": "json", "result_path": "", "runtime_s": 60,
        "schema": [_field("smiles", "SMILES (one per line)", "textarea", default="CC(=O)Oc1ccccc1C(=O)O")],
    },
    "admet-ai": {
        "output": "json", "result_path": "", "runtime_s": 120,
        "schema": [_field("smiles", "Molecules (SMILES)", "textarea", False, "CC(=O)Oc1ccccc1C(=O)O")],
    },
    "reinvent4": {
        "output": "json", "result_path": "", "runtime_s": 180,
        "schema": [_field("mode", "Design mode", "select", True, "de_novo")],
    },
    "dnabert2": {
        "output": "json", "result_path": "", "runtime_s": 60,
        "schema": [_field("sequence", "DNA sequence", "textarea", default="ATGGCGTACGTTAGC")],
    },
    "omegafold": {
        "output": "pdb", "result_path": "pdbs.0", "runtime_s": 600,
        "schema": [_field("sequence", "Protein sequence", "textarea", default=_DEMO)],
    },
    "chai1": {
        "output": "cif", "result_path": "structures.0.structure", "runtime_s": 900,
        "schema": [
            _field("sequence", "Protein sequence", "textarea", default=_DEMO),
            _field("ligand_smiles", "Ligand SMILES (optional)", "text", False),
        ],
    },
    "bioemu2": {
        "output": "pdb", "result_path": "pdbs.0", "runtime_s": 1200,
        "schema": [_field("sequence", "Protein sequence", "textarea", default="NLYIQWLKDGGPSSGRPPPS")],
    },
    "rfdiffusion": {
        "output": "pdb", "result_path": "pdbs.0", "runtime_s": 900,
        "schema": [
            _field("contigs", "Contig map (e.g. 100-100)", "text", default="100-100"),
            _field("num_designs", "Number of designs", "number", False, "1"),
        ],
    },
    "gnina": {
        "output": "sdf", "result_path": "ligand_positions.0", "runtime_s": 900,
        "schema": [
            _field("protein", "Protein structure (PDB text)", "textarea"),
            _field("ligand", "Ligand (3D SDF text)", "textarea"),
            _field("num_poses", "Number of poses", "number", False, "5"),
        ],
    },
    "p2rank": {
        "output": "json", "result_path": "", "runtime_s": 120,
        "schema": [_field("protein", "Protein structure (PDB text)", "textarea")],
    },
    "foldseek": {
        "output": "json", "result_path": "", "runtime_s": 300,
        "schema": [
            _field("structure", "Query structure (PDB text)", "textarea"),
            _field("max_hits", "Maximum hits", "number", False, "25"),
        ],
    },
    "nucleotide-transformer": {
        "output": "json", "result_path": "", "runtime_s": 120,
        "schema": [_field("sequence", "DNA sequence", "textarea", default="ATGGCGTACGTTAGC")],
    },
    "segmentnt": {
        "output": "json", "result_path": "", "runtime_s": 600,
        "schema": [_field("sequence", "DNA sequence", "textarea", default="ATGGCGTACGTTAGC"),
                   _in("threshold", "Probability threshold", "number", False, "0.5", min=0.05, max=0.95, step=0.05),
                   _in("min_length", "Minimum segment length (bases)", "number", False, "1", min=1, max=10000, step=1)],
    },
    "ligandmpnn": {
        "output": "fasta", "result_path": "mfasta", "runtime_s": 300,
        "schema": [_field("input_pdb", "Backbone structure (PDB text)", "textarea")],
    },
    "thermompnn": {
        "output": "json", "result_path": "", "runtime_s": 180,
        "schema": [_field("input_pdb", "Protein structure (PDB or mmCIF text)", "textarea")],
    },
    "prostt5": {
        "output": "json", "result_path": "", "runtime_s": 300,
        "schema": [_field("sequence", "Sequence", "textarea", default=_DEMO)],
    },
    "cellgemma": {
        "output": "json", "result_path": "", "runtime_s": 900,
        "schema": [_field("dataset", "Dataset", "text", False, "tahoe"),
                   _field("drug_name", "Drug name", "text", False, "Panobinostat")],
    },
    "protgpt2": {
        "output": "fasta", "result_path": "mfasta", "runtime_s": 300,
        "schema": [_field("num_sequences", "Number of sequences", "number", False, "3")],
    },
    "alphagenome": {
        "output": "json", "result_path": "", "runtime_s": 600,
        "schema": [
            _field("sequence", "DNA sequence", "textarea", False, "ATGGCGTACGTTAGC"),
            _field("organism", "Organism", "select", False, "HOMO_SAPIENS"),
        ],
    },
}

# Deploy-time options, handed to the container as environment variables.
# type: choice | bool | number. ``leaves`` marks options that send inputs to a third party.
from .model_licenses import EXTERNAL_SERVICES as _EXT  # noqa: E402

_MSA_TERMS = "Server terms: " + _EXT["colabfold-msa"]["terms"]

OPTIONS: Dict[str, List[Dict[str, Any]]] = {
    "esmfold": [
        {"key": "chunk_size", "label": "Trunk chunk size (lower = less memory, slower)", "type": "choice",
         "choices": ["16", "32", "64", "128"], "default": "64", "env": "PHONOS_ESMFOLD_CHUNK"},
        {"key": "max_length", "label": "Longest sequence accepted (residues)", "type": "number", "default": 1024,
         "min": 100, "max": 2048, "env": "PHONOS_ESMFOLD_MAXLEN"},
    ],
    "boltz2": [
        {"key": "msa_server", "label": "Use the public ColabFold MSA server (better accuracy)", "type": "bool",
         "default": False, "env": "PHONOS_BOLTZ_MSA_SERVER", "leaves": True,
         "help": "Sends protein sequences to api.colabfold.com. " + _MSA_TERMS},
    ],
    "bioemu2": [
        {"key": "msa_url", "label": "ColabFold database URL (local MSAs; leave empty to run without)",
         "type": "text", "default": "", "env": "PHONOS_MSA_URL",
         "help": "Optional local ColabFold / MMseqs2 database container URL, e.g. http://host.docker.internal:8120. "
                 "Keeps all sequences local. Leave empty to run single-sequence or custom A3M unless the public MSA server is enabled."},
        {"key": "msa_server", "label": "Use the public ColabFold MSA server (better accuracy, no local database)",
         "type": "bool", "default": False, "env": "PHONOS_BIOEMU2_MSA_SERVER", "leaves": True,
         "help": "Sends protein sequences to api.colabfold.com. Ignored when a local database URL or custom A3M is supplied. " + _MSA_TERMS},
        {"key": "precision", "label": "Inference precision", "type": "choice",
         "choices": ["bf16-mixed", "32-true"], "default": "bf16-mixed", "env": "PHONOS_BIOEMU2_PRECISION",
         "help": "bf16-mixed is faster and uses less VRAM on Ampere+ GPUs; 32-true runs full float32 precision."},
    ],
    "evo2": [
        {"key": "model", "label": "Model size", "type": "choice",
         "choices": ["evo2_1b_base", "evo2_7b", "evo2_40b"],
         "default": "evo2_7b", "env": "PHONOS_EVO2_MODEL",
         "help": "evo2_1b_base (~2.5 GB, 8+ GB VRAM), evo2_7b (~15 GB, 24+ GB VRAM), or evo2_40b (~80 GB, FP8 / multi-GPU H100 recommended)."},
    ],
    "esm2": [
        {"key": "model", "label": "Model size", "type": "choice",
         "choices": ["esm2_t6_8M_UR50D", "esm2_t12_35M_UR50D", "esm2_t30_150M_UR50D", "esm2_t33_650M_UR50D",
                     "esm2_t36_3B_UR50D"],
         "default": "esm2_t33_650M_UR50D", "env": "PHONOS_ESM2_MODEL"},
    ],
    "amplify": [
        {"key": "model", "label": "Model size", "type": "choice",
         "choices": ["chandar-lab/AMPLIFY_120M", "chandar-lab/AMPLIFY_350M"],
         "default": "chandar-lab/AMPLIFY_120M", "env": "PHONOS_AMPLIFY_MODEL"},
    ],
    "alphafold2": [
        {"key": "msa_url", "label": "ColabFold database URL (local MSAs; leave empty to run without)",
         "type": "text", "default": "", "env": "PHONOS_MSA_URL",
         "help": "Set up “ColabFold / MMseqs2 databases” under Containers first, tick “Expose to LAN” there, then use "
                 "http://host.docker.internal:8120 (database on this server) or http://<its address>:8120. "
                 "127.0.0.1 would point at the model container itself. Without any MSA source, accuracy is much lower."},
        {"key": "msa_server", "label": "Use the public ColabFold MSA server (better accuracy, no local database)",
         "type": "bool", "default": False, "env": "PHONOS_COLABFOLD_MSA_SERVER", "leaves": True,
         "help": "Sends protein sequences to api.colabfold.com. Ignored when a database URL is set. " + _MSA_TERMS},
        {"key": "num_models", "label": "Models to run (1 = fastest)", "type": "number", "default": 1,
         "min": 1, "max": 5, "env": "PHONOS_AF2_MODELS"},
        {"key": "num_recycles", "label": "Recycles", "type": "number", "default": 3, "min": 0, "max": 12,
         "env": "PHONOS_AF2_RECYCLES"},
    ],
    "nucleotide-transformer": [
        {"key": "model", "label": "Model size", "type": "choice",
         "choices": ["nucleotide-transformer-v2-50m-multi-species", "nucleotide-transformer-v2-100m-multi-species",
                     "nucleotide-transformer-v2-250m-multi-species", "nucleotide-transformer-v2-500m-multi-species"],
         "default": "nucleotide-transformer-v2-100m-multi-species", "env": "PHONOS_NT_MODEL"},
    ],
    "segmentnt": [
        {"key": "model", "label": "Checkpoint", "type": "choice",
         "choices": ["segment_nt", "segment_nt_multi_species", "segment_nt_30kb"],
         "default": "segment_nt", "env": "PHONOS_SEGNT_MODEL",
         "help": "segment_nt: human, trained on 3 kb windows (up to ~50 kb). segment_nt_multi_species: human plus other "
                 "species. segment_nt_30kb: trained on 30 kb windows."},
    ],
    "alphagenome": [
        {"key": "fold", "label": "Checkpoint fold (google/alphagenome-*)", "type": "choice",
         "choices": ["all_folds", "fold_0", "fold_1", "fold_2", "fold_3"],
         "default": "all_folds", "env": "PHONOS_ALPHAGENOME_FOLD",
         "help": "all_folds is the distilled full-genome checkpoint (google/alphagenome-all-folds)."},
        {"key": "max_tracks", "label": "Maximum tracks summarized per modality", "type": "number",
         "default": 24, "min": 1, "max": 256, "env": "PHONOS_ALPHAGENOME_MAX_TRACKS",
         "help": "Caps the per-modality track list returned in the JSON summary."},
    ],
    "alphafold3": [
        {"key": "weights_source", "label": "Weights source (after Google DeepMind authorization)", "type": "choice",
         "choices": ["gcs_official", "custom_url", "huggingface", "mounted_only"],
         "default": "gcs_official", "env": "PHONOS_AF3_WEIGHTS_SOURCE",
         "help": "Request authorization at https://forms.gle/svvpY4u2jsHEwWYS6 first. gcs_official downloads the selected file from "
                 "Google DeepMind's GCS bucket into the container cache; custom_url fetches your authorized link; huggingface pulls "
                 "from a private Hugging Face repo; mounted_only expects /root/models to be bind-mounted via Containers."},
        {"key": "weights_variant", "label": "Official parameter file", "type": "choice",
         "choices": ["af3.bin.zst", "af3_synthid.bin.zst", "af3_leaving_atom.bin.zst"],
         "default": "af3.bin.zst", "env": "PHONOS_AF3_WEIGHTS_FILE",
         "help": "Used when Weights source is gcs_official or huggingface."},
        {"key": "weights_url", "label": "Authorized weights URL (custom_url only)", "type": "text",
         "default": "", "env": "PHONOS_AF3_WEIGHTS_URL",
         "placeholder": "https://storage.googleapis.com/alphafold3/af3.bin.zst",
         "help": "Full http(s) URL to your authorized AlphaFold 3 parameter file."},
        {"key": "hf_repo", "label": "Private Hugging Face weights repo (huggingface only)", "type": "text",
         "format": "hf_repo", "default": "", "env": "PHONOS_AF3_HF_REPO",
         "placeholder": "your-org/alphafold3-weights",
         "help": "Private org/repo containing your authorized parameters (uses the Hugging Face token linked above)."},
    ],
}


def validate_options(model_id: str, raw: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Checked ``{ENV_NAME: value}`` for a deploy. Unknown keys are refused."""
    spec = {o["key"]: o for o in OPTIONS.get(model_id, [])}
    if raw is not None and not isinstance(raw, dict):
        raise ValueError("Options must be an object.")
    raw = raw or {}
    unknown = set(raw) - set(spec)
    if unknown:
        raise ValueError(f"Unknown option: {sorted(unknown)[0]}")
    env: Dict[str, str] = {}
    for key, o in spec.items():
        val = raw.get(key, o.get("default"))
        if o["type"] == "bool":
            env[o["env"]] = "1" if str(val).strip().lower() in ("1", "true", "on", "yes") else "0"
        elif o["type"] == "text":
            val = str(val or "").strip()
            if o.get("format") == "hf_repo":
                if val and not _HF_REPO_RE.match(val):
                    raise ValueError(f"{o['label']}: enter a Hugging Face repo id like org/model-weights.")
            elif val and not _URL_RE.match(val):
                raise ValueError(f"{o['label']}: enter an http(s) URL such as http://127.0.0.1:8140.")
            env[o["env"]] = val
        elif o["type"] == "choice":
            if str(val) not in o["choices"]:
                raise ValueError(f"{o['label']}: choose one of {', '.join(o['choices'])}.")
            env[o["env"]] = str(val)
        else:
            try:
                num = int(float(val))
            except (TypeError, ValueError, OverflowError):  # OverflowError: "inf"
                raise ValueError(f"{o['label']}: enter a number.") from None
            if not o["min"] <= num <= o["max"]:
                raise ValueError(f"{o['label']}: between {o['min']} and {o['max']}.")
            env[o["env"]] = str(num)
    return env


def extend(catalog: List[Dict[str, Any]], run_specs: Dict[str, Dict[str, Any]]) -> None:
    have = {m["id"] for m in catalog}
    catalog.extend(m for m in NEW_MODELS if m["id"] not in have)
    run_specs.update(NEW_RUN_SPECS)
    run_specs.get("gnina", {}).update(result_path="sdf")  # the container returns all poses as one SDF
    for mid, fields in INPUTS.items():
        if mid in run_specs:
            run_specs[mid]["schema"] = fields
    for m in catalog:
        m.setdefault("category", CATEGORY_OF.get(m["id"], "structure"))
        m.setdefault("options", OPTIONS.get(m["id"], []))
        if m["id"] in HF_REPOS:
            m.setdefault("hf_url", "https://huggingface.co/" + HF_REPOS[m["id"]])
        if m["id"] in HF_GATED:
            m.setdefault("hf_gated", {"repo": HF_GATED[m["id"]]})
    from .model_licenses import apply as _apply_licenses

    _apply_licenses(catalog)  # structured code/weights licenses, commercial flag, terms URL, acceptance gate
