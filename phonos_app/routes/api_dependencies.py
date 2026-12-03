"""Server Settings → Dependencies (and the setup wizard): check, install and relaunch what Phonos needs.

Admin-only, except during first-run setup: while no account exists, a browser on this machine
(loopback) may use these routes so the wizard can install Docker/Redis before the first admin exists.
A sudo password is accepted only over loopback or HTTPS; it lives in memory for that one job.
The work is done by :mod:`phonos_app.helpers.dep_installer`.
"""
from __future__ import annotations

import logging
import os
from functools import wraps
from pathlib import Path

from flask import jsonify, request, session

from ..app import app
from ..helpers import dep_installer as inst
from ..helpers import get_db
from ..helpers.auth import admin_required
from ..helpers.runtime_settings import is_loopback
from ..helpers.security import csrf_protect

logger = logging.getLogger(__name__)


def _err(msg: str, code: int = 400):
    return jsonify({"status": "error", "message": msg}), code


def _base_dir() -> Path:
    raw = os.environ.get("PHONOS_DATA_DIR")
    if raw:
        d = Path(raw)
    else:
        from ..launcher import _default_base_dir

        d = _default_base_dir()
    return d.parent if d.name in ("playground", "production") else d


def _first_run_local() -> bool:
    if not is_loopback(request.remote_addr or ""):
        return False
    try:
        row = get_db().execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        cnt = row["cnt"] if hasattr(row, "keys") else row[0]
        return int(cnt or 0) == 0
    except Exception:  # noqa: BLE001 - no users table yet counts as first run
        return True


def admin_or_first_run(f):
    admin_f = admin_required(f)

    @wraps(f)
    def wrapper(*args, **kwargs):
        if _first_run_local():
            return f(*args, **kwargs)
        return admin_f(*args, **kwargs)

    return wrapper


def _audit(action: str, result: str = "success", **details) -> None:
    try:
        from ..helpers.audit_log import log_audit_event

        log_audit_event("admin.dependencies", action, result=result, resource_type="server",
                        resource_id="dependencies", details=details or None)
    except Exception as exc:  # noqa: BLE001 - auditing must never break the action
        logger.warning("Dependencies audit log failed (%s): %s", action, exc)


@app.route("/api/admin/dependencies", methods=["GET"])
@admin_or_first_run
def api_dependencies():
    plan = inst.plan(_base_dir())
    plan["password_allowed"] = request.is_secure or is_loopback(request.remote_addr or "")
    return jsonify({"status": "success", **plan})


@app.route("/api/admin/dependencies/fix", methods=["POST"])
@admin_or_first_run
@csrf_protect
def api_dependencies_fix():
    data = request.get_json(silent=True) or {}
    items = data.get("items")
    if items in (None, "all", "missing"):
        plan = inst.plan(_base_dir())
        items = [k for k in inst.FIXABLE if k in plan["fixable"]] + ["relaunch"]
    elif not isinstance(items, list):
        return _err("items must be a list.")
    password = data.get("password") or None
    if password and not (request.is_secure or is_loopback(request.remote_addr or "")):
        return _err("For safety the sudo password is only accepted on this machine or over HTTPS.", 403)
    try:
        job_id = inst.start_fix(_base_dir(), [str(i) for i in items], password=password,
                                mode=os.environ.get("PHONOS_MODE"),
                                actor=str(session.get("username") or "setup"), app=app,
                                restart_after=bool(data.get("restart")))
    except ValueError as exc:
        return _err(str(exc), 409 if "already running" in str(exc) else 400)
    _audit("fix", items=items, with_password=bool(password))
    return jsonify({"status": "success", "job_id": job_id})


@app.route("/api/admin/dependencies/jobs/<job_id>", methods=["GET"])
@admin_or_first_run
def api_dependencies_job(job_id: str):
    job = inst.get_job(job_id)
    if not job:
        return _err("Job not found (the server may have restarted).", 404)
    return jsonify({"status": "success", "job": job})


@app.route("/api/admin/dependencies/settings", methods=["PUT"])
@admin_required
@csrf_protect
def api_dependencies_settings():
    data = request.get_json(silent=True) or {}
    settings = inst.load_settings(_base_dir())
    if "auto_on_launch" in data:
        settings["auto_on_launch"] = bool(data["auto_on_launch"])
    inst.save_settings(_base_dir(), settings)
    _audit("settings", **settings)
    return jsonify({"status": "success", "settings": settings,
                    "auto_on_launch": inst.auto_on_launch_enabled(_base_dir())})
