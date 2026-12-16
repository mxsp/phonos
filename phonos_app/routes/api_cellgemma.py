"""CellGemma Studio: an interactive page for the self-hosted CellGemma model.

The page (``/cellgemma``) works like Google's CellGemma Space, in Phonos styling:
curated drug and CRISPR presets, a SMILES / gene editor, a control-cell picker,
then a run that shows the top genes turned up and down, the stage-1 prompt and
raw output, and a CSV of every gene.

Routes
* ``GET  /cellgemma``                     the page
* ``GET  /api/cellgemma/bootstrap``       presets, datasets, featured genes and whether a server is connected
* ``GET  /api/cellgemma/molecule?smiles=`` RDKit facts and a 2D SVG for the SMILES editor
* ``POST /api/cellgemma/prompt``          the exact Stage-1 prompt the container would send (no generation)
* ``POST /api/cellgemma/predict``         forwards one prediction to the CellGemma container

The model runs in the container from ``deploy/models/cellgemma`` (Model Library →
CellGemma → Deploy, or "Use existing server"); this module only finds its URL
and relays requests. Nothing here downloads weights. The same helpers serve the
classic CellGemma job (``production/cellgemma_worker.py``), the CellGemma Live
add-on (``helpers/cellgemma_addon.py``) and Pandora (``agent/lab_tools.py``).

Request contract (``build_request``), following the model card's "Describing Perturbations":
``kind`` drug (``smiles``, ``drug_name``, ``concentration_um`` / ``concentration``), crispr (``gene``,
combinations ``MYC+DNMT1``), cytokine (``gene`` = the cytokine's gene symbol, e.g. IFNG), clinical
(``treatment``) or other (``description``); extra drugs of a combination in ``perturbations``.
"""
from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.request
from typing import Optional

from flask import jsonify, render_template, request, session

from ..app import app
from ..helpers import get_db, login_required
from ..helpers.model_access import model_access_required
from ..helpers.security import csrf_protect

MODEL_ID = "cellgemma"
API_PATH = "/biology/google/cellgemma/predict"
PROMPT_PATH = "/biology/google/cellgemma/prompt"
PREDICT_TIMEOUT_S = int(os.environ.get("PHONOS_CELLGEMMA_TIMEOUT", "900"))
DEFAULT_TEMPERATURE = 0.7      # model card "Sampling Parameters"
# Owner 2026-12-12: 2048 by default (~1.5 min on a GPU instead of ~6); the strongest ~900 ranked genes, truncation handled
# like the official Space (TRUNCATED_LIST_FLOOR). 8192 = the full ranked list of the model card's evaluation, on request.
DEFAULT_MAX_NEW_TOKENS = 2048
KINDS = ("drug", "crispr", "cytokine", "clinical", "other")
_KIND_ALIASES = {"knockdown": "crispr", "crispri": "crispr", "gene_knockdown": "crispr", "custom": "other"}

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
FEATURED_CYTOKINES = ["IFNG", "TNF", "IL6", "IL1B", "IL2", "IL4", "IL10", "IL13", "IL17A", "TGFB1", "IFNB1", "CSF2"]
DATASETS = [
    {"id": "tahoe", "label": "Tahoe-100M · drugs (A549 sample cells)", "kinds": ["drug"], "sample_cells": True},
    {"id": "k562", "label": "K562 CRISPRi (Replogle)", "kinds": ["crispr"], "sample_cells": True},
    {"id": "hepg2", "label": "HepG2 CRISPRi", "kinds": ["crispr"]},
    {"id": "jurkat", "label": "Jurkat CRISPRi", "kinds": ["crispr"]},
    {"id": "rpe1", "label": "RPE1 CRISPRi", "kinds": ["crispr"]},
    {"id": "l1000", "label": "L1000 · drugs (bulk)", "kinds": ["drug"]},
    {"id": "sciplex", "label": "sci-Plex · drugs", "kinds": ["drug"]},
    {"id": "emeraldbay", "label": "Emerald Bay · drugs and combinations", "kinds": ["drug"]},
    {"id": "norman", "label": "Norman · combinatorial CRISPRa", "kinds": ["crispr"]},
    {"id": "vcc", "label": "Virtual Cell Challenge", "kinds": ["crispr"]},
    {"id": "parse", "label": "Parse · cytokines (PBMC)", "kinds": ["cytokine"]},
    {"id": "dong", "label": "Dong · cytokines (PBMC)", "kinds": ["cytokine"]},
    {"id": "tisch", "label": "TISCH2 · clinical cohorts", "kinds": ["clinical", "other"]},
]
_DATASET_IDS = {d["id"] for d in DATASETS}
_SAMPLE_DATASETS = {d["id"] for d in DATASETS if d.get("sample_cells")}
_GENE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,19}$")
_SMILES_RE = re.compile(r"^[A-Za-z0-9@+\-\[\]()=#$%/\\.*:]+$")


def _err(message: str, status: int = 400):
    response = jsonify({"status": "error", "message": message})
    response.status_code = status
    return response


def endpoint_url(db) -> str:
    """The CellGemma predict URL: the Model Library deployment (endpoint override of the built-in
    ``cellgemma`` card, or an older "(self-hosted)" custom card), else ``PHONOS_CELLGEMMA_URL``."""
    url = ""
    try:
        from production.nim_endpoints import nim_url

        url = (nim_url((MODEL_ID,), "CELLGEMMA_API_URL", "") or "").strip().rstrip("/")
        if url and "/biology/" not in url:
            url += API_PATH
    except Exception:  # noqa: BLE001 - override table may not exist on a fresh install
        url = ""
    if not url:
        try:
            from ..helpers.model_deploy import active_custom_urls

            url = active_custom_urls(db).get(MODEL_ID) or ""
        except Exception:  # noqa: BLE001 - Model Library tables may not exist on a fresh install
            db.rollback()
            url = ""
    if not url:
        base = (os.environ.get("PHONOS_CELLGEMMA_URL") or os.environ.get("CELLGEMMA_API_URL") or "").strip().rstrip("/")
        if base:
            url = base if base.endswith(API_PATH) else base + API_PATH
    return url


def resolve_endpoint_url() -> str:
    """:func:`endpoint_url` from outside a request (classic job worker thread)."""
    try:
        with app.app_context():
            return endpoint_url(get_db())
    except Exception:  # noqa: BLE001 - e.g. no database configured in a standalone worker
        base = (os.environ.get("PHONOS_CELLGEMMA_URL") or os.environ.get("CELLGEMMA_API_URL") or "").strip().rstrip("/")
        return (base if base.endswith(API_PATH) else base + API_PATH) if base else ""


def _base(url: str) -> str:
    return url[: -len(API_PATH)] if url.endswith(API_PATH) else url.rsplit("/biology/", 1)[0]


def _offload(fn, *args, **kwargs):
    """Run blocking I/O off the eventlet hub so long CellGemma runs never freeze Phonos."""
    if app.config.get("TESTING"):
        return fn(*args, **kwargs)
    from ..agent.concurrency import offload

    return offload(fn, *args, **kwargs)


def server_status(url: str) -> dict:
    if not url:
        return {"connected": False, "state": "missing",
                "detail": "No CellGemma server yet. An administrator can deploy it under Server Settings → Model Library."}
    try:
        from ..helpers.model_deploy import probe_status

        code, info = _offload(probe_status, _base(url), timeout=2.0)
    except Exception as exc:  # noqa: BLE001
        return {"connected": False, "state": "unreachable", "detail": str(exc)[:200]}
    if code == 200:
        return {"connected": True, "state": "ready", "device": (info or {}).get("device"), "detail": "Ready"}
    if code == 503:
        progress = (info or {}).get("progress") or {}
        detail = (info or {}).get("error") or progress.get("detail") or "Loading the model (first start downloads ~16 GB)."
        return {"connected": True, "state": "loading", "detail": detail, "progress": progress}
    return {"connected": False, "state": "unreachable", "detail": "The CellGemma server does not answer."}


_READY_CACHE = {"at": 0.0, "url": None, "ready": False}
READY_CACHE_S = 15.0


def is_running(db) -> bool:
    """True while a CellGemma container is connected and answers ready (cached for a few seconds).

    Model pickers list the built-in CellGemma card only then: without a running container the
    self-hosted model would just fail every job.  The exception is FyreFly Cloud, which boots a GPU on the
    first job: the card is offered while nothing runs, because submitting to it is how it starts.
    """
    import time

    try:  # deployed to FyreFly Cloud GPU (or a forwarder route there): a GPU boots for the first job
        from ..helpers import backend_router

        if backend_router.cloud_ready(db, MODEL_ID):
            return True
    except Exception:  # noqa: BLE001 - no relay configured: fall back to the container check
        pass
    url = endpoint_url(db)
    if not url:
        return False
    try:
        from ..helpers.model_deploy import list_deployments

        if (list_deployments(db).get(MODEL_ID) or {}).get("target") == "fyrefly-cloud":
            return True
    except Exception:  # noqa: BLE001
        pass
    now = time.monotonic()
    if _READY_CACHE["url"] == url and now - _READY_CACHE["at"] < READY_CACHE_S:
        return _READY_CACHE["ready"]
    ready = server_status(url).get("state") == "ready"
    _READY_CACHE.update(at=now, url=url, ready=ready)
    return ready


def hide_unless_running(db, models: list) -> list:
    """Drop the CellGemma card from a model list unless its container is up and running."""
    if not any(isinstance(m, dict) and m.get("id") == MODEL_ID for m in models):
        return models
    if is_running(db):
        return models
    return [m for m in models if not (isinstance(m, dict) and m.get("id") == MODEL_ID)]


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
        "featured_cytokines": FEATURED_CYTOKINES,
        "datasets": DATASETS,
        "server": server_status(url),
        "is_admin": bool(session.get("is_admin")),
        "limits": {"cell_idx_max": 99, "dose_min": 0.001, "dose_max": 100.0, "temperature_max": 1.5,
                   "max_new_tokens_max": 8192},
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
    if value in (None, ""):
        value = default
    try:
        value = cast(float(value))
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number.") from None
    if not (low <= value <= high) or (isinstance(value, float) and not math.isfinite(value)):
        raise ValueError(f"'{key}' must be between {low} and {high}.")
    return value


def _kind(payload) -> str:
    kind = str(payload.get("kind") or payload.get("perturbation_type") or "drug").strip().lower()
    kind = _KIND_ALIASES.get(kind, kind)
    if kind not in KINDS:
        raise ValueError("Unknown perturbation kind.")
    return kind


def _genes(raw) -> str:
    parts = [p.strip() for p in re.split(r"[,;+]+", str(raw or "").strip()) if p.strip()]
    if not parts:
        raise ValueError("Enter a human gene symbol, e.g. MYC.")
    for part in parts:
        if not _GENE_RE.match(part):
            raise ValueError(f"'{part}' is not a human gene symbol (e.g. MYC).")
    if len(parts) > 4:
        raise ValueError("Up to four genes can be combined.")
    return "+".join(dict.fromkeys(p.upper() for p in parts))


def _drug(entry: dict, *, first: bool) -> dict:
    smiles = re.sub(r"\s+", "", str(entry.get("smiles") or entry.get("drug_smiles") or ""))[:400]
    if not smiles:
        raise ValueError("Enter the drug's SMILES." if first else "Every drug of the combination needs a SMILES.")
    if not _SMILES_RE.match(smiles):
        raise ValueError("The SMILES contains characters that are not valid in SMILES.")
    name = " ".join(str(entry.get("drug_name") or entry.get("name") or "").split())[:60] or "Custom Compound"
    raw_conc = entry.get("concentration")
    if raw_conc not in (None, "") and not isinstance(raw_conc, (int, float)):
        text = " ".join(str(raw_conc).split())
        if not re.fullmatch(r"[0-9]*\.?[0-9]+\s*(uM|µM|μM|nM|mM|pM|M|ng/mL|ug/mL|µg/mL)", text):
            raise ValueError("Concentration needs a number and a unit, e.g. 0.5 uM.")
        concentration = text
    else:
        dose = _number(entry, "concentration_um", 0.5, 0.001, 100.0)
        concentration = f"{float(dose)} uM"  # the official helper's f"{concentration_um} uM" with a float
    return {"perturbation_type": "drug", "drug_name": name, "smiles": smiles, "concentration": concentration}


def build_request(payload: dict) -> dict:
    """Validate a page / job / add-on / Pandora request and translate it to the container's API."""
    kind = _kind(payload)
    dataset = str(payload.get("dataset") or ("k562" if kind == "crispr" else "parse" if kind == "cytokine"
                                             else "tisch" if kind == "clinical" else "tahoe")).lower()
    if dataset not in _DATASET_IDS:
        raise ValueError("Unknown dataset.")
    body = {"dataset": dataset, "cell_index": _number(payload, "cell_idx", payload.get("cell_index", 0), 0, 100000, int),
            "temperature": _number(payload, "temperature", DEFAULT_TEMPERATURE, 0.0, 1.5),
            "max_new_tokens": _number(payload, "max_new_tokens", DEFAULT_MAX_NEW_TOKENS, 32, 8192, int),
            "decode": True, "top_n": _number(payload, "top_n", 50, 1, 500, int), "return_prompt": True,
            "all_genes": True}
    if payload.get("seed") not in (None, ""):
        body["seed"] = _number(payload, "seed", 0, 0, 2 ** 31 - 1, int)
    if kind == "drug":
        body.update(_drug(payload, first=True))
        extra = [p for p in (payload.get("perturbations") or []) if isinstance(p, dict)]
        if extra:  # a drug combination: every drug written out in full, one after another
            if len(extra) > 3:
                raise ValueError("Up to four drugs can be combined.")
            body["perturbations"] = [dict(_drug(payload, first=True))] + [_drug(p, first=False) for p in extra]
    elif kind in ("crispr", "cytokine"):
        body.update(perturbation_type=kind, gene=_genes(payload.get("gene") or payload.get("target_gene")
                                                         or payload.get("cytokine")))
    elif kind == "clinical":
        name = " ".join(str(payload.get("treatment") or payload.get("description") or "").split())[:300]
        if not name:
            raise ValueError("Enter the clinical treatment's name.")
        body.update(perturbation_type="clinical", treatment=name)
    else:
        text = " ".join(str(payload.get("description") or payload.get("perturbation_text") or "").split())[:2000]
        if not text:
            raise ValueError("Describe the perturbation.")
        body.update(perturbation_type="other", description=text)
    control = payload.get("control_expression")
    if isinstance(control, (dict, list)) and control:
        control = json.dumps(control)
    if isinstance(control, str) and control.strip():
        body["control_expression"] = control[:2_000_000]
    elif dataset not in _SAMPLE_DATASETS:
        raise ValueError(f"The {dataset} decoder ships no sample control cells: add a baseline expression profile "
                         "(GENE value per line, log1p-normalised) or pick tahoe / k562.")
    return body


def label_for(body: dict) -> str:
    """Short label for a request (job names, CSV titles)."""
    kind = body.get("perturbation_type")
    if kind == "drug":
        drugs = body.get("perturbations") or [body]
        if len(drugs) > 1:
            return " + ".join(d.get("drug_name") or "Compound" for d in drugs)
        return f"{body.get('drug_name') or 'Compound'} · {body.get('concentration') or ''}".strip(" ·")
    if kind == "crispr":
        return f"CRISPRi {body.get('gene', '').replace('+', ' + ')}"
    if kind == "cytokine":
        return f"Cytokine {body.get('gene', '').replace('+', ' + ')}"
    if kind == "clinical":
        return body.get("treatment") or "Clinical treatment"
    return (body.get("description") or "Custom perturbation")[:60]


def enrich(result: dict) -> dict:
    """Add the Space's display numbers (fold change and % shift vs the untreated cell) and a headline.

    ``lfc`` is the change in log1p expression, so ``fold_change`` = exp(lfc) is the ratio of (1 + expression).
    """
    rows = result.get("all_genes") or result.get("changes") or []
    for row in rows:
        lfc = float(row.get("lfc") or 0.0)
        fold = math.exp(max(-50.0, min(50.0, lfc)))
        row["fold_change"] = round(fold, 4)
        row["pct_change"] = round((fold - 1) * 100, 2)  # signed: +50 = 1.5x, -40 = 0.6x
        row.setdefault("control", row.get("baseline"))
        row.setdefault("mean_baseline", row.get("global_mean"))
        if row.get("mean_shift") is None and row.get("global_mean") is not None and row.get("baseline") is not None:
            row["mean_shift"] = round(float(row["global_mean"]) - float(row["baseline"]), 4)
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
    result.setdefault("warnings", [])
    return result


class CellGemmaError(Exception):
    """A relay failure with the HTTP status the page should answer with."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def _cellgemma_headers(url: str) -> dict:
    """Build headers for CellGemma POSTs, including loopback-only Phonos attribution headers."""
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    try:
        from production.nim_endpoints import is_loopback_url, job_context_headers

        for k, v in job_context_headers(url).items():
            headers.setdefault(k, v)
        if is_loopback_url(url) and "X-Phonos-User-Id" not in headers:
            from flask import has_request_context

            if has_request_context() and session.get("user_id") is not None:
                headers["X-Phonos-User-Id"] = str(int(session["user_id"]))
    except Exception:  # noqa: BLE001 - best effort attribution
        pass
    return headers


def _extract_error_detail(raw: bytes) -> str:
    """Read FastAPI ``detail`` or FyreFly Cloud ``message`` / ``error.message`` from an HTTP error body."""
    try:
        parsed = json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(parsed, dict):
        return ""
    if parsed.get("detail"):
        return str(parsed["detail"])
    if parsed.get("message"):
        return str(parsed["message"])
    err = parsed.get("error")
    if isinstance(err, dict) and err.get("message"):
        return str(err["message"])
    if isinstance(err, str) and err:
        return err
    return ""


def _post_sync(url: str, body: dict, timeout: int, headers: Optional[dict] = None) -> dict:
    import socket as _socket
    import time as _time
    import uuid as _uuid

    from production.nim_endpoints import is_loopback_url

    data = json.dumps(body).encode("utf-8")
    headers = dict(headers) if headers is not None else _cellgemma_headers(url)
    is_local = is_loopback_url(url)
    if is_local and "Idempotency-Key" not in headers:
        headers["Idempotency-Key"] = f"cg-{_uuid.uuid4().hex}"
    max_attempts = 3 if is_local else 1
    result = None
    for attempt in range(1, max_attempts + 1):
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:  # noqa: S310 - admin-configured URL
                result = json.loads(response.read(64 * 1024 * 1024).decode("utf-8") or "{}")
            break
        except urllib.error.HTTPError as exc:
            if is_local and exc.code in (429, 503) and attempt < max_attempts:
                try:
                    wait = min(10.0, max(1.0, float((exc.headers.get("Retry-After") if exc.headers else None) or (2 * attempt))))
                except (TypeError, ValueError):
                    wait = float(2 * attempt)
                exc.close()
                _time.sleep(wait)
                continue
            detail = ""
            try:
                detail = _extract_error_detail(exc.read(4000) or b"")
            except Exception:  # noqa: BLE001
                pass
            status = 503 if exc.code == 503 else (400 if exc.code == 422 else 404 if exc.code == 404 else 502)
            raise CellGemmaError(str(detail or f"The CellGemma server answered with HTTP {exc.code}."), status) from exc
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", None)
            is_timeout = isinstance(exc, (_socket.timeout, TimeoutError)) or isinstance(reason, (_socket.timeout, TimeoutError))
            if is_local and not is_timeout and attempt < max_attempts:
                _time.sleep(float(attempt))
                continue
            raise CellGemmaError(f"Could not reach the CellGemma server: {exc}", 502) from exc
        except Exception as exc:  # noqa: BLE001
            raise CellGemmaError(f"Could not reach the CellGemma server: {exc}", 502) from exc
    if not isinstance(result, dict):
        raise CellGemmaError("The CellGemma server returned an unexpected answer.", 502)
    return result


def _post(url: str, body: dict, timeout: int) -> dict:
    # Capture thread-local job context and Flask session BEFORE offloading onto tpool worker thread.
    headers = _cellgemma_headers(url)
    return _offload(_post_sync, url, body, timeout, headers)


def _with_db(db, fn):
    """Run ``fn(db)`` using ``db``, the active Flask app context, or a short-lived ``app.app_context()``."""
    if db is not None:
        try:
            return fn(db)
        except Exception:  # noqa: BLE001
            return None
    try:
        from flask import has_app_context

        if has_app_context():
            return fn(get_db())
        with app.app_context():
            return fn(get_db())
    except Exception:  # noqa: BLE001 - no DB configured (standalone unit tests)
        return None


def call_predict(url: str, body: dict, *, timeout: int | None = None, db=None) -> dict:
    """POST one prediction to the container and return the enriched result (shared by the page and Pandora).

    The limit follows this model's own history (``helpers/dynamic_timeout``): slow-but-normal calls are never
    cut, and after a failed attempt the next one gets the cold-GPU allowance (a spot VM, pull and load).
    When targeting a FyreFly Cloud forwarder, the cold-start floor (>= COLD_START_WAIT, 2700 s) always applies.
    """
    import time as _time

    from ..helpers import dynamic_timeout
    from ..helpers import fyrefly_cloud_client as fcc

    is_cloud_fwd = bool(_with_db(db, lambda d: fcc.is_forwarder_url(url, db=d))) or fcc.is_forwarder_url(url)
    base_floor = max(PREDICT_TIMEOUT_S, int(fcc.COLD_START_WAIT), 2700) if is_cloud_fwd else PREDICT_TIMEOUT_S
    if timeout is not None:
        limit = int(timeout)
    else:
        dyn = _with_db(db, lambda d: dynamic_timeout.timeout_for(d, MODEL_ID, base=base_floor, cold=is_cloud_fwd))
        limit = int(dyn or base_floor)
    started = _time.time()
    try:
        result = enrich(_post(url, body, limit))
    except CellGemmaError as exc:
        cold = exc.status in (502, 504) or "timed out" in str(exc).lower()
        _with_db(db, lambda d: dynamic_timeout.record(d, MODEL_ID, _time.time() - started, False, cold_failure=cold))
        raise
    except Exception:
        _with_db(db, lambda d: dynamic_timeout.record(d, MODEL_ID, _time.time() - started, False, cold_failure=True))
        raise
    _with_db(db, lambda d: dynamic_timeout.record(d, MODEL_ID, _time.time() - started, True))
    result["request"] = {k: v for k, v in body.items() if k != "control_expression"}
    result["label"] = label_for(body)
    return result


def call_prompt(url: str, body: dict, *, timeout: int = 60) -> dict:
    """The exact Stage-1 prompt from the container's ``/prompt`` route (no generation)."""
    prompt_url = (url[: -len(API_PATH)] + PROMPT_PATH) if url.endswith(API_PATH) else url.rsplit("/", 1)[0] + "/prompt"
    try:
        return _post(prompt_url, body, timeout)
    except CellGemmaError as exc:
        if exc.status == 404:
            raise CellGemmaError("This CellGemma server is older and has no prompt preview; redeploy it from the "
                                 "Model Library.", 501) from exc
        raise


@app.route("/api/cellgemma/prompt", methods=["POST"])
@login_required
@csrf_protect
def cellgemma_prompt():
    db = get_db()
    url = endpoint_url(db)
    if not url:
        return _err(server_status("")["detail"], 503)
    try:
        body = build_request(request.get_json(silent=True) or {})
        return jsonify({"status": "success", "result": call_prompt(url, body)})
    except ValueError as exc:
        return _err(str(exc))
    except CellGemmaError as exc:
        return _err(str(exc), exc.status)


@app.route("/api/cellgemma/predict", methods=["POST"])
@login_required
@csrf_protect
@model_access_required("cellgemma")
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
