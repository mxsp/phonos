"""Local Remote Workers: discovery, pairing and heartbeat for ``phonos_local_worker.py``; admin approval.

Worker-facing routes take no login (the worker has no account): pairing only creates a request an
admin must approve after comparing the code, and heartbeats need the token issued at approval.
"""
from __future__ import annotations

import logging

from flask import Response, jsonify, request, send_file

from ..app import app
from ..helpers import admin_required, get_db
from ..helpers import remote_workers as rw
from ..helpers.security import csrf_protect

logger = logging.getLogger(__name__)
API = "/api/remote-workers/v1"


def _err(msg: str, code: int = 400):
    return jsonify({"status": "error", "message": msg}), code


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


# --------------------------------------------------------------------------- worker-facing
@app.route(f"{API}/hello", methods=["GET"])
def api_remote_worker_hello():
    try:
        return _no_store(jsonify(rw.hello()))
    except Exception as exc:  # noqa: BLE001 - e.g. cryptography missing
        logger.warning("Remote worker hello failed: %s", exc)
        return _err("Remote workers are not available on this server.", 503)


@app.route(f"{API}/pair", methods=["POST"])
def api_remote_worker_pair():
    try:
        res = rw.create_request(get_db(), request.get_json(silent=True) or {}, request.remote_addr or "")
    except rw.PairingError as exc:
        return _err(str(exc), 429 if "Too many" in str(exc) else 400)
    return _no_store(jsonify(res)), 201


@app.route(f"{API}/pair/<rid>", methods=["GET"])
def api_remote_worker_pair_status(rid: str):
    try:
        res = rw.poll_request(get_db(), rid, request.headers.get("X-Pair-Secret", ""))
    except rw.PairingError as exc:
        return _err(str(exc), 404)
    return _no_store(jsonify(res))


@app.route(f"{API}/heartbeat", methods=["POST"])
def api_remote_worker_heartbeat():
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    try:
        res = rw.heartbeat(get_db(), token, request.get_json(silent=True) or {}, request.remote_addr or "")
    except rw.Revoked as exc:
        return _err(str(exc), 401)
    return _no_store(jsonify(res))


@app.route(f"{API}/script", methods=["GET"])
def api_remote_worker_script():
    path = rw.script_path()
    if not path.is_file():
        return _err("Worker script not found on this server.", 404)
    return send_file(str(path), mimetype="text/x-python", as_attachment=True, download_name="phonos_local_worker.py")


@app.route(f"{API}/<any('setup.sh', 'setup.ps1'):kind>", methods=["GET"])
def api_remote_worker_setup_script(kind: str):
    """Setup/control script (Linux/macOS sh or Windows PowerShell) that already knows this server's address."""
    text = rw.setup_script(kind, request.host_url)
    if text is None:
        return _err("Setup script not found on this server.", 404)
    resp = Response(text, mimetype="text/plain; charset=utf-8")
    resp.headers["Content-Disposition"] = f"attachment; filename={rw.SETUP_SCRIPTS[kind]}"
    return _no_store(resp)


# --------------------------------------------------------------------------- admin
@app.route("/api/admin/remote-workers", methods=["GET"])
@admin_required
def api_admin_remote_workers():
    return jsonify({"status": "success", **rw.remote_machines(get_db())})


@app.route("/api/admin/remote-workers/requests/<rid>/approve", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_remote_worker_approve(rid: str):
    data = request.get_json(silent=True) or {}
    try:
        target = rw.approve_request(get_db(), rid, data.get("name"))
    except rw.PairingError as exc:
        return _err(str(exc), 404 if "Unknown" in str(exc) else 400)
    return jsonify({"status": "success", "target": target})


@app.route("/api/admin/remote-workers/requests/<rid>/reject", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_remote_worker_reject(rid: str):
    try:
        rw.reject_request(get_db(), rid)
    except rw.PairingError as exc:
        return _err(str(exc), 404)
    return jsonify({"status": "success"})
