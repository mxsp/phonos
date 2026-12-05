"""CellGemma Studio: an interactive page for the self-hosted CellGemma model.

The page (``/cellgemma``) works like Google's CellGemma Space, in Phonos styling:
curated drug and CRISPR presets, a SMILES / gene editor, a control-cell picker,
then a run that shows the top genes turned up and down, the stage-1 prompt and
raw output, and a CSV of every gene.

Routes
* ``GET  /cellgemma``                     the page
* ``GET  /api/cellgemma/bootstrap``       presets, datasets, featured genes and whether a server is connected
* ``GET  /api/cellgemma/molecule?smiles=`` RDKit facts and a 2D SVG for the SMILES editor
* ``POST /api/cellgemma/predict``         forwards one prediction to the CellGemma container

The model runs in the container from ``deploy/models/cellgemma`` (Model Library →
CellGemma → Deploy, or "Use existing server"); this module only finds its URL
and relays requests. Nothing here downloads weights.
"""
from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.request

from flask import jsonify, render_template, request, session

from ..app import app
from ..helpers import get_db, login_required
from ..helpers.security import csrf_protect

MODEL_ID = "cellgemma"
API_PATH = "/biology/google/cellgemma/predict"
PREDICT_TIMEOUT_S = int(os.environ.get("PHONOS_CELLGEMMA_TIMEOUT", "900"))

PRESETS = [
    {"id": "panobinostat", "kind": "drug", "dataset": "tahoe", "name": "Panobinostat", "role": "HDAC inhibitor",
     "smiles": "Cc1[nH]c2ccccc2c1CCNCc1ccc(/C=C/C(=O)NO)cc1", "concentration_um": 0.5, "cell_idx": 0},
    {"id": "dasatinib", "kind": "drug", "dataset": "tahoe", "name": "Dasatinib", "role": "BCR-ABL / SRC kinase inhibitor",
     "smiles": "Cc1nc(Nc2ncc(s2)C(=O)Nc2c(C)cccc2Cl)cc(n1)N1CCN(CCO)CC1", "concentration_um": 0.5, "cell_idx": 0},
    {"id": "trametinib", "kind": "drug", "dataset": "tahoe", "name": "Trametinib", "role": "MEK1/2 inhibitor",
     "smiles": "CC1=C2C(=C(N(C1=O)C)NC1=C(C=C(C=C1)I)F)C(=O)N(C(=O)N2C1=CC=CC(=C1)NC(C)=O)C1CC1",
     "concentration_um": 0.5, "cell_idx": 0},
    {"id": "myc_kd", "kind": "crispr", "dataset": "k562", "name": "Mute MYC", "role": "CRISPRi knockdown",
     "gene": "MYC", "cell_idx": 0},
    {"id": "dnmt1_kd", "kind": "crispr", "dataset": "k562", "name": "Mute DNMT1", "role": "CRISPRi knockdown",
     "gene": "DNMT1", "cell_idx": 0},
]
FEATURED_GENES = ["MYC", "DNMT1", "TP53", "KRAS", "EGFR", "GATA1", "BRCA1", "EZH2", "HDAC1", "STAT3", "BCL2", "CDK4"]
DATASETS = [
    {"id": "tahoe", "label": "Tahoe-100M · drugs (A549 sample cells)", "kinds": ["drug"], "sample_cells": True},
    {"id": "k562", "label": "K562 CRISPRi (Replogle)", "kinds": ["crispr"], "sample_cells": True},
    {"id": "hepg2", "label": "HepG2 CRISPRi", "kinds": ["crispr"]},
    {"id": "jurkat", "label": "Jurkat CRISPRi", "kinds": ["crispr"]},
    {"id": "rpe1", "label": "RPE1 CRISPRi", "kinds": ["crispr"]},
    {"id": "l1000", "label": "L1000 · drugs", "kinds": ["drug"]},
    {"id": "sciplex", "label": "sci-Plex · drugs", "kinds": ["drug"]},
    {"id": "emeraldbay", "label": "Emerald Bay · drugs", "kinds": ["drug"]},
    {"id": "norman", "label": "Norman · combinatorial CRISPRa", "kinds": ["crispr"]},
    {"id": "vcc", "label": "Virtual Cell Challenge", "kinds": ["crispr"]},
    {"id": "parse", "label": "Parse · cytokines (PBMC)", "kinds": ["cytokine"]},
    {"id": "dong", "label": "Dong · cytokines", "kinds": ["cytokine"]},
    {"id": "tisch", "label": "TISCH · clinical", "kinds": ["other"]},
]
_DATASET_IDS = {d["id"] for d in DATASETS}
_GENE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,19}$")


def _err(message: str, status: int = 400):
    response = jsonify({"status": "error", "message": message})
    response.status_code = status
    return response


def endpoint_url(db) -> str:
    """The CellGemma predict URL: the Model Library's managed endpoint, else ``PHONOS_CELLGEMMA_URL``."""
    try:
        from ..helpers.model_deploy import active_custom_urls

        url = active_custom_urls(db).get(MODEL_ID) or ""
    except Exception:  # noqa: BLE001 - Model Library tables may not exist on a fresh install
        db.rollback()
        url = ""
    if not url:
        base = (os.environ.get("PHONOS_CELLGEMMA_URL") or "").strip().rstrip("/")
        if base:
            url = base if base.endswith(API_PATH) else base + API_PATH
    return url


def _base(url: str) -> str:
    return url[: -len(API_PATH)] if url.endswith(API_PATH) else url.rsplit("/biology/", 1)[0]


def server_status(url: str) -> dict:
    if not url:
        return {"connected": False, "state": "missing",
                "detail": "No CellGemma server yet. An administrator can deploy it under Server Settings → Model Library."}
    try:
        from ..helpers.model_deploy import probe_status

        code, info = probe_status(_base(url), timeout=2.0)
    except Exception as exc:  # noqa: BLE001
        return {"connected": False, "state": "unreachable", "detail": str(exc)[:200]}
    if code == 200:
        return {"connected": True, "state": "ready", "device": (info or {}).get("device"), "detail": "Ready"}
    if code == 503:
        progress = (info or {}).get("progress") or {}
        detail = (info or {}).get("error") or progress.get("detail") or "Loading the model (first start downloads ~16 GB)."
        return {"connected": True, "state": "loading", "detail": detail, "progress": progress}
    return {"connected": False, "state": "unreachable", "detail": "The CellGemma server does not answer."}


# ---------------------------------------------------------------------------
@app.route("/cellgemma")
@login_required
def cellgemma_page():
    from .pages import _current_user_info

    return render_template("cellgemma.html", current_user=_current_user_info())


@app.route("/api/cellgemma/bootstrap", methods=["GET"])
@login_required
def cellgemma_bootstrap():
    db = get_db()
    url = endpoint_url(db)
    return jsonify({
        "status": "success",
        "presets": PRESETS,
        "featured_genes": FEATURED_GENES,
        "datasets": DATASETS,
        "server": server_status(url),
        "is_admin": bool(session.get("is_admin")),
        "limits": {"cell_idx_max": 99, "dose_min": 0.05, "dose_max": 5.0, "temperature_max": 1.0},
    })


@app.route("/api/cellgemma/molecule", methods=["GET"])
@login_required
def cellgemma_molecule():
    smiles = (request.args.get("smiles") or "").strip()
    if not smiles or len(smiles) > 400:
        return _err("Enter a SMILES string (up to 400 characters).")
    try:
        from rdkit import Chem
        from rdkit.Chem import Descriptors, rdMolDescriptors
        from rdkit.Chem.Draw import rdMolDraw2D
    except ImportError:
        return _err("RDKit is not installed on this server.", 501)
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return _err("RDKit could not read this SMILES.")
    drawer = rdMolDraw2D.MolDraw2DSVG(360, 240)
    options = drawer.drawOptions()
    options.clearBackground = False
    options.bondLineWidth = 2
    drawer.DrawMolecule(mol)
    drawer.FinishDrawing()
    svg = drawer.GetDrawingText()
    svg = re.sub(r"<\?xml[^>]*\?>", "", svg).strip()
    return jsonify({
        "status": "success",
        "canonical_smiles": Chem.MolToSmiles(mol),
        "num_atoms": mol.GetNumHeavyAtoms(),
        "mol_weight": round(Descriptors.MolWt(mol), 2),
        "num_rings": rdMolDescriptors.CalcNumRings(mol),
        "formula": rdMolDescriptors.CalcMolFormula(mol),
        "svg": svg,
    })


def _number(payload, key, default, low, high, cast=float):
    value = payload.get(key, default)
    try:
        value = cast(float(value))
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number.") from None
    if not (low <= value <= high) or (isinstance(value, float) and not math.isfinite(value)):
        raise ValueError(f"'{key}' must be between {low} and {high}.")
    return value


def build_request(payload: dict) -> dict:
    """Validate the page's request and translate it to the container's API."""
    dataset = str(payload.get("dataset") or "tahoe").lower()
    if dataset not in _DATASET_IDS:
        raise ValueError("Unknown dataset.")
    kind = str(payload.get("kind") or "drug").lower()
    body = {"dataset": dataset, "cell_index": _number(payload, "cell_idx", 0, 0, 100000, int),
            "temperature": _number(payload, "temperature", 0.0, 0.0, 1.5),
            "max_new_tokens": _number(payload, "max_new_tokens", 1024, 32, 8192, int),
            "decode": True, "top_n": 50, "return_prompt": True, "all_genes": True}
    if kind == "drug":
        smiles = re.sub(r"\s+", "", str(payload.get("smiles") or ""))[:400]
        name = " ".join(str(payload.get("drug_name") or "").split())[:60] or "Custom Compound"
        if not smiles:
            raise ValueError("Enter the drug's SMILES.")
        dose = _number(payload, "concentration_um", 0.5, 0.001, 100.0)
        body.update(perturbation_type="drug", drug_name=name, smiles=smiles, concentration=f"{dose:g} uM")
    elif kind in ("crispr", "cytokine"):
        gene = str(payload.get("gene") or "").strip()
        if not _GENE_RE.match(gene):
            raise ValueError("Enter a human gene symbol, e.g. MYC.")
        body.update(perturbation_type=kind, gene=gene.upper())
    elif kind == "other":
        text = " ".join(str(payload.get("description") or "").split())[:2000]
        if not text:
            raise ValueError("Describe the perturbation.")
        body.update(perturbation_type="other", description=text)
    else:
        raise ValueError("Unknown perturbation kind.")
    control = payload.get("control_expression")
    if isinstance(control, str) and control.strip():
        body["control_expression"] = control[:2_000_000]
    return body


def enrich(result: dict) -> dict:
    """Add the Space's display numbers: fold change and % shift vs the untreated cell."""
    rows = result.get("all_genes") or result.get("changes") or []
    for row in rows:
        lfc = float(row.get("lfc") or 0.0)
        fold = math.exp(max(-50.0, min(50.0, lfc)))
        row["fold_change"] = round(fold, 4)
        row["pct_change"] = round((fold - 1) * 100, 2)  # signed: +50 = 1.5x, -40 = 0.6x
    up = sorted((r for r in rows if r.get("direction") == "up"), key=lambda r: -float(r.get("lfc") or 0))
    down = sorted((r for r in rows if r.get("direction") == "down"), key=lambda r: float(r.get("lfc") or 0))
    result["top_up"] = up[:12]
    result["top_down"] = down[:12]
    if up or down:
        lead = (down[:1] if down and (not up or abs(down[0]["lfc"]) > abs(up[0]["lfc"])) else up[:1])
        result["headline"] = (f"{result.get('count_up', len(up))} genes up · {result.get('count_down', len(down))} down"
                              + (f" · strongest: {lead[0]['gene']} ({lead[0]['pct_change']:+.0f}%)" if lead else ""))
    else:
        result["headline"] = "No differentially expressed genes predicted"
    return result


class CellGemmaError(Exception):
    """A relay failure with the HTTP status the page should answer with."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def call_predict(url: str, body: dict, *, timeout: int | None = None) -> dict:
    """POST one prediction to the container and return the enriched result (shared by the page and Copilot)."""
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout or PREDICT_TIMEOUT_S) as response:  # noqa: S310 - admin-configured URL
            result = json.loads(response.read(32 * 1024 * 1024).decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = (json.loads(exc.read(4000).decode("utf-8", "replace")) or {}).get("detail") or ""
        except Exception:  # noqa: BLE001
            pass
        status = 503 if exc.code == 503 else (400 if exc.code == 422 else 502)
        raise CellGemmaError(str(detail or f"The CellGemma server answered with HTTP {exc.code}."), status) from exc
    except Exception as exc:  # noqa: BLE001
        raise CellGemmaError(f"Could not reach the CellGemma server: {exc}", 502) from exc
    if not isinstance(result, dict):
        raise CellGemmaError("The CellGemma server returned an unexpected answer.", 502)
    result = enrich(result)
    result["request"] = {k: v for k, v in body.items() if k != "control_expression"}
    return result


@app.route("/api/cellgemma/predict", methods=["POST"])
@login_required
@csrf_protect
def cellgemma_predict():
    db = get_db()
    url = endpoint_url(db)
    if not url:
        return _err(server_status("")["detail"], 503)
    try:
        body = build_request(request.get_json(silent=True) or {})
    except ValueError as exc:
        return _err(str(exc))
    try:
        result = call_predict(url, body)
    except CellGemmaError as exc:
        return _err(str(exc), exc.status)
    return jsonify({"status": "success", "result": result})
