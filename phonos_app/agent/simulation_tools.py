"""Advanced simulation tools for Phonos Pandora (pack: ``simulate``).

First-class molecular dynamics, electronic-structure, trajectory and quantum
simulation workflows with deterministic input validation, provenance
manifests, sandbox execution and artifact integration.

* ``list_simulation_engines`` / ``simulation_guide`` — engine availability and
  reproducible playbooks.
* ``prepare_simulation`` — validate parameters, force-field/solvent
  compatibility, units and PDB quality; write manifest + runnable script under
  ``.copilot/simulations/<simulation_id>/``.
* ``run_simulation`` / ``submit_simulation_batch`` — run in the Phonos Sandbox
  via ``cowork_tools._run``; persist status transitions and results.
* ``check_simulation`` / ``cancel_simulation`` — inspect or cancel runs.
* ``analyse_trajectory`` — aligned RMSD, RMSF, Rg, contacts, approximate
  H-bonds and convergence flags from multi-model PDB/XYZ/JSON trajectories;
  emit trajectory, metrics and chart artifacts.
* ``simulation_scores`` — compare stored simulation metrics.
* ``quantum_status`` / ``run_quantum_circuit`` — Qiskit/Aer/IBM Runtime via
  ``helpers/quantum_runtime.py``. Only key presence/source/health metadata is
  exposed, never key material.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import artifacts, charts, cowork_tools, workspace
from .artifact_tools import brief, new_artifact
from .db import ensure_schema, jsonable, load_json
from .tools import ToolContext, ToolError, ToolSpec, _int, _schema, _text

# ---------------------------------------------------------------------------
# Engine catalog
# ---------------------------------------------------------------------------
ENGINES: dict[str, dict] = {
    "openmm": {
        "label": "OpenMM",
        "category": "molecular_dynamics",
        "module": "openmm",
        "package": "openmm",
        "description": "GPU/CPU molecular dynamics, energy minimisation, explicit/implicit solvent, force fields "
                       "(AMBER14, CHARMM36, OPLS-AA), integrators and reporters.",
        "capabilities": ["md", "minimisation", "implicit_solvent", "explicit_solvent", "free_energy"],
    },
    "mdanalysis": {
        "label": "MDAnalysis",
        "category": "trajectory_analysis",
        "module": "MDAnalysis",
        "package": "mdanalysis",
        "description": "Trajectory I/O, RMSD/RMSF/Rg, contacts, hydrogen bonds, dihedrals and membrane analysis.",
        "capabilities": ["trajectory_analysis", "trajectory_io"],
    },
    "ase": {
        "label": "ASE",
        "category": "atomistic",
        "module": "ase",
        "package": "ase",
        "description": "Atomic Simulation Environment: periodic structures, EMT/LJ/MLIP calculators, optimisation "
                       "and molecular dynamics.",
        "capabilities": ["md", "optimisation", "periodic", "materials"],
    },
    "xtb": {
        "label": "xTB",
        "category": "quantum_chemistry",
        "module": "xtb",
        "package": "xtb",
        "binary": "xtb",
        "description": "Semi-empirical tight-binding GFN1/GFN2 quantum chemistry: optimisation, frequencies, "
                       "single-point energies and solvation.",
        "capabilities": ["dft", "tight_binding", "optimisation", "frequencies"],
    },
    "parmed": {
        "label": "ParmEd",
        "category": "parameterisation",
        "module": "parmed",
        "package": "parmed",
        "description": "Force-field topology editing, parameterisation, solvation and format conversion.",
        "capabilities": ["topology", "parameterisation", "solvate"],
    },
    "qiskit": {
        "label": "Qiskit / Aer / IBM Quantum",
        "category": "quantum_computing",
        "module": "qiskit",
        "package": "qiskit",
        "description": "Quantum circuit construction and execution on local Aer simulators or IBM Quantum hardware.",
        "capabilities": ["quantum_simulation", "quantum_hardware"],
    },
    "docking": {
        "label": "Docking / binding free energy",
        "category": "binding",
        "module": None,
        "package": None,
        "description": "External docking and binding-energy workflows (GNINA, DiffDock, MM-GBSA/FEP); Pandora "
                       "orchestrates inputs, provenance and scoring while docking engines run as external tools.",
        "capabilities": ["docking", "binding_energy", "external"],
    },
    "generic": {
        "label": "Generic / BYOM adapter",
        "category": "external",
        "module": None,
        "package": None,
        "description": "Bring-your-own-model adapter: run a command or Python module in the sandbox with a "
                       "provenance manifest and typed output capture (use for custom engines, MLIPs, external "
                       "Docker models or BYOM scripts).",
        "capabilities": ["external", "byom", "custom"],
    },
}

ENGINE_ALIASES = {
    "md": "openmm", "molecular_dynamics": "openmm", "molecular-dynamics": "openmm",
    "amber": "openmm", "charmm": "openmm",
    "mda": "mdanalysis", "mdaanalysis": "mdanalysis",
    "xtb_opt": "xtb", "gfn": "xtb", "gfn2": "xtb",
    "qiskit_aer": "qiskit", "quantum": "qiskit", "ibm": "qiskit", "ibm_quantum": "qiskit",
    "dock": "docking", "gnina": "docking", "diffdock": "docking",
    "external": "generic", "byom": "generic", "custom": "generic",
}

DEFAULT_SANDBOX_REQUIREMENTS = (
    "numpy>=2.1,<3\npandas>=2.2,<3\nscipy>=1.14,<2\nmatplotlib>=3.9,<4\nseaborn>=0.13,<1\n"
    "biopython>=1.84,<2\nrdkit>=2024.9\nscikit-learn>=1.5,<2\nstatsmodels>=0.14,<1\n"
    "openpyxl>=3.1,<4\npyarrow>=17\ntabulate>=0.9\n"
)


def _normalize_engine(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        raise ToolError('Parameter "engine" is required (e.g. openmm, xtb, ase, mdanalysis, qiskit, generic).',
                        kind="invalid_args")
    engine = ENGINE_ALIASES.get(raw, raw)
    if engine not in ENGINES:
        raise ToolError(f"Unknown simulation engine '{value}'. Supported: {', '.join(ENGINES)}.", kind="invalid_args")
    return engine


def _sandbox_declared_packages() -> set[str]:
    """Package names declared in deploy/sandbox/requirements.txt (best effort)."""
    try:
        req = Path(__file__).resolve().parents[2] / "deploy" / "sandbox" / "requirements.txt"
        text = req.read_text(encoding="utf-8") if req.is_file() else DEFAULT_SANDBOX_REQUIREMENTS
    except Exception:  # noqa: BLE001
        text = DEFAULT_SANDBOX_REQUIREMENTS
    names: set[str] = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith(("-", ".")):
            continue
        name = re.split(r"[<>=!~\[\]@;\s]", line, 1)[0].strip().lower()
        if name:
            names.add(name)
    # The sandbox image also installs the xTB binary from Debian's apt repo (there is no
    # Python 3.12 wheel for the PyPI package), so declare it alongside the pip packages.
    try:
        dockerfile = req.parent / "Dockerfile" if "req" in locals() else Path(__file__).resolve().parents[2] / "deploy" / "sandbox" / "Dockerfile"
        df = dockerfile.read_text(encoding="utf-8") if dockerfile.is_file() else ""
        if re.search(r"(?<![A-Za-z0-9_-])xtb(?![A-Za-z0-9_-])", df):
            names.add("xtb")
    except Exception:  # noqa: BLE001
        pass
    return names


def _local_has_module(module: str | None) -> bool:
    if not module:
        return False
    try:
        return importlib.util.find_spec(module) is not None
    except Exception:  # noqa: BLE001
        return False


def probe_engines() -> list[dict]:
    """Availability snapshot for every engine (local import probe + sandbox declaration)."""
    import shutil

    declared = _sandbox_declared_packages()
    out: list[dict] = []
    for key, meta in ENGINES.items():
        pkg = (meta.get("package") or "").lower()
        binary = meta.get("binary")
        local = _local_has_module(meta.get("module"))
        in_sandbox_decl = bool(pkg and pkg in declared)
        executable = bool(binary and shutil.which(binary)) if binary else None
        if meta.get("module") is None:
            available = True
            status = "external"
        elif local or executable:
            available = True
            status = "available"
        elif in_sandbox_decl:
            available = True
            status = "declared_in_sandbox"
        else:
            available = False
            status = "missing"
        out.append({
            "id": key,
            "label": meta["label"],
            "category": meta["category"],
            "description": meta["description"],
            "capabilities": list(meta.get("capabilities") or []),
            "package": meta.get("package"),
            "available": available,
            "available_local": bool(local or executable),
            "declared_in_sandbox": in_sandbox_decl,
            "status": status,
        })
    return out


# ---------------------------------------------------------------------------
# Playbooks / guidance
# ---------------------------------------------------------------------------
SIMULATION_PLAYBOOKS: dict[str, dict] = {
    "md_equilibration": {
        "title": "Molecular dynamics: preparation, equilibration and production",
        "engines": ["openmm", "mdanalysis", "parmed"],
        "summary": "Build a protonated, solvated, neutralised system; minimise; equilibrate NVT then NPT; run "
                   "production; assess convergence before drawing conclusions.",
        "steps": [
            "Fetch/choose an experimental or predicted structure and check missing loops, cofactors, metals, "
            "disulfides and pH-dependent protonation states (His, Cys, Asp/Glu, ligand).",
            "prepare_simulation: fix force field + water model compatibility, add hydrogens, choose box padding "
            ">= 1.0 nm and ionic strength ~0.15 M, set timestep 2 fs (4 fs with HBonds constraints), temperature 300 K.",
            "Energy minimise, then NVT equilibration (100-500 ps with restrained heavy atoms), then NPT "
            "equilibration (1-5 ns) until density/box volume stabilises.",
            "Production MD with a seeded integrator; save trajectory every 10-50 ps and log temperatures/pressures.",
            "Analyse RMSD/RMSF/Rg/contacts/H-bonds with analyse_trajectory; require at least 10-20 ns and a stable "
            "plateau tail before claiming equilibration; report convergence flags honestly.",
        ],
        "pitfalls": [
            "No hydrogens or wrong protonation states — prepare_simulation flags missing hydrogens.",
            "CHARMM36 with OPC/SPC/E water (use TIP3P) or AMBER force fields with incompatible water models.",
            "Timestep > 4 fs without constraints or > 10 fs (unit error / instability).",
            "Explicit solvent without a box, or nonbonded cutoff larger than half the box.",
            "Calling a 100 ps run converged or reporting one frame as a trajectory.",
        ],
        "outputs": ["manifest.json", "trajectory PDB/DCD", "metrics JSON", "RMSD/RMSF charts"],
    },
    "trajectory_analysis": {
        "title": "Trajectory analysis and convergence checks",
        "engines": ["mdanalysis", "openmm"],
        "summary": "Quantify structural drift, flexibility, contacts and hydrogen bonds; verify convergence.",
        "steps": [
            "Use analyse_trajectory on a multi-model PDB, XYZ or JSON frame file (workspace path or artifact).",
            "Report aligned RMSD plateau, per-residue RMSF, radius of gyration, persistent contacts/H-bonds and the "
            "number of frames; inspect warnings for too few frames or unconverged tails.",
            "For production-grade analyses use MDAnalysis in the sandbox; keep the deterministic Python metrics "
            "as an orthogonal sanity check.",
        ],
        "pitfalls": [
            "Comparing RMSD without superposition when rotational drift dominates.",
            "Claiming equilibrium from < 10 frames or a still-rising RMSD curve.",
            "Treating heavy-atom N/O proximity as exact hydrogen bonds when hydrogens are absent.",
        ],
        "outputs": ["metrics JSON", "RMSD chart", "trajectory artifact"],
    },
    "dft_xtb": {
        "title": "Quantum chemistry with xTB (GFN2/GFN1)",
        "engines": ["xtb"],
        "summary": "Semi-empirical geometry optimisation, frequencies and thermochemistry with xTB.",
        "steps": [
            "Provide a neutral or charged molecular structure (XYZ) with correct total charge and multiplicity.",
            "Start with GFN2-xTB optimisation (opt) and verify SCF convergence; check the gradient and imaginary "
            "frequencies for minima vs transition states.",
            "Use tight-binding results for relative trends, conformer ranking and pre-screening before DFT; do not "
            "present xTB energies as high-level DFT/CCSD(T) benchmarks.",
        ],
        "pitfalls": [
            "Wrong charge/multiplicity or missing implicit solvent (ALPB) for solution chemistry.",
            "Failed or unconverged SCF energy reported as final.",
            "Treating semi-empirical energies as chemical accuracy.",
        ],
        "outputs": ["optimised coordinates", "energy/frequency logs", "provenance manifest"],
    },
    "ase_materials": {
        "title": "Materials and periodic atomistic simulations with ASE",
        "engines": ["ase"],
        "summary": "Periodic cells, EMT/LJ/MLIP calculators, relaxations and thermal MD for materials.",
        "steps": [
            "Read or build a periodic structure (CIF/XYZ), set calculator and k-points/pbc consistently.",
            "Relax ions then cell; run MD at target temperature with a timestep appropriate for the lightest "
            "element (<= 1 fs when hydrogens move).",
            "Record energies, stress and trajectories; verify force convergence and conservation.",
        ],
        "pitfalls": ["Unconverged k-points/cutoff", "Inconsistent periodic boundary conditions", "Timestep too large"],
        "outputs": ["optimised structure", "energy trace", "trajectory"],
    },
    "binding_energy": {
        "title": "Binding free energy and docking provenance",
        "engines": ["docking", "openmm", "generic"],
        "summary": "Separate docking pose prediction from true binding free energy; use rigorous FEP/MM-GBSA "
                   "workflows with controls and uncertainty.",
        "steps": [
            "Calibrate docking by redocking the co-crystal ligand (positive control, RMSD <= 2 Å) and a decoy "
            "(negative control).",
            "Rank poses by consensus; treat docking scores as relative ranking proxies, not kcal/mol binding free "
            "energies.",
            "For free energies use alchemical FEP/TI or MM-GBSA with adequate sampling, reported uncertainty and "
            "matched positive/negative controls.",
        ],
        "pitfalls": [
            "Reporting a single docking score as an experimental affinity or exact ΔG.",
            "Ignoring protonation, water displacement, entropy and induced fit.",
            "No positive/negative controls or uncertainty estimates.",
        ],
        "outputs": ["docking poses with provenance", "scores table", "binding-energy report with uncertainty"],
    },
    "quantum_circuits": {
        "title": "Quantum circuits (Qiskit/Aer/IBM Quantum)",
        "engines": ["qiskit"],
        "summary": "Build OpenQASM/typed circuits, run on local Aer simulators or IBM hardware depending on the "
                   "user's execution mode and key state.",
        "steps": [
            "Check quantum_status for execution mode, credential source and key health (presence/source only; "
            "never request key material).",
            "Run small circuits with run_quantum_circuit; inspect counts, probabilities and shot noise.",
            "For hardware runs note queue wait may exceed the sync timeout; discuss backend selection and error "
            "mitigation (transpilation, shots) explicitly.",
        ],
        "pitfalls": [
            "Exponent-size statevector simulation (> ~20 qubits).",
            "Interpreting finite-shot histograms as exact amplitudes.",
            "Confusing simulator mode with real quantum hardware.",
        ],
        "outputs": ["counts/probabilities JSON", "histogram chart", "runtime metadata"],
    },
    "byom_simulations": {
        "title": "Bring-your-own-model (BYOM) and external simulation engines",
        "engines": ["generic", "docking"],
        "summary": "Run custom scripts, MLIPs or external engines through a typed manifest, sandbox execution and "
                   "provenance capture.",
        "steps": [
            "Prepare a reproducible workspace input and command/module; keep it deterministic and seed random "
            "number generators.",
            "Use prepare_simulation(engine='generic', command=...) -> run_simulation; outputs are captured and "
            "summarised as simulation/metrics artifacts.",
            "Declare software versions and input hashes in the manifest; BYOM models still require the standard "
            "epistemic caveats (computational prediction, not measurement).",
        ],
        "pitfalls": ["Network access is off by default in the sandbox", "Non-deterministic seeds", "Uncaptured outputs"],
        "outputs": ["manifest.json", "result.json", "metrics artifact"],
    },
}


def _engine_playbook(engine: str) -> str:
    mapping = {
        "openmm": "md_equilibration", "mdanalysis": "trajectory_analysis", "parmed": "md_equilibration",
        "ase": "ase_materials", "xtb": "dft_xtb", "qiskit": "quantum_circuits",
        "docking": "binding_energy", "generic": "byom_simulations",
    }
    return mapping.get(engine, "byom_simulations")


def _render_playbook(pid: str) -> str:
    pb = SIMULATION_PLAYBOOKS[pid]
    lines = [f"# Simulation Playbook: {pb['title']}", "", pb["summary"], "",
             f"**Engines:** {', '.join(pb['engines'])}", "", "## Workflow"]
    lines += [f"{i}. {step}" for i, step in enumerate(pb["steps"], 1)]
    lines += ["", "## Common Pitfalls"]
    lines += [f"- {p}" for p in pb["pitfalls"]]
    lines += ["", "## Provenance Outputs", "- " + "; ".join(pb["outputs"])]
    return "\n".join(lines)


def list_simulation_engines(ctx: ToolContext, args: dict) -> dict:
    engines = probe_engines()
    q = str(args.get("query") or "").strip().lower()
    if q:
        engines = [e for e in engines if q in f"{e['id']} {e['label']} {e['category']} {e['description']}".lower()]
    ready = [e["id"] for e in engines if e["available"]]
    return {
        "ok": True,
        "engines": engines,
        "count": len(engines),
        "ready": ready,
        "playbooks": [{"id": k, "title": v["title"], "engines": v["engines"]} for k, v in SIMULATION_PLAYBOOKS.items()],
        "summary": (f"{len(engines)} simulation engine(s); available/declared: {', '.join(ready) or 'none'}. "
                    "Call simulation_guide for a reproducible protocol."),
        "note": "Availability probes this server locally and checks deploy/sandbox/requirements.txt; sandbox "
                "packages become usable after the sandbox image is prepared/rebuilt.",
    }


def simulation_guide(ctx: ToolContext, args: dict) -> dict:
    engine = str(args.get("engine") or "").strip().lower()
    topic = str(args.get("topic") or args.get("id") or "").strip().lower()
    if topic:
        key = topic.replace("-", "_").replace(" ", "_")
        if key not in SIMULATION_PLAYBOOKS:
            close = [k for k in SIMULATION_PLAYBOOKS if key[:6] in k]
            if not close:
                raise ToolError(f"Unknown simulation guide topic '{topic}'. Available: {', '.join(SIMULATION_PLAYBOOKS)}.",
                                kind="invalid_args")
            key = close[0]
    elif engine:
        key = _engine_playbook(_normalize_engine(engine))
    else:
        return {
            "ok": True,
            "playbooks": [{"id": k, "title": v["title"], "summary": v["summary"], "engines": v["engines"]}
                          for k, v in SIMULATION_PLAYBOOKS.items()],
            "summary": f"{len(SIMULATION_PLAYBOOKS)} simulation playbooks; pass engine= or topic= for the full protocol.",
        }
    pb = SIMULATION_PLAYBOOKS[key]
    return {"ok": True, "id": key, "title": pb["title"], "guide": _render_playbook(key),
            "playbook": {**pb, "id": key}, "summary": f"Loaded simulation playbook '{pb['title']}'."}


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------
def _scope_key(ctx: ToolContext) -> str:
    scope = (ctx.extras or {}).get("scope")
    pid = getattr(scope, "project_id", None) if scope is not None else None
    if pid is not None:
        return f"project:{int(pid)}"
    return f"user:{int(ctx.user_id)}"


def _owner(ctx: ToolContext):
    return cowork_tools._owner(ctx)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dumps(value: Any) -> str:
    return json.dumps(jsonable(value), ensure_ascii=False, sort_keys=True)


def _sim_out(row: dict | None) -> dict | None:
    if not row:
        return None
    raw = {k: row.get(k) for k in ("id", "simulation_id", "batch_id", "chat_id", "user_id", "engine", "status",
                                   "title", "input_path", "work_dir", "params", "manifest", "validation",
                                   "command", "result", "metrics", "error", "artifacts", "started_at",
                                   "finished_at", "created_at", "updated_at")}
    for key in ("params", "manifest", "validation", "result", "metrics", "artifacts"):
        raw[key] = load_json(raw.get(key), {} if key != "artifacts" else []) if raw.get(key) is not None else (
            {} if key != "artifacts" else [])
        if raw[key] is None:
            raw[key] = {} if key != "artifacts" else []
    for key in ("started_at", "finished_at", "created_at", "updated_at"):
        if raw.get(key) is not None:
            raw[key] = str(raw[key])[:19]
    return raw


def _fetch_row(db, ctx: ToolContext, simulation_id: str) -> dict | None:
    ensure_schema(db)
    row = db.execute(
        "SELECT * FROM phonos_agent_simulations WHERE scope_key = %s AND simulation_id = %s",
        (_scope_key(ctx), str(simulation_id)),
    ).fetchone()
    return _sim_out(_as_dict(row))


def _as_dict(row) -> dict | None:
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    try:
        return dict(row)
    except Exception:  # noqa: BLE001
        try:
            return {k: row[k] for k in row.keys()}
        except Exception:  # noqa: BLE001
            return None


def _insert_sim(db, ctx: ToolContext, record: dict) -> dict:
    ensure_schema(db)
    keys = ("simulation_id", "batch_id", "chat_id", "scope_key", "user_id", "engine", "status", "title",
            "input_path", "work_dir", "params", "manifest", "validation", "command", "result", "metrics",
            "error", "artifacts", "started_at", "finished_at")
    values = []
    for key in keys:
        val = record.get(key)
        if key in ("params", "manifest", "validation", "result", "metrics", "artifacts"):
            val = _dumps(val if val is not None else ({} if key != "artifacts" else []))
        values.append(val)
    db.execute(
        f"INSERT INTO phonos_agent_simulations ({', '.join(keys)}) VALUES ({', '.join(['%s'] * len(keys))})",
        tuple(values),
    )
    db.commit()
    return _fetch_row(db, ctx, record["simulation_id"]) or {}


def _update_sim(db, ctx: ToolContext, simulation_id: str, **fields) -> dict:
    if not fields:
        return _fetch_row(db, ctx, simulation_id) or {}
    cols, vals = [], []
    for key, val in fields.items():
        cols.append(f"{key} = %s")
        vals.append(_dumps(val) if key in ("params", "manifest", "validation", "result", "metrics", "artifacts") else val)
    vals.extend([_scope_key(ctx), simulation_id])
    db.execute(
        f"UPDATE phonos_agent_simulations SET {', '.join(cols)}, updated_at = CURRENT_TIMESTAMP "
        "WHERE scope_key = %s AND simulation_id = %s",
        tuple(vals),
    )
    db.commit()
    return _fetch_row(db, ctx, simulation_id) or {}


# ---------------------------------------------------------------------------
# Deterministic validation
# ---------------------------------------------------------------------------
FORCEFIELDS = {
    "amber14-all.xml": "amber14", "amber14/protein.ff14sb.xml": "amber14", "amber14/protein.ff19sb.xml": "amber14",
    "amber14/tip3p.xml": "amber14", "amber14/tip3pfb.xml": "amber14", "amber14/opc.xml": "amber14",
    "amber14/spce.xml": "amber14", "amber14/gbneck2.xml": "amber14",
    "charmm36.xml": "charmm", "charmm36/charmm36.xml": "charmm", "charmm36/water.xml": "charmm",
    "oplsaa.xml": "opls", "gaff.xml": "gaff", "gaff2.xml": "gaff",
}
SOLVENTS = {
    "none": "none", "vacuum": "none", "implicit": "implicit", "gb": "implicit", "gbneck": "implicit",
    "gbneck2": "implicit", "tip3p": "tip3p", "tip3p.xml": "tip3p", "tip3pfb": "tip3p",
    "spce": "spce", "spce.xml": "spce", "opc": "opc", "opc.xml": "opc", "explicit": "explicit",
    "water": "explicit",
}


def _num(value, default=None, name: str = "parameter") -> float | None:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ToolError(f"{name} must be a number, not a boolean.", kind="invalid_args")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ToolError(f"{name} must be a number (got {value!r}).", kind="invalid_args") from exc
    if not math.isfinite(number):
        raise ToolError(f"{name} must be finite.", kind="invalid_args")
    return number


def _pdb_quality(text: str) -> tuple[dict, list[str]]:
    """Deterministic structure quality checks: hydrogens, altlocs, clashes, residues."""
    lines = text.splitlines()
    atoms: list[dict] = []
    models = 0
    residues: set[tuple] = set()
    waters = 0
    altlocs = set()
    has_h = False
    has_het = False
    for line in lines:
        if line.startswith("MODEL"):
            models += 1
        if not line.startswith(("ATOM", "HETATM")):
            continue
        try:
            name = line[12:16].strip()
            alt = line[16:17].strip()
            resname = line[17:20].strip()
            chain = line[21:22].strip() or "A"
            resseq = line[22:26].strip()
            x = float(line[30:38])
            y = float(line[38:46])
            z = float(line[46:54])
        except (ValueError, IndexError):
            continue
        element = (line[76:78].strip() or re.sub(r"[^A-Za-z]", "", name)[:1]).upper()
        is_h = element == "H" or (not element and name.startswith("H"))
        if line.startswith("HETATM"):
            has_het = True
        if resname in ("HOH", "WAT", "TIP3", "SOL"):
            waters += 1
        if alt:
            altlocs.add(alt)
        residues.add((chain, resseq, resname))
        if is_h:
            has_h = True
        else:
            atoms.append({"name": name, "resname": resname, "chain": chain, "resseq": resseq,
                          "xyz": (x, y, z), "is_h": is_h})
    warnings: list[str] = []
    if not residues:
        warnings.append("No ATOM/HETATM records parsed from the structure.")
    if residues and not has_h:
        warnings.append(
            "Structure has no hydrogens: add hydrogens and verify protonation states at target pH before MD "
            "(OpenMM Modeller.addHydrogens / reduce); missing hydrogens can leave unsatisfied valences."
        )
    if len(altlocs) > 1:
        warnings.append(f"Alternate locations detected ({', '.join(sorted(altlocs))}) — choose one conformer or "
                        "let the preparer pick the highest-occupancy altloc.")
    clashes = 0
    min_dist = None
    if atoms:
        sample = atoms[:900]
        for i in range(len(sample)):
            a = sample[i]
            for j in range(i + 1, len(sample)):
                b = sample[j]
                if a["chain"] == b["chain"] and abs(int(a["resseq"] or 0) - int(b["resseq"] or 0)) <= 1:
                    continue
                dx = a["xyz"][0] - b["xyz"][0]
                dy = a["xyz"][1] - b["xyz"][1]
                dz = a["xyz"][2] - b["xyz"][2]
                d2 = dx * dx + dy * dy + dz * dz
                if min_dist is None or d2 < min_dist:
                    min_dist = d2
                if d2 < 1.5 * 1.5:
                    clashes += 1
    if clashes:
        dist_txt = f" (min {math.sqrt(min_dist):.2f} Å)" if min_dist is not None else ""
        warnings.append(
            f"{clashes} steric clash(es) detected between non-adjacent heavy atoms closer than 1.5 Å{dist_txt}; "
            "relax/minimise the structure or fix duplicate/overlapping residues before dynamics."
        )
    if 0 < len(residues) < 20:
        warnings.append(f"Small structure ({len(residues)} residues): validate whether this is a peptide/fragment.")
    if len(residues) and not waters:
        warnings.append("No crystallographic/added water molecules in the input (solvation step will add them if "
                        "explicit solvent is selected).")
    info = {
        "residues": len(residues), "heavy_atoms": len(atoms), "hydrogens_present": has_h,
        "waters": waters, "models": max(1, models), "altlocs": sorted(altlocs), "clashes": clashes,
        "min_heavy_distance_a": round(math.sqrt(min_dist), 3) if min_dist is not None else None,
        "has_hetatm": has_het,
    }
    return info, warnings


def _validate_params(ctx: ToolContext, engine: str, raw: dict) -> tuple[dict, list[str], dict]:
    """Return ``(clean_params, warnings, structure_quality)`` or raise ToolError on invalid input."""
    params = dict(raw.get("params") or {}) if isinstance(raw.get("params"), dict) else {}
    for key, val in raw.items():
        if key not in ("params", "engine", "title", "structure_path", "input_path", "command", "batch_id"):
            if val is not None:
                params[key] = val
    warnings: list[str] = []
    quality: dict = {}
    clean: dict = {}

    input_path = str(raw.get("structure_path") or raw.get("input_path") or params.get("structure_path") or
                     params.get("input_path") or "").strip()
    if input_path:
        try:
            data, clean_path = workspace.read_bytes(_owner(ctx), input_path)
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Input structure '{input_path}' could not be read from the workspace: {exc}",
                            kind="invalid_args") from exc
        clean["input_path"] = clean_path
        sha = hashlib.sha256(data).hexdigest()
        clean["input_sha256"] = sha
        clean["input_bytes"] = len(data)
        text = data[:1_000_000].decode("utf-8", "replace")
        if clean_path.lower().endswith((".pdb", ".ent")):
            quality, pdb_warnings = _pdb_quality(text)
            warnings.extend(pdb_warnings)
        else:
            quality = {"format": os.path.splitext(clean_path)[1].lower().lstrip(".") or "unknown",
                       "bytes": len(data)}
            if len(data) < 20:
                warnings.append("Input structure file is suspiciously small (< 20 bytes).")

    if engine == "openmm":
        ff = str(params.get("forcefield") or params.get("force_field") or "amber14/protein.ff14SB.xml").strip()
        solvent_raw = str(params.get("solvent") or "tip3p").strip().lower()
        timestep = _num(params.get("timestep_fs", params.get("timestep")), 2.0, "timestep_fs")
        temperature = _num(params.get("temperature_k", params.get("temperature")), 300.0, "temperature_k")
        pressure = _num(params.get("pressure_atm"), 1.0, "pressure_atm")
        steps = _int(params.get("steps"), default=5000)
        if steps is None or steps < 1:
            raise ToolError("steps must be a positive integer (>= 1).", kind="invalid_args")
        if steps > 100_000_000:
            raise ToolError("steps is unreasonably large; split production runs into shorter chunks.",
                            kind="invalid_args")
        if timestep is None or timestep <= 0:
            raise ToolError("timestep_fs must be > 0 fs.", kind="invalid_args")
        if timestep > 10.0:
            raise ToolError(
                f"timestep_fs={timestep} is outside the stable range (<= 10 fs). Check units: timestep is in "
                "femtoseconds, not picoseconds; typical MD uses 2 fs (1-4 fs with constraints).",
                kind="invalid_args",
            )
        if timestep > 4.0:
            warnings.append(f"Timestep {timestep} fs is large for all-atom MD; use 2 fs or add HBonds constraints.")
        if temperature is None or not (0.0 < temperature <= 1000.0):
            raise ToolError(
                f"temperature_k={temperature} is invalid for MD (must be > 0 K and <= 1000 K; did you pass "
                "Celsius or a negative value?)", kind="invalid_args")
        if pressure < -100 or pressure > 1000:
            raise ToolError(
                f"pressure_atm={pressure} is outside the valid range for MD (check units: atmospheres, not Pa/bar "
                "mixed up).", kind="invalid_args")
        ff_lower = ff.lower()
        if ff_lower.endswith(".xml"):
            genre = "custom"
            for known, name in FORCEFIELDS.items():
                if ff_lower == known or ff_lower.endswith("/" + known.split("/")[-1]):
                    genre = name
                    break
        else:
            genre = FORCEFIELDS.get(ff_lower, "")
            if not genre:
                aliases = {"amber14": "amber14/protein.ff14SB.xml", "amber": "amber14/protein.ff14SB.xml",
                           "ff14sb": "amber14/protein.ff14SB.xml", "ff19sb": "amber14/protein.ff19SB.xml",
                           "charmm36": "charmm36.xml", "charmm36m": "charmm36.xml",
                           "opls": "oplsaa.xml", "oplsaa": "oplsaa.xml", "gaff": "gaff.xml",
                           "gaff2": "gaff2.xml"}
                if ff_lower in aliases:
                    ff = aliases[ff_lower]
                    genre = FORCEFIELDS[ff_lower]
                else:
                    raise ToolError(
                        f"Unknown force field '{ff}'. Use a standard OpenMM force-field XML/alias "
                        "(amber14/protein.ff14SB.xml, charmm36.xml, oplsaa.xml, gaff2.xml …).",
                        kind="invalid_args",
                    )
        if solvent_raw not in SOLVENTS:
            raise ToolError(
                f"Unknown solvent/water model '{solvent_raw}'. Use one of: none, implicit, gb, tip3p, spce, opc, "
                "explicit.", kind="invalid_args")
        solvent = SOLVENTS[solvent_raw]
        if genre == "charmm" and solvent in ("opc", "spce"):
            raise ToolError(
                "Force-field/solvent incompatibility: CHARMM36 requires TIP3P water, not OPC/SPC/E. Choose "
                "solvent='tip3p' or an AMBER14 force field.", kind="invalid_args")
        if genre == "amber14" and solvent == "spce":
            warnings.append("AMBER14 + SPC/E is non-standard; AMBER14 usually pairs with TIP3P, TIP3P-FB or OPC.")
        box_padding = _num(params.get("box_padding_nm"), None, "box_padding_nm")
        box_size = _num(params.get("box_size_nm"), None, "box_size_nm")
        cutoff = _num(params.get("cutoff_nm"), 1.0, "cutoff_nm")
        if cutoff is not None and cutoff <= 0:
            raise ToolError("cutoff_nm must be > 0 nm.", kind="invalid_args")
        explicit = solvent in ("tip3p", "spce", "opc", "explicit")
        if explicit:
            if box_padding is None and box_size is None:
                box_padding = 1.0
                warnings.append("Explicit solvent selected without box_padding_nm/box_size_nm; defaulted to a "
                                "1.0 nm padding box.")
            if box_padding is not None and box_padding <= 0:
                raise ToolError("Explicit solvent requires a positive box_padding_nm (> 0 nm).", kind="invalid_args")
            if box_padding is not None and 0 < box_padding < 0.5:
                warnings.append("box_padding_nm < 0.5 nm risks periodic self-interaction of periodic images; "
                                "use >= 1.0 nm for production.")
            if box_size is not None and box_size <= 1.0:
                raise ToolError("box_size_nm must be > 1.0 nm for an explicit-solvent simulation box.",
                                kind="invalid_args")
            est_box = box_size if box_size is not None else (2.0 * (box_padding or 1.0) + 4.0)
            if cutoff is not None and cutoff >= est_box / 2.0:
                raise ToolError(
                    f"Nonbonded cutoff {cutoff} nm must be smaller than half the box length (~{est_box / 2:.2f} nm); "
                    "increase box_padding_nm/box_size_nm or lower cutoff_nm.", kind="invalid_args")
        else:
            if box_size is not None and box_size <= 0:
                raise ToolError("box_size_nm must be positive.", kind="invalid_args")
        ionic = _num(params.get("ionic_strength_m"), 0.15, "ionic_strength_m")
        if ionic is not None and (ionic < 0 or ionic > 5):
            raise ToolError("ionic_strength_m must be between 0 and 5 M (check units: molar, not mM).",
                            kind="invalid_args")
        clean.update({
            "forcefield": ff, "forcefield_family": genre, "solvent": solvent,
            "timestep_fs": timestep, "temperature_k": temperature, "pressure_atm": pressure, "steps": steps,
            "box_padding_nm": box_padding, "box_size_nm": box_size, "cutoff_nm": cutoff,
            "ionic_strength_m": ionic,
            "friction_ps": _num(params.get("friction_ps"), 1.0, "friction_ps"),
            "minimize": bool(params.get("minimize", True)), "seed": _int(params.get("seed"), default=42),
            "report_interval": max(1, _int(params.get("report_interval"), default=max(1, min(100, steps or 1))) or 1),
            "constraints": str(params.get("constraints") or "HBonds"),
        })
        if temperature < 1.0:
            warnings.append("temperature_k < 1 K is essentially frozen; verify this is intended.")
        if explicit and solvent not in ("tip3p", "explicit") and genre == "amber14":
            warnings.append(f"AMBER14 with {solvent.upper()} water: confirm the chosen water model file matches.")
    elif engine == "mdanalysis":
        traj_path = str(params.get("trajectory_path") or params.get("path") or "").strip()
        if traj_path:
            clean["trajectory_path"] = traj_path
        clean["select"] = str(params.get("select") or "protein and name CA")
        clean["rmsd_cutoff_a"] = _num(params.get("rmsd_cutoff_a"), 2.0, "rmsd_cutoff_a")
    elif engine == "ase":
        steps = _int(params.get("steps"), default=1000)
        if steps is None or steps < 1:
            raise ToolError("steps must be >= 1.", kind="invalid_args")
        timestep = _num(params.get("timestep_fs"), 1.0, "timestep_fs")
        if timestep is None or timestep <= 0 or timestep > 10:
            raise ToolError("timestep_fs must be in (0, 10] fs for ASE (<= 1 fs for hydrogen-containing systems).",
                            kind="invalid_args")
        temp = _num(params.get("temperature_k"), 300.0, "temperature_k")
        if temp is None or temp < 0 or temp > 5000:
            raise ToolError("temperature_k must be between 0 and 5000 K.", kind="invalid_args")
        calc = str(params.get("calculator") or "emt").lower()
        if calc not in ("emt", "lj", "zero", "mace", "chgnet", "nequip", "custom"):
            raise ToolError(f"Unknown ASE calculator '{calc}'.", kind="invalid_args")
        clean.update({"calculator": calc, "steps": steps, "timestep_fs": timestep, "temperature_k": temp,
                      "optimize": bool(params.get("optimize", False)), "fmax": _num(params.get("fmax"), 0.05, "fmax"),
                      "seed": _int(params.get("seed"), default=42)})
        if calc == "emt" and quality.get("format") not in ("xyz", "cif", "pdb", None):
            warnings.append("EMT calculator supports limited elements (metals); verify the structure elements.")
    elif engine == "xtb":
        charge = _int(params.get("charge"), default=0)
        mult = _int(params.get("multiplicity"), default=1)
        if mult is None or mult < 1:
            raise ToolError("multiplicity must be >= 1.", kind="invalid_args")
        method = str(params.get("method") or "gfn2").lower()
        if method not in ("gfn2", "gfn1", "gfn0", "ff"):
            raise ToolError("xtb method must be one of gfn2, gfn1, gfn0, ff.", kind="invalid_args")
        opt = bool(params.get("optimize", params.get("opt", True)))
        cycles = _int(params.get("cycles"), default=100)
        if cycles is None or cycles < 1:
            raise ToolError("cycles must be >= 1.", kind="invalid_args")
        clean.update({"charge": charge or 0, "multiplicity": mult, "method": method, "optimize": opt,
                      "cycles": cycles, "solvent": str(params.get("solvent") or ""),
                      "temperature_k": _num(params.get("temperature_k"), None, "temperature_k")})
        if not clean.get("input_path"):
            warnings.append("xTB preparation usually needs an XYZ structure (pass structure_path).")
    elif engine == "parmed":
        fmt = str(params.get("output_format") or "pdb").lower()
        if fmt not in ("pdb", "prmtop", "inpcrd", "mol2", "cif", "rst7"):
            raise ToolError("output_format must be one of pdb, prmtop, inpcrd, mol2, cif, rst7.", kind="invalid_args")
        clean.update({"output_format": fmt, "solvate": bool(params.get("solvate", False)),
                      "box_padding_nm": _num(params.get("box_padding_nm"), 1.0, "box_padding_nm")})
    elif engine == "qiskit":
        n = _int(params.get("num_qubits"), default=2)
        shots = _int(params.get("shots"), default=1024)
        if n is None or not 1 <= n <= 24:
            raise ToolError("num_qubits must be between 1 and 24.", kind="invalid_args")
        if shots is None or not 1 <= shots <= 1_000_000:
            raise ToolError("shots must be between 1 and 1,000,000.", kind="invalid_args")
        clean.update({"num_qubits": n, "shots": shots,
                      "qasm": str(params.get("qasm") or "").strip()})
        if n > 16:
            warnings.append("Statevector simulation above ~16-20 qubits becomes memory/time expensive.")
    elif engine == "docking":
        box = params.get("box")
        if box is not None and isinstance(box, list) and len(box) != 6:
            raise ToolError("Docking box must be 6 numbers [min_x,min_y,min_z,max_x,max_y,max_z] in Å.",
                            kind="invalid_args")
        clean.update({"docking_engine": str(params.get("docking_engine") or "external"),
                      "ligand_path": str(params.get("ligand_path") or params.get("ligand") or ""),
                      "box": box, "exhaustiveness": _int(params.get("exhaustiveness"), default=8),
                      "seed": _int(params.get("seed"), default=42)})
        if not clean["ligand_path"]:
            warnings.append("No ligand_path provided; docking input preparation needs a ligand structure/SMILES file.")
    elif engine == "generic":
        command = str(params.get("command") or raw.get("command") or "").strip()
        if not command:
            raise ToolError("Generic/BYOM engine requires a sandbox command (e.g. 'python3 script.py') or module.",
                            kind="invalid_args")
        if re.search(r"\brm\s+-rf\s+/|\bmkfs\b|\bdd\s+if=|\bshutdown\b|\breboot\b", command):
            raise ToolError("Refused unsafe command for generic simulation.", kind="permission")
        clean.update({"command": command, "timeout_s": _int(params.get("timeout_s"), default=300),
                      "module": str(params.get("module") or "")})
    else:  # pragma: no cover - normalized engine should be in catalog
        raise ToolError(f"Unsupported engine '{engine}'.", kind="invalid_args")

    for key, val in params.items():
        if key not in clean and key not in ("raw", "metadata") and isinstance(val, (str, int, float, bool, list, dict)):
            clean.setdefault(key, val)
    if params.get("units") and str(params.get("units")).lower() not in ("fs", "k", "nm", "standard", "si"):
        warnings.append(f"Unrecognised units declaration '{params.get('units')}'; parameters are interpreted as "
                        "fs, K, nm and atm.")
    return clean, warnings, quality


# ---------------------------------------------------------------------------
# Runnable script generation
# ---------------------------------------------------------------------------
def _script_for(engine: str, sim_id: str, work_dir: str, manifest: dict, params: dict) -> str:
    results_line = "print('PHONOS_RESULT_JSON: ' + json.dumps(RESULT, ensure_ascii=False))"
    input_path = params.get("input_path") or ""
    common_head = (
        "#!/usr/bin/env python3\n"
        f"# Phonos Pandora simulation {sim_id} (engine: {engine})\n"
        "import importlib.util, json, os, sys, time, hashlib\n"
        f"MANIFEST = {manifest!r}\n"
        f"PARAMS = {params!r}\n"
        "RESULT = {'simulation_id': %r, 'engine': %r, 'metrics': {}, 'outputs': [], 'warnings': []}\n"
        "def need(mod, pkg=None):\n"
        "    if importlib.util.find_spec(mod) is None:\n"
        "        print('MISSING_DEPENDENCY: ' + (pkg or mod) + ' is not installed in this sandbox image; "
        "rebuild/prepare the sandbox or install the package.', file=sys.stderr)\n"
        "        sys.exit(3)\n"
        % (sim_id, engine)
    )
    if engine == "openmm":
        body = (
            "need('openmm'); need('openmm.app')\n"
            "import openmm as mm\n"
            "from openmm import app, unit\n"
            "p = PARAMS\n"
            "src = p.get('input_path')\n"
            "if not src:\n"
            "    print('No input structure: pass structure_path to run MD.', file=sys.stderr); sys.exit(2)\n"
            "ff = app.ForceField(p['forcefield'])\n"
            "solv = p.get('solvent', 'tip3p')\n"
            "if solv == 'implicit':\n"
            "    ff = app.ForceField(p['forcefield'], 'amber14/GBn2.xml')\n"
            "pdb = app.PDBFile(src)\n"
            "modeller = app.Modeller(pdb.topology, pdb.positions)\n"
            "modeller.addHydrogens(ff)\n"
            "explicit = solv in ('tip3p', 'explicit', 'opc', 'spce')\n"
            "if explicit:\n"
            "    water = {'tip3p': 'tip3p.xml', 'opc': 'opc.xml', 'spce': 'spce.xml'}.get(solv, 'tip3p.xml')\n"
            "    modeller.addSolvent(ff, model=solv if solv in ('tip3p', 'opc', 'spce') else 'tip3p', "
            "padding=p.get('box_padding_nm', 1.0)*unit.nanometer, ionicStrength=p.get('ionic_strength_m', 0.15)*unit.molar)\n"
            "    system = ff.createSystem(modeller.topology, nonbondedMethod=app.PME, nonbondedCutoff=p.get('cutoff_nm', 1.0)*unit.nanometer, "
            "constraints=app.HBonds)\n"
            "    barostat = True\n"
            "else:\n"
            "    method = app.GBn2 if solv == 'implicit' else app.NoCutoff\n"
            "    system = ff.createSystem(modeller.topology, nonbondedMethod=method, constraints=None)\n"
            "    barostat = False\n"
            "temperature = p.get('temperature_k', 300.0)*unit.kelvin\n"
            "friction = p.get('friction_ps', 1.0)/unit.picosecond\n"
            "timestep = p.get('timestep_fs', 2.0)*unit.femtoseconds\n"
            "system.addForce(mm.MonteCarloBarostat(p.get('pressure_atm', 1.0)*unit.atmosphere, temperature, 25)) if barostat else None\n"
            "integrator = mm.LangevinMiddleIntegrator(temperature, friction, timestep)\n"
            "integrator.setRandomNumberSeed(int(p.get('seed') or 42))\n"
            "sim = app.Simulation(modeller.topology, system, integrator)\n"
            "sim.context.setPositions(modeller.positions)\n"
            "if p.get('minimize', True):\n"
            "    e0 = sim.context.getState(getEnergy=True).getPotentialEnergy().value_in_unit(unit.kilojoules_per_mole)\n"
            "    sim.minimizeEnergy()\n"
            "    e1 = sim.context.getState(getEnergy=True).getPotentialEnergy().value_in_unit(unit.kilojoules_per_mole)\n"
            "    RESULT['metrics']['potential_energy_before_kj_mol'] = e0\n"
            "    RESULT['metrics']['potential_energy_after_kj_mol'] = e1\n"
            "steps = int(p.get('steps', 5000))\n"
            "report = max(1, int(p.get('report_interval', 100)))\n"
            "sim.reporters.append(app.StateDataReporter(os.path.join(os.path.dirname(__file__) or '.', 'state.csv'), report, "
            "step=True, potentialEnergy=True, kineticEnergy=True, temperature=True, volume=True, speed=True))\n"
            "t0 = time.time()\n"
            "sim.step(steps)\n"
            "RESULT['metrics']['steps'] = steps\n"
            "RESULT['metrics']['production_seconds'] = round(time.time()-t0, 3)\n"
            "RESULT['metrics']['temperature_k'] = p.get('temperature_k', 300.0)\n"
            "RESULT['metrics']['timestep_fs'] = p.get('timestep_fs', 2.0)\n"
            "out_pdb = os.path.join(os.path.dirname(__file__) or '.', 'final.pdb')\n"
            "out_state = sim.context.getState(getPositions=True, getEnergy=True, enforcePeriodicBox=True)\n"
            "with open(out_pdb, 'w') as fh:\n"
            "    app.PDBFile.writeFile(sim.topology, out_state.getPositions(), fh, keepIds=True)\n"
            "RESULT['outputs'].append(out_pdb)\n"
            "RESULT['metrics']['final_potential_energy_kj_mol'] = out_state.getPotentialEnergy().value_in_unit(unit.kilojoules_per_mole)\n"
            "RESULT['metrics']['atoms'] = modeller.topology.getNumAtoms()\n"
        )
    elif engine == "ase":
        body = (
            "need('ase'); need('ase.io')\n"
            "from ase.io import read, write\n"
            "from ase import units\n"
            "from ase.md.velocitydistribution import MaxwellBoltzmannDistribution, Stationary\n"
            "from ase.md.verlet import VelocityVerlet\n"
            "from ase.optimize import BFGS\n"
            "p = PARAMS\n"
            "src = p.get('input_path')\n"
            "if not src:\n"
            "    print('ASE requires structure_path (CIF/XYZ/POSCAR).', file=sys.stderr); sys.exit(2)\n"
            "atoms = read(src)\n"
            "calc = p.get('calculator', 'emt')\n"
            "if calc == 'lj':\n"
            "    from ase.calculators.lj import LennardJones as Calc\n"
            "elif calc == 'zero':\n"
            "    from ase.calculators.emt import EMT as Calc\n"
            "else:\n"
            "    from ase.calculators.emt import EMT as Calc\n"
            "atoms.calc = Calc()\n"
            "if p.get('optimize'):\n"
            "    opt = BFGS(atoms, logfile=None)\n"
            "    opt.run(fmax=float(p.get('fmax', 0.05)), steps=min(500, int(p.get('steps', 1000))))\n"
            "RESULT['metrics']['energy_ev'] = float(atoms.get_potential_energy())\n"
            "steps = int(p.get('steps', 1000))\n"
            "MaxwellBoltzmannDistribution(atoms, temperature_K=float(p.get('temperature_k', 300.0)))\n"
            "Stationary(atoms)\n"
            "dyn = VelocityVerlet(atoms, timestep=float(p.get('timestep_fs', 1.0))*units.fs)\n"
            "out_xyz = os.path.join(os.path.dirname(__file__) or '.', 'trajectory.xyz')\n"
            "frames = [atoms.copy()]\n"
            "for _ in range(max(1, min(steps, 2000))):\n"
            "    dyn.run(1); frames.append(atoms.copy())\n"
            "write(out_xyz, frames)\n"
            "RESULT['outputs'].append(out_xyz)\n"
            "RESULT['metrics']['frames'] = len(frames)\n"
            "RESULT['metrics']['steps'] = steps\n"
        )
    elif engine == "xtb":
        body = (
            "import shutil, subprocess\n"
            "src = PARAMS.get('input_path')\n"
            "if not src:\n"
            "    print('xTB requires structure_path (XYZ).', file=sys.stderr); sys.exit(2)\n"
            "exe = shutil.which('xtb') or shutil.which('xtb.exe')\n"
            "if not exe:\n"
            "    print('MISSING_DEPENDENCY: xtb binary not installed in sandbox image.', file=sys.stderr); sys.exit(3)\n"
            "args = [exe, os.path.basename(src), '--chrg', str(PARAMS.get('charge', 0)), '--uhf', str(int(PARAMS.get('multiplicity', 1))-1)]\n"
            "if PARAMS.get('optimize', True): args += ['--opt', 'normal']\n"
            "args += ['--gfn', '2' if PARAMS.get('method', 'gfn2') == 'gfn2' else '1']\n"
            "if PARAMS.get('solvent'): args += ['--alpb', str(PARAMS['solvent'])]\n"
            "proc = subprocess.run(args, cwd=os.path.dirname(__file__) or '.', capture_output=True, text=True)\n"
            "print(proc.stdout[-4000:]); print(proc.stderr[-2000:], file=sys.stderr)\n"
            "log = proc.stdout + '\\n' + proc.stderr\n"
            "if proc.returncode != 0 or 'SCF not converged' in log or 'failed' in log.lower():\n"
            "    RESULT['warnings'].append('xTB run failed or SCF did not converge')\n"
            "    RESULT['metrics']['scf_converged'] = False\n"
            "    print('PHONOS_RESULT_JSON: ' + json.dumps(RESULT)); sys.exit(1)\n"
            "m = None\n"
            "import re\n"
            "mt = re.search(r'TOTAL ENERGY\\s+([-0-9.]+)', log)\n"
            "if mt: m = float(mt.group(1)); RESULT['metrics']['total_energy_eh'] = m\n"
            "RESULT['metrics']['scf_converged'] = True\n"
            "RESULT['metrics']['exit_code'] = proc.returncode\n"
        )
    elif engine == "mdanalysis":
        body = (
            "need('MDAnalysis'); import MDAnalysis as mda\n"
            "p = PARAMS\n"
            "src = p.get('input_path') or p.get('trajectory_path')\n"
            "if not src:\n"
            "    print('MDAnalysis requires a trajectory/topology path.', file=sys.stderr); sys.exit(2)\n"
            "u = mda.Universe(src)\n"
            "RESULT['metrics']['atoms'] = len(u.atoms); RESULT['metrics']['frames'] = len(u.trajectory)\n"
        )
    elif engine == "parmed":
        body = (
            "need('parmed'); import parmed as pmd\n"
            "src = PARAMS.get('input_path')\n"
            "if not src:\n"
            "    print('ParmEd requires structure_path.', file=sys.stderr); sys.exit(2)\n"
            "s = pmd.load_file(src)\n"
            "RESULT['metrics']['atoms'] = len(s.atoms)\n"
        )
    elif engine == "docking":
        body = (
            "print('Docking is orchestrated through external engine inputs; manifest prepared for BYOM.')\n"
            "RESULT['metrics']['prepared_only'] = True\n"
        )
    elif engine == "qiskit":
        body = (
            "need('qiskit')\n"
            "print('Use run_quantum_circuit for quantum execution; qiskit engine preparation is a manifest only.')\n"
            "RESULT['metrics']['prepared_only'] = True\n"
        )
    else:  # generic / BYOM
        body = (
            "import subprocess\n"
            "cmd = PARAMS.get('command')\n"
            "if not cmd:\n"
            "    print('No command specified.', file=sys.stderr); sys.exit(2)\n"
            # Stream through the bounded sandbox capture, including the child's metrics.
            "proc = subprocess.run(cmd, shell=True, cwd=os.getcwd())\n"
            "print()  # keep the wrapper result on its own line\n"
            "RESULT['metrics']['exit_code'] = proc.returncode\n"
            "if proc.returncode != 0:\n"
            "    RESULT['warnings'].append('Command exited with code %s' % proc.returncode)\n"
            "    print('PHONOS_RESULT_JSON: ' + json.dumps(RESULT)); sys.exit(proc.returncode)\n"
        )
    tail = (
        "\nRESULT.setdefault('finished_at', time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))\n"
        + results_line + "\n"
    )
    return common_head + body + tail


SENSITIVE_RE = re.compile(r"(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+", re.I)


def _scrub(text: str) -> str:
    return SENSITIVE_RE.sub(lambda m: m.group(0).split(":")[0].split("=")[0] + "=***", str(text or ""))


# ---------------------------------------------------------------------------
# prepare / run / batch / check / cancel
# ---------------------------------------------------------------------------
def _artifact_try(ctx: ToolContext, *, kind: str, title: str, content: str, note: str = "") -> tuple[dict | None, dict | None]:
    try:
        item, event = new_artifact(ctx, kind=kind, title=title, content=content, note=note[:300])
        return item, event
    except Exception:  # noqa: BLE001 - artifacts are best effort (subagents, huge content)
        return None, None


def prepare_simulation(ctx: ToolContext, args: dict) -> dict:
    engine = _normalize_engine(args.get("engine"))
    title = _text(args.get("title") or f"{ENGINES[engine]['label']} simulation", 160)
    params, warnings, quality = _validate_params(ctx, engine, args)
    errors: list[str] = []
    sim_id = "sim_" + secrets.token_hex(5)
    work_dir = f".copilot/simulations/{sim_id}"
    manifest = {
        "schema": "phonos.simulation.manifest/1",
        "simulation_id": sim_id,
        "created_at": _now(),
        "engine": engine,
        "engine_label": ENGINES[engine]["label"],
        "title": title,
        "params": params,
        "validation": {"ok": not errors, "errors": errors, "warnings": warnings, "structure_quality": quality},
        "environment": {
            "python": "3.12 (sandbox)",
            "engine_available_local": any(e["id"] == engine and e["available_local"] for e in probe_engines()),
            "sandbox_declared": any(e["id"] == engine and e["declared_in_sandbox"] for e in probe_engines()),
            "sandbox_requirements": "deploy/sandbox/requirements.txt",
        },
        "provenance": {
            "tool": "prepare_simulation",
            "scope": _scope_key(ctx),
            "input_path": params.get("input_path") or "",
            "input_sha256": params.get("input_sha256") or "",
            "input_bytes": params.get("input_bytes") or 0,
            "random_seed": params.get("seed"),
        },
    }
    script = _script_for(engine, sim_id, work_dir, manifest, params)
    command = "python3 " + work_dir + "/run.py"
    manifest["command"] = command
    try:
        cowork_tools._ws(workspace.write_text, ctx.db, _owner(ctx), f"{work_dir}/manifest.json",
                         json.dumps(manifest, indent=2, ensure_ascii=False),
                         chat_id=ctx.chat_id, tool="prepare_simulation")
        cowork_tools._ws(workspace.write_text, ctx.db, _owner(ctx), f"{work_dir}/params.json",
                         json.dumps(params, indent=2, ensure_ascii=False),
                         chat_id=ctx.chat_id, tool="prepare_simulation")
        cowork_tools._ws(workspace.write_text, ctx.db, _owner(ctx), f"{work_dir}/run.py", script,
                         chat_id=ctx.chat_id, tool="prepare_simulation")
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Could not write simulation inputs to the workspace: {exc}") from exc
    record = {
        "simulation_id": sim_id, "batch_id": args.get("batch_id") or None, "chat_id": ctx.chat_id,
        "scope_key": _scope_key(ctx), "user_id": int(ctx.user_id), "engine": engine, "status": "prepared",
        "title": title, "input_path": params.get("input_path") or "", "work_dir": work_dir,
        "params": params, "manifest": manifest, "validation": manifest["validation"],
        "command": command, "result": {}, "metrics": {}, "error": "", "artifacts": [],
    }
    stored = _insert_sim(ctx.db, ctx, record) if ctx.db is not None else record
    guide = _render_playbook(_engine_playbook(engine))
    return {
        "ok": True,
        "simulation_id": sim_id,
        "engine": engine,
        "status": "prepared",
        "title": title,
        "work_dir": work_dir,
        "manifest_path": f"{work_dir}/manifest.json",
        "script_path": f"{work_dir}/run.py",
        "command": command,
        "params": params,
        "warnings": warnings,
        "structure_quality": quality,
        "playbook": guide,
        "simulation": stored,
        "summary": (f"Prepared {ENGINES[engine]['label']} simulation {sim_id} in {work_dir}"
                    + (f" with {len(warnings)} warning(s)" if warnings else "")
                    + ". Review warnings, then call run_simulation."),
        "next_step": "run_simulation(simulation_id=...)",
    }


def _parse_result_json(output: str) -> dict:
    found: dict = {}
    for line in str(output or "").splitlines():
        if line.startswith("PHONOS_RESULT_JSON:"):
            try:
                data = json.loads(line.split(":", 1)[1].strip())
                if isinstance(data, dict):
                    # The generic wrapper emits its exit code after the child's result.
                    # Merge both records, with later values winning for duplicate metrics.
                    for key, value in data.items():
                        if key == "metrics" and isinstance(value, dict):
                            found.setdefault(key, {}).update(value)
                        elif key in ("outputs", "warnings") and isinstance(value, list):
                            found.setdefault(key, []).extend(value)
                        elif key not in ("metrics", "outputs", "warnings"):
                            found[key] = value
            except (ValueError, RecursionError):
                continue
    return found


def _run_record(ctx: ToolContext, record: dict, *, timeout_s: int | None = None) -> tuple[dict, list[dict]]:
    """Execute one stored simulation synchronously; returns ``(updated_record, artifact_events)``."""
    sim_id = record["simulation_id"]
    if record.get("status") in ("running",):
        raise ToolError(f"Simulation {sim_id} is already running.")
    if record.get("status") in ("completed", "cancelled", "failed") and not record.get("_allow_rerun"):
        if record.get("status") == "cancelled":
            raise ToolError(f"Simulation {sim_id} was cancelled; prepare a new simulation.")
    ensure_schema(ctx.db)
    started = _now()
    record = _update_sim(ctx.db, ctx, sim_id, status="running", started_at=started, error="")
    command = record.get("command") or f"python3 {record.get('work_dir')}/run.py"
    max_timeout = 900
    params = record.get("params") or {}
    timeout = int(timeout_s or params.get("timeout_s") or 600)
    timeout = max(5, min(timeout, max_timeout))
    events: list[dict] = []
    try:
        result = cowork_tools._run(ctx, command, timeout, backend="sandbox")
    except ToolError as exc:
        failed = _update_sim(ctx.db, ctx, sim_id, status="failed", finished_at=_now(),
                             error=_scrub(str(exc))[:2000])
        raise ToolError(f"Simulation {sim_id} could not start: {exc}") from exc
    output = _scrub(str(result.get("output") or ""))
    parsed = _parse_result_json(output)
    ok = bool(result.get("ok")) and not (result.get("timed_out") or result.get("stopped"))
    status = "completed" if ok else ("timed_out" if result.get("timed_out") else "failed")
    if result.get("stopped"):
        status = "cancelled"
    metrics = parsed.get("metrics") if isinstance(parsed.get("metrics"), dict) else {}
    error = "" if ok else (output[-1200:] or str(result.get("summary") or "simulation failed"))
    result_payload = {
        "ok": ok, "status": status, "exit_code": result.get("exit_code"),
        "timed_out": bool(result.get("timed_out")), "duration_s": result.get("duration_s"),
        "stdout_tail": output[-6000:], "outputs": parsed.get("outputs") or [],
        "warnings": parsed.get("warnings") or [], "summary": result.get("summary") or "",
    }
    record_artifacts: list[dict] = list(result.get("artifacts") or [])
    for ev in result.get("_artifact_events") or ():
        events.append(ev)
    work_dir = record.get("work_dir") or f".copilot/simulations/{sim_id}"
    try:
        cowork_tools._ws(workspace.write_text, ctx.db, _owner(ctx), f"{work_dir}/result.json",
                         json.dumps({"result": result_payload, "metrics": metrics,
                                     "manifest": record.get("manifest") or {}}, indent=2, ensure_ascii=False),
                         chat_id=ctx.chat_id, tool="run_simulation")
    except Exception:  # noqa: BLE001
        pass
    if ctx.chat_id:
        sim_doc = {
            "simulation_id": sim_id, "batch_id": record.get("batch_id"), "engine": record.get("engine"),
            "title": record.get("title"), "status": status, "started_at": started,
            "finished_at": _now(), "params": params, "metrics": metrics,
            "warnings": list((record.get("validation") or {}).get("warnings") or []) + list(result_payload["warnings"]),
            "results": result_payload, "manifest_path": f"{work_dir}/manifest.json",
            "result_path": f"{work_dir}/result.json",
        }
        item, ev = _artifact_try(ctx, kind="simulation",
                                 title=f"Simulation · {record.get('title') or sim_id}",
                                 content=json.dumps(jsonable(sim_doc), indent=2, ensure_ascii=False),
                                 note=f"run_simulation {sim_id} ({status}); engine={record.get('engine')}")
        if item and ev:
            record_artifacts.append({"uid": item["uid"], "kind": "simulation", "title": item["title"]})
            events.append(ev)
        if metrics:
            m_item, m_ev = _artifact_try(ctx, kind="metrics",
                                         title=f"Simulation metrics · {record.get('title') or sim_id}",
                                         content=json.dumps(jsonable(metrics), indent=2, ensure_ascii=False),
                                         note=f"Metrics from {sim_id}")
            if m_item and m_ev:
                record_artifacts.append({"uid": m_item["uid"], "kind": "metrics", "title": m_item["title"]})
                events.append(m_ev)
    updated = _update_sim(ctx.db, ctx, sim_id, status=status, finished_at=_now(), result=result_payload,
                          metrics=metrics, error=error[:2000], artifacts=record_artifacts)
    return updated, events


def run_simulation(ctx: ToolContext, args: dict) -> dict:
    sim_id = _text(args.get("simulation_id") or args.get("id"), 60)
    if not sim_id:
        raise ToolError('Parameter "simulation_id" is required (from prepare_simulation).')
    record = _fetch_row(ctx.db, ctx, sim_id)
    if not record:
        raise ToolError(f"Simulation {sim_id} not found. Run prepare_simulation first.")
    updated, events = _run_record(ctx, record, timeout_s=_int(args.get("timeout_s"), default=None))
    status = updated.get("status")
    out = {
        "ok": status == "completed",
        "simulation_id": sim_id,
        "status": status,
        "engine": updated.get("engine"),
        "metrics": updated.get("metrics") or {},
        "result": updated.get("result") or {},
        "artifacts": updated.get("artifacts") or [],
        "error": updated.get("error") or "",
        "summary": f"Simulation {sim_id} {status}."
                   + (f" Metrics: {', '.join(f'{k}={v}' for k, v in list((updated.get('metrics') or {}).items())[:6])}."
                      if updated.get("metrics") else "")
                   + (f" Error: {str(updated.get('error'))[:300]}" if status != "completed" else ""),
    }
    if len(events) == 1:
        out["_artifact_event"] = events[0]
    elif events:
        out["_artifact_events"] = events
    return out


def submit_simulation_batch(ctx: ToolContext, args: dict) -> dict:
    items = args.get("simulations") or args.get("tasks")
    if not isinstance(items, list) or not items:
        raise ToolError("submit_simulation_batch needs a non-empty 'simulations' list of simulation specs.",
                        kind="invalid_args")
    items = items[:12]
    execute = args.get("run", True) is not False
    batch_id = "batch_" + secrets.token_hex(4)
    prepared: list[dict] = []
    for idx, spec in enumerate(items, 1):
        if not isinstance(spec, dict):
            raise ToolError(f"simulations[{idx - 1}] must be an object.", kind="invalid_args")
        spec = dict(spec)
        spec.setdefault("title", f"Batch {batch_id} run {idx}")
        spec["batch_id"] = batch_id
        prep = prepare_simulation(ctx, spec)
        prepared.append(prep)
    results: list[dict] = []
    events: list[dict] = []
    for prep in prepared:
        record = _fetch_row(ctx.db, ctx, prep["simulation_id"])
        if not execute:
            results.append({"simulation_id": prep["simulation_id"], "status": "prepared",
                            "engine": prep["engine"], "warnings": prep.get("warnings") or []})
            continue
        try:
            updated, run_events = _run_record(ctx, record)
            results.append({
                "simulation_id": updated["simulation_id"], "status": updated["status"],
                "engine": updated["engine"], "metrics": updated.get("metrics") or {},
                "error": updated.get("error") or "",
                "artifacts": updated.get("artifacts") or [],
            })
            events.extend(run_events)
        except ToolError as exc:
            results.append({"simulation_id": prep["simulation_id"], "status": "failed", "error": str(exc)})
    done = sum(1 for r in results if r["status"] == "completed")
    out = {
        "ok": all(r["status"] in ("completed", "prepared") for r in results),
        "batch_id": batch_id,
        "executed": execute,
        "simulations": results,
        "completed": done,
        "total": len(results),
        "summary": (f"Batch {batch_id}: {done}/{len(results)} simulation(s) completed."
                    if execute else f"Batch {batch_id}: prepared {len(results)} simulation(s)."),
    }
    if len(events) == 1:
        out["_artifact_event"] = events[0]
    elif events:
        out["_artifact_events"] = events
    return out


def check_simulation(ctx: ToolContext, args: dict) -> dict:
    sim_id = _text(args.get("simulation_id") or args.get("id"), 60)
    batch_id = _text(args.get("batch_id"), 60)
    if not sim_id and not batch_id:
        raise ToolError('Pass "simulation_id" or "batch_id".')
    if sim_id:
        record = _fetch_row(ctx.db, ctx, sim_id)
        if not record:
            raise ToolError(f"Simulation {sim_id} not found.")
        record.pop("manifest", None)
        return {"ok": True, "simulation": record,
                "summary": f"Simulation {sim_id}: {record['status']} ({record['engine']})."}
    ensure_schema(ctx.db)
    rows = ctx.db.execute(
        "SELECT * FROM phonos_agent_simulations WHERE scope_key = %s AND batch_id = %s ORDER BY id ASC",
        (_scope_key(ctx), batch_id),
    ).fetchall()
    sims = [_sim_out(_as_dict(r)) for r in rows]
    sims = [s for s in sims if s]
    for s in sims:
        s.pop("manifest", None)
    counts: dict[str, int] = {}
    for s in sims:
        counts[s["status"]] = counts.get(s["status"], 0) + 1
    return {"ok": True, "batch_id": batch_id, "simulations": sims, "count": len(sims),
            "status_counts": counts,
            "summary": f"Batch {batch_id}: {len(sims)} simulation(s)"
                       + (f" — {', '.join(f'{k}={v}' for k, v in sorted(counts.items()))}." if counts else ".")}


def cancel_simulation(ctx: ToolContext, args: dict) -> dict:
    sim_id = _text(args.get("simulation_id") or args.get("id"), 60)
    if not sim_id:
        raise ToolError('Parameter "simulation_id" is required.')
    record = _fetch_row(ctx.db, ctx, sim_id)
    if not record:
        raise ToolError(f"Simulation {sim_id} not found.")
    if record.get("status") in ("completed", "failed", "cancelled", "timed_out"):
        return {"ok": True, "simulation_id": sim_id, "status": record["status"],
                "summary": f"Simulation {sim_id} already in terminal state '{record['status']}'."}
    updated = _update_sim(ctx.db, ctx, sim_id, status="cancelled", finished_at=_now(),
                          error="Cancelled by user/model request.")
    return {"ok": True, "simulation_id": sim_id, "status": "cancelled",
            "simulation": {k: updated.get(k) for k in ("simulation_id", "status", "engine", "title")},
            "summary": f"Cancelled simulation {sim_id}."}


# ---------------------------------------------------------------------------
# Trajectory parsing and analysis (pure Python; numpy optional for Kabsch)
# ---------------------------------------------------------------------------
def _atom_meta(name="", element="", resname="", chain="", resseq=""):
    return {"name": name, "element": element.upper() if element else "", "resname": resname or "UNK",
            "chain": chain or "A", "resseq": str(resseq or "")}


def _parse_xyz_frames(text: str):
    lines = text.splitlines()
    frames: list[list[list[float]]] = []
    elements: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        try:
            count = int(line)
        except ValueError:
            break
        i += 2  # atom count + comment line
        coords = []
        els: list[str] = []
        for _ in range(count):
            if i >= n:
                break
            parts = lines[i].split()
            i += 1
            if len(parts) >= 4:
                sym, xyz = parts[0], parts[-3:]
            elif len(parts) == 3:
                sym, xyz = "C", parts
            else:
                continue
            if not all(_is_number(v) for v in xyz[:3]):
                continue
            clean_sym = re.sub(r"[^A-Za-z]", "", sym)[:2].upper()
            if clean_sym in ("CL", "BR", "FE", "ZN", "MG", "NA"):
                el = clean_sym
            else:
                el = clean_sym[:1] or "C"
            els.append(el)
            coords.append([float(xyz[0]), float(xyz[1]), float(xyz[2])])
        if coords:
            frames.append(coords)
            if not elements:
                elements = els
    meta = [_atom_meta(f"{elements[j] if j < len(elements) else 'C'}{j + 1}",
                       elements[j] if j < len(elements) else "C")
            for j in range(len(frames[0]))] if frames else []
    return frames, meta, "xyz"


def _is_number(value: Any) -> bool:
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False


def _norm_coords(frame) -> list[list[float]]:
    coords: list[list[float]] = []
    for item in frame or []:
        if isinstance(item, dict):
            xyz = item.get("xyz") or item.get("coords") or item.get("position")
            if xyz is None and all(k in item for k in ("x", "y", "z")):
                xyz = [item.get("x"), item.get("y"), item.get("z")]
        else:
            xyz = item
        if isinstance(xyz, (list, tuple)) and len(xyz) >= 3:
            try:
                coords.append([float(xyz[0]), float(xyz[1]), float(xyz[2])])
            except (TypeError, ValueError):
                continue
    return coords


def _parse_json_frames(text: str):
    data = json.loads(text)
    raw_frames = None
    meta: list[dict] = []
    if isinstance(data, dict):
        raw_frames = data.get("frames") or data.get("models") or data.get("trajectory") or data.get("coords")
        if raw_frames is not None and isinstance(raw_frames, list) and raw_frames and all(
                isinstance(v, (int, float)) for v in raw_frames[:3]) and len(raw_frames) == 3:
            raw_frames = [raw_frames]
        if isinstance(data.get("meta"), list):
            meta = [(_atom_meta(m.get("name", ""), m.get("element", ""), m.get("resname", ""),
                                m.get("chain", ""), m.get("resseq", "")) if isinstance(m, dict)
                     else _atom_meta("", str(m)[:2])) for m in data["meta"]]
    elif isinstance(data, list):
        raw_frames = data
    if raw_frames is None:
        raise ValueError("JSON trajectory has no frames")
    if isinstance(raw_frames, dict):
        raw_frames = [raw_frames]
    frames: list[list[list[float]]] = []
    for fr in raw_frames:
        if isinstance(fr, dict):
            atoms_meta = fr.get("atoms") if isinstance(fr.get("atoms"), list) else None
            coords_src = fr.get("coords") or fr.get("positions") or fr.get("xyz") or fr.get("atoms")
            coords = _norm_coords(coords_src if isinstance(coords_src, list) else [])
            if atoms_meta and not meta:
                meta = [(_atom_meta(a.get("name", ""), a.get("element", ""), a.get("resname", ""),
                                    a.get("chain", ""), a.get("resseq", "")) if isinstance(a, dict) else _atom_meta())
                        for a in atoms_meta]
            if coords:
                frames.append(coords)
        else:
            coords = _norm_coords(fr)
            if coords:
                frames.append(coords)
    if frames and not meta:
        meta = [_atom_meta(f"X{j + 1}", "C") for j in range(len(frames[0]))]
    return frames, meta, "json"


def _parse_trajectory(text: str, fmt: str = "auto"):
    fmt = str(fmt or "auto").strip().lower()
    warnings: list[str] = []
    stripped = text.lstrip()
    if fmt in ("auto", "json") and stripped[:1] in "[{":
        try:
            frames, meta, kind = _parse_json_frames(text)
            if frames:
                return frames, meta, kind, warnings
        except Exception as exc:  # noqa: BLE001
            if fmt == "json":
                raise ToolError(f"Could not parse JSON trajectory: {exc}") from exc
    if fmt in ("auto", "pdb", "ent") and re.search(r"^(ATOM|HETATM)", text, flags=re.M):
        frames, meta = [], []
        block_re = re.compile(r"^MODEL\b.*?^ENDMDL\b", flags=re.M | re.S | re.I)
        blocks = block_re.findall(text)
        if not blocks:
            blocks = [text]
        for block in blocks:
            coords, m = [], []
            for line in block.splitlines():
                if not line.startswith(("ATOM", "HETATM")):
                    continue
                try:
                    x, y, z = float(line[30:38]), float(line[38:46]), float(line[46:54])
                except (ValueError, IndexError):
                    continue
                name = line[12:16].strip()
                element = (line[76:78].strip() or re.sub(r"[^A-Za-z]", "", name)[:1]).upper()
                m.append(_atom_meta(name, element, line[17:20].strip(), line[21:22].strip() or "A",
                                    line[22:26].strip()))
                coords.append([x, y, z])
            if coords:
                frames.append(coords)
                if not meta:
                    meta = m
        if frames:
            size = min(len(f) for f in frames)
            frames = [f[:size] for f in frames]
            meta = meta[:size]
            return frames, meta, "pdb", warnings
    if fmt in ("auto", "xyz") or stripped[:1].isdigit():
        frames, meta, kind = _parse_xyz_frames(text)
        if frames:
            size = min(len(f) for f in frames)
            frames = [f[:size] for f in frames]
            return frames, meta[:size], kind, warnings
    raise ToolError("Could not parse trajectory. Provide multi-model PDB (MODEL/ENDMDL), multi-frame XYZ or "
                    "JSON with a 'frames' list.", kind="invalid_args")


def _center(coords):
    n = len(coords)
    if not n:
        return coords, [0.0, 0.0, 0.0]
    cx = sum(p[0] for p in coords) / n
    cy = sum(p[1] for p in coords) / n
    cz = sum(p[2] for p in coords) / n
    return [[p[0] - cx, p[1] - cy, p[2] - cz] for p in coords], [cx, cy, cz]


def _align_and_rmsd(mobile, reference):
    """Superpose mobile onto reference (Kabsch when numpy is present); return (rmsd, aligned coords)."""
    try:
        import numpy as np  # type: ignore

        P = np.asarray(mobile, dtype=float)
        Q = np.asarray(reference, dtype=float)
        Pc = P - P.mean(axis=0)
        Qc = Q - Q.mean(axis=0)
        H = Pc.T @ Qc
        try:
            U, _S, Vt = np.linalg.svd(H)
            d = np.sign(np.linalg.det(Vt.T @ U.T))
            D = np.diag([1.0, 1.0, d])
            R = Vt.T @ D @ U.T
            aligned = Pc @ R.T
            rmsd = float(np.sqrt(np.mean(np.sum((aligned - Qc) ** 2, axis=1))))
            return rmsd, aligned.tolist()
        except Exception:  # noqa: BLE001
            rmsd = float(np.sqrt(np.mean(np.sum((Pc - Qc) ** 2, axis=1))))
            return rmsd, Pc.tolist()
    except Exception:  # noqa: BLE001 - pure Python fallback (translation only)
        Pc, _ = _center(mobile)
        Qc, _ = _center(reference)
        n = len(Pc)
        if not n:
            return 0.0, []
        rmsd = math.sqrt(sum((Pc[i][0] - Qc[i][0]) ** 2 + (Pc[i][1] - Qc[i][1]) ** 2 +
                             (Pc[i][2] - Qc[i][2]) ** 2 for i in range(n)) / n)
        return rmsd, Pc


def _distance(a, b) -> float:
    dx, dy, dz = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def analyse_trajectory(ctx: ToolContext, args: dict) -> dict:
    path = _text(args.get("path") or args.get("trajectory_path") or args.get("file"), 400)
    content = args.get("content") if isinstance(args.get("content"), str) else None
    sim_id = _text(args.get("simulation_id"), 60)
    title = _text(args.get("title") or "Trajectory analysis", 160)
    source = "inline"
    if not content and sim_id:
        record = _fetch_row(ctx.db, ctx, sim_id)
        if not record:
            raise ToolError(f"Simulation {sim_id} not found.")
        work_dir = record.get("work_dir") or f".copilot/simulations/{sim_id}"
        for cand in (record.get("params", {}).get("trajectory_path"), f"{work_dir}/trajectory.pdb",
                     f"{work_dir}/trajectory.xyz", f"{work_dir}/final.pdb"):
            if cand:
                try:
                    data, clean = workspace.read_bytes(_owner(ctx), cand)
                    content = data.decode("utf-8", "replace")
                    path, source = clean, clean
                    break
                except Exception:  # noqa: BLE001
                    continue
        if content is None:
            raise ToolError(f"No trajectory file found for simulation {sim_id} in {work_dir}.", kind="unavailable")
    if content is None:
        if not path:
            raise ToolError('Provide "path" (workspace file), "content" (trajectory text) or "simulation_id".')
        try:
            data, clean = workspace.read_bytes(_owner(ctx), path)
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Trajectory file '{path}' could not be read: {exc}", kind="invalid_args") from exc
        content = data.decode("utf-8", "replace")
        path, source = clean, clean
    stride = max(1, _int(args.get("stride"), default=1) or 1)
    cutoff = _num(args.get("cutoff_a", args.get("contact_cutoff_a")), 4.5, "cutoff_a") or 4.5
    hb_cutoff = _num(args.get("hbond_cutoff_a"), 3.5, "hbond_cutoff_a") or 3.5
    if cutoff <= 0 or hb_cutoff <= 0:
        raise ToolError("Distance cutoffs must be > 0 Å.", kind="invalid_args")
    min_frames = max(2, _int(args.get("min_frames"), default=10) or 10)
    threshold = _num(args.get("convergence_threshold_a"), 0.5, "convergence_threshold_a") or 0.5
    frames, meta, fmt, warnings = _parse_trajectory(content, str(args.get("format") or "auto"))
    if not frames:
        raise ToolError("Trajectory contains no coordinate frames.", kind="invalid_args")
    if stride > 1:
        frames = frames[::stride]
    frames = frames[:5000]
    n_frames = len(frames)
    n_atoms = len(frames[0])
    if n_frames < 2:
        warnings.append("Only 1 frame: RMSD/RMSF dynamics and convergence cannot be assessed.")
    if n_frames < min_frames:
        warnings.append(f"Too few frames ({n_frames} < {min_frames}): trajectory is too short to establish "
                        "convergence; do not report an equilibrated/converged simulation from this trajectory.")
    ref_idx = _int(args.get("reference_frame"), default=0) or 0
    ref_idx = max(0, min(ref_idx, n_frames - 1))
    reference = frames[ref_idx]
    rmsd_values: list[float] = []
    aligned_frames: list[list[list[float]]] = []
    rg_values: list[float] = []
    for fr in frames:
        if len(fr) != n_atoms:
            fr = fr[:n_atoms]
        rmsd, aligned = _align_and_rmsd(fr, reference)
        rmsd_values.append(round(rmsd, 4))
        aligned_frames.append(aligned)
        if aligned:
            rg_values.append(round(math.sqrt(sum(p[0] ** 2 + p[1] ** 2 + p[2] ** 2 for p in aligned) / len(aligned)), 4))
    mean_rmsd = sum(rmsd_values) / n_frames if n_frames else 0.0
    tail_n = max(1, n_frames // 5)
    tail = rmsd_values[-tail_n:]
    tail_mean = sum(tail) / len(tail)
    tail_std = math.sqrt(sum((v - tail_mean) ** 2 for v in tail) / len(tail))
    drift = 0.0
    if n_frames >= 2 * tail_n:
        early = rmsd_values[-2 * tail_n:-tail_n]
        drift = abs(tail_mean - (sum(early) / len(early)))
    converged = bool(n_frames >= min_frames and drift <= threshold and tail_std <= threshold)
    if n_frames >= min_frames and not converged:
        warnings.append(f"Trajectory appears unconverged: tail RMSD drift {drift:.3f} Å / std {tail_std:.3f} Å "
                        f"exceeds threshold {threshold} Å (extend sampling or inspect before claiming convergence).")
    # RMSF per atom and per residue
    rmsf_atoms: list[float] = []
    if aligned_frames:
        n = min(len(a) for a in aligned_frames)
        means = [[sum(a[i][k] for a in aligned_frames) / n_frames for k in range(3)] for i in range(n)]
        for i in range(n):
            dev = sum((a[i][0] - means[i][0]) ** 2 + (a[i][1] - means[i][1]) ** 2 +
                      (a[i][2] - means[i][2]) ** 2 for a in aligned_frames) / n_frames
            rmsf_atoms.append(math.sqrt(dev))
    per_res: dict[str, list[float]] = {}
    for idx, val in enumerate(rmsf_atoms):
        info = meta[idx] if idx < len(meta) else _atom_meta()
        if info.get("element") == "H":
            continue
        key = f"{info.get('chain', 'A')}:{info.get('resseq', idx)}:{info.get('resname', 'UNK')}"
        per_res.setdefault(key, []).append(val)
    residue_rmsf = [{"residue": k, "rmsf_a": round(sum(v) / len(v), 4)}
                    for k, v in sorted(per_res.items(), key=lambda kv: -sum(kv[1]) / len(kv[1]))]
    rmsf_heavy = [v for i, v in enumerate(rmsf_atoms)
                  if i >= len(meta) or meta[i].get("element") != "H"]
    # Heavy atom metadata for contacts / H-bonds
    heavy_idx = [i for i in range(min(n_atoms, len(meta) if meta else n_atoms))
                 if not meta or meta[i].get("element") != "H"]
    res_keys = [f"{meta[i].get('chain', 'A')}:{meta[i].get('resseq', i)}:{meta[i].get('resname', 'UNK')}"
                if meta else f"A:{i}:UNK" for i in range(len(meta) if meta else n_atoms)]
    polar_idx = [i for i in heavy_idx if meta and meta[i].get("element") in ("N", "O")]
    has_h = any(m.get("element") == "H" for m in meta) if meta else False
    contact_counts: list[int] = []
    hbond_counts: list[int] = []
    contact_freq: dict[str, int] = {}
    sample_frames = frames if n_frames <= 60 else [frames[int(i * (n_frames - 1) / 59)] for i in range(60)]
    for fr in sample_frames:
        n = min(len(fr), len(heavy_idx))
        seen_pairs: set[str] = set()
        cnt = 0
        for ai in range(n):
            ia = heavy_idx[ai]
            for bi in range(ai + 1, n):
                ib = heavy_idx[bi]
                if ia >= len(res_keys) or ib >= len(res_keys) or res_keys[ia] == res_keys[ib]:
                    continue
                if _distance(fr[ia], fr[ib]) <= cutoff:
                    cnt += 1
                    pair = res_keys[ia] + "|" + res_keys[ib]
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
        contact_counts.append(cnt)
        for pair in seen_pairs:
            contact_freq[pair] = contact_freq.get(pair, 0) + 1
        hcnt = 0
        pn = min(len(fr), len(polar_idx))
        for ai in range(pn):
            ia = polar_idx[ai]
            for bi in range(ai + 1, pn):
                ib = polar_idx[bi]
                if ia >= len(res_keys) or ib >= len(res_keys) or res_keys[ia] == res_keys[ib]:
                    continue
                if _distance(fr[ia], fr[ib]) <= hb_cutoff:
                    hcnt += 1
        hbond_counts.append(hcnt)
    persistent = [{"pair": p.replace("|", " — "), "frames_present": c,
                   "fraction": round(c / max(1, len(sample_frames)), 3)}
                  for p, c in sorted(contact_freq.items(), key=lambda kv: -kv[1])[:12]]
    if not has_h and polar_idx and sample_frames:
        warnings.append("No hydrogens in trajectory: H-bond counts use N/O heavy-atom proximity (<= "
                        f"{hb_cutoff} Å) as an approximation, not explicit donor–hydrogen–acceptor geometry.")
    metrics = {
        "n_frames": n_frames, "n_atoms": n_atoms, "format": fmt, "source": source,
        "stride": stride, "reference_frame": ref_idx,
        "rmsd_a": rmsd_values,
        "mean_rmsd_a": round(mean_rmsd, 4), "final_rmsd_a": rmsd_values[-1] if rmsd_values else None,
        "max_rmsd_a": round(max(rmsd_values), 4) if rmsd_values else None,
        "tail_rmsd_mean_a": round(tail_mean, 4), "tail_rmsd_std_a": round(tail_std, 4),
        "tail_drift_a": round(drift, 4),
        "rmsf_mean_a": round(sum(rmsf_heavy) / len(rmsf_heavy), 4) if rmsf_heavy else None,
        "rmsf_max_a": round(max(rmsf_heavy), 4) if rmsf_heavy else None,
        "top_rmsf_residues": residue_rmsf[:10],
        "radius_of_gyration_mean_a": round(sum(rg_values) / len(rg_values), 4) if rg_values else None,
        "contacts": {
            "cutoff_a": cutoff, "sampled_frames": len(sample_frames),
            "mean_heavy_atom_pairs": round(sum(contact_counts) / max(1, len(contact_counts)), 2),
            "persistent_pairs": persistent,
        },
        "hbonds": {
            "cutoff_a": hb_cutoff, "method": "explicit_geometry" if has_h else "n_o_proximity_approx",
            "mean_count": round(sum(hbond_counts) / max(1, len(hbond_counts)), 2),
            "max_count": max(hbond_counts) if hbond_counts else 0,
        },
        "converged": converged, "min_frames": min_frames, "convergence_threshold_a": threshold,
        "warnings": list(warnings),
    }
    events: list[dict] = []
    artifact_briefs: list[dict] = []
    save = args.get("save_artifacts", True) is not False
    if save and not (ctx.extras or {}).get("subagent"):
        # trajectory artifact: original text when compact/parseable, else downsampled JSON
        traj_text = content
        if len(content.encode("utf-8")) > 420_000:
            keep = frames[:120]
            traj_text = json.dumps({"format": "json", "note": "downsampled trajectory for display",
                                    "frames": [{"coords": [[round(c, 3) for c in p] for p in fr]} for fr in keep],
                                    "meta": meta[:2000]}, ensure_ascii=False)
        item, ev = _artifact_try(ctx, kind="trajectory", title=f"{title} · trajectory",
                                 content=traj_text, note=f"analyse_trajectory ({fmt}, {n_frames} frames, {source})")
        if item and ev:
            artifact_briefs.append(brief(item))
            events.append(ev)
        mitem, mev = _artifact_try(ctx, kind="metrics", title=f"{title} · metrics",
                                   content=json.dumps(jsonable(metrics), indent=2, ensure_ascii=False),
                                   note=f"Deterministic trajectory metrics ({n_frames} frames, {source})")
        if mitem and mev:
            artifact_briefs.append(brief(mitem))
            events.append(mev)
        if n_frames >= 2:
            try:
                svg = charts.render("line",
                                    categories=[str(i + 1) for i in range(n_frames)],
                                    series=[{"name": "RMSD (Å)", "x": [str(i + 1) for i in range(n_frames)],
                                             "y": rmsd_values}],
                                    title=f"{title} — RMSD", x_label="Frame", y_label="RMSD (Å)")
                c_item, c_ev = _artifact_try(ctx, kind="svg", title=f"{title} · RMSD chart", content=svg,
                                             note=f"analyse_trajectory RMSD chart ({source})")
                if c_item and c_ev:
                    artifact_briefs.append(brief(c_item))
                    events.append(c_ev)
            except Exception:  # noqa: BLE001
                pass
    out = {
        "ok": True,
        "metrics": metrics,
        "warnings": warnings,
        "artifacts": artifact_briefs,
        "summary": (f"Analysed {n_frames} frame(s) / {n_atoms} atom(s) ({fmt}): mean RMSD {metrics['mean_rmsd_a']} Å, "
                    f"final {metrics['final_rmsd_a']} Å, mean RMSF {metrics['rmsf_mean_a']} Å, "
                    f"converged={converged}" + (f"; {len(warnings)} warning(s)." if warnings else ".")),
    }
    if len(events) == 1:
        out["_artifact_event"] = events[0]
    elif events:
        out["_artifact_events"] = events
    return out


def simulation_scores(ctx: ToolContext, args: dict) -> dict:
    ensure_schema(ctx.db)
    sim_id = _text(args.get("simulation_id"), 60)
    batch_id = _text(args.get("batch_id"), 60)
    status_filter = _text(args.get("status"), 30)
    limit = max(1, min(_int(args.get("limit"), default=50) or 50, 200))
    if sim_id:
        record = _fetch_row(ctx.db, ctx, sim_id)
        if not record:
            raise ToolError(f"Simulation {sim_id} not found.")
        rows = [record]
    else:
        sql = "SELECT * FROM phonos_agent_simulations WHERE scope_key = %s"
        params: list[Any] = [_scope_key(ctx)]
        if batch_id:
            sql += " AND batch_id = %s"
            params.append(batch_id)
        if status_filter:
            sql += " AND status = %s"
            params.append(status_filter)
        sql += " ORDER BY id DESC LIMIT %s"
        params.append(limit)
        rows = [s for s in (_sim_out(_as_dict(r)) for r in ctx.db.execute(sql, tuple(params)).fetchall()) if s]
    rank_by = _text(args.get("rank_by") or args.get("metric"), 60)
    scores: list[dict] = []
    for rec in rows:
        metrics = rec.get("metrics") if isinstance(rec.get("metrics"), dict) else {}
        numeric = {k: v for k, v in metrics.items()
                   if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))}
        scores.append({
            "simulation_id": rec.get("simulation_id"), "batch_id": rec.get("batch_id"),
            "engine": rec.get("engine"), "title": rec.get("title"), "status": rec.get("status"),
            "converged": metrics.get("converged"), "n_frames": metrics.get("n_frames"),
            "mean_rmsd_a": metrics.get("mean_rmsd_a"), "final_rmsd_a": metrics.get("final_rmsd_a"),
            "rmsf_mean_a": metrics.get("rmsf_mean_a"), "metrics": numeric,
            "error": str(rec.get("error") or "")[:240],
        })
    if rank_by:
        reverse = str(args.get("order") or "asc").lower() == "desc"
        def _key(row):
            val = row["metrics"].get(rank_by)
            if val is None:
                val = row.get(rank_by)
            return (val is None, float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else 0.0)
        scores.sort(key=_key, reverse=reverse)
    else:
        scores.sort(key=lambda r: (r["status"] != "completed", r["final_rmsd_a"] is None,
                                   float(r["final_rmsd_a"] or 0.0)))
    completed = sum(1 for s in scores if s["status"] == "completed")
    return {
        "ok": True,
        "scores": scores,
        "count": len(scores),
        "ranked_by": rank_by or "status_completion_then_final_rmsd",
        "summary": f"{len(scores)} simulation record(s): {completed} completed, "
                   f"{sum(1 for s in scores if s['converged'])} converged.",
        "note": "Scores come from stored simulation records and analysed trajectory metrics; compare only runs with "
                "comparable force fields, lengths and units. Docking scores are not free energies.",
    }


# ---------------------------------------------------------------------------
# Quantum tools (Qiskit / Aer / IBM Runtime)
# ---------------------------------------------------------------------------
def _quantum_metadata(ctx: ToolContext, *, refresh: bool = False) -> dict:
    from ..helpers import quantum_runtime as qr
    from ..helpers import quantum_user_creds as qc

    out: dict = {"qiskit_installed": _local_has_module("qiskit")}
    try:
        status = qr.get_runtime_status(ctx.user_id)
        out.update({
            "execution_mode": status.get("execution_mode"),
            "credential_source": status.get("credential_source"),
            "preferred_backend": status.get("backend"),
            "runtime_session": status.get("runtime_session"),
        })
    except Exception as exc:  # noqa: BLE001
        out["runtime_status_error"] = _scrub(str(exc))[:200]
    try:
        # Read only presence/source: never retain or expose the key itself.
        key, source, _instance, resolved_backend = qr.resolve_credentials(ctx.user_id)
        out["key_configured"] = bool(key)
        out["key_source"] = source or "none"
        out["resolved_backend"] = resolved_backend or ""
    except Exception as exc:  # noqa: BLE001
        out["key_configured"] = False
        out["key_source"] = "unknown"
        out["credential_error"] = _scrub(str(exc))[:200]
    try:
        meta = qc.get_credentials_metadata(ctx.user_id)
        out["personal_key_saved"] = bool(meta.get("has_key"))
        out["last_verified_at"] = meta.get("last_verified_at")
        out["last_error"] = _scrub(meta.get("last_error"))[:240] if meta.get("last_error") else None
    except Exception:  # noqa: BLE001
        out["personal_key_saved"] = False
    try:
        backends = qr.get_available_backends(ctx.user_id, refresh=refresh)
        out["backends"] = {
            "live": bool(backends.get("live")),
            "simulator": backends.get("simulator") or [],
            "hardware": backends.get("hardware") or [],
        }
    except Exception as exc:  # noqa: BLE001
        out["backends_error"] = _scrub(str(exc))[:200]
    mode = str(out.get("execution_mode") or "").lower()
    if not out.get("qiskit_installed"):
        label = "qiskit_missing"
    elif mode == "simulator":
        label = "simulator_ready" if out.get("key_configured") else "simulator_needs_credentials"
    elif not out.get("key_configured"):
        label = "hardware_credentials_missing"
    elif out.get("last_error"):
        label = "hardware_last_error"
    else:
        label = "hardware_ready_untested" if not out.get("last_verified_at") else "hardware_verified"
    out["status_label"] = label
    out["working"] = label in ("simulator_ready", "hardware_ready_untested", "hardware_verified")
    return out


def quantum_status(ctx: ToolContext, args: dict) -> dict:
    meta = _quantum_metadata(ctx, refresh=bool(args.get("refresh")))
    src = meta.get("credential_source") or "None"
    return {
        "ok": True,
        **meta,
        "summary": (f"Quantum runtime: mode={meta.get('execution_mode')}, credential source={src}, "
                    f"key configured={'yes' if meta.get('key_configured') else 'no'} "
                    f"(source={meta.get('key_source')}), status={meta.get('status_label')}. "
                    "Only key presence/source/health is exposed; key values are never shown."),
    }


def _build_circuit(ctx: ToolContext, args: dict):
    try:
        import qiskit
        from qiskit import QuantumCircuit
    except Exception as exc:  # noqa: BLE001
        raise ToolError("Qiskit is not installed in this server environment; install qiskit and qiskit-aer to run "
                        "quantum circuits.", kind="unavailable") from exc
    qasm = str(args.get("qasm") or "").strip()
    if qasm:
        try:
            qc = QuantumCircuit.from_qasm_str(qasm)
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"OpenQASM could not be parsed: {exc}", kind="invalid_args") from exc
        if not qc.cregs:
            qc.measure_all()
        return qc
    n = _int(args.get("num_qubits"), default=None)
    gates = args.get("gates") or args.get("operations")
    if n is None:
        if not isinstance(gates, list):
            raise ToolError('Provide "qasm" or "num_qubits" + "gates".', kind="invalid_args")
        n = _int(args.get("num_qubits"), default=2) or 2
    if not 1 <= int(n) <= 24:
        raise ToolError("num_qubits must be between 1 and 24.", kind="invalid_args")
    qc = QuantumCircuit(int(n), int(n))
    if isinstance(gates, str):
        try:
            gates = json.loads(gates)
        except Exception as exc:  # noqa: BLE001
            raise ToolError("gates must be a list of gate objects or JSON list.", kind="invalid_args") from exc
    if gates is not None and not isinstance(gates, list):
        raise ToolError("gates must be a list of gate objects.", kind="invalid_args")
    for i, gate in enumerate(gates or []):
        if isinstance(gate, str):
            parts = gate.split()
            gate = {"gate": parts[0], "qubits": [int(x) for x in parts[1:]] if len(parts) > 1 else [i % int(n)]}
        if not isinstance(gate, dict):
            raise ToolError(f"gates[{i}] must be an object.", kind="invalid_args")
        name = str(gate.get("gate") or gate.get("name") or "").lower()
        qubits = gate.get("qubits")
        if qubits is None:
            qubits = [gate.get("qubit", 0)] if gate.get("qubit") is not None else [0]
        if not isinstance(qubits, list):
            qubits = [qubits]
        qs = [int(q) for q in qubits]
        if any(q < 0 or q >= int(n) for q in qs):
            raise ToolError(f"gates[{i}] references a qubit outside 0..{int(n) - 1}.", kind="invalid_args")
        params = gate.get("params") or ([gate.get("param")] if gate.get("param") is not None else [])
        try:
            apply_gate = {
                "h": lambda q: qc.h(q[0]), "x": lambda q: qc.x(q[0]), "y": lambda q: qc.y(q[0]),
                "z": lambda q: qc.z(q[0]), "s": lambda q: qc.s(q[0]), "sdg": lambda q: qc.sdg(q[0]),
                "t": lambda q: qc.t(q[0]), "tdg": lambda q: qc.tdg(q[0]),
                "cx": lambda q: qc.cx(q[0], q[1]),
                "cnot": lambda q: qc.cx(q[0], q[1]),
                "cz": lambda q: qc.cz(q[0], q[1]), "swap": lambda q: qc.swap(q[0], q[1]),
                "rx": lambda q: qc.rx(float(params[0]), q[0]),
                "ry": lambda q: qc.ry(float(params[0]), q[0]),
                "rz": lambda q: qc.rz(float(params[0]), q[0]),
                "p": lambda q: qc.p(float(params[0]), q[0]),
                "u": lambda q: qc.u(float(params[0]), float(params[1]), float(params[2]), q[0]),
            }[name]
        except KeyError as exc:
            raise ToolError(f"Unsupported gate '{name}' in gates[{i}].", kind="invalid_args") from exc
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Invalid parameters for gate '{name}': {exc}", kind="invalid_args") from exc
        apply_gate(qs)
    qc.measure_all()
    return qc


def run_quantum_circuit(ctx: ToolContext, args: dict) -> dict:
    shots = _int(args.get("shots"), default=1024)
    if shots is None or not 1 <= shots <= 1_000_000:
        raise ToolError("shots must be between 1 and 1,000,000.", kind="invalid_args")
    qc = _build_circuit(ctx, args)
    from ..helpers import quantum_runtime as qr

    if args.get("dry_run"):
        depth = qc.depth() if callable(getattr(qc, "depth", None)) else int(getattr(qc, "depth", 0) or 0)
        return {"ok": True, "num_qubits": qc.num_qubits, "depth": depth,
                "summary": f"Built circuit with {qc.num_qubits} qubit(s), depth {depth} (dry run)."}
    status_meta = _quantum_metadata(ctx)
    try:
        res = qr.execute_circuit(qc, ctx.user_id, shots=shots)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Quantum execution failed: {_scrub(str(exc))[:300]}", kind="unavailable") from exc
    data = res.to_dict() if hasattr(res, "to_dict") else dict(getattr(res, "__dict__", {}))
    counts = {str(k): int(v) for k, v in (data.get("counts") or {}).items()}
    total = sum(counts.values()) or 1
    probs = {k: round(v / total, 6) for k, v in sorted(counts.items(), key=lambda kv: -kv[1])}
    ok = not bool(data.get("error"))
    metadata = {
        "backend": data.get("backend"), "mode": data.get("mode"), "shots": data.get("shots"),
        "session_state": data.get("session_state"), "time_remaining": data.get("time_remaining"),
        "num_qubits": qc.num_qubits,
        "depth": qc.depth() if callable(getattr(qc, "depth", None)) else int(getattr(qc, "depth", 0) or 0),
        "key_configured": status_meta.get("key_configured"), "key_source": status_meta.get("key_source"),
        "credential_source": status_meta.get("credential_source"), "status_label": status_meta.get("status_label"),
    }
    title = _text(args.get("title") or "Quantum circuit", 140)
    events: list[dict] = []
    artifacts_brief: list[dict] = []
    save = args.get("save_artifacts", True) is not False
    if ok and counts and save and not (ctx.extras or {}).get("subagent"):
        metric_doc = {"title": title, "counts": counts, "probabilities": probs, "metadata": metadata,
                      "top_bitstrings": list(probs)[:16]}
        mitem, mev = _artifact_try(ctx, kind="metrics", title=f"Quantum results · {title}",
                                   content=json.dumps(jsonable(metric_doc), indent=2, ensure_ascii=False),
                                   note=f"run_quantum_circuit ({metadata.get('backend')})")
        if mitem and mev:
            artifacts_brief.append(brief(mitem))
            events.append(mev)
        try:
            top = list(counts.items())[:20]
            svg = charts.render("bar", categories=[k for k, _ in top],
                                series=[{"name": "Counts", "y": [v for _, v in top]}],
                                title=f"{title} — measurement counts",
                                x_label="Bitstring", y_label="Counts")
            c_item, c_ev = _artifact_try(ctx, kind="svg", title=f"Quantum histogram · {title}", content=svg,
                                         note="run_quantum_circuit measurement histogram")
            if c_item and c_ev:
                artifacts_brief.append(brief(c_item))
                events.append(c_ev)
        except Exception:  # noqa: BLE001
            pass
    out = {
        "ok": ok,
        "error": _scrub(data.get("error")) if data.get("error") else None,
        "counts": counts,
        "probabilities": probs,
        "metadata": metadata,
        "artifacts": artifacts_brief,
        "summary": (f"Circuit ran on {metadata.get('backend')} ({metadata.get('mode')}, {metadata.get('shots')} shots): "
                    f"{len(counts)} outcome(s)." if ok else
                    f"Quantum execution did not complete: {_scrub(data.get('error')) or 'unknown error'} "
                    f"(key configured={'yes' if status_meta.get('key_configured') else 'no'}, "
                    f"status={status_meta.get('status_label')})."),
    }
    if len(events) == 1:
        out["_artifact_event"] = events[0]
    elif events:
        out["_artifact_events"] = events
    return out


# ---------------------------------------------------------------------------
# Tool specs (pack: simulate)
# ---------------------------------------------------------------------------
_SIM_PARAMS = {
    "engine": {"type": "string", "description": "Simulation engine: openmm (MD), mdanalysis, ase, xtb, parmed, "
                                                  "qiskit/quantum, docking or generic/BYOM."},
    "title": {"type": "string", "description": "Short run title for artifacts and provenance."},
    "structure_path": {"type": "string", "description": "Workspace-relative input structure path (PDB/CIF/XYZ)."},
    "input_path": {"type": "string", "description": "Alias of structure_path."},
    "params": {"type": "object", "description": "Engine parameters: forcefield, solvent, timestep_fs, "
                                                  "temperature_k, pressure_atm, steps, box_padding_nm, cutoff_nm, "
                                                  "ionic_strength_m, seed, charge, multiplicity, method, shots, "
                                                  "command, etc."},
    "forcefield": {"type": "string", "description": "OpenMM force field (e.g. amber14/protein.ff14SB.xml, charmm36.xml)."},
    "solvent": {"type": "string", "description": "Solvent/water model: none, implicit/gb, tip3p, opc, spce, explicit."},
    "timestep_fs": {"type": "number", "description": "Integration timestep in femtoseconds (1-4 fs typical)."},
    "temperature_k": {"type": "number", "description": "Temperature in kelvin."},
    "pressure_atm": {"type": "number", "description": "Pressure in atmospheres (NPT)."},
    "steps": {"type": "integer", "description": "Number of MD/optimisation steps."},
    "box_padding_nm": {"type": "number", "description": "Explicit-solvent box padding in nanometres (>= 1.0 nm)."},
    "cutoff_nm": {"type": "number", "description": "Nonbonded cutoff in nanometres (must be < box/2)."},
    "command": {"type": "string", "description": "Sandbox command for engine='generic' / BYOM."},
    "charge": {"type": "integer", "description": "Total charge for xTB."},
    "multiplicity": {"type": "integer", "description": "Spin multiplicity for xTB (default 1)."},
    "timeout_s": {"type": "integer", "description": "Sandbox timeout seconds (max 900)."},
}
_SIM_PARAMS_NOCOMMAND = dict(_SIM_PARAMS)

SIMULATION_SPECS: list[ToolSpec] = [
    ToolSpec(
        "list_simulation_engines",
        "List simulation engines (OpenMM MD, MDAnalysis, ASE, xTB, ParmEd, Qiskit/IBM Quantum, docking, generic "
        "BYOM) with local/sandbox availability, capabilities and recommended playbooks.",
        _schema({"query": {"type": "string", "description": "Optional filter (e.g. md, quantum, dft)."}}),
        list_simulation_engines, category="Simulation", tags=("pack:simulate",),
    ),
    ToolSpec(
        "simulation_guide",
        "Get a reproducible simulation playbook (MD preparation/equilibration, trajectory convergence, xTB DFT, "
        "ASE materials, binding free energy/docking, quantum circuits, BYOM provenance) by engine or topic.",
        _schema({"engine": {"type": "string", "description": "Engine id (openmm, xtb, ase, mdanalysis, qiskit…)."},
                 "topic": {"type": "string", "description": "Playbook id (md_equilibration, trajectory_analysis, "
                                                              "dft_xtb, binding_energy, quantum_circuits, byom_simulations…)."}}),
        simulation_guide, category="Simulation", tags=("pack:simulate",),
    ),
    ToolSpec(
        "prepare_simulation",
        "Deterministically validate a simulation request (engine, force-field/solvent compatibility, timestep units, "
        "temperature, explicit-solvent box/cutoff, PDB hydrogens/clashes), write manifest.json + run.py under "
        ".copilot/simulations/<simulation_id>/ with provenance hash, and persist a prepared simulation record. "
        "Returns simulation_id, warnings, structure quality and the relevant playbook.",
        _schema(_SIM_PARAMS_NOCOMMAND, required=["engine"]),
        prepare_simulation, category="Simulation", mutates=True, tags=("pack:simulate",),
    ),
    ToolSpec(
        "run_simulation",
        "Run a simulation prepared with prepare_simulation in the Phonos Sandbox (approval-gated, timeout <= 900 s), "
        "recording status transitions, stdout/result.json, metrics and simulation/metrics artifacts with provenance.",
        _schema({"simulation_id": {"type": "string", "description": "Simulation id returned by prepare_simulation."},
                 "timeout_s": {"type": "integer", "description": "Override sandbox timeout seconds (max 900)."}},
                required=["simulation_id"]),
        run_simulation, category="Simulation", mutates=True, approval=True, tags=("pack:simulate",),
    ),
    ToolSpec(
        "submit_simulation_batch",
        "Prepare (and by default run sequentially in the sandbox) a batch of up to 12 simulations with a shared "
        "batch_id, aggregated provenance and artifact events. Use run=false to validate/prepare only.",
        _schema({"simulations": {"type": "array", "items": {"type": "object"},
                                 "description": "List of prepare_simulation argument objects (engine, structure_path, "
                                                "params, title…)."},
                 "run": {"type": "boolean", "description": "Execute the prepared runs (default true)."},
                 "tasks": {"type": "array", "items": {"type": "object"}, "description": "Alias of simulations."}},
                required=["simulations"]),
        submit_simulation_batch, category="Simulation", mutates=True, approval=True, tags=("pack:simulate",),
    ),
    ToolSpec(
        "check_simulation",
        "Check the status, metrics, warnings and artifacts of a simulation (simulation_id) or a whole batch "
        "(batch_id).",
        _schema({"simulation_id": {"type": "string"}, "batch_id": {"type": "string"}}),
        check_simulation, category="Simulation", tags=("pack:simulate",),
    ),
    ToolSpec(
        "cancel_simulation",
        "Mark a prepared or running simulation record as cancelled (does not delete provenance/workspace files).",
        _schema({"simulation_id": {"type": "string"}}, required=["simulation_id"]),
        cancel_simulation, category="Simulation", mutates=True, tags=("pack:simulate",),
    ),
    ToolSpec(
        "analyse_trajectory",
        "Deterministically analyse a molecular trajectory (multi-model PDB, multi-frame XYZ or JSON frames) from a "
        "workspace path, simulation_id or inline content: Kabsch-aligned RMSD, RMSF (per residue), radius of "
        "gyration, heavy-atom contacts, approximate H-bonds, convergence flags, and too-few-frames/clash/protonation "
        "warnings. Saves trajectory, metrics JSON and RMSD chart artifacts.",
        _schema({"path": {"type": "string", "description": "Workspace-relative trajectory file path."},
                 "simulation_id": {"type": "string", "description": "Load trajectory from a stored simulation."},
                 "content": {"type": "string", "description": "Inline trajectory text (PDB/XYZ/JSON)."},
                 "format": {"type": "string", "enum": ["auto", "pdb", "xyz", "json"]},
                 "stride": {"type": "integer", "description": "Use every Nth frame (default 1)."},
                 "cutoff_a": {"type": "number", "description": "Contact cutoff in Å (default 4.5)."},
                 "hbond_cutoff_a": {"type": "number", "description": "H-bond donor/acceptor cutoff in Å (default 3.5)."},
                 "min_frames": {"type": "integer", "description": "Minimum frames required to assess convergence (default 10)."},
                 "convergence_threshold_a": {"type": "number", "description": "Max tail RMSD drift/std in Å (default 0.5)."},
                 "reference_frame": {"type": "integer", "description": "0-based reference frame for RMSD."},
                 "title": {"type": "string"}, "save_artifacts": {"type": "boolean"}}),
        analyse_trajectory, category="Simulation", tags=("pack:simulate",),
    ),
    ToolSpec(
        "simulation_scores",
        "Compare stored simulation runs and trajectory metrics (status, convergence, frames, RMSD/RMSF etc.) for the "
        "current project/user, a batch_id or one simulation; optionally rank by a numeric metric.",
        _schema({"simulation_id": {"type": "string"}, "batch_id": {"type": "string"},
                 "status": {"type": "string", "description": "Filter (prepared/running/completed/failed/cancelled)."},
                 "rank_by": {"type": "string", "description": "Metric to sort by (e.g. final_rmsd_a, rmsf_mean_a, "
                                                                "tail_rmsd_std_a)."},
                 "order": {"type": "string", "enum": ["asc", "desc"]},
                 "limit": {"type": "integer"}}),
        simulation_scores, category="Simulation", tags=("pack:simulate",),
    ),
    ToolSpec(
        "quantum_status",
        "Report quantum runtime readiness without exposing secrets: Qiskit availability, execution mode, credential "
        "source (personal/platform/none), key presence/source, masked key health/last verification and available "
        "simulator/hardware backends.",
        _schema({"refresh": {"type": "boolean", "description": "Refresh live IBM backend list."}}),
        quantum_status, category="Simulation", tags=("pack:simulate",),
    ),
    ToolSpec(
        "run_quantum_circuit",
        "Build and execute a quantum circuit (OpenQASM or num_qubits + typed gates) through the Phonos quantum "
        "runtime (Qiskit/Aer simulator or IBM hardware per user settings). Returns measurement counts, probabilities, "
        "runtime metadata (never key material) and optional metrics/histogram artifacts.",
        _schema({"qasm": {"type": "string", "description": "OpenQASM 2 circuit text."},
                 "num_qubits": {"type": "integer", "description": "Qubit count when building from gates."},
                 "gates": {"type": "array", "items": {"type": "object"},
                           "description": "Gate list: {gate: h|x|y|z|s|t|cx|cz|swap|rx|ry|rz|p|u, qubits: [..], params: [..]}."},
                 "shots": {"type": "integer", "description": "Shots (default 1024, max 1,000,000)."},
                 "title": {"type": "string"}, "dry_run": {"type": "boolean"},
                 "save_artifacts": {"type": "boolean"}}),
        run_quantum_circuit, category="Simulation", mutates=True, network=True, approval=True,
        tags=("pack:simulate",),
    ),
]

__all__ = [
    "SIMULATION_SPECS", "ENGINES", "SIMULATION_PLAYBOOKS", "probe_engines", "prepare_simulation",
    "run_simulation", "analyse_trajectory", "quantum_status",
]
