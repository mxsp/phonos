"""Catalog of open-source, downloadable models that can replace Phonos' built-in cloud models.

Each deployable entry ships a Phonos-built container (``deploy/models/<id>/``) whose
small HTTP server speaks the same request/response format as the NVIDIA cloud endpoint
that Phonos already calls. Deploying one and pointing the built-in model at it needs no
other code change (see ``nim_endpoints.nim_url``).

Licenses were checked against the upstream projects (Dec 2026); always re-check the
upstream model card before commercial use.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
from typing import Any, Dict, List, Optional

CONTAINER_PORT = 8000
HEALTH_PATH = "/v1/health/ready"  # same path NVIDIA NIM containers expose

# deployable: Phonos can build + run it.  gpu: "required" | "recommended" | "optional"
CATALOG: List[Dict[str, Any]] = [
    {
        "id": "esmfold",
        "name": "ESMFold",
        "task": "Protein structure from a single sequence",
        "builtin_ids": ["esmfold", "type-0"],
        "api_path": "/biology/meta/esmfold",
        "default_port": 8101,
        "license": "MIT",
        "weights": "huggingface.co/facebook/esmfold_v1 (~2.7 GB)",
        "code": "github.com/facebookresearch/esm",
        "gpu": "recommended", "min_vram_gb": 8, "min_ram_gb": 16,
        # Loading holds the 3B-parameter ESM-2 stack in full precision before .cuda(): about 16 GB of host RAM at the peak.
        # Without this the GPU default (half of min_ram_gb, +25 %) was a 10 GB limit and the container was OOM-killed
        # while loading (FyreFly Cloud, 2026-12-18: jobs stuck at 97 %, then 409 model_unavailable).
        "gpu_host_ram_gb": 24,
        "cpu_note": "Runs on CPU for short sequences (minutes per structure).",
        "disk_gb": 12,
        "deployable": True,
    },
    {
        "id": "proteinmpnn",
        "name": "ProteinMPNN",
        "task": "Sequence design for a given backbone",
        "builtin_ids": ["proteinmpnn", "type-4"],
        "api_path": "/biology/ipd/proteinmpnn/predict",
        "default_port": 8102,
        "license": "MIT",
        "weights": "Included in github.com/dauparas/ProteinMPNN (~50 MB)",
        "code": "github.com/dauparas/ProteinMPNN",
        "gpu": "optional", "min_vram_gb": 0, "min_ram_gb": 4,
        "cpu_note": "Fast on CPU.",
        "disk_gb": 4,
        "deployable": True,
    },
    {
        "id": "boltz2",
        "name": "Boltz-2",
        "task": "Protein–ligand complex structure + binding affinity",
        "builtin_ids": ["boltz2-enhanced", "type-9"],
        "api_path": "/biology/mit/boltz2/predict",
        "default_port": 8103,
        "license": "MIT (code and weights)",
        "weights": "Downloaded by `boltz` on first run (~6 GB)",
        "code": "github.com/jwohlwend/boltz",
        "gpu": "recommended", "min_vram_gb": 16, "min_ram_gb": 32,
        "cloud_gpu_ram_gb": 64, "recommended_gpu_ram_gb": 64,
        "cpu_note": "CPU mode works but is very slow (tens of minutes per complex).",
        "disk_gb": 25,
        "deployable": True,
    },
    {
        "id": "diffdock",
        "name": "DiffDock-L",
        "task": "Molecular docking (ligand poses)",
        "builtin_ids": ["diffdock", "type-3"],
        "api_path": "/biology/mit/diffdock",
        "default_port": 8104,
        "license": "MIT",
        "weights": "Downloaded from the DiffDock GitHub release on first run (~1 GB)",
        "code": "github.com/gcorso/DiffDock",
        "gpu": "recommended", "min_vram_gb": 12, "min_ram_gb": 16,
        "cpu_note": "CPU possible but slow.",
        "disk_gb": 20,
        "deployable": True,
    },
    {
        "id": "evo2",
        "name": "Arc Evo 2",
        "task": "DNA/RNA sequence generation (1B / 7B / 40B)",
        "builtin_ids": ["evo2", "type-8"],
        "api_path": "/biology/arc/evo2-40b/generate",
        "default_port": 8105,
        "license": "Apache-2.0 (check Arc Institute model card)",
        "weights": "huggingface.co/arcinstitute/evo2_1b_base (~2.5 GB), evo2_7b (~15 GB), or evo2_40b (~80 GB; FP8 / multi-GPU)",
        "code": "github.com/ArcInstitute/evo2",
        "gpu": "required", "min_vram_gb": 24, "min_ram_gb": 32,
        "cpu_note": "Not supported on CPU.",
        "disk_gb": 45,
        "deployable": True,
    },
    {
        "id": "rfdiffusion",
        "name": "RFdiffusion",
        "task": "De novo protein backbone design",
        "builtin_ids": ["type-12"],
        "api_path": "/biology/ipd/rfdiffusion/generate",
        "default_port": 8106,
        "license": "BSD-3-Clause (code), weights freely downloadable",
        "weights": "files.ipd.uw.edu RFdiffusion checkpoints (~3 GB)",
        "code": "github.com/RosettaCommons/RFdiffusion",
        "gpu": "required", "min_vram_gb": 12, "min_ram_gb": 16,
        "cpu_note": "Not practical on CPU.",
        "disk_gb": 30,
        "deployable": True,
    },
    {
        "id": "openfold3",
        "name": "OpenFold3",
        "task": "Biomolecular complex structure (AlphaFold3-like)",
        "builtin_ids": ["openfold3"],
        "api_path": "/biology/openfold/openfold3/predict",
        "default_port": 8107,
        "license": "Apache-2.0 (weights gated on Hugging Face, needs HF token)",
        "weights": "huggingface.co/OpenFold/OpenFold3 (gated)",
        "code": "github.com/aqlaboratory/openfold-3",
        "gpu": "required", "min_vram_gb": 40, "min_ram_gb": 64,
        "cpu_note": "Not supported on CPU.",
        "disk_gb": 60,
        "deployable": True,
        "status_note": "Needs a Hugging Face token whose account accepted the OpenFold3 terms.",
    },
    {
        "id": "alphafold3",
        "name": "AlphaFold 3",
        "task": "Biomolecular complex structure (proteins, nucleic acids, ligands)",
        "builtin_ids": [],
        "api_path": "/biology/deepmind/alphafold3/predict",
        "default_port": 8111,
        "license": "Apache-2.0 code; weights under Google DeepMind's AlphaFold 3 terms (non-commercial)",
        "weights": "Request access from Google DeepMind (forms.gle/svvpY4u2jsHEwWYS6; ~1 GB af3.bin.zst). Download at runtime via Model Library (authorized GCS / custom URL / private HF repo) after accepting terms, or mount read-only under Containers.",
        "code": "github.com/google-deepmind/alphafold3",
        "gpu": "required", "min_vram_gb": 40, "min_ram_gb": 64,
        "cpu_note": "Not supported on CPU.",
        "disk_gb": 700,
        "deployable": True,
        "open": False,
        "containers": True,  # also configurable in Server Settings -> Containers for read-only bind-mounted weights + databases
        "mounts": [
            {"key": "weights_dir", "label": "Model weights folder (af3.bin.zst)", "target": "/root/models",
             "mode": "ro", "required": True},
            {"key": "db_dir", "label": "Genetic databases folder (fetch_databases.sh, ~630 GB)", "target": "/root/public_databases",
             "mode": "ro", "required": False},
        ],
        "status_note": "Deploy directly from Model Library (downloads authorized weights at container startup after accepting DeepMind's non-commercial terms) or mount existing local weights & genetic databases under Server Settings → Containers.",
    },
    {
        "id": "alphafold2",
        "name": "ColabFold (AlphaFold2)",
        "task": "Protein structure with MSAs",
        "builtin_ids": ["alphafold2", "type-2"],
        "api_path": "/biology/deepmind/alphafold2",
        "default_port": 8108,
        "license": "Apache-2.0 code, CC-BY-4.0 weights (ColabFold: MIT)",
        "weights": "AlphaFold2 params (~5 GB); full MSA databases ~2.6 TB or ColabFold MSA server",
        "code": "github.com/sokrypton/ColabFold",
        "gpu": "required", "min_vram_gb": 16, "min_ram_gb": 32,
        "cpu_note": "Not practical on CPU.",
        "disk_gb": 80,
        "deployable": True,
        "status_note": "Runs AlphaFold2 through ColabFold. For good accuracy give it MSAs: the Containers → ColabFold database, or the public ColabFold server (sends sequences out). Complexes (the AlphaFold2-Multimer card) are predicted with AlphaFold-Multimer: they work with the public server option or without MSAs, not yet with the local database.",
    },
    {
        "id": "genmol",
        "name": "GenMol",
        "task": "Fragment-based molecule generation",
        "builtin_ids": ["genmol"],
        "api_path": "/biology/nvidia/genmol/generate",
        "default_port": 8109,
        "license": "Apache-2.0 code, NVIDIA Open Model License weights",
        "weights": "NGC catalog (nvidia/clara/genmol)",
        "code": "github.com/NVIDIA-Digital-Bio/genmol",
        "gpu": "recommended", "min_vram_gb": 8, "min_ram_gb": 16,
        "cpu_note": "Small model (89M); CPU possible.",
        "disk_gb": 8,
        "deployable": False,
        "open": False,
        "status_note": "Weights are downloadable but under NVIDIA's own model license, not an open-source one.",
    },
    {
        "id": "molmim",
        "name": "MolMIM",
        "task": "Controlled molecule generation",
        "builtin_ids": ["molmim"],
        "api_path": "/biology/nvidia/molmim/generate",
        "default_port": 8110,
        "license": "Proprietary (NVIDIA NIM only)",
        "weights": "Not publicly downloadable",
        "code": "—",
        "gpu": "required", "min_vram_gb": 8, "min_ram_gb": 16,
        "cpu_note": "",
        "disk_gb": 0,
        "deployable": False,
        "open": False,
        "status_note": "Not open source — only available through NVIDIA's cloud API.",
    },
]

_DEMO_SEQ = "MKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQ"


def _field(name: str, label: str, kind: str = "text", required: bool = True, default: Any = None) -> Dict[str, Any]:
    out = {"name": name, "label": label, "type": kind, "required": required}
    if default is not None:
        out["default"] = default
    return out


# How a deployed model is registered as a runnable custom model. Custom-model jobs run
# inside the web server, so they work without Redis, the MRS broker or worker processes.
RUN_SPECS: Dict[str, Dict[str, Any]] = {
    "esmfold": {
        "output": "pdb", "result_path": "pdbs.0", "runtime_s": 600,
        "schema": [_field("sequence", "Protein sequence", "textarea", default=_DEMO_SEQ)],
    },
    "proteinmpnn": {
        "output": "fasta", "result_path": "mfasta", "runtime_s": 300,
        "schema": [
            _field("input_pdb", "Backbone structure (PDB text)", "textarea"),
            _field("num_seq_per_target", "Number of sequences", "number", False, "4"),
            _field("sampling_temp", "Sampling temperature", "number", False, "0.1"),
        ],
    },
    "boltz2": {
        "output": "cif", "result_path": "structures.0.structure", "runtime_s": 600,
        "schema": [
            _field("sequence", "Protein sequence", "textarea", default=_DEMO_SEQ),
            _field("ligand_smiles", "Ligand SMILES (optional)", "text", False),
        ],
    },
    "diffdock": {
        "output": "sdf", "result_path": "ligand_positions.0", "runtime_s": 600,
        "schema": [
            _field("protein", "Protein structure (PDB text)", "textarea"),
            _field("ligand", "Ligand (SMILES or SDF text)", "textarea", default="CC(=O)Oc1ccccc1C(=O)O"),
            _field("num_poses", "Number of poses", "number", False, "5"),
        ],
    },
    "alphafold3": {
        "output": "cif", "result_path": "structures.0.structure", "runtime_s": 3600,
        "schema": [
            _field("sequence", "Protein sequence", "textarea", default=_DEMO_SEQ),
            _field("ligand_smiles", "Ligand SMILES (optional)", "text", False),
        ],
    },
    "openfold3": {
        "output": "cif", "result_path": "structures.0.structure", "runtime_s": 1800,
        "schema": [
            _field("sequence", "Protein sequence", "textarea", default=_DEMO_SEQ),
            _field("ligand_smiles", "Ligand SMILES (optional)", "text", False),
        ],
    },
    "alphafold2": {
        "output": "pdb", "result_path": "pdbs.0", "runtime_s": 1800,
        "schema": [_field("sequence", "Protein sequence", "textarea", default=_DEMO_SEQ)],
    },
    "evo2": {
        "output": "fasta", "result_path": "sequence", "runtime_s": 300,
        "schema": [
            _field("sequence", "DNA sequence", "textarea", default="ATGGCGTAC"),
            _field("num_tokens", "Bases to generate", "number", False, "100"),
        ],
    },
}

from .model_catalog_more import CATEGORIES, extend as _extend, validate_options  # noqa: E402,F401

_extend(CATALOG, RUN_SPECS)

# Lowest NVIDIA compute capability the model's GPU kernels run on (flash-attention, bf16 and fused kernels need
# Ampere, 8.0). Checked before a local deploy, and again inside the container (PHONOS_MIN_COMPUTE_CAPABILITY).
MIN_COMPUTE_CAPABILITY = {"evo2": "8.0", "openfold3": "8.0", "alphafold3": "8.0", "bioemu2": "7.5", "chai1": "8.0"}
for _m in CATALOG:
    if _m["id"] in MIN_COMPUTE_CAPABILITY:
        _m.setdefault("min_compute_capability", MIN_COMPUTE_CAPABILITY[_m["id"]])

CATALOG_BY_ID = {m["id"]: m for m in CATALOG}


def _run(cmd: List[str], timeout: float = 6.0) -> Optional[str]:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return out.stdout if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _run_with_err(cmd: List[str], timeout: float = 6.0) -> tuple[Optional[str], str]:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        if out.returncode == 0:
            return out.stdout, ""
        err = (out.stderr or out.stdout or "").strip()
        return None, err[:300]
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)[:300]


def detect_gpus() -> List[Dict[str, Any]]:
    """NVIDIA GPUs visible on this machine (empty list when none / no driver)."""
    exe = shutil.which("nvidia-smi") or ("/usr/lib/wsl/lib/nvidia-smi" if os.path.exists("/usr/lib/wsl/lib/nvidia-smi") else None)
    if not exe:
        return []
    # ``compute_cap`` needs a driver from 2022 on; older drivers reject the field, so fall back to name + memory.
    raw = _run([exe, "--query-gpu=name,memory.total,compute_cap", "--format=csv,noheader,nounits"])
    with_cc = raw is not None
    if raw is None:
        raw = _run([exe, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
    gpus = []
    for line in (raw or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2:
            try:
                gpu = {"name": parts[0], "vram_gb": round(int(float(parts[1])) / 1024, 1)}
            except ValueError:
                continue
            if with_cc and len(parts) >= 3 and compute_capability_tuple(parts[2]):
                gpu["compute_capability"] = parts[2]
            gpus.append(gpu)
    return gpus


def compute_capability_tuple(value: Any) -> Optional[tuple]:
    """``"8.9"`` -> ``(8, 9)``; None when it is not a capability."""
    parts = str(value or "").strip().split(".")
    try:
        return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return None


def gpu_compute_problem(model: Dict[str, Any], gpus: List[Dict[str, Any]]) -> str:
    """Why none of ``gpus`` can run ``model`` (compute capability too low), or "" when it fits or is unknown."""
    need = compute_capability_tuple(model.get("min_compute_capability"))
    known = [(compute_capability_tuple(g.get("compute_capability")), g) for g in gpus]
    known = [(cc, g) for cc, g in known if cc]
    if not need or not known:
        return ""
    best_cc, best = max(known, key=lambda item: item[0])
    if best_cc >= need:
        return ""
    return (f"{model.get('name') or model['id']} needs an NVIDIA GPU with compute capability {need[0]}.{need[1]} or "
            f"higher (Ampere or later for 8.0); the best GPU here is {best['name']} "
            f"({best_cc[0]}.{best_cc[1]}).")


def _format_docker_error(detail: str, docker_host: str = "") -> str:
    low = (detail or "").lower()
    target = f" at {docker_host}" if docker_host else ""
    if "permission denied" in low:
        return f"Permission denied accessing Docker daemon{target}. Add the server user to the 'docker' group and restart."
    if "is the docker daemon running" in low or "cannot connect to the docker daemon" in low:
        return f"Docker daemon is not running{target}."
    if detail:
        return f"Docker daemon not reachable{target}: {detail.splitlines()[-1][:200]}"
    return f"Docker daemon not reachable{target}."


def docker_info(docker_host: str = "", tls_args: Optional[List[str]] = None) -> Dict[str, Any]:
    """Docker availability (and NVIDIA runtime) on the local daemon or ``docker_host`` (ssh://… / tcp://…).

    ``tls_args`` are extra global CLI flags (``--tlsverify --tlscacert …``) for a paired Local Remote Worker.
    """
    exe = shutil.which("docker")
    if not exe:
        return {"available": False, "detail": "Docker CLI not installed on the Phonos server."}
    cmd = [exe] + list(tls_args or []) + (["-H", docker_host] if docker_host else []) + ["info", "--format", "{{json .}}"]
    raw, err = _run_with_err(cmd, timeout=15)
    if raw is None:
        return {"available": False, "detail": _format_docker_error(err, docker_host)}
    import json

    try:
        info = json.loads(raw)
    except ValueError:
        info = {}
    runtimes = info.get("Runtimes") or {}
    runtime_keys = {str(k).lower() for k in runtimes} if isinstance(runtimes, dict) else set()
    cdi_specs = info.get("CdiSpecs") or []
    gpu_runtime = (
        "nvidia" in runtime_keys
        or "nvidia" in str(info.get("DefaultRuntime", "")).lower()
        or any("nvidia" in str(s).lower() for s in (cdi_specs if isinstance(cdi_specs, list) else []))
    )
    return {
        "available": True,
        "server_version": info.get("ServerVersion"),
        "cpus": info.get("NCPU"),
        "ram_gb": round((info.get("MemTotal") or 0) / 1024 ** 3, 1),
        "mem_total": int(info.get("MemTotal") or 0),
        "gpu_runtime": gpu_runtime,
        "os": info.get("OperatingSystem"),
        "detail": "OK",
    }


def _detect_ram_gb() -> Optional[float]:
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return round(int(line.split()[1]) / 1024 / 1024, 1)
    except OSError:
        pass
    if platform.system() == "Darwin":
        raw = _run(["sysctl", "-n", "hw.memsize"])
        if raw and raw.strip().isdigit():
            return round(int(raw.strip()) / 1024 ** 3, 1)
    if os.name == "nt":
        try:
            import ctypes

            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemStatus()
            stat.dwLength = ctypes.sizeof(_MemStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return round(stat.ullTotalPhys / 1024 ** 3, 1)
        except Exception:
            pass
    return None


def detect_local_hardware() -> Dict[str, Any]:
    ram_gb = _detect_ram_gb()
    gpus = detect_gpus()
    return {
        "cpus": os.cpu_count(),
        "ram_gb": ram_gb,
        "gpus": gpus,
        "max_vram_gb": max((g["vram_gb"] for g in gpus), default=0),
        "os": f"{platform.system()} {platform.release()}",
        "docker": docker_info(),
    }


def fit_for(model: Dict[str, Any], hw: Dict[str, Any]) -> Dict[str, str]:
    """Rough suitability of ``model`` for hardware ``hw`` -> {level: good|slow|no, reason}."""
    vram = hw.get("max_vram_gb") or 0
    ram = hw.get("ram_gb") or 0
    if model.get("min_ram_gb") and ram and ram < model["min_ram_gb"] * 0.75:
        return {"level": "no", "reason": f"Needs about {model['min_ram_gb']} GB RAM (has {ram} GB)."}
    gpu_ok = vram >= (model.get("min_vram_gb") or 0) and vram > 0
    cc_problem = gpu_compute_problem(model, hw.get("gpus") or []) if gpu_ok else ""
    if cc_problem:
        gpu_ok = False
    if ram:
        from .resource_guard import GIB, model_need_bytes, safe_cap

        cap = safe_cap(int(ram * GIB))
        need = model_need_bytes(model, gpu=gpu_ok)
        if need > cap:
            return {"level": "no", "reason": f"Needs about {need / GIB:.0f} GB RAM {'with a GPU' if gpu_ok else 'on CPU'}; "
                                             f"Phonos allows models at most {cap / GIB:.0f} GB of this machine's {ram} GB "
                                             "so the system stays responsive."}
    if gpu_ok:
        return {"level": "good", "reason": f"GPU with {vram} GB VRAM."}
    if model["gpu"] == "required":
        return {"level": "no", "reason": cc_problem or f"Needs an NVIDIA GPU with {model['min_vram_gb']}+ GB VRAM."}
    if model["gpu"] == "recommended":
        return {"level": "slow", "reason": model.get("cpu_note") or "Runs on CPU, slowly."}
    return {"level": "good", "reason": model.get("cpu_note") or "Runs well on CPU."}


def public_catalog() -> List[Dict[str, Any]]:
    out = []
    for m in CATALOG:
        d = dict(m)
        d.setdefault("open", True)
        d["recipe_present"] = os.path.isfile(recipe_dockerfile(m["id"]))
        # "Use existing server" only does something when Phonos can route jobs to it.
        d["connectable"] = bool(m.get("builtin_ids")) or m["id"] in RUN_SPECS
        out.append(d)
    return out


def recipes_root() -> str:
    """Docker build context shared by all recipes."""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, "..", "..", "deploy", "models"))


def recipe_dockerfile(model_id: str) -> str:
    return os.path.join(recipes_root(), model_id, "Dockerfile")
