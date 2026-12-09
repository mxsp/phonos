"""Cloud GPUs: rented GPU VMs that Phonos sets up over SSH and pairs as Remote Workers (admin only).

  GET    /api/admin/cloud-gpus                     Phonos's SSH public key, user name, cloud-init; all cloud GPUs
  POST   /api/admin/cloud-gpus                     add one {name, host, port, user} and start its setup
  PATCH  /api/admin/cloud-gpus/<id>                change name / address / port / user (spot VM on a new IP)
  POST   /api/admin/cloud-gpus/<id>/setup          run the setup again {trust_new_host_key}
  POST   /api/admin/cloud-gpus/<id>/reconnect      restart the SSH link
  GET    /api/admin/cloud-gpus/<id>/log?since=N    setup log lines
  DELETE /api/admin/cloud-gpus/<id>?uninstall=1    uninstall on the VM (best effort), remove the deploy target

See ``helpers/cloud_workers.py`` for the flow and the SSH link.
"""
from __future__ import annotations

import logging

from flask import jsonify, request, session

from ..app import app
from ..helpers import admin_required, get_db
from ..helpers import cloud_workers as cw
from ..helpers import remote_links
from ..helpers.security import csrf_protect

logger = logging.getLogger(__name__)
BASE = "/api/admin/cloud-gpus"


def _err(msg: str, code: int = 400):
    return jsonify({"status": "error", "message": msg}), code


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _actor() -> str:
    return str(session.get("username") or session.get("user_id") or "")


def _audit(action: str, ref: str, result: str = "success", **details) -> None:
    try:
        from ..helpers.audit_log import log_audit_event

        log_audit_event("admin.cloud_gpu", action, result=result, resource_type="cloud_gpu", resource_id=ref,
                        details=details or None)
    except Exception as exc:  # noqa: BLE001 - auditing must never break the action
        logger.warning("Cloud GPU audit log failed (%s %s): %s", action, ref, exc)


@app.route(BASE, methods=["GET"])
@admin_required
def api_admin_cloud_gpus():
    db = get_db()
    try:
        ident = cw.identity_info()
    except Exception as exc:  # noqa: BLE001 - e.g. cryptography missing
        logger.warning("Cloud GPU identity unavailable: %s", exc)
        return _err("Cloud GPUs are not available on this server (SSH key could not be created).", 503)
    try:
        cw.sync(db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Cloud GPU links could not be updated: %s", exc)
    items = [cw.public_view(db, r) for r in sorted(cw.records(db).values(), key=lambda r: r.get("created") or 0)]
    return _no_store(jsonify({"status": "success", "identity": ident, "items": items,
                              "allow_internet": remote_links.allow_internet(db)}))


@app.route(BASE, methods=["POST"])
@admin_required
@csrf_protect
def api_admin_cloud_gpu_add():
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        rec = cw.create_record(db, data)
    except cw.CloudError as exc:
        return _err(str(exc))
    _audit("add", rec["id"], name=rec["name"], host=rec["host"], port=rec["port"], user=rec["user"], by=_actor())
    started, note = True, ""
    try:
        cw.start_setup(app, db, rec["id"])
        _audit("setup", rec["id"], by=_actor())
    except cw.CloudError as exc:
        started, note = False, str(exc)
    return jsonify({"status": "success", "item": cw.public_view(db, cw.get_record(db, rec["id"]) or rec),
                    "started": started, "message": note})


@app.route(f"{BASE}/<cid>", methods=["PATCH"])
@admin_required
@csrf_protect
def api_admin_cloud_gpu_edit(cid: str):
    data = request.get_json(silent=True) or {}
    fields = {k: data[k] for k in ("name", "host", "port", "user") if k in data}
    if not fields:
        return _err("Nothing to change.")
    db = get_db()
    try:
        rec = cw.edit_record(db, cid, fields)
    except cw.CloudError as exc:
        return _err(str(exc), 404 if "Unknown" in str(exc) else 400)
    _audit("edit", cid, by=_actor(), **fields)
    return jsonify({"status": "success", "item": cw.public_view(db, rec)})


@app.route(f"{BASE}/<cid>/setup", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_cloud_gpu_setup(cid: str):
    data = request.get_json(silent=True) or {}
    trust = data.get("trust_new_host_key") is True
    db = get_db()
    try:
        cw.start_setup(app, db, cid, reset_host_key=trust)
    except cw.CloudError as exc:
        return _err(str(exc), 404 if "Unknown" in str(exc) else 409)
    _audit("setup", cid, by=_actor(), trust_new_host_key=trust)
    return jsonify({"status": "success", "item": cw.public_view(db, cw.get_record(db, cid) or {"id": cid})})


@app.route(f"{BASE}/<cid>/reconnect", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_cloud_gpu_reconnect(cid: str):
    db = get_db()
    if not cw.get_record(db, cid):
        return _err("Unknown cloud GPU.", 404)
    cw.restart_link(db, cid)
    _audit("reconnect", cid, by=_actor())
    return jsonify({"status": "success", "item": cw.public_view(db, cw.get_record(db, cid))})


@app.route(f"{BASE}/<cid>/log", methods=["GET"])
@admin_required
def api_admin_cloud_gpu_log(cid: str):
    db = get_db()
    rec = cw.get_record(db, cid)
    if not rec:
        return _err("Unknown cloud GPU.", 404)
    try:
        since = max(0, int(request.args.get("since") or 0))
    except ValueError:
        since = 0
    lines = cw.read_log(db, cid)
    return _no_store(jsonify({"status": "success", "lines": lines[since:], "next": len(lines),
                              "item": cw.public_view(db, rec)}))


@app.route(f"{BASE}/<cid>", methods=["DELETE"])
@admin_required
@csrf_protect
def api_admin_cloud_gpu_remove(cid: str):
    uninstall = request.args.get("uninstall", "1") not in ("0", "false", "no")
    db = get_db()
    try:
        res = cw.remove(db, cid, uninstall=uninstall)
    except cw.CloudError as exc:
        return _err(str(exc), 404 if "Unknown" in str(exc) else 409)
    try:
        remote_links.ensure(db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Remote worker links could not be updated: %s", exc)
    _audit("remove", cid, by=_actor(), uninstall=uninstall, note=res.get("note") or "")
    return jsonify({"status": "success", **res})
