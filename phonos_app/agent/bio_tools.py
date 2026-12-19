"""Bio-model tools: choose, validate, chain and run the platform's AI models.

These tools sit on top of the same tables and helpers the web UI uses:
``Config.SUPPORTED_MODELS`` for the catalog, ``helpers.model_io`` for payload
classification and chaining, ``helpers.sequence_utils`` for sequence checks and
the submission endpoint in ``routes/api_jobs.py`` for the actual job.

A tool never submits a job on its own. ``propose_job`` returns a draft as a
``confirm_job`` client action; the chat UI shows the cost and the input, and
only the user's click calls ``POST /api/agent/jobs``.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Iterator
from typing import Any

from production.config import Config

from ..helpers.model_access import filter_models, order_rank
from ..helpers import model_io
from ..helpers import sequence_utils
from ..helpers.paths import resolve_file_path
from . import boundary
from . import viewer_context
from .tools import (
    TEXT_EXTENSIONS,
    ToolContext,
    ToolError,
    ToolSpec,
    _file_ref,
    _int,
    _job_artifacts,
    _job_ref,
    _model_def,
    unknown_model,
    _ok,
    _project_id,
    _read_text,
    _require_file,
    _require_job,
    _require_project,
    _schema,
    _text,
)

MAX_TEXT = 24000
# Structures are parsed, not shown to the model: read them whole. A 1 MB Boltz-2 complex cut at 144 KB
# (MAX_TEXT * 6) parsed as one half chain or failed with "list index out of range" (2026-12-18).
MAX_STRUCTURE_TEXT = 16 * 1024 * 1024
MAX_SEQUENCE = 100_000


# ---------------------------------------------------------------------------
# input helpers
# ---------------------------------------------------------------------------
def _input_text(ctx: ToolContext, args: dict) -> tuple[str, str]:
    """Return (content, filename) from ``text`` or a project file."""
    text = str(args.get("text") or "")
    filename = _text(args.get("filename"), 200)
    file_id = _file_ref(ctx, args, required=False)
    if file_id is not None:
        row = _require_file(ctx, file_id)
        path = resolve_file_path(row.get("path") or "")
        if not path:
            raise ToolError("The selected file is not available on disk.")
        content, _ = _read_text(path, MAX_TEXT)
        return content, row.get("name") or filename
    if not text.strip():
        raise ToolError("Pass text, or select a project file with file_id.")
    return text[:MAX_TEXT], filename


def _sequence_arg(args: dict) -> str:
    raw = str(args.get("sequence") or "").strip()
    if not raw:
        raise ToolError("Pass a sequence.")
    if len(raw) > MAX_SEQUENCE:
        raise ToolError("The sequence is longer than 100,000 characters.")
    if raw.startswith(">"):
        records = model_io.parse_fasta(raw)
        if not records:
            raise ToolError("The FASTA input contains no sequence.")
        raw = records[0].get("sequence") or ""
    raw = "".join(raw.split())
    return raw


def _sequence_kind(args: dict, model: dict | None = None) -> str:
    explicit = str(args.get("seq_type") or "").strip().lower()
    if explicit in ("dna", "rna", "protein"):
        return explicit
    task = str((model or {}).get("task") or "").lower()
    if "dna" in task:
        return "dna"
    return sequence_utils.detect_sequence_type(_sequence_arg(args))


def _validate_sequence(sequence: str, kind: str) -> tuple[bool, str]:
    ok, error = sequence_utils.validate_sequence(sequence, kind)
    return ok, error


def _structure_text(ctx: ToolContext, args: dict) -> tuple[str, str]:
    inline = str(args.get("structure") or args.get("pdb_text") or "")
    if inline.strip():
        return inline[:MAX_STRUCTURE_TEXT], _text(args.get("filename"), 200)
    job_ref = _job_ref(ctx, args, required=False)
    if job_ref:
        job = _require_job(ctx, job_ref)
        project = _require_project(ctx, job.get("project_id"))
        artifacts = _job_artifacts(project, job)
        candidates = [
            item for item in artifacts
            if os.path.splitext(item["name"])[1].lower() in (".pdb", ".cif", ".mmcif", ".ent")
        ]
        if not candidates:
            raise ToolError("This job has no PDB/mmCIF output.")
        content, _ = _read_text(candidates[0]["path"], MAX_STRUCTURE_TEXT)
        return content, candidates[0]["name"]
    file_id = _file_ref(ctx, args, required=False)
    if file_id is not None:
        row = _require_file(ctx, file_id)
        extension = os.path.splitext(row.get("name") or "")[1].lower()
        if extension not in (".pdb", ".cif", ".mmcif", ".ent"):
            raise ToolError("The selected file is not a PDB/mmCIF structure.")
        path = resolve_file_path(row.get("path") or "")
        if not path:
            raise ToolError("The selected file is not available on disk.")
        content, _ = _read_text(path, MAX_STRUCTURE_TEXT)
        return content, row.get("name") or ""
    raise ToolError("Pass structure text, a structure file_id, or a job_id with a PDB output.")


# ---------------------------------------------------------------------------
# model catalog and readiness
# ---------------------------------------------------------------------------
def _custom_accepts_kinds(schema: list[dict]) -> list[str]:
    """Infer model_io payload kinds accepted by a custom model's ``input_schema``."""
    kinds: list[str] = []
    for field in schema or []:
        if not isinstance(field, dict):
            continue
        ftype = str(field.get("type") or "").lower()
        fname = str(field.get("name") or "").lower()
        label = str(field.get("label") or "").lower()
        exts = {str(e).lower().lstrip(".") for e in (field.get("extensions") or []) if e}
        if ftype == "smiles" or "smiles" in fname or "smiles" in label:
            if model_io.KIND_SMILES not in kinds:
                kinds.append(model_io.KIND_SMILES)
        if ftype == "sequence" or fname in ("sequence", "sequences"):
            kind = model_io.KIND_NUCLEOTIDE if ("dna" in label or "rna" in label or "dna" in fname) else model_io.KIND_PROTEIN
            if kind not in kinds:
                kinds.append(kind)
        if ftype == "file" or fname in ("protein", "input_pdb", "structure", "ligand"):
            if exts & {"pdb", "cif", "mmcif", "ent"} or any(w in fname for w in ("pdb", "protein", "structure")):
                if model_io.KIND_STRUCTURE not in kinds:
                    kinds.append(model_io.KIND_STRUCTURE)
            if exts & {"sdf", "mol", "mol2"} or "ligand" in fname:
                if model_io.KIND_LIGAND not in kinds:
                    kinds.append(model_io.KIND_LIGAND)
                if "smiles" in label and model_io.KIND_SMILES not in kinds:
                    kinds.append(model_io.KIND_SMILES)
    return kinds


def model_input_schema(ctx: ToolContext, args: dict) -> dict:
    from . import model_tools

    raw_id = str(args.get("model_id") or "")
    model = _model_def(raw_id)
    if model:
        accepted = list(model_io.MODEL_INPUT_KINDS.get(model.get("id"), ()))
        fields = []
        for field in model.get("custom_fields") or []:
            if not isinstance(field, dict):
                continue
            fields.append({
                "name": field.get("name"),
                "label": field.get("label"),
                "type": field.get("type"),
                "required": bool(field.get("required")),
                "default": field.get("default"),
                "options": [
                    option.get("value") for option in (field.get("options") or [])
                    if isinstance(option, dict)
                ][:30],
                "help": field.get("help"),
            })
        runs_on = None
        try:
            from ..helpers.model_location import resolve_run_location

            runs_on = resolve_run_location(model)
        except Exception:  # noqa: BLE001
            pass
        return _ok(
            f"Input schema for {model.get('short_name') or model.get('name')}.",
            model={
                "id": model.get("id"),
                "name": model.get("name"),
                "source": "builtin",
                "task": model.get("task"),
                "input_modes": model.get("input_modes"),
                "output_extension": model.get("output_extension"),
                "credit_cost": model.get("credit_cost"),
                "runs_on": runs_on,
                "accepts": accepted,
                "accepts_labels": [model_io.KIND_LABELS.get(kind, kind) for kind in accepted],
                "active": bool(model.get("is_active")) and not bool(model.get("retired")),
                "offline_reason": model.get("offline_reason"),
            },
            fields=fields,
        )

    custom = model_tools.resolve_custom_model(ctx, raw_id, include_inactive=True)
    if custom:
        schema = custom.get("input_schema") or []
        accepted = _custom_accepts_kinds(schema)
        return _ok(
            f"Input schema for custom model {custom['model_name']} ({custom['agent_model_id']}).",
            model={
                "id": custom["agent_model_id"],
                "custom_id": custom["id"],
                "name": custom["model_name"],
                "source": "custom",
                "library_id": custom.get("library_id"),
                "endpoint_mode": custom["endpoint_mode"],
                "runs_on": custom["runs_on"],
                "output_extension": custom["output_format"],
                "credit_cost": custom["effective_credit_cost"],
                "accepts": accepted,
                "accepts_labels": [model_io.KIND_LABELS.get(k, k) for k in accepted],
                "active": bool(custom["is_active"]),
            },
            fields=schema,
        )

    lib = model_tools.resolve_library_model(raw_id)
    if lib:
        from ..helpers import model_catalog as cat

        spec = cat.RUN_SPECS.get(lib["id"]) or {}
        schema = spec.get("schema") or []
        accepted = _custom_accepts_kinds(schema)
        return _ok(
            f"Input schema for Model Library entry {lib['name']} ({lib['id']}).",
            model={
                "id": lib["id"],
                "name": lib["name"],
                "source": "library",
                "task": lib.get("task"),
                "output_extension": spec.get("output"),
                "deployable": bool(lib.get("deployable")),
                "builtin_ids": lib.get("builtin_ids") or [],
                "accepts": accepted,
                "accepts_labels": [model_io.KIND_LABELS.get(k, k) for k in accepted],
            },
            fields=schema,
            deploy_options=lib.get("options") or [],
        )

    raise ToolError(unknown_model(raw_id))


def match_models_to_input(ctx: ToolContext, args: dict) -> dict:
    from . import model_tools

    content, filename = _input_text(ctx, args)
    classified = model_io.classify_payload(filename or "", content)
    kinds = set(classified.get("kinds") or [])
    models = model_io.compatible_models(
        list(kinds),
        filter_models(ctx.db, ctx.user_id, [dict(m) for m in Config.SUPPORTED_MODELS]),
        include_unavailable=True,
    )
    custom_matches = []
    for cm in model_tools.accessible_custom_models(ctx, include_inactive=False):
        cm_kinds = _custom_accepts_kinds(cm.get("input_schema") or [])
        if kinds and (set(cm_kinds) & kinds):
            custom_matches.append({
                "id": cm["agent_model_id"],
                "name": cm["model_name"],
                "source": "custom",
                "library_id": cm.get("library_id"),
                "runs_on": cm["runs_on"],
                "credit_cost": cm["effective_credit_cost"],
                "output_extension": cm["output_format"],
                "accepts": cm_kinds,
            })
    sequences = [
        {
            "name": record.get("name"),
            "kind": record.get("kind"),
            "length": len(record.get("sequence") or ""),
            "preview": (record.get("sequence") or "")[:60],
        }
        for record in (classified.get("sequences") or [])[:12]
    ]
    return _ok(
        "Input classified as " + ", ".join(classified.get("kinds") or ["unknown"])
        + f": {len(models)} built-in and {len(custom_matches)} custom/self-hosted model(s) match.",
        filename=filename,
        kinds=classified.get("kinds") or [],
        needs_file=bool(classified.get("needs_file")),
        sequences=sequences,
        smiles=classified.get("smiles") or [],
        model_count=len(models),
        models=models,
        custom_models=custom_matches,
    )


def model_compatibility_matrix(ctx: ToolContext, args: dict) -> dict:
    matrix = model_io.describe_matrix(Config.SUPPORTED_MODELS)
    return _ok("Model I/O compatibility matrix.", **matrix)


def check_model_ready(ctx: ToolContext, args: dict) -> dict:
    from . import model_tools

    raw_id = str(args.get("model_id") or "")
    model = _model_def(raw_id)
    if model:
        from ..helpers.model_location import resolve_run_location
        from ..helpers.worker_runtime import apply_runtime_status_to_models
        from .model_runs import execution_info

        enriched = apply_runtime_status_to_models([model])[0]
        state = execution_info(ctx, enriched)
        runs_on = resolve_run_location(enriched)
        needs_nvidia = (runs_on or {}).get("kind") == "cloud"
        has_nvidia_key = bool(state.get("has_key")) if needs_nvidia else True
        ready = bool(state["ready"])
        return _ok(
            f"{enriched.get('short_name') or enriched.get('name')} ({(runs_on or {}).get('label') or 'unknown'}) is "
            + ("ready. " if ready else "not ready. ") + state["note"],
            execution=state,
            model={
                "id": enriched.get("id"),
                "name": enriched.get("name"),
                "short_name": enriched.get("short_name"),
                "source": "builtin",
                "task": enriched.get("task"),
                "ready": ready,
                "runs_on": runs_on,
                "needs_nvidia_key": needs_nvidia,
                "nvidia_key_configured": has_nvidia_key if needs_nvidia else None,
                "is_active": bool(enriched.get("is_active")),
                "available": bool(enriched.get("available", True)),
                "retired": bool(enriched.get("retired")),
                "runtime_status": enriched.get("runtime_status"),
                "worker_count": enriched.get("worker_count"),
                "active_jobs": enriched.get("active_jobs"),
                "queue_depth": enriched.get("queue_depth"),
                "nim_available": enriched.get("nim_available"),
                "offline_reason": enriched.get("offline_reason") or (None if ready else state.get("note")),
                "replacement": enriched.get("replacement"),
            },
        )

    custom = model_tools.resolve_custom_model(ctx, raw_id, include_inactive=True)
    if custom:
        probe_res = None
        ready = bool(custom["is_active"]) and (
            custom["endpoint_mode"] == "webhook_bridge" or bool(custom["has_endpoint_url"])
        )
        if args.get("probe") and custom["has_endpoint_url"]:
            probe_out = model_tools.test_custom_model_endpoint(ctx, {"model_id": custom["agent_model_id"]})
            probe_res = probe_out.get("probe")
            ready = ready and bool(probe_out.get("reachable"))
        return _ok(
            f"Custom model {custom['model_name']} ({custom['agent_model_id']}, {custom['runs_on'].get('label')}) is "
            + ("ready." if ready else "not ready."),
            model={
                "id": custom["agent_model_id"],
                "custom_id": custom["id"],
                "name": custom["model_name"],
                "source": "custom",
                "ready": ready,
                "is_active": bool(custom["is_active"]),
                "endpoint_mode": custom["endpoint_mode"],
                "has_endpoint_url": bool(custom["has_endpoint_url"]),
                "runs_on": custom["runs_on"],
                "effective_credit_cost": custom["effective_credit_cost"],
                "library_id": custom.get("library_id"),
                "probe": probe_res,
            },
        )

    lib = model_tools.resolve_library_model(raw_id)
    if lib:
        info = model_tools.get_library_model(ctx, {"model_id": lib["id"], "check_health": True})
        runnable = info.get("runnable") or {}
        health = info.get("health") or {}
        dep_info = info.get("deployment") or {}
        ready = bool(runnable.get("runnable_now")) and (not dep_info or health.get("state") in (None, "ready"))
        return _ok(
            f"Model Library '{lib['name']}' is "
            + (f"ready (runnable as {runnable.get('model_id')})." if ready else "not deployed/ready yet."),
            model={
                "id": lib["id"],
                "name": lib["name"],
                "source": "library",
                "ready": ready,
                "deployable": bool(lib.get("deployable")),
                "runnable": runnable,
                "deployment": dep_info or None,
                "health": health or None,
                "active_deploy_job": info.get("active_deploy_job"),
            },
        )

    raise ToolError(unknown_model(raw_id))


def estimate_job_cost(ctx: ToolContext, args: dict) -> dict:
    from . import model_tools

    raw_id = str(args.get("model_id") or "")
    model = _model_def(raw_id)
    user = ctx.db.execute("SELECT credits FROM users WHERE id = %s", (ctx.user_id,)).fetchone()
    credits = int((dict(user) if user else {}).get("credits") or 0)

    if model:
        cost = 0
        return _ok(
            f"{cost} credits for one {model.get('short_name') or model.get('name')} job ({credits} available).",
            model={"id": model.get("id"), "name": model.get("name"), "source": "builtin",
                   "credit_cost": 0},
            cost=cost,
            credits_available=credits,
            affordable=True,
        )

    custom_m = model_tools.resolve_custom_model(ctx, raw_id, include_inactive=True)
    if custom_m:
        cost = custom_m["effective_credit_cost"]
        return _ok(
            f"{cost} credits for one {custom_m['model_name']} job ({credits} available; "
            f"{custom_m['runs_on'].get('label')}).",
            model={"id": custom_m["agent_model_id"], "name": custom_m["model_name"], "source": "custom",
                   "credit_cost": cost, "runs_on": custom_m["runs_on"]},
            cost=cost,
            credits_available=credits,
            affordable=credits >= cost or cost == 0,
        )

    raise ToolError(unknown_model(raw_id))


# ---------------------------------------------------------------------------
# sequence and structure helpers
# ---------------------------------------------------------------------------
def sequence_analysis(ctx: ToolContext, args: dict) -> dict:
    sequence = _sequence_arg(args)
    kind = _sequence_kind(args)
    valid, error = _validate_sequence(sequence, kind)
    if not valid:
        return _ok(f"Invalid {kind} sequence: {error}", valid=False, error=error, kind=kind)
    stats = sequence_utils.get_sequence_statistics(sequence, kind)
    extra: dict[str, Any] = {}
    if kind in ("dna", "rna"):
        extra["orfs"] = sequence_utils.find_orfs(sequence, _int(args.get("min_orf"), default=100) or 100)[:10]
    else:
        extra["protein_properties"] = sequence_utils.calculate_protein_properties(sequence)
    return _ok(
        f"Valid {kind} sequence, {len(sequence)} residues.",
        valid=True,
        kind=kind,
        length=len(sequence),
        statistics=stats,
        **extra,
    )


def translate_sequence(ctx: ToolContext, args: dict) -> dict:
    sequence = _sequence_arg(args)
    kind = _sequence_kind(args)
    if kind not in ("dna", "rna"):
        raise ToolError("Translation expects a DNA or RNA sequence.")
    frame = max(1, min(_int(args.get("reading_frame"), default=1) or 1, 3))
    protein = sequence_utils.translate(sequence, frame, kind)
    return _ok(
        f"Translated {kind} frame {frame}: {len(protein)} amino acids.",
        kind=kind,
        reading_frame=frame,
        protein=protein[:MAX_TEXT],
        length=len(protein),
    )


def reverse_complement(ctx: ToolContext, args: dict) -> dict:
    sequence = _sequence_arg(args)
    kind = _sequence_kind(args)
    if kind not in ("dna", "rna"):
        raise ToolError("Reverse complement expects a DNA or RNA sequence.")
    result = sequence_utils.reverse_complement(sequence, kind)
    return _ok(f"Reverse complement of {len(sequence)} bases.", sequence=result, kind=kind)


def find_orfs(ctx: ToolContext, args: dict) -> dict:
    sequence = _sequence_arg(args)
    kind = _sequence_kind(args)
    if kind not in ("dna", "rna"):
        raise ToolError("ORF search expects a DNA or RNA sequence.")
    minimum = max(30, min(_int(args.get("min_length"), default=100) or 100, 10000))
    orfs = sequence_utils.find_orfs(sequence, minimum, bool(args.get("include_nested")))
    return _ok(f"{len(orfs)} ORF(s) at least {minimum} bp.", orfs=orfs[:50], count=len(orfs))


def structure_summary(ctx: ToolContext, args: dict) -> dict:
    content, filename = _structure_text(ctx, args)
    upper = content[:2000].upper()
    fmt = "cif" if ("DATA_" in upper or "_ATOM_SITE." in upper) else "pdb"
    chains = model_io.parse_structure_sequences(content, fmt)
    ligands = model_io.extract_structure_ligands(content)
    atom_lines = sum(1 for line in content.splitlines() if line.startswith(("ATOM", "HETATM")))
    residues = set()
    models = 0
    for line in content.splitlines():
        if line.startswith("MODEL"):
            models += 1
        if line.startswith(("ATOM", "HETATM")) and len(line) >= 27:
            residues.add((line[21:22], line[22:27].strip()))
    resolution = None
    for line in content.splitlines()[:200]:
        if line.startswith("REMARK   2 RESOLUTION"):
            parts = line.split()
            for token in parts:
                try:
                    value = float(token)
                except ValueError:
                    continue
                if 0 < value < 20:
                    resolution = value
                    break
    return _ok(
        f"{fmt.upper()} structure: {len(chains)} chain(s), {len(residues)} residue(s), {len(ligands)} ligand(s).",
        format=fmt,
        filename=filename,
        chains=[
            {"id": chain.get("chain") or chain.get("id"), "length": len(chain.get("sequence") or ""),
             "sequence": (chain.get("sequence") or "")[:5000]}
            for chain in chains[:20]
        ],
        ligands=ligands[:50],
        atoms=atom_lines,
        residues=len(residues),
        models=models or 1,
        resolution=resolution,
    )


def extract_structure_sequence(ctx: ToolContext, args: dict) -> dict:
    summary = structure_summary(ctx, args)
    chains = summary.get("chains") or []
    if not chains:
        raise ToolError("No protein chain could be read from this structure.")
    return _ok(
        f"Extracted {len(chains)} chain sequence(s).",
        chains=chains,
        format=summary.get("format"),
    )


def structure_ligands(ctx: ToolContext, args: dict) -> dict:
    content, filename = _structure_text(ctx, args)
    ligands = model_io.extract_structure_ligands(content)
    return _ok(f"{len(ligands)} ligand residue(s).", ligands=ligands, filename=filename)


def validate_ligand(ctx: ToolContext, args: dict) -> dict:
    smiles = _text(args.get("smiles"), 2000)
    if not smiles:
        raise ToolError("Pass a SMILES string.")
    result: dict[str, Any] = {"smiles": smiles}
    try:
        from rdkit import Chem
        from rdkit.Chem import Descriptors, rdMolDescriptors

        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            return _ok("RDKit could not parse this SMILES.", valid=False, error="Invalid SMILES")
        result.update({
            "valid": True,
            "formula": rdMolDescriptors.CalcMolFormula(mol),
            "molecular_weight": round(float(Descriptors.MolWt(mol)), 2),
            "logp": round(float(Descriptors.MolLogP(mol)), 2),
            "h_donors": int(rdMolDescriptors.CalcNumHBD(mol)),
            "h_acceptors": int(rdMolDescriptors.CalcNumHBA(mol)),
            "rotatable_bonds": int(rdMolDescriptors.CalcNumRotatableBonds(mol)),
            "rings": int(rdMolDescriptors.CalcNumRings(mol)),
            "atoms": int(mol.GetNumAtoms()),
        })
        return _ok(f"Valid molecule, {result['formula']}, {result['molecular_weight']} Da.", **result)
    except ImportError:
        looks = model_io.looks_like_smiles(smiles, trusted=True)
        return _ok(
            "RDKit is not installed; only a basic SMILES check was possible.",
            valid=bool(looks),
            error=None if looks else "The string does not look like SMILES.",
            **result,
        )


# ---------------------------------------------------------------------------
# running a model
# ---------------------------------------------------------------------------
def _first_ligand_field(model: dict) -> str | None:
    for field in model.get("custom_fields") or []:
        if not isinstance(field, dict):
            continue
        name = str(field.get("name") or "")
        if name in ("ligand", "ligand_smiles", "smiles", "ligand_smiles_string"):
            return name
    return None


# ---------------------------------------------------------------------------
# following a job after the user confirmed it
# ---------------------------------------------------------------------------
JOB_DONE = {"completed", "complete", "succeeded", "success", "done", "finished"}
JOB_FAILED = {"failed", "error", "cancelled", "canceled", "timeout", "timed_out", "rejected"}
WAIT_DEFAULT_S = 240
WAIT_MAX_S = 900
WAIT_INTERVAL_S = 4.0


def _job_progress_fields(job: dict) -> dict[str, Any]:
    """Extract live progress (``pct``, ``label``, ``eta_s``, ``kind``, ``stage``) and ``message`` from a job row."""
    out: dict[str, Any] = {}
    raw_prog = job.get("progress")
    prog = None
    if isinstance(raw_prog, dict):
        prog = raw_prog
    elif isinstance(raw_prog, str) and raw_prog.strip():
        try:
            parsed = json.loads(raw_prog)
            if isinstance(parsed, dict):
                prog = parsed
        except (TypeError, ValueError):
            pass
    if prog:
        clean = {k: prog[k] for k in ("pct", "label", "eta_s", "kind", "stage") if prog.get(k) is not None}
        if clean:
            out["progress"] = clean
    msg = str(job.get("message") or "").strip()
    if msg:
        out["message"] = msg[:500]
    return out


def poll_job(ctx: ToolContext, args: dict) -> Iterator[dict | None]:
    """Watch a job until it finishes, fails, the timeout passes or the user stops the turn.

    Yields ``None`` between polls (the runner turns those into keep-alive pings) and
    finally the tool result dict.
    """
    from .concurrency import pause

    many = args.get("job_ids")
    if isinstance(many, str):
        many = [part for part in many.replace(",", " ").split() if part]
    many = [str(item).strip() for item in many if str(item).strip()] if isinstance(many, list) else []
    if len(many) > 1:
        yield from _poll_many(ctx, args, many)
        return
    if len(many) == 1 and not args.get("job_id"):
        args = {**args, "job_id": many[0]}
    job_ref = _job_ref(ctx, args)
    try:
        timeout = float(args.get("timeout_s") or WAIT_DEFAULT_S)
    except (TypeError, ValueError):
        timeout = WAIT_DEFAULT_S
    timeout = max(5.0, min(timeout, WAIT_MAX_S))
    should_stop = (ctx.extras or {}).get("should_stop") or (lambda: False)
    started = time.monotonic()
    job = _require_job(ctx, job_ref)
    while True:
        status = str(job.get("status") or "").strip().lower()
        if status in JOB_DONE or status in JOB_FAILED:
            break
        if time.monotonic() - started >= timeout or should_stop():
            break
        yield None
        pause(WAIT_INTERVAL_S)
        try:
            ctx.db.commit()  # end the read snapshot so the next query sees the worker's update
        except Exception:  # noqa: BLE001
            pass
        job = _require_job(ctx, job_ref)

    status = str(job.get("status") or "").strip().lower()
    waited = round(time.monotonic() - started, 1)
    project = _require_project(ctx, job.get("project_id"))
    artifacts = _job_artifacts(project, job) if status in JOB_DONE else []
    result: dict[str, Any] = {
        "job_id": job.get("job_id"),
        "model": job.get("model"),
        "status": status or "unknown",
        "finished": status in JOB_DONE,
        "failed": status in JOB_FAILED,
        "waited_s": waited,
        "artifacts": [
            {"name": item.get("name"), "size": item.get("size")} for item in artifacts[:30]
        ],
    }
    if status not in JOB_DONE:
        result.update(_job_progress_fields(job))
    if status in JOB_FAILED or not (status in JOB_DONE):
        try:
            rows = ctx.db.execute(
                "SELECT status, message, timestamp FROM job_logs WHERE job_id = %s "
                "ORDER BY timestamp DESC LIMIT 5",
                (str(job.get("job_id")),),
            ).fetchall()
            result["recent_log"] = [
                {"status": dict(row).get("status"), "message": str(dict(row).get("message") or "")[:500]}
                for row in reversed(rows)
            ]
        except Exception:  # noqa: BLE001
            ctx.db.rollback()
    if status in JOB_DONE:
        summary = (f"Job {job.get('job_id')} finished after {waited:.0f}s with {len(artifacts)} output file(s). "
                   "Next: summarize_job_result (or read_job_output) to report the result.")
    elif status in JOB_FAILED:
        summary = f"Job {job.get('job_id')} ended as {status}. See recent_log for the reason."
    elif should_stop():
        summary = f"Stopped waiting; job {job.get('job_id')} is still {status or 'pending'}."
    else:
        prog = result.get("progress") if isinstance(result.get("progress"), dict) else {}
        prog_bits = []
        if prog.get("label"):
            prog_bits.append(str(prog["label"]))
        if prog.get("pct") is not None:
            prog_bits.append(f"{int(prog['pct'])}%")
        if prog.get("eta_s"):
            prog_bits.append(f"~{max(1, int(prog['eta_s']) // 60)} min left")
        prog_note = f" ({', '.join(prog_bits)})" if prog_bits else (
            f" ({result['message'][:120]})" if result.get("message") else ""
        )
        summary = (f"Job {job.get('job_id')} is still {status or 'pending'}{prog_note} after {waited:.0f}s. "
                   "Tell the user it is running; call wait_for_job again later if they want to wait.")
    return_value = _ok(summary, **result)
    yield return_value


def _poll_many(ctx: ToolContext, args: dict, refs: list[str]) -> Iterator[dict | None]:
    """Wait for several jobs at once (a fan-out of designs); the result lists every job's state.

    ``failed`` stays false when only some jobs failed: the turn continues with the ones that finished.
    """
    from .concurrency import pause

    if len(refs) > 60:
        raise ToolError("Wait for at most 60 jobs at a time.")
    try:
        timeout = float(args.get("timeout_s") or WAIT_DEFAULT_S)
    except (TypeError, ValueError):
        timeout = WAIT_DEFAULT_S
    timeout = max(5.0, min(timeout, WAIT_MAX_S))
    should_stop = (ctx.extras or {}).get("should_stop") or (lambda: False)
    started = time.monotonic()
    jobs = [_require_job(ctx, ref) for ref in refs]

    def state(job: dict) -> str:
        return str(job.get("status") or "").strip().lower()

    while True:
        pending = [j for j in jobs if state(j) not in JOB_DONE and state(j) not in JOB_FAILED]
        if not pending or time.monotonic() - started >= timeout or should_stop():
            break
        yield None
        pause(WAIT_INTERVAL_S)
        try:
            ctx.db.commit()
        except Exception:  # noqa: BLE001
            pass
        jobs = [_require_job(ctx, ref) for ref in refs]

    rows: list[dict[str, Any]] = []
    for job in jobs:
        status = state(job)
        row: dict[str, Any] = {"job_id": job.get("job_id"), "name": job.get("name"), "model": job.get("model"),
                               "status": status or "unknown", "finished": status in JOB_DONE,
                               "failed": status in JOB_FAILED}
        if status in JOB_DONE:
            project = _require_project(ctx, job.get("project_id"))
            row["artifacts"] = [item.get("name") for item in _job_artifacts(project, job)[:12]]
        elif status in JOB_FAILED:
            try:
                logs = ctx.db.execute(
                    "SELECT message FROM job_logs WHERE job_id = %s ORDER BY timestamp DESC LIMIT 1",
                    (str(job.get("job_id")),),
                ).fetchall()
                row["reason"] = str(dict(logs[0]).get("message") or job.get("message") or "")[:300] if logs \
                    else str(job.get("message") or "")[:300]
            except Exception:  # noqa: BLE001
                ctx.db.rollback()
        else:
            row.update(_job_progress_fields(job))
        rows.append(row)
    done = sum(1 for r in rows if r["finished"])
    bad = sum(1 for r in rows if r["failed"])
    waiting = len(rows) - done - bad
    waited = round(time.monotonic() - started, 1)
    if waiting == 0:
        summary = (f"All {len(rows)} jobs ended after {waited:.0f}s: {done} finished, {bad} failed. "
                   "Next: job_scores to rank them" + (", and look at the failed ones' reasons." if bad else "."))
    elif should_stop():
        summary = f"Stopped waiting: {done} finished, {bad} failed, {waiting} still running."
    else:
        summary = (f"{done} finished, {bad} failed, {waiting} still running after {waited:.0f}s. Tell the user, "
                   "or call wait_for_job again with the unfinished job_ids.")
    yield _ok(summary, jobs=rows, finished=waiting == 0, finished_count=done, failed_count=bad,
              running_count=waiting, failed=False, waited_s=waited,
              unfinished=[r["job_id"] for r in rows if not r["finished"] and not r["failed"]])


def wait_for_job(ctx: ToolContext, args: dict) -> dict:
    """Blocking form of :func:`poll_job` (tool test page, subagents)."""
    result: dict = {}
    for item in poll_job(ctx, args):
        if isinstance(item, dict):
            result = item
    return result


def propose_job(ctx: ToolContext, args: dict) -> dict:
    from . import model_tools

    raw_model_id = str(args.get("model_id") or "")
    model = _model_def(raw_model_id)
    if not model:
        custom = model_tools.resolve_custom_model(ctx, raw_model_id, include_inactive=True)
        if custom:
            return model_tools.build_custom_model_proposal(ctx, custom, args)
        lib = model_tools.resolve_library_model(raw_model_id)
        if lib:
            raise ToolError(
                f"'{lib['name']}' is in the Model Library (id '{lib['id']}') but is not deployed yet. "
                "Inspect it with get_library_model; an administrator can deploy it via deploy_library_model "
                "or Server Settings → Model Library."
            )
        raise ToolError(unknown_model(raw_model_id))
    if model.get("retired") or model.get("is_active") is False or not model.get("available", True):
        raise ToolError(
            f"{model.get('short_name') or model.get('name')} is not active. "
            f"{model.get('offline_reason') or ''}".strip()
        )
    project = _require_project(ctx, _project_id(ctx, args))
    sequence = str(args.get("sequence") or "").strip()
    if sequence.startswith(">"):
        records = model_io.parse_fasta(sequence)
        if records:
            sequence = records[0].get("sequence") or ""
    sequence = "".join(sequence.split())[:MAX_SEQUENCE]
    file_id = _file_ref(ctx, args, required=False)
    custom = args.get("custom_params") if isinstance(args.get("custom_params"), dict) else {}
    custom = {str(key): value for key, value in list(custom.items())[:40]}

    modes = set(model.get("input_modes") or [])
    needs_sequence = "sequence" in modes
    needs_file = bool({"file", "pdb"} & modes)
    if needs_sequence and not sequence and file_id is None:
        raise ToolError("This model needs a sequence. Pass sequence, or a FASTA file_id.")
    if needs_file and file_id is None and not sequence:
        raise ToolError(
            "This model needs a structure/ligand file. Pass file_id from the project."
        )
    if sequence:
        kind = _sequence_kind(args, model)
        valid, error = _validate_sequence(sequence, kind)
        if not valid:
            raise ToolError(f"The {kind} sequence is invalid: {error}")
    if file_id is not None:
        row = _require_file(ctx, file_id)
        extension = os.path.splitext(row.get("name") or "")[1].lower()
        if extension and extension not in TEXT_EXTENSIONS | {".pdb", ".cif", ".mmcif"}:
            raise ToolError(f"{extension} is not a supported input format for this model.")

    ligand = _text(args.get("ligand_smiles"), 2000)
    if ligand:
        field = _first_ligand_field(model)
        if not field:
            raise ToolError("This model has no ligand field. Check its input schema.")
        custom[field] = ligand

    if not custom:
        defaults = {
            field.get("name"): field.get("default")
            for field in model.get("custom_fields") or []
            if isinstance(field, dict) and field.get("default") is not None
        }
        custom = defaults

    required = [
        field.get("name")
        for field in model.get("custom_fields") or []
        if isinstance(field, dict) and field.get("required")
        and field.get("name") not in ("sequence", "input_file", "file")
        and field.get("default") is None
    ]
    missing = [name for name in required if name and name not in custom]
    if missing:
        raise ToolError("The model needs these fields first: " + ", ".join(missing))

    name = _text(args.get("name"), 120) or f"{model.get('short_name') or model.get('name')} run"
    duplicates = []
    try:
        rows = ctx.db.execute(
            "SELECT job_id, name, status, sequence, created_at FROM jobs "
            "WHERE project_id = %s AND model = %s AND creator_id = %s "
            "ORDER BY created_at DESC LIMIT 20",
            (project["id"], model.get("id"), ctx.user_id),
        ).fetchall()
        for row in rows:
            item = dict(row)
            if str(item.get("status") or "").lower() in ("failed", "cancelled", "canceled"):
                continue
            if sequence and str(item.get("sequence") or "") == sequence:
                duplicates.append({
                    "job_id": item.get("job_id"),
                    "name": item.get("name"),
                    "status": item.get("status"),
                    "created_at": item.get("created_at"),
                })
            if len(duplicates) >= 3:
                break
    except Exception:
        duplicates = []

    draft = {
        "model": model.get("id"),
        "project_id": project["id"],
        "name": name,
        "sequence": sequence,
        "custom_params": custom,
    }
    files = []
    if file_id is not None:
        draft["file_id"] = file_id
        row = _require_file(ctx, file_id)
        files.append({"id": row.get("id"), "name": row.get("name"), "size": row.get("size"), "role": "input"})
    input_summary = (
        f"{len(sequence)} residues" if sequence
        else f"file #{file_id}"
    )
    runs_on = None
    provider_warning = ""
    try:
        from ..helpers.model_location import resolve_run_location
        from ..helpers.model_providers import resolve_nvidia_api_key

        runs_on = resolve_run_location(model)
        if (runs_on or {}).get("kind") == "cloud" and not resolve_nvidia_api_key(user_id=ctx.user_id, db=ctx.db):
            provider_warning = (
                "This model is currently routed to NVIDIA NIM cloud, but no NVIDIA API key is configured. "
                "Add a key under Server Settings → API keys or deploy a self-hosted container in Model Library."
            )
    except Exception:  # noqa: BLE001
        pass

    action = {
        "type": "confirm_job",
        "draft": draft,
        "model_name": model.get("short_name") or model.get("name"),
        "project_name": project["name"],
        "input_summary": input_summary,
        "files": files,
        "duplicates": duplicates,
        "runs_on": runs_on,
    }
    if duplicates:
        action["warning"] = "A matching job already exists. Auto-run is paused; confirm manually if you really want another copy."
    elif provider_warning:
        action["warning"] = provider_warning
    from . import autonomy

    if (ctx.chat_id and not duplicates
            and autonomy.may_auto_submit(ctx, str(model.get("id") or ""), custom, runs_on)):
        from . import jobtokens
        action["auto"] = True
        action["auto_token"] = jobtokens.issue(ctx.user_id, ctx.chat_id, draft)
    summary = (
        f"Ready to run {model.get('short_name') or model.get('name')} on {input_summary} "
        f"in \"{project['name']}\". "
        + ("Auto-run is enabled; the job will be submitted now." if action.get("auto") else "The user must confirm.")
        + (" A matching job already exists; auto-run is paused." if duplicates else "")
        + (f" Note: {provider_warning}" if provider_warning else "")
    )
    return _ok(
        summary,
        client_action=action,
        draft=draft,
        files=files,
        duplicates=duplicates,
        runs_on=runs_on,
    )


def propose_pipeline(ctx: ToolContext, args: dict) -> dict:
    from . import model_tools

    goal = _text(args.get("goal"), 200).lower()
    if not goal:
        raise ToolError("Describe the goal, for example 'fold then dock', 'pocket then dock', or 'design sequences'.")
    active = [
        model for model in sorted(filter_models(ctx.db, ctx.user_id, [dict(m) for m in Config.SUPPORTED_MODELS]),
                                  key=order_rank)
        if model.get("is_active") and not model.get("retired") and model.get("available", True)
    ]
    by_task: dict[str, list[dict]] = {}
    for model in active:
        by_task.setdefault(str(model.get("task") or ""), []).append(model)

    customs = model_tools.accessible_custom_models(ctx, include_inactive=False)
    custom_by_lib = {cm["library_id"]: cm for cm in customs if cm.get("library_id")}

    def _custom_stage(cm: dict) -> dict:
        return {
            "id": cm["agent_model_id"],
            "name": cm["model_name"],
            "short_name": cm["model_name"],
            "task": f"self-hosted:{cm.get('library_id') or 'custom'}",
            "output_extension": cm["output_format"],
            "credit_cost": cm["effective_credit_cost"],
            "accepts": _custom_accepts_kinds(cm.get("input_schema") or []),
            "source": "custom",
        }

    stages: list[dict] = []
    if any(word in goal for word in ("pocket", "p2rank")):
        if "p2rank" in custom_by_lib:
            stages.append(_custom_stage(custom_by_lib["p2rank"]))
    if any(word in goal for word in ("dock", "docking", "ligand", "binding")):
        if "fold" in goal or "structure" in goal:
            folding = (by_task.get("protein_folding") or by_task.get("structure_prediction")
                       or by_task.get("protein_complex_folding") or [])
            if folding:
                stages.append(folding[0])
            elif "omegafold" in custom_by_lib:
                stages.append(_custom_stage(custom_by_lib["omegafold"]))
        if "gnina" in custom_by_lib and "gnina" in goal:
            stages.append(_custom_stage(custom_by_lib["gnina"]))
        else:
            candidates = by_task.get("molecular_docking") or by_task.get("fold_and_dock") or []
            if candidates:
                stages.append(candidates[0])
            elif "gnina" in custom_by_lib:
                stages.append(_custom_stage(custom_by_lib["gnina"]))
    elif any(word in goal for word in ("stability", "ddg", "thermompnn", "mutagenesis", "ssm", "stabiliz")):
        if "thermompnn" in custom_by_lib:
            stages.append(_custom_stage(custom_by_lib["thermompnn"]))
    elif any(word in goal for word in ("ensemble", "dynamics", "conformation", "conformational", "equilibrium", "bioemu")):
        if "bioemu2" in custom_by_lib:
            stages.append(_custom_stage(custom_by_lib["bioemu2"]))
    elif any(word in goal for word in ("design", "backbone", "sequence design", "binder")):
        if "backbone" in goal or "binder" in goal or "rfdiffusion" in goal:
            rfd = [m for m in by_task.get("protein_design", []) if "rfdiffusion" in str(m.get("id")) or m.get("id") == "type-12"]
            stages.extend(rfd[:1])
        if ("ligand" in goal or "metal" in goal) and "ligandmpnn" in custom_by_lib:
            stages.append(_custom_stage(custom_by_lib["ligandmpnn"]))
        else:
            mpnn = [m for m in by_task.get("protein_design", []) if "proteinmpnn" in str(m.get("id")) or m.get("id") == "type-4"]
            stages.extend(mpnn[:1] or by_task.get("protein_design", [])[:1])
        if any(word in goal for word in ("validate", "fold", "complex", "binder")):
            folding = by_task.get("protein_complex_folding") or by_task.get("structure_prediction") or []
            if folding:
                stages.append(folding[0])
            elif "chai1" in custom_by_lib:
                stages.append(_custom_stage(custom_by_lib["chai1"]))
    elif any(word in goal for word in ("search", "homolog", "foldseek", "3di")):
        if "prostt5" in custom_by_lib:
            stages.append(_custom_stage(custom_by_lib["prostt5"]))
        if "foldseek" in custom_by_lib:
            stages.append(_custom_stage(custom_by_lib["foldseek"]))
    elif any(word in goal for word in ("embed", "embedding", "vector")):
        for lib_id in ("amplify", "esm2", "prott5", "chemberta", "dnabert2", "nucleotide-transformer"):
            if lib_id in custom_by_lib:
                stages.append(_custom_stage(custom_by_lib[lib_id]))
                break
    elif any(word in goal for word in ("dna", "gene", "genome")):
        stages.extend((by_task.get("dna_generation") or by_task.get("dna_sequence_generation") or [])[:1])
    elif any(word in goal for word in ("admet", "toxicity", "tox", "physchem", "druglike", "drug-like", "herg", "dili", "ames", "bbb")):
        if "admet-ai" in custom_by_lib:
            stages.append(_custom_stage(custom_by_lib["admet-ai"]))
    elif any(word in goal for word in ("molecule", "smiles", "compound", "ligand generation", "reinvent", "linker", "r-group", "mol2mol")):
        if "reinvent4" in custom_by_lib:
            stages.append(_custom_stage(custom_by_lib["reinvent4"]))
        else:
            stages.extend((by_task.get("molecule_generation") or [])[:2])
        if "admet-ai" in custom_by_lib:
            stages.append(_custom_stage(custom_by_lib["admet-ai"]))
    else:
        folding = by_task.get("protein_folding") or by_task.get("structure_prediction") or by_task.get("protein_complex_folding") or []
        if folding:
            stages.append(folding[0])
        elif "omegafold" in custom_by_lib:
            stages.append(_custom_stage(custom_by_lib["omegafold"]))

    if not stages:
        raise ToolError("No active or deployed model matches that goal. Check list_model_library for deployable models.")
    out = []
    for index, model in enumerate(stages, 1):
        out.append({
            "stage": index,
            "model_id": model.get("id"),
            "name": model.get("short_name") or model.get("name"),
            "source": model.get("source") or "builtin",
            "task": model.get("task"),
            "accepts": model.get("accepts") if "accepts" in model else list(model_io.MODEL_INPUT_KINDS.get(model.get("id"), ())),
            "output_extension": model.get("output_extension"),
        })
    return _ok(
        f"Suggested {len(out)}-stage pipeline. Propose each stage with propose_job or run from the wizard; nothing is queued yet.",
        goal=goal,
        stages=out,
        note="Pipelines are user-confirmed. Use ws_import_job_output after a stage to get a project file_id for the next stage.",
    )


def _quick_mean_plddt(content: str, fmt: str) -> float | None:
    vals: list[float] = []
    seen: set[tuple[str, int]] = set()
    if fmt == "pdb":
        for line in content.splitlines():
            if line.startswith("ATOM  ") and len(line) >= 66 and line[12:16].strip() == "CA":
                try:
                    cid = line[21:22].strip() or "A"
                    rseq = int(line[22:26].strip())
                    bfac = float(line[60:66].strip())
                except ValueError:
                    continue
                if (cid, rseq) not in seen:
                    seen.add((cid, rseq))
                    vals.append(bfac * 100.0 if 0.0 < bfac <= 1.0 else bfac)
    elif "_atom_site." in content:
        for line in content.splitlines():
            if line.startswith("ATOM "):
                parts = line.split()
                if len(parts) >= 15 and parts[3] == "CA":
                    try:
                        bfac = float(parts[14])
                    except ValueError:
                        continue
                    vals.append(bfac * 100.0 if 0.0 < bfac <= 1.0 else bfac)
    return round(sum(vals) / len(vals), 2) if vals else None


def _summarize_json_artifact(data: Any) -> dict:
    if isinstance(data, dict):
        out: dict[str, Any] = {"keys": list(data.keys())[:25]}
        # Confidence / affinity metrics (Boltz-2, OpenFold3, Chai-1, DiffDock, etc.)
        for k in (
            "confidence_score", "ptm", "iptm", "complex_plddt", "complex_iplddt",
            "affinity_pred_value", "affinity_probability_binary", "ranking_score",
            "mean_plddt", "plddt", "scores", "format", "latency_ms",
        ):
            if k in data:
                val = data[k]
                out[k] = val[:10] if isinstance(val, list) else val
        # Pockets (P2Rank)
        if isinstance(data.get("pockets"), list):
            out["pocket_count"] = len(data["pockets"])
            out["top_pockets"] = data["pockets"][:5]
        # Foldseek hits
        if isinstance(data.get("hits"), list):
            out["hit_count"] = len(data["hits"])
            out["top_hits"] = data["hits"][:8]
        # Embeddings (ESM-2, ProtT5, ChemBERTa, DNABERT-2, Nucleotide Transformer)
        for ek in ("embeddings", "embedding"):
            if ek in data and isinstance(data[ek], list):
                emb = data[ek]
                if emb and isinstance(emb[0], list):
                    out["embedding_shape"] = [len(emb), len(emb[0])]
                else:
                    out["embedding_dim"] = len(emb)
        return out
    if isinstance(data, list):
        return {"list_length": len(data), "sample": data[:3]}
    return {"preview": str(data)[:400]}


def summarize_job_result(ctx: ToolContext, args: dict) -> dict:
    from ..helpers.models import get_supported_model_name

    job = _require_job(ctx, _job_ref(ctx, args))
    project = _require_project(ctx, job.get("project_id"))
    artifacts = _job_artifacts(project, job)
    model_name = get_supported_model_name(job.get("model"), db=ctx.db)
    summary: dict[str, Any] = {
        "job_id": job.get("job_id"),
        "name": job.get("name"),
        "model": job.get("model"),
        "model_name": model_name,
        "status": job.get("status"),
        "execution_time": job.get("execution_time"),
        "artifacts": [{"name": item["name"], "size": item["size"]} for item in artifacts],
    }
    raw_msg = job.get("message")
    if raw_msg:
        try:
            parsed_msg = json.loads(raw_msg) if isinstance(raw_msg, str) else raw_msg
            if isinstance(parsed_msg, dict):
                summary["metrics"] = _summarize_json_artifact(parsed_msg)
            else:
                summary["message"] = str(raw_msg)[:600]
        except (TypeError, ValueError):
            summary["message"] = str(raw_msg)[:600]

    for artifact in artifacts:
        extension = os.path.splitext(artifact["name"])[1].lower()
        if extension in (".pdb", ".cif", ".mmcif") and "structure" not in summary:
            try:
                content, _ = _read_text(artifact["path"], MAX_STRUCTURE_TEXT)
                fmt = "cif" if extension != ".pdb" else "pdb"
                chains = model_io.parse_structure_sequences(content, fmt)
                summary["structure"] = {
                    "file": artifact["name"],
                    "format": fmt,
                    "mean_plddt": _quick_mean_plddt(content, fmt),
                    "chains": [{"id": chain.get("chain") or chain.get("id"),
                                "length": len(chain.get("sequence") or "")} for chain in chains],
                    "ligands": model_io.extract_structure_ligands(content)[:20],
                }
            except Exception:
                pass
        elif extension in (".fasta", ".fa", ".faa") and "sequences" not in summary:
            try:
                content, _ = _read_text(artifact["path"], MAX_TEXT)
                records = model_io.parse_fasta(content)
                summary["sequences"] = [
                    {"name": record.get("name"), "length": len(record.get("sequence") or "")}
                    for record in records[:20]
                ]
                summary["sequence_count"] = len(records)
            except Exception:
                pass
        elif extension in (".sdf", ".mol", ".mol2") and "docking_poses" not in summary:
            try:
                content, _ = _read_text(artifact["path"], MAX_TEXT * 4)
                poses = content.count("$$$$") or (1 if content.strip() else 0)
                scores = []
                lines = content.splitlines()
                for idx, ln in enumerate(lines):
                    if ln.startswith("> <") and idx + 1 < len(lines):
                        prop = ln[3:].split(">", 1)[0].strip()
                        if any(k in prop.lower() for k in ("score", "cnn", "affinity", "confidence", "vina", "energy")):
                            scores.append({prop: lines[idx + 1].strip()})
                            if len(scores) >= 15:
                                break
                summary["docking_poses"] = {"file": artifact["name"], "pose_count": poses, "scores": scores}
            except Exception:
                pass
        elif extension == ".json" and "json_summary" not in summary:
            try:
                content, _ = _read_text(artifact["path"], MAX_TEXT * 2)
                parsed = json.loads(content)
                summary["json_summary"] = {"file": artifact["name"], **_summarize_json_artifact(parsed)}
            except Exception:
                pass
    return _ok(f"Result summary for {job.get('job_id')} ({model_name}, {job.get('status')}).", **summary)



# ---------------------------------------------------------------------------
# live 3D / sequence context
# ---------------------------------------------------------------------------
def _viewer_or_error(ctx: ToolContext) -> dict:
    item = boundary.viewer(ctx)
    if not item:
        raise ToolError(
            "No live 3D/sequence snapshot is attached. Open a structure in the viewer or the project "
            "visualizer, then ask again."
        )
    return item


def get_viewer_context(ctx: ToolContext, args: dict) -> dict:
    item = _viewer_or_error(ctx)
    summary = boundary.viewer_summary(ctx)
    return _ok(
        "Live viewer snapshot: "
        + (summary.get("name") or "structure")
        + (f" · {len(summary.get('selection') or [])} selected residue(s)" if summary.get("selection") else ""),
        viewer=summary,
        analysis=item.get("analysis") or {},
        sequence_chains=[
            {"chain": chain.get("chain"), "length": len(chain.get("sequence") or "")}
            for chain in item.get("chains") or []
        ],
    )


def read_viewer_structure(ctx: ToolContext, args: dict) -> dict:
    item = _viewer_or_error(ctx)
    text = item.get("structure_text") or ""
    if not text:
        raise ToolError("The viewer snapshot has no structure text.")
    max_chars = max(1000, min(_int(args.get("max_chars"), default=24000) or 24000, 200000))
    return _ok(
        f"Read the live structure ({len(text)} characters).",
        name=item.get("name") or "",
        format=item.get("format") or "pdb",
        content=text[:max_chars],
        truncated=len(text) > max_chars,
    )


def viewer_sequence(ctx: ToolContext, args: dict) -> dict:
    item = _viewer_or_error(ctx)
    chains = item.get("chains") or []
    if not chains:
        raise ToolError("The snapshot has no extracted sequence.")
    return _ok(
        f"{len(chains)} chain sequence(s) from the live viewer.",
        chains=[
            {"chain": chain.get("chain"), "length": len(chain.get("sequence") or ""),
             "sequence": chain.get("sequence") or ""}
            for chain in chains
        ],
    )


def viewer_selection(ctx: ToolContext, args: dict) -> dict:
    item = _viewer_or_error(ctx)
    selection = item.get("selection") or []
    if not selection and not item.get("ligand"):
        raise ToolError("Nothing is selected in the viewer. Select residues or a ligand first.")
    return _ok(
        f"{len(selection)} selected residue(s)"
        + (f", ligand {item.get('ligand')}" if item.get("ligand") else "") + ".",
        selection=selection,
        ligand=item.get("ligand") or "",
        name=item.get("name") or "",
    )


def find_in_viewer_structure(ctx: ToolContext, args: dict) -> dict:
    item = _viewer_or_error(ctx)
    motif = _text(args.get("motif") or args.get("query"), 120).upper()
    if not motif:
        raise ToolError("Pass a motif or sequence pattern.")
    hits = []
    for chain in item.get("chains") or []:
        sequence = (chain.get("sequence") or "").upper()
        start = 0
        while True:
            index = sequence.find(motif, start)
            if index < 0:
                break
            hits.append({"chain": chain.get("chain"), "start": index + 1, "end": index + len(motif)})
            start = index + 1
            if len(hits) >= 100:
                break
        if len(hits) >= 100:
            break
    return _ok(
        f"{len(hits)} match(es) for {motif} in the live structure.",
        motif=motif,
        hits=hits,
        chains=[{"chain": chain.get("chain"), "length": len(chain.get("sequence") or "")}
                for chain in item.get("chains") or []],
    )


# ---------------------------------------------------------------------------
# Deep 3D analysis, protein-ligand interactions, RMSD, job comparison & ADMET
# ---------------------------------------------------------------------------
def _structure_from_source(ctx: ToolContext, args: dict, *, suffix: str = "") -> tuple[str, str, str]:
    """Load ``(content, source_name, fmt)`` from viewer, job_id, file_id, or inline text."""
    use_viewer = bool(args.get("use_viewer" + suffix))
    if use_viewer:
        item = boundary.viewer(ctx)
        if not item or not item.get("structure_text"):
            raise ToolError("No structure is currently attached in the 3D viewer.")
        content = str(item.get("structure_text") or "")
        source_name = str(item.get("name") or "viewer_structure.pdb")
    else:
        sub = {
            "structure": args.get("structure" + suffix),
            "pdb_text": args.get("pdb_text" + suffix),
            "filename": args.get("filename" + suffix),
            "job_id": args.get("job_id" + suffix),
            "file_id": args.get("file_id" + suffix),
        }
        content, source_name = _structure_text(ctx, sub)
    head = content[:2000].upper()
    fmt = "cif" if ("DATA_" in head or "_ATOM_SITE." in head or source_name.lower().endswith((".cif", ".mmcif"))) else "pdb"
    return content, source_name, fmt


def analyze_structure_deep(ctx: ToolContext, args: dict) -> dict:
    """Run deep structural analysis: pockets, surface chemistry, domains, flexibility and quaternary interfaces."""
    from ..helpers.structure_analysis import StructureAnalyzer

    content, source_name, fmt = _structure_from_source(ctx, args)
    result = StructureAnalyzer.deep_analysis(content)
    if not isinstance(result, dict) or not result.get("success", True):
        raise ToolError(str((result or {}).get("error") or "Deep structure analysis failed."))
    # Strip bulky per-residue overlay map to keep context crisp
    trimmed = {k: v for k, v in result.items() if k != "residue_map"}
    if isinstance(trimmed.get("pockets"), list):
        trimmed["pockets"] = trimmed["pockets"][:10]
    if isinstance(trimmed.get("domains"), list):
        trimmed["domains"] = trimmed["domains"][:12]
    pockets_n = len(trimmed.get("pockets") or [])
    domains_n = len(trimmed.get("domains") or [])
    return _ok(
        f"Deep structure analysis of {source_name} ({fmt.upper()}): {pockets_n} pocket(s), {domains_n} domain(s).",
        source=source_name,
        format=fmt,
        **trimmed,
    )


def analyze_protein_ligand_interactions(ctx: ToolContext, args: dict) -> dict:
    """Detect PLIP-style protein-ligand interactions (H-bonds, hydrophobic, salt bridges, pi-stacking, halogen, cation-pi, metals, waters)."""
    from ..helpers import interaction_analysis, ligand_split

    prot_text, source_name, prot_fmt = _structure_from_source(ctx, args)
    lig_text = str(args.get("ligand_text") or "").strip()
    lig_fmt = str(args.get("ligand_format") or "sdf").strip().lower()
    lig_label = ""

    lig_file_id = _int(args.get("ligand_file_id"), default=None)
    if lig_file_id is not None:
        frow = _require_file(ctx, lig_file_id)
        path = resolve_file_path(frow.get("path") or "")
        if not path:
            raise ToolError("The selected ligand file is not available on disk.")
        lig_text, _ = _read_text(path, MAX_TEXT * 4)
        ext = os.path.splitext(frow.get("name") or "")[1].lower().lstrip(".")
        lig_fmt = ext if ext in ("sdf", "mol", "mol2", "pdb") else "sdf"
        lig_label = frow.get("name") or f"file #{lig_file_id}"
    elif not lig_text:
        # Auto-extract embedded ligand HETATM from the complex (Boltz-2 / OpenFold3 / PDB complex)
        selector = {}
        if args.get("ligand_resname"):
            selector["resname"] = str(args["ligand_resname"]).strip()
        if args.get("ligand_chain"):
            selector["chain"] = str(args["ligand_chain"]).strip()
        if args.get("ligand_resnum") not in (None, ""):
            selector["resnum"] = str(args["ligand_resnum"]).strip()
        ligands_found = ligand_split.list_ligand_residues(prot_text, prot_fmt)
        if not ligands_found:
            raise ToolError(
                "No non-solvent ligand found embedded in this structure. Pass ligand_file_id or ligand_text (3D SDF/MOL)."
            )
        if not selector and len(ligands_found) > 1:
            first = ligands_found[0]
            selector = {"chain": first.get("chain"), "resnum": first.get("resnum"), "resname": first.get("resname")}
        lig_text = ligand_split.extract_ligand_sdf(prot_text, prot_fmt, selector or None) or ""
        lig_fmt = "sdf"
        if selector:
            lig_label = f"{selector.get('chain', '')}:{selector.get('resnum', '')}:{selector.get('resname', '')}".strip(":")
        else:
            first = ligands_found[0]
            lig_label = f"{first.get('chain', '')}:{first.get('resnum', '')}:{first.get('resname', '')}".strip(":")
        if not lig_text:
            raise ToolError("Could not extract a 3D ligand SDF from this structure.")

    cutoff = float(args.get("distance_cutoff") or 5.0)
    cutoff = max(2.0, min(cutoff, 8.0))
    try:
        res = interaction_analysis.analyze_interactions(prot_text, prot_fmt, lig_text, lig_fmt, distance_cutoff=cutoff)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Interaction analysis failed: {exc}") from exc

    interactions = res.get("interactions") or []
    counts = res.get("counts") or {}
    # Aggregate key contacting residues for crisp scientific reporting
    by_residue: dict[str, list[str]] = {}
    for item in interactions:
        p = item.get("protein") or {}
        label = f"{p.get('chain', '')}:{p.get('resname', '')}{p.get('resnum', '')}"
        itype = str(item.get("type") or "contact")
        if itype not in by_residue.setdefault(label, []):
            by_residue[label].append(itype)
    contact_residues = [{"residue": k, "types": v} for k, v in sorted(by_residue.items())][:30]
    return _ok(
        f"Found {len(interactions)} interaction(s) for {source_name}"
        + (f" (ligand {lig_label})" if lig_label else "") + f": {counts}.",
        source=source_name,
        ligand=lig_label or lig_fmt,
        counts=counts,
        total_interactions=len(interactions),
        contact_residues=contact_residues,
        interactions=interactions[:80],
    )


def compare_structures_rmsd(ctx: ToolContext, args: dict) -> dict:
    """Superimpose two PDB/mmCIF structures on C-alpha atoms and compute global + regional RMSD (Å)."""
    from Bio import PDB
    from Bio.PDB import Superimposer
    from Bio.PDB.MMCIFParser import MMCIFParser
    import numpy as np

    content_a, name_a, fmt_a = _structure_from_source(ctx, args, suffix="_a")
    content_b, name_b, fmt_b = _structure_from_source(ctx, args, suffix="_b")
    chain_a = str(args.get("chain_a") or "").strip()
    chain_b = str(args.get("chain_b") or "").strip()

    def _ca_atoms(content: str, fmt: str, wanted_chain: str):
        suffix = ".cif" if fmt == "cif" else ".pdb"
        tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False, mode="w", encoding="utf-8")
        try:
            tmp.write(content)
            tmp.close()
            parser = MMCIFParser(QUIET=True) if fmt == "cif" else PDB.PDBParser(QUIET=True)
            struct = parser.get_structure("s", tmp.name)
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
        atoms = []
        meta = []
        models = list(struct.get_models())
        if not models:
            return atoms, meta
        for chain in models[0]:
            if wanted_chain and chain.id != wanted_chain:
                continue
            for res in chain:
                if res.id[0] == " " and "CA" in res:
                    atoms.append(res["CA"])
                    meta.append((chain.id, res.id[1], res.resname))
        return atoms, meta

    atoms_a, meta_a = _ca_atoms(content_a, fmt_a, chain_a)
    atoms_b, meta_b = _ca_atoms(content_b, fmt_b, chain_b)
    if not atoms_a or not atoms_b:
        raise ToolError("Could not extract C-alpha atoms from one or both structures.")
    n = min(len(atoms_a), len(atoms_b))
    sup = Superimposer()
    sup.set_atoms(atoms_b[:n], atoms_a[:n])
    sup.apply(atoms_a[:n])
    rmsd = round(float(sup.rms), 3)
    dists = [
        {
            "index": i + 1,
            "chain_a": meta_a[i][0],
            "res_a": f"{meta_a[i][2]}{meta_a[i][1]}",
            "chain_b": meta_b[i][0],
            "res_b": f"{meta_b[i][2]}{meta_b[i][1]}",
            "rmsd_A": round(float(np.linalg.norm(atoms_a[i].coord - atoms_b[i].coord)), 3),
        }
        for i in range(n)
    ]
    vals = sorted(d["rmsd_A"] for d in dists)
    top_deviations = sorted(dists, key=lambda d: d["rmsd_A"], reverse=True)[:12]
    return _ok(
        f"C-alpha RMSD between {name_a} and {name_b}: {rmsd} Å over {n} residues.",
        structure_a=name_a,
        structure_b=name_b,
        aligned_ca_atoms=n,
        length_a=len(atoms_a),
        length_b=len(atoms_b),
        global_rmsd_A=rmsd,
        median_ca_deviation_A=vals[n // 2],
        max_ca_deviation_A=vals[-1],
        top_deviations=top_deviations,
    )


def compare_jobs(ctx: ToolContext, args: dict) -> dict:
    """Compare 2 to 6 jobs side-by-side (model, status, runtime, cost, artifacts, chains, pLDDT, ligands)."""
    raw_ids = args.get("job_ids")
    if isinstance(raw_ids, str):
        raw_ids = [p.strip() for p in raw_ids.split(",") if p.strip()]
    if not isinstance(raw_ids, list) or len(raw_ids) < 2:
        raise ToolError('Parameter "job_ids" must contain 2 to 6 job ids.')
    rows = []
    for jid in raw_ids[:6]:
        try:
            s = summarize_job_result(ctx, {"job_id": str(jid)})
            rows.append({
                "job_id": s.get("job_id"),
                "name": s.get("name"),
                "model": s.get("model"),
                "model_name": s.get("model_name"),
                "status": s.get("status"),
                "execution_time": s.get("execution_time"),
                "artifact_count": len(s.get("artifacts") or []),
                "structure": s.get("structure"),
                "sequence_count": s.get("sequence_count"),
                "docking_poses": s.get("docking_poses"),
                "metrics": s.get("metrics") or s.get("json_summary"),
            })
        except ToolError as exc:
            rows.append({"job_id": str(jid), "error": str(exc)})
    return _ok(f"Compared {len(rows)} job(s).", jobs=rows)


def admet_lipinski_profile(ctx: ToolContext, args: dict) -> dict:
    """Profile one or more SMILES molecules with RDKit (Lipinski, Veber, TPSA, QED, structural alerts)."""
    raw_list = args.get("smiles_list")
    if isinstance(raw_list, list):
        candidates = [str(s).strip() for s in raw_list if str(s).strip()]
    else:
        single = str(args.get("smiles") or "").strip()
        candidates = [s.strip() for s in single.splitlines() if s.strip()]
    if not candidates:
        raise ToolError("Provide 'smiles' or 'smiles_list' with at least one SMILES string.")

    try:
        from rdkit import Chem
        from rdkit.Chem import Crippen, Descriptors, Lipinski, QED, rdMolDescriptors
    except ImportError as exc:
        raise ToolError(f"RDKit is not available: {exc}") from exc

    results = []
    for smi in candidates[:50]:
        mol = Chem.MolFromSmiles(smi)
        if mol is None:
            results.append({"smiles": smi, "valid": False, "error": "Invalid SMILES"})
            continue
        mw = round(Descriptors.MolWt(mol), 2)
        logp = round(Crippen.MolLogP(mol), 2)
        hbd = int(Lipinski.NumHDonors(mol))
        hba = int(Lipinski.NumHAcceptors(mol))
        tpsa = round(rdMolDescriptors.CalcTPSA(mol), 2)
        rot = int(Lipinski.NumRotatableBonds(mol))
        rings = int(rdMolDescriptors.CalcNumRings(mol))
        qed_val = round(float(QED.qed(mol)), 3)
        chiral = len(Chem.FindMolChiralCenters(mol, includeUnassigned=True))
        violations = sum([mw > 500, logp > 5, hbd > 5, hba > 10])
        veber_pass = bool(rot <= 10 and tpsa <= 140)
        results.append({
            "smiles": Chem.MolToSmiles(mol, canonical=True),
            "valid": True,
            "formula": rdMolDescriptors.CalcMolFormula(mol),
            "mw": mw,
            "clogp": logp,
            "hbd": hbd,
            "hba": hba,
            "tpsa": tpsa,
            "rotatable_bonds": rot,
            "rings": rings,
            "chiral_centers": chiral,
            "qed": qed_val,
            "lipinski_violations": violations,
            "lipinski_pass": violations <= 1,
            "veber_pass": veber_pass,
        })
    valid_cnt = sum(1 for r in results if r.get("valid"))
    return _ok(f"Profiled {valid_cnt}/{len(results)} molecule(s) for ADMET/drug-likeness.", molecules=results)


def structure_confidence_plddt(ctx: ToolContext, args: dict) -> dict:
    """Compute per-chain and regional pLDDT / B-factor confidence breakdown for a 3D structure."""
    content = ""
    source_name = ""
    if args.get("use_viewer"):
        item = boundary.viewer(ctx)
        if not item or not item.get("structure_text"):
            raise ToolError("No structure is currently attached in the 3D viewer.")
        content = str(item.get("structure_text") or "")
        source_name = str(item.get("name") or "viewer_structure.pdb")
    else:
        content, source_name = _structure_text(ctx, args)

    chain_scores: dict[str, list[tuple[int, str, float]]] = {}
    seen_res: set[tuple[str, int]] = set()

    for line in content.splitlines():
        if line.startswith("ATOM  ") and len(line) >= 66:
            atom_name = line[12:16].strip()
            if atom_name != "CA":
                continue
            chain_id = (line[21:22].strip() or "A")
            try:
                res_seq = int(line[22:26].strip())
                bfac = float(line[60:66].strip())
            except ValueError:
                continue
            res_name = line[17:20].strip()
            if (chain_id, res_seq) in seen_res:
                continue
            seen_res.add((chain_id, res_seq))
            # Scale 0..1 confidence to 0..100 if needed
            score = bfac * 100.0 if 0.0 < bfac <= 1.0 else bfac
            chain_scores.setdefault(chain_id, []).append((res_seq, res_name, score))

    # Minimal mmCIF _atom_site CA fallback when no PDB ATOM lines matched
    if not chain_scores and "_atom_site." in content:
        for line in content.splitlines():
            if not line.startswith("ATOM "):
                continue
            parts = line.split()
            if len(parts) >= 15 and parts[3] == "CA":
                try:
                    chain_id = parts[6]
                    res_name = parts[5]
                    res_seq = int(parts[8]) if parts[8].lstrip("-").isdigit() else len(seen_res) + 1
                    bfac = float(parts[14])
                    score = bfac * 100.0 if 0.0 < bfac <= 1.0 else bfac
                    if (chain_id, res_seq) not in seen_res:
                        seen_res.add((chain_id, res_seq))
                        chain_scores.setdefault(chain_id, []).append((res_seq, res_name, score))
                except (ValueError, IndexError):
                    continue

    if not chain_scores:
        raise ToolError("Could not extract C-alpha B-factor / pLDDT values from structure.")

    summary_chains = []
    all_vals: list[float] = []
    low_segments = []
    for cid, residues in sorted(chain_scores.items()):
        vals = [r[2] for r in residues]
        all_vals.extend(vals)
        mean_v = round(sum(vals) / len(vals), 2)
        bands = {
            "very_high_gt90": sum(1 for v in vals if v >= 90),
            "confident_70_90": sum(1 for v in vals if 70 <= v < 90),
            "low_50_70": sum(1 for v in vals if 50 <= v < 70),
            "disordered_lt50": sum(1 for v in vals if v < 50),
        }
        summary_chains.append({"chain": cid, "residues": len(vals), "mean_plddt": mean_v, "bands": bands})
        # Collapse contiguous <70 stretches for ProteinMPNN/RFdiffusion redesign hints
        seg_start = None
        seg_end = None
        for res_seq, _, sc in residues:
            if sc < 70.0:
                if seg_start is None:
                    seg_start = res_seq
                seg_end = res_seq
            elif seg_start is not None:
                if seg_end - seg_start >= 2:
                    low_segments.append({"chain": cid, "start": seg_start, "end": seg_end, "length": seg_end - seg_start + 1})
                seg_start = None
        if seg_start is not None and seg_end is not None and seg_end - seg_start >= 2:
            low_segments.append({"chain": cid, "start": seg_start, "end": seg_end, "length": seg_end - seg_start + 1})

    global_mean = round(sum(all_vals) / len(all_vals), 2)
    return _ok(
        f"Confidence analysis for {source_name}: global mean pLDDT = {global_mean} across {len(all_vals)} C-alpha residues.",
        source=source_name,
        global_mean_plddt=global_mean,
        total_residues=len(all_vals),
        chains=summary_chains,
        low_confidence_segments=low_segments[:30],
    )


def design_mutation_scan(ctx: ToolContext, args: dict) -> dict:
    """Generate a targeted point-mutation screening panel (alanine, stability, or solubility scan)."""
    seq = _sequence_arg(args).upper()
    strategy = str(args.get("strategy") or "alanine").strip().lower()
    start_raw = _int(args.get("start_pos"), default=1) or 1
    start_pos = max(1, min(start_raw, len(seq)))
    end_raw = _int(args.get("end_pos"), default=min(len(seq), start_pos + 19)) or min(len(seq), start_pos + 19)
    end_pos = max(start_pos, min(end_raw, len(seq)))

    palette = {
        "alanine": ["A"],
        "solubility": ["K", "R", "E", "D", "Q"],
        "stability": ["V", "I", "L", "P", "Y"],
        "disulfide": ["C"],
    }.get(strategy, ["A"])

    variants = []
    for pos in range(start_pos, min(end_pos + 1, start_pos + 40)):
        wt = seq[pos - 1]
        for mut in palette:
            if mut == wt:
                continue
            mut_seq = seq[:pos - 1] + mut + seq[pos:]
            label = f"{wt}{pos}{mut}"
            variants.append({"mutation": label, "position": pos, "wild_type": wt, "mutant": mut, "sequence": mut_seq})
            if len(variants) >= 60:
                break
        if len(variants) >= 60:
            break

    fasta = "\n".join(f">{v['mutation']}\n{v['sequence']}" for v in variants)
    return _ok(
        f"Generated {len(variants)} {strategy} variant(s) across residues {start_pos}-{end_pos}.",
        strategy=strategy,
        count=len(variants),
        variants=variants,
        fasta=fasta,
    )

# ---------------------------------------------------------------------------
# specs
# ---------------------------------------------------------------------------
_MODEL_ID = {"model_id": {"type": "string", "description": "Model id from list_models, e.g. openfold3 or diffdock."}}

BIO_SPECS = [
    ToolSpec(
        "model_input_schema",
        "Read exactly what any model (built-in, custom BYOM user-model-<id>, or Model Library entry) needs: "
        "accepted payload kinds, input fields, formats, output and run location.",
        _schema(_MODEL_ID, ["model_id"]), model_input_schema, "Models",
    ),
    ToolSpec(
        "match_models_to_input",
        "Classify a sequence, structure, ligand or SMILES input and list every built-in and custom/self-hosted model that can consume it.",
        _schema({"text": {"type": "string"}, "filename": {"type": "string"},
                 "file_id": {"type": "integer"}}, []),
        match_models_to_input, "Models",
    ),
    ToolSpec(
        "model_compatibility_matrix",
        "Return the full model I/O matrix: which models accept which payload kinds and what they emit.",
        _schema(), model_compatibility_matrix, "Models",
    ),
    ToolSpec(
        "check_model_ready",
        "Check whether a built-in, custom BYOM, or Model Library model is ready right now (workers, run location, "
        "NVIDIA key availability, self-hosted container health, or optional live custom endpoint probe).",
        _schema({**_MODEL_ID, "probe": {"type": "boolean", "description": "For custom models, also probe HTTP reachability."}}, ["model_id"]),
        check_model_ready, "Models",
    ),
    ToolSpec(
        "estimate_job_cost",
        "Estimate the credits for one built-in or custom model job (0 for local/self-hosted models) and compare with the user's balance.",
        _schema({**_MODEL_ID, "sequence": {"type": "string"},
                 "custom_params": {"type": "object"}}, ["model_id"]),
        estimate_job_cost, "Models",
    ),
    ToolSpec(
        "sequence_analysis",
        "Validate a DNA/RNA/protein sequence and return length, composition, GC, MW, pI and ORFs.",
        _schema({"sequence": {"type": "string"}, "seq_type": {"type": "string"},
                 "min_orf": {"type": "integer"}}, ["sequence"]),
        sequence_analysis, "Bio",
    ),
    ToolSpec(
        "translate_sequence",
        "Translate a DNA/RNA sequence in reading frame 1-3.",
        _schema({"sequence": {"type": "string"}, "seq_type": {"type": "string"},
                 "reading_frame": {"type": "integer"}}, ["sequence"]),
        translate_sequence, "Bio",
    ),
    ToolSpec(
        "reverse_complement",
        "Return the reverse complement of a DNA/RNA sequence.",
        _schema({"sequence": {"type": "string"}, "seq_type": {"type": "string"}}, ["sequence"]),
        reverse_complement, "Bio",
    ),
    ToolSpec(
        "find_orfs",
        "Find open reading frames in a DNA/RNA sequence.",
        _schema({"sequence": {"type": "string"}, "min_length": {"type": "integer"},
                 "include_nested": {"type": "boolean"}}, ["sequence"]),
        find_orfs, "Bio",
    ),
    ToolSpec(
        "structure_summary",
        "Summarise a PDB/mmCIF structure: chains, residue count, ligands, models and resolution.",
        _schema({"structure": {"type": "string"}, "filename": {"type": "string"},
                 "file_id": {"type": "integer"}, "job_id": {"type": "string"}}),
        structure_summary, "Bio",
    ),
    ToolSpec(
        "extract_structure_sequence",
        "Extract one-letter sequences per chain from a PDB/mmCIF structure.",
        _schema({"structure": {"type": "string"}, "file_id": {"type": "integer"},
                 "job_id": {"type": "string"}}),
        extract_structure_sequence, "Bio",
    ),
    ToolSpec(
        "structure_ligands",
        "List the non-solvent ligand residue names embedded in a structure.",
        _schema({"structure": {"type": "string"}, "file_id": {"type": "integer"},
                 "job_id": {"type": "string"}}),
        structure_ligands, "Bio",
    ),
    ToolSpec(
        "validate_ligand",
        "Validate a SMILES string with RDKit: formula, molecular weight, logP, donors, acceptors and rings.",
        _schema({"smiles": {"type": "string"}}, ["smiles"]), validate_ligand, "Bio",
    ),
    ToolSpec(
        "propose_job",
        "Draft a real bio-model run (built-in, deployed Model Library, or custom BYOM user-model-<id>) and ask the user "
        "to confirm it in a dialog; nothing is queued until they click Run. Prefer run_model for built-in models unless the user wants the dialog.",
        _schema({**_MODEL_ID, "project_id": {"type": "integer"},
                 "sequence": {"type": "string"}, "file_id": {"type": "integer"},
                 "ligand_smiles": {"type": "string"}, "name": {"type": "string"},
                 "custom_params": {"type": "object"}, "inputs": {"type": "object"}}, ["model_id"]),
        propose_job, "Run", action=True,
    ),
    ToolSpec(
        "wait_for_job",
        "Wait for running jobs to finish, fail or time out (default 4 min, max 15). One job_id returns its status, "
        "output files and, on failure, the recent log; job_ids (up to 60, e.g. from run_models) waits for all of "
        "them and lists every job's state. Use it after run_model / run_models or a confirmed propose_job; call it "
        "again with the unfinished ids if the wait ends first.",
        _schema({"job_id": {"type": "string"},
                 "job_ids": {"type": "array", "items": {"type": "string"}},
                 "timeout_s": {"type": "integer", "description": f"seconds to wait, default {WAIT_DEFAULT_S}, "
                                                                 f"max {WAIT_MAX_S}"}}),
        wait_for_job, "Run", special="wait",
    ),
    ToolSpec(
        "propose_pipeline",
        "Plan a multi-stage bio-model pipeline (fold, dock, design, generate) from the available models.",
        _schema({"goal": {"type": "string"}}, ["goal"]), propose_pipeline, "Run",
    ),
    ToolSpec(
        "summarize_job_result",
        "Summarise a finished job: artifacts, structure chains and ligands, or generated sequences.",
        _schema({"job_id": {"type": "string"}}), summarize_job_result, "Run",
    ),
    ToolSpec(
        "get_viewer_context",
        "Read the live 3D/sequence snapshot: structure name, chains, selection, ligand and analysis.",
        _schema(), get_viewer_context, "3D",
    ),
    ToolSpec(
        "read_viewer_structure",
        "Read the full PDB/mmCIF currently open in the 3D viewer (optionally truncated).",
        _schema({"max_chars": {"type": "integer"}}), read_viewer_structure, "3D",
    ),
    ToolSpec(
        "viewer_sequence",
        "Read the per-chain sequences extracted from the live 3D viewer.",
        _schema(), viewer_sequence, "3D",
    ),
    ToolSpec(
        "viewer_selection",
        "Read the residues and ligand the user selected in the 3D viewer or sequence panel.",
        _schema(), viewer_selection, "3D",
    ),
    ToolSpec(
        "find_in_viewer_structure",
        "Find a sequence motif in the live structure (1-based residue positions).",
        _schema({"motif": {"type": "string"}}, ["motif"]), find_in_viewer_structure, "3D",
    ),
    ToolSpec(
        "admet_lipinski_profile",
        "Compute RDKit drug-likeness & ADMET descriptors (Lipinski, Veber, MW, cLogP, TPSA, QED, chiral centers) for SMILES.",
        _schema({
            "smiles": {"type": "string"},
            "smiles_list": {"type": "array", "items": {"type": "string"}},
        }),
        admet_lipinski_profile, "Bio",
    ),
    ToolSpec(
        "structure_confidence_plddt",
        "Analyse per-chain and regional pLDDT / B-factor confidence and flag low-confidence loops (<70) for redesign.",
        _schema({
            "structure": {"type": "string"},
            "file_id": {"type": "integer"},
            "job_id": {"type": "string"},
            "use_viewer": {"type": "boolean"},
        }),
        structure_confidence_plddt, "3D",
    ),
    ToolSpec(
        "analyze_structure_deep",
        "Run deep structural biology analysis on a PDB/mmCIF (from job_id, file_id, inline text, or live viewer): "
        "binding pockets, surface chemistry & hydrophobic/charged patches, domains, flexibility, and quaternary interfaces.",
        _schema({
            "structure": {"type": "string"},
            "file_id": {"type": "integer"},
            "job_id": {"type": "string"},
            "use_viewer": {"type": "boolean"},
        }),
        analyze_structure_deep, "3D",
    ),
    ToolSpec(
        "analyze_protein_ligand_interactions",
        "Detect real PLIP-style protein-ligand interactions (H-bonds, hydrophobic contacts, salt bridges, pi-stacking, "
        "halogen bonds, cation-pi, metal coordination, water bridges) from a complex structure or separate receptor + ligand SDF.",
        _schema({
            "structure": {"type": "string"},
            "file_id": {"type": "integer"},
            "job_id": {"type": "string"},
            "use_viewer": {"type": "boolean"},
            "ligand_file_id": {"type": "integer", "description": "Optional separate 3D ligand SDF/MOL file_id."},
            "ligand_text": {"type": "string", "description": "Optional inline 3D ligand SDF/MOL text."},
            "ligand_format": {"type": "string", "enum": ["sdf", "mol", "mol2", "pdb"]},
            "ligand_resname": {"type": "string", "description": "Optional ligand residue name when multiple ligands exist in the complex."},
            "ligand_chain": {"type": "string"},
            "distance_cutoff": {"type": "number", "description": "Search radius in Å (2-8, default 5.0)."},
        }),
        analyze_protein_ligand_interactions, "3D",
    ),
    ToolSpec(
        "compare_structures_rmsd",
        "Superimpose two PDB/mmCIF structures on C-alpha atoms and report global RMSD (Å), median/max deviation and highest-deviation residues.",
        _schema({
            "job_id_a": {"type": "string"}, "file_id_a": {"type": "integer"},
            "structure_a": {"type": "string"}, "use_viewer_a": {"type": "boolean"},
            "chain_a": {"type": "string"},
            "job_id_b": {"type": "string"}, "file_id_b": {"type": "integer"},
            "structure_b": {"type": "string"}, "use_viewer_b": {"type": "boolean"},
            "chain_b": {"type": "string"},
        }),
        compare_structures_rmsd, "3D",
    ),
    ToolSpec(
        "design_mutation_scan",
        "Generate a targeted point-mutation variant library (alanine, solubility, stability, or disulfide scan) in FASTA.",
        _schema({
            "sequence": {"type": "string"},
            "strategy": {"type": "string", "enum": ["alanine", "solubility", "stability", "disulfide"]},
            "start_pos": {"type": "integer"},
            "end_pos": {"type": "integer"},
        }, ["sequence"]),
        design_mutation_scan, "Bio",
    ),

]
