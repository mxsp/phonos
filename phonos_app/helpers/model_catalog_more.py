"""Additional Model Library entries, model families and per-model deploy options.

Imported at the end of ``model_catalog`` (``extend(CATALOG, RUN_SPECS)``). Entries without a
container recipe are "catalog only": Phonos shows the facts and a link to the code, and an admin
can run the server elsewhere and connect it with "Use existing server".

Licenses are summarised from the upstream repositories and model cards; check the model card
before commercial use (marked "check" where code and weights differ).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

CATEGORIES = {
    "structure": "Structure prediction",
    "complex": "Complexes & co-folding",
    "design": "Protein design",
    "docking": "Docking & pockets",
    "molecules": "Small molecules",
    "genomics": "DNA / RNA",
    "embeddings": "Embeddings & search",
}

CATEGORY_OF = {
    "esmfold": "structure", "alphafold2": "structure", "omegafold": "structure",
    "openfold3": "complex", "alphafold3": "complex", "boltz2": "complex", "chai1": "complex", "protenix": "complex",
    "proteinmpnn": "design", "rfdiffusion": "design",
    "diffdock": "docking", "vina": "docking", "gnina": "docking", "unimol-docking": "docking", "p2rank": "docking",
    "genmol": "molecules", "molmim": "molecules", "chemberta": "molecules",
    "evo2": "genomics", "dnabert2": "genomics", "nucleotide-transformer": "genomics",
    "esm2": "embeddings", "prott5": "embeddings", "foldseek": "embeddings",
}

# Gated weights on Hugging Face: a read token plus accepting the model's terms (helpers/hf_access.py).
HF_GATED = {"openfold3": "OpenFold/OpenFold3"}


def _entry(id: str, name: str, task: str, port: int, license: str, weights: str, code: str, *, gpu: str = "optional",
           vram: int = 0, ram: int = 8, disk: int = 8, cpu: str = "", deployable: bool = False, open_: bool = True,
           note: str = "", api_path: str = "") -> Dict[str, Any]:
    d: Dict[str, Any] = {
        "id": id, "name": name, "task": task, "builtin_ids": [], "api_path": api_path, "default_port": port,
        "license": license, "weights": weights, "code": code, "gpu": gpu, "min_vram_gb": vram, "min_ram_gb": ram,
        "cpu_note": cpu, "disk_gb": disk, "deployable": deployable,
    }
    if not open_:
        d["open"] = False
    if note:
        d["status_note"] = note
    return d


NEW_MODELS: List[Dict[str, Any]] = [
    _entry("esm2", "ESM-2 embeddings", "Protein language-model embeddings (one vector per sequence)", 8113, "MIT",
           "huggingface.co/facebook/esm2_* (8M to 3B parameters; the 650M model is ~2.5 GB)",
           "github.com/facebookresearch/esm", disk=10, cpu="Fine on CPU up to the 650M model.",
           deployable=True, api_path="/biology/meta/esm2/embeddings"),
    _entry("chai1", "Chai-1", "Biomolecular complex structure (proteins, nucleic acids, ligands)", 8112, "Apache-2.0",
           "Downloaded by chai_lab on first run (~5 GB)", "github.com/chaidiscovery/chai-lab",
           gpu="required", vram=24, ram=32, disk=30, cpu="Not supported on CPU.", deployable=True, api_path="/biology/chaidiscovery/chai1/predict"),
    _entry("protenix", "Protenix", "Biomolecular complex structure (AlphaFold 3 reproduction)", 8117, "Apache-2.0",
           "Downloaded by protenix on first run (~1.5 GB), optional MSA databases", "github.com/bytedance/Protenix",
           gpu="required", vram=24, ram=32, disk=30, cpu="Not supported on CPU.",
           note="Catalog only for now. Run it yourself and connect it with “Use existing server”."),
    _entry("omegafold", "OmegaFold", "Protein structure from a single sequence (no MSA)", 8128,
           "Apache-2.0 (check the weights' terms upstream)", "Downloaded on first run (~700 MB)",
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
    _entry("dnabert2", "DNABERT-2", "DNA language-model embeddings", 8125, "Apache-2.0",
           "huggingface.co/zhihan1996/DNABERT-2-117M (~470 MB)", "github.com/MAGICS-LAB/DNABERT_2", ram=8, disk=5,
           cpu="Works on CPU.", deployable=True, api_path="/biology/magics/dnabert2/embeddings"),
    _entry("nucleotide-transformer", "Nucleotide Transformer v2", "Genomic language-model embeddings", 8126,
           "CC-BY-NC-SA-4.0 (non-commercial)", "huggingface.co/InstaDeepAI/nucleotide-transformer-v2-* (50M to 500M)",
           "github.com/instadeepai/nucleotide-transformer", ram=8, disk=6, cpu="Small variants work on CPU.",
           open_=False, deployable=True, api_path="/biology/instadeep/nucleotide-transformer/embeddings",
           note="Non-commercial license: check the model card before use."),
]

_DEMO = "MKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQ"


def _field(name: str, label: str, kind: str = "text", required: bool = True, default: Any = None) -> Dict[str, Any]:
    out = {"name": name, "label": label, "type": kind, "required": required}
    if default is not None:
        out["default"] = default
    return out


NEW_RUN_SPECS: Dict[str, Dict[str, Any]] = {
    "esm2": {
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
}

# Deploy-time options, handed to the container as environment variables.
# type: choice | bool | number. ``leaves`` marks options that send inputs to a third party.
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
         "help": "Sends protein sequences to api.colabfold.com."},
    ],
    "evo2": [
        {"key": "model", "label": "Model size", "type": "choice", "choices": ["evo2_7b", "evo2_1b_base"],
         "default": "evo2_7b", "env": "PHONOS_EVO2_MODEL"},
    ],
    "esm2": [
        {"key": "model", "label": "Model size", "type": "choice",
         "choices": ["esm2_t6_8M_UR50D", "esm2_t12_35M_UR50D", "esm2_t30_150M_UR50D", "esm2_t33_650M_UR50D",
                     "esm2_t36_3B_UR50D"],
         "default": "esm2_t33_650M_UR50D", "env": "PHONOS_ESM2_MODEL"},
    ],
    "nucleotide-transformer": [
        {"key": "model", "label": "Model size", "type": "choice",
         "choices": ["nucleotide-transformer-v2-50m-multi-species", "nucleotide-transformer-v2-100m-multi-species",
                     "nucleotide-transformer-v2-250m-multi-species", "nucleotide-transformer-v2-500m-multi-species"],
         "default": "nucleotide-transformer-v2-100m-multi-species", "env": "PHONOS_NT_MODEL"},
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
            env[o["env"]] = "1" if val in (True, "1", "true", "on", 1) else "0"
        elif o["type"] == "choice":
            if str(val) not in o["choices"]:
                raise ValueError(f"{o['label']}: choose one of {', '.join(o['choices'])}.")
            env[o["env"]] = str(val)
        else:
            try:
                num = int(float(val))
            except (TypeError, ValueError):
                raise ValueError(f"{o['label']}: enter a number.") from None
            if not o["min"] <= num <= o["max"]:
                raise ValueError(f"{o['label']}: between {o['min']} and {o['max']}.")
            env[o["env"]] = str(num)
    return env


def extend(catalog: List[Dict[str, Any]], run_specs: Dict[str, Dict[str, Any]]) -> None:
    have = {m["id"] for m in catalog}
    catalog.extend(m for m in NEW_MODELS if m["id"] not in have)
    run_specs.update(NEW_RUN_SPECS)
    for m in catalog:
        m.setdefault("category", CATEGORY_OF.get(m["id"], "structure"))
        m.setdefault("options", OPTIONS.get(m["id"], []))
        if m["id"] in HF_GATED:
            m.setdefault("hf_gated", {"repo": HF_GATED[m["id"]]})
