"""API routes for the built-in Chai-1 biomolecular complex model (self-hosted / FyreFly Cloud)."""
from __future__ import annotations

import os

import requests
from flask import jsonify, redirect, request, session

from ..app import app, logger
from ..helpers import get_db, login_required
from ..helpers.model_access import model_access_required
from ..helpers.nim_endpoints import (
    auth_headers as _auth_headers,
    hosted_wait_headers as _wait_headers,
    key_missing as _key_missing,
    live_nim_url as _live_url,
    post_read_timeout as _read_timeout,
)
try:
    from ..helpers.nim_endpoints import nim_url as _nim_url
except Exception:  # pragma: no cover - minimal worker environments
    def _nim_url(_ids, env_var, default):
        return os.getenv(env_var, default)
from ..helpers.security import csrf_protect

CHAI1_DEFAULT_URL = "https://health.api.nvidia.com/v1/biology/chaidiscovery/chai1/predict"
CHAI1_URL = _nim_url(("chai1",), "CHAI1_API_URL", CHAI1_DEFAULT_URL)


def current_chai1_url() -> str:
    return _live_url(("chai1",), "CHAI1_API_URL", CHAI1_DEFAULT_URL)


@app.route("/chai1")
@login_required
def chai1_page():
    return redirect("/dashboard#submit-job", code=302)


@app.route("/api/chai1/predict", methods=["POST"])
@login_required
@csrf_protect
@model_access_required("chai1")
def chai1_predict():
    endpoint_url = current_chai1_url()
    data = request.get_json(silent=True) or {}
    sequence = str(data.get("sequence") or "").strip()
    if not sequence:
        return jsonify({"error": True, "message": "No protein sequence provided"}), 400
    payload = {"sequence": sequence}
    for key in ("additional_chains", "ligand_smiles", "num_trunk_recycles", "num_diffn_timesteps", "seed"):
        val = data.get(key)
        if val not in (None, ""):
            payload[key] = val
    try:
        from ..helpers.model_providers import resolve_nvidia_api_key

        api_key = resolve_nvidia_api_key(user_id=session.get("user_id"))
    except Exception:  # noqa: BLE001
        api_key = ""
    if _key_missing(endpoint_url, api_key):
        return jsonify({"error": True, "message": "Model backend is not configured."}), 503
    headers = {
        **_auth_headers(endpoint_url, api_key),
        **_wait_headers(endpoint_url),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        response = requests.post(endpoint_url, headers=headers, json=payload,
                                 timeout=(30, _read_timeout(endpoint_url, 300)))
    except requests.exceptions.Timeout:
        return jsonify({"error": True, "message": "Chai-1 request timed out"}), 504
    except requests.exceptions.RequestException as exc:
        logger.warning("Chai-1 request failed: %s", exc)
        return jsonify({"error": True, "message": f"Chai-1 request failed: {exc}"}), 502
    if response.status_code >= 400:
        try:
            body = response.json()
        except ValueError:
            body = {"error": True, "message": (response.text or "Chai-1 request failed")[:500]}
        return jsonify(body), response.status_code
    try:
        result = response.json()
    except ValueError:
        result = {"structure": response.text, "format": "cif"}
    return jsonify(result)


@app.route("/api/chai1/info", methods=["GET"])
@login_required
def chai1_info():
    return jsonify({
        "model": "Chai-1",
        "provider": "Chai Discovery",
        "description": "Biomolecular complex structure prediction (proteins, nucleic acids, glycans and ligands)",
        "input_formats": {"sequence": "protein sequence", "additional_chains": "protein:/dna:/rna:/glycan: lines",
                          "ligand_smiles": "SMILES"},
        "parameters": {
            "num_trunk_recycles": {"min": 1, "max": 10, "default": 3},
            "num_diffn_timesteps": {"min": 10, "max": 400, "default": 200},
            "seed": {"min": 0, "max": 999999, "default": 42},
        },
        "output_format": "mmCIF",
    })
