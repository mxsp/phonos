#!/usr/bin/env python3
"""CellGemma classic job worker.

Runs one CellGemma (google/cellgemma-e4b) perturbation prediction on the self-hosted container
(``deploy/models/cellgemma``, deployed from the Model Library) and stores the result as job files:

* ``<job_id>_cellgemma.json`` the full answer: every emitted gene with untreated, mean-shift baseline,
  residual, predicted log1p expression and log-fold change; the Stage-1 prompt and raw ``+GENE/-GENE`` text
* ``<job_id>_degs.csv``       the same genes as a table

The request is built by the CellGemma Studio relay (``phonos_app/routes/api_cellgemma.build_request``), so
the job, the Studio page, the CellGemma Live add-on and Copilot send identical, model-card-conformant prompts.
The job runs in-process (``helpers/inprocess_runner.py``); the endpoint is the Model Library deployment or
``PHONOS_CELLGEMMA_URL`` / ``CELLGEMMA_API_URL``.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import logging
import time
from typing import Any, Dict

WORKER_TYPE = "cellgemma"
logger = logging.getLogger(__name__)

CSV_COLUMNS = ["gene", "direction", "model_rank", "emit_rank", "control_log1p", "mean_shift_baseline_log1p",
               "mean_shift", "cellgemma_residual", "predicted_log1p", "delta_log1p", "fold_change_1p", "pct_change"]


def _relay():
    from phonos_app.routes import api_cellgemma

    return api_cellgemma


def request_from_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """Translate the job form's parameters to the Studio relay's request."""
    from phonos_app.helpers.cellgemma_jobs import request_from_params as translate

    return translate(params)


def degs_csv(result: Dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_COLUMNS)
    for row in result.get("all_genes") or result.get("changes") or []:
        writer.writerow([row.get("gene"), row.get("direction"), row.get("rank"), row.get("emit_rank"),
                         row.get("control", row.get("baseline")), row.get("mean_baseline", row.get("global_mean")),
                         row.get("mean_shift"), row.get("residual"), row.get("predicted"), row.get("lfc"),
                         row.get("fold_change"), row.get("pct_change")])
    return buf.getvalue()


def summary_for_metadata(result: Dict[str, Any]) -> Dict[str, Any]:
    """The small part of the answer kept in the job's metadata (lists, overview cards, Copilot)."""
    def slim(rows):
        return [{k: r.get(k) for k in ("gene", "direction", "rank", "lfc", "pct_change", "control", "predicted",
                                       "mean_shift", "residual")} for r in rows]

    return {
        "model": result.get("model") or "google/cellgemma-e4b",
        "label": result.get("label"),
        "headline": result.get("headline"),
        "dataset": result.get("dataset"),
        "perturbation_type": (result.get("request") or {}).get("perturbation_type"),
        "count_up": result.get("count_up"),
        "count_down": result.get("count_down"),
        "cell": result.get("cell") or {},
        "truncated": bool(result.get("truncated")),
        "decoded": bool(result.get("decoded")),
        "warnings": list(result.get("warnings") or [])[:6],
        "top_up": slim(result.get("top_up") or []),
        "top_down": slim(result.get("top_down") or []),
        "up_genes": (result.get("up_genes") or [])[:100],
        "down_genes": (result.get("down_genes") or [])[:100],
    }


def _error(job_id: str, worker_id: str, started: float, message: str) -> Dict[str, Any]:
    return {"job_id": job_id, "worker_id": worker_id, "status": "error", "message": message,
            "model_used": WORKER_TYPE, "execution_time": round(time.time() - started, 2)}


def process_cellgemma_job(job: Dict[str, Any], worker_id: str = "cellgemma-worker") -> Dict[str, Any]:
    """Execute one classic CellGemma job against the configured CellGemma endpoint."""
    job_id = str(job.get("job_id") or "cellgemma-job")
    started = time.time()
    try:
        cg = _relay()
    except Exception as exc:  # noqa: BLE001
        return _error(job_id, worker_id, started, f"The CellGemma integration is not available here: {exc}")

    params = dict(job.get("custom_params") or {})
    params.update(job.get("params") or {})
    try:
        body = cg.build_request(request_from_params(params))
    except ValueError as exc:
        return _error(job_id, worker_id, started, f"Invalid CellGemma input: {exc}")

    url = cg.resolve_endpoint_url()
    if not url:
        return _error(job_id, worker_id, started,
                      "No CellGemma server is connected. An administrator can deploy it under Server Settings → "
                      "Model Library → CellGemma (or set PHONOS_CELLGEMMA_URL).")
    try:
        result = cg.call_predict(url, body)
    except cg.CellGemmaError as exc:
        return _error(job_id, worker_id, started, f"CellGemma: {exc}")

    result["job_id"] = job_id
    json_bytes = json.dumps(result, indent=2, ensure_ascii=False).encode("utf-8")
    csv_bytes = degs_csv(result).encode("utf-8")
    json_filename = f"{job_id}_cellgemma.json"
    csv_filename = f"{job_id}_degs.csv"
    message = f"CellGemma: {result.get('headline') or 'prediction complete'}."
    if result.get("truncated"):
        message += " The gene list hit the token budget (raise Max new tokens for the full list)."
    return {
        "job_id": job_id,
        "worker_id": worker_id,
        "status": "success",
        "message": message,
        "model_used": WORKER_TYPE,
        "execution_time": round(time.time() - started, 2),
        "output_filename": json_filename,
        "output_file_content": base64.b64encode(json_bytes).decode("ascii"),
        "artifacts": [
            {"name": "cellgemma_degs_csv", "filename": csv_filename,
             "display_name": "Predicted genes: expression & log-fold change (CSV)", "type": "csv",
             "content_b64": base64.b64encode(csv_bytes).decode("ascii")},
        ],
        "cellgemma_output": summary_for_metadata(result),
    }
