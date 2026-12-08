"""Classic CellGemma job submissions (``model == "cellgemma"`` in ``routes/api_jobs.py``).

CellGemma has no sequence: its input is a perturbation (drug, knockdown, cytokine, clinical treatment or free
text) plus a baseline cell. :func:`prepare_submission` checks the form's parameters with the same validator the
Studio page uses, reads an optional baseline-expression project file, and returns the job label that stands in
for the sequence in job lists.
"""
from __future__ import annotations

import os
from typing import Any

MAX_BASELINE_BYTES = 2_000_000

# Job form field -> Studio relay field (routes/api_cellgemma.build_request)
_FIELD_MAP = {
    "perturbation_type": "kind", "dataset": "dataset", "drug_name": "drug_name", "drug_smiles": "smiles",
    "concentration_um": "concentration_um", "target_gene": "gene", "treatment": "treatment",
    "perturbation_text": "description", "control_expression": "control_expression", "cell_idx": "cell_idx",
    "temperature": "temperature", "max_new_tokens": "max_new_tokens", "seed": "seed",
}


def request_from_params(params: dict) -> dict:
    """Translate the job form's parameters to the Studio relay's request (also used by the worker)."""
    out: dict = {}
    for src, dst in _FIELD_MAP.items():
        value = params.get(src)
        if value not in (None, ""):
            out[dst] = value
    kind = str(params.get("perturbation_type") or "drug").strip().lower()
    if kind == "drug" and str(params.get("drug2_smiles") or "").strip():
        out["perturbations"] = [{"drug_name": params.get("drug2_name") or "Compound 2",
                                 "smiles": params.get("drug2_smiles"),
                                 "concentration_um": params.get("drug2_concentration_um")
                                 or params.get("concentration_um") or 0.5}]
    return out


def _read_baseline_file(db, project_id: int, file_ref: Any) -> tuple[str, str]:
    """``(text, name)`` of a project file holding a baseline expression profile (JSON / CSV / TSV / GENE value)."""
    ref = str(file_ref or "").strip()
    if not ref:
        return "", ""
    row = None
    if ref.isdigit():
        row = db.execute("SELECT id, project_id, path, name FROM files WHERE id = %s", (int(ref),)).fetchone()
    if not row:
        row = db.execute(
            "SELECT job_id AS id, project_id, output_file AS path, output_display_name AS name FROM jobs "
            "WHERE job_id = %s AND output_file IS NOT NULL", (ref,)).fetchone()
    if not row or int(row["project_id"]) != int(project_id):
        raise ValueError("The baseline expression file was not found in this project.")
    path = row["path"]
    if not path or not os.path.isfile(path):
        raise ValueError("The baseline expression file is missing on the server.")
    if os.path.getsize(path) > MAX_BASELINE_BYTES:
        raise ValueError("The baseline expression file is larger than 2 MB; keep one cell (or pseudobulk) profile.")
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read(), row["name"] or os.path.basename(path)


def prepare_submission(db, project_id: int, custom_params: dict) -> tuple[dict, dict, str]:
    """Validate a CellGemma job and return ``(worker_params, metadata_params, label)``.

    Raises ValueError with a message for the user when the input does not form a valid CellGemma request.
    """
    from ..routes import api_cellgemma as cg

    if not cg.is_running(db):
        raise ValueError("CellGemma is not running: start or deploy its container under Server Settings → "
                         "Model Library, then submit again.")
    params = dict(custom_params or {})
    text, name = _read_baseline_file(db, project_id, params.pop("control_file", None))
    if text:
        params["control_expression"] = text
    body = cg.build_request(request_from_params(params))  # same checks as the Studio page
    meta = dict(params)
    if meta.get("control_expression"):
        lines = sum(1 for ln in str(meta["control_expression"]).splitlines() if ln.strip())
        meta["control_expression"] = f"<baseline profile: {name or 'pasted'}, {lines} lines>"
        if name:
            meta["control_file_name"] = name
    return params, meta, cg.label_for(body)
