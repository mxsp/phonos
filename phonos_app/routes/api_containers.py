"""Server Settings → Containers: admin API for database, notebook and model-server containers.

Every route is admin-only; every state-changing route also needs the CSRF token.
The work is done by :mod:`phonos_app.helpers.container_manager`.
"""
from __future__ import annotations

import logging

from flask import jsonify, request, session

from ..app import app
from ..helpers import admin_required
from ..helpers import container_manager as cm
from ..helpers import resource_guard
from ..helpers.security import csrf_protect

logger = logging.getLogger(__name__)


def _err(msg: str, code: int = 400):
    return jsonify({"status": "error", "message": msg}), code


def _actor() -> str:
    return str(session.get("username") or session.get("user_id") or "")


def _audit(action: str, ref: str, result: str = "success", **details) -> None:
    try:
        from ..helpers.audit_log import log_audit_event

        log_audit_event("admin.container", action, result=result, resource_type="container",
                        resource_id=ref, details=details or None)
    except Exception as exc:  # noqa: BLE001 - auditing must never break the action
        logger.warning("Container audit log failed (%s %s): %s", action, ref, exc)


def _guarded(fn):
    """Map the module's exceptions to JSON answers."""
    try:
        return fn()
    except cm.ContainerNotManaged as exc:
        return _err(str(exc), 404)
    except ValueError as exc:
        return _err(str(exc), 400)
    except cm.DockerUnavailable as exc:
        return jsonify({"status": "error", "docker": {"available": False, "detail": str(exc)},
                        "message": str(exc)}), 503
    except cm.DockerError as exc:
        return _err(f"Docker error: {exc}", 502)


def _local_notebook_runtime_rows(existing_rows: list) -> list:
    """Include active in-process / local-Python notebook sessions so they appear under Notebook runtimes."""
    try:
        from ..helpers.kernel_manager import kernel_manager
    except Exception:
        return []
    existing_sessions = {str(r.get("notebook_session") or "") for r in (existing_rows or []) if r.get("notebook_session")}
    existing_ids = {str(r.get("id") or "") for r in (existing_rows or [])}
    rows = []
    for sid, sess in list((getattr(kernel_manager, "sessions", None) or {}).items()):
        if not sess:
            continue
        if str(sid) in existing_sessions:
            continue
        cid = str(getattr(sess, "container_id", "") or "")
        if cid and cid[:12] in existing_ids:
            continue
        is_local = bool(getattr(sess, "is_virtual", False)) or cid.startswith("local-")
        if not is_local:
            continue
        runtime_lvl = str(getattr(sess, "runtime_level", None) or "python")
        is_wolfram = runtime_lvl == "wolfram"
        rows.append({
            "id": f"local-nb-{str(sid)[:12]}",
            "name": f"phonos-nb-local-{str(sid)[:8]}",
            "kind": "notebook",
            "template": "local-wolfram" if is_wolfram else "local-python",
            "managed_by": "notebook_local",
            "model_id": "",
            "compose_project": "",
            "core": False,
            "image": "Wolfram service" if is_wolfram else "Local Python (subprocess)",
            "state": "running",
            "status": "Running (local runtime)",
            "health": "healthy",
            "ports": [],
            "created": None,
            "expose_lan": False,
            "autostart": None,
            "local_process": True,
            "notebook_id": str(getattr(sess, "notebook_id", "") or ""),
            "notebook_session": str(sid),
            "notebook_user": str(getattr(sess, "user_id", "") or ""),
            "notebook_project": "",
            "notebook_runtime": runtime_lvl,
        })
    return rows


def _stop_local_notebook_runtime(ref: str):
    """Stop an active local-Python notebook session referenced as ``local-nb-<prefix>``."""
    if not ref.startswith("local-nb-"):
        return None
    prefix = ref[len("local-nb-"):]
    from ..helpers.kernel_manager import kernel_manager

    for sid in list((getattr(kernel_manager, "sessions", None) or {}).keys()):
        if str(sid).startswith(prefix):
            kernel_manager.stop_session(sid)
            return {"id": ref, "name": f"phonos-nb-local-{str(sid)[:8]}", "managed_by": "notebook_local",
                    "model_id": "", "removed_volumes": [], "state": "stopped"}
    raise cm.ContainerNotManaged("Notebook runtime session not found.")


@app.route("/api/admin/containers", methods=["GET"])
@admin_required
def api_containers_list():
    from ..helpers import model_deploy as _dep
    docker = _dep._offload_io(cm.status)
    out = {"status": "success", "docker": docker, "templates": cm.public_templates(),
           "jobs": cm.active_jobs(), "containers": {k: [] for k in cm.KINDS},
           "guard": {"enabled": resource_guard.enabled(), "events": list(resource_guard.EVENTS)[:10]}}
    if docker["available"]:
        try:
            out.update(_dep._offload_io(cm.list_containers, with_stats=request.args.get("stats") == "1"))
        except cm.DockerUnavailable as exc:
            out["docker"] = {"available": False, "detail": str(exc)}
        except cm.DockerError as exc:
            out["error"] = f"Docker error: {exc}"
    nb_list = out.setdefault("containers", {}).setdefault("notebook", [])
    local_rows = _local_notebook_runtime_rows(nb_list)
    if local_rows:
        nb_list.extend(local_rows)
        out["count"] = int(out.get("count") or 0) + len(local_rows)
    return jsonify(out)


@app.route("/api/admin/containers/guard", methods=["GET"])
@admin_required
def api_containers_guard():
    """Memory guard: host memory, the budget for model containers, what is reserved and recent actions."""
    from ..helpers import autostart

    return _guarded(lambda: jsonify({"status": "success", "guard": resource_guard.status(),
                                     "autostart": autostart.status()}))


@app.route("/api/admin/containers/<ref>/autostart", methods=["PUT"])
@admin_required
@csrf_protect
def api_containers_autostart(ref: str):
    on = (request.get_json(silent=True) or {}).get("autostart")

    def run():
        result = cm.set_autostart(ref, on, _actor())
        _audit("autostart", ref, enabled=bool(on))
        return jsonify({"status": "success", **result})

    return _guarded(run)


@app.route("/api/admin/containers", methods=["POST"])
@admin_required
@csrf_protect
def api_containers_create():
    def run():
        body = dict(request.get_json(silent=True) or {})
        accept = body.pop("accept_license", False) is True
        tpl_id = str(body.get("template") or "")
        if tpl_id.startswith("model-"):  # Model Library recipe: restricted weights need accepted terms
            from ..helpers import model_licenses as lic
            from ..helpers.model_catalog import CATALOG_BY_ID
            from ..helpers import get_db

            model = CATALOG_BY_ID.get(tpl_id[len("model-"):])
            if model:
                try:
                    lic.require_acceptance(get_db(), model, accept, session.get("user_id"),
                                           str(session.get("username") or ""))
                except lic.LicenseNotAccepted as exc:
                    return jsonify({"status": "error", "message": str(exc), "license": exc.payload}), 409
        spec = cm.validate_create(body)
        job_id = cm.start_create_job(spec, actor=_actor())
        _audit("create", spec["container_name"], template=spec["template"]["id"], host_port=spec["host_port"],
               expose_lan=spec["expose_lan"], memory_mb=spec["memory_mb"], cpus=spec["cpus"], gpu=spec["gpu"])
        return jsonify({"status": "success", "job_id": job_id, "name": spec["container_name"]}), 202

    return _guarded(run)


@app.route("/api/admin/containers/jobs/<job_id>", methods=["GET"])
@admin_required
def api_containers_job(job_id: str):
    if not job_id.isalnum() or len(job_id) > 32:
        return _err("Invalid job id.")
    job = cm.get_job(job_id)
    if not job:
        return _err("Job not found.", 404)
    return jsonify({"status": "success", "job": job})


@app.route("/api/admin/containers/<ref>", methods=["GET"])
@admin_required
def api_containers_inspect(ref: str):
    return _guarded(lambda: jsonify({"status": "success", "container": cm.inspect(ref)}))


@app.route("/api/admin/containers/<ref>/logs", methods=["GET"])
@admin_required
def api_containers_logs(ref: str):
    def run():
        try:
            tail = int(request.args.get("tail", 200))
        except (TypeError, ValueError):
            raise ValueError("tail must be a number.") from None
        return jsonify(dict(cm.logs(ref, tail), status="success"))

    return _guarded(run)


@app.route("/api/admin/containers/<ref>/settings", methods=["GET"])
@admin_required
def api_containers_settings_get(ref: str):
    return _guarded(lambda: jsonify({"status": "success", "config": cm.current_config(ref)}))


@app.route("/api/admin/containers/<ref>/settings", methods=["PUT"])
@admin_required
@csrf_protect
def api_containers_settings_put(ref: str):
    def run():
        old, spec, mode = cm.plan_reconfigure(ref, request.get_json(silent=True) or {})
        if mode == "none":
            return jsonify({"status": "success", "mode": "none"})
        if mode == "live":
            result = cm.apply_live(ref, spec)
            _audit("resize", old["id"], memory_mb=spec["memory_mb"], cpus=spec["cpus"])
            return jsonify(dict(result, status="success"))
        job_id = cm.start_recreate_job(ref, spec, actor=_actor())
        _audit("reconfigure", old["id"], host_port=spec["host_port"], expose_lan=spec["expose_lan"],
               gpu=spec["gpu"], settings=spec["settings"])
        return jsonify({"status": "success", "mode": "recreate", "job_id": job_id}), 202

    return _guarded(run)


@app.route("/api/admin/containers/<ref>/data", methods=["GET"])
@admin_required
def api_containers_data_status(ref: str):
    return _guarded(lambda: jsonify({"status": "success", "data": cm.data_status(ref)}))


@app.route("/api/admin/containers/<ref>/data/init", methods=["POST"])
@admin_required
@csrf_protect
def api_containers_data_init(ref: str):
    def run():
        result = cm.data_initialise(ref)
        _audit("initialise_data", ref)
        return jsonify({"status": "success", "result": result})

    return _guarded(run)


@app.route("/api/admin/containers/<ref>/register", methods=["POST"])
@admin_required
@csrf_protect
def api_containers_register(ref: str):
    def run():
        from ..helpers import get_db

        result = cm.register_model(ref, get_db(), session.get("user_id"))
        _audit("register_model", ref, custom_model_id=result["custom_model_id"])
        return jsonify(dict(result, status="success"))

    return _guarded(run)


@app.route("/api/admin/containers/<ref>/<verb>", methods=["POST"])
@admin_required
@csrf_protect
def api_containers_action(ref: str, verb: str):
    def run():
        if ref.startswith("local-nb-"):
            if verb != "stop":
                raise ValueError("Local notebook runtimes only support stop.")
            result = _stop_local_notebook_runtime(ref)
            _audit(verb, result["id"])
            return jsonify(dict(result, status="success"))
        result = cm.action(ref, verb)
        _audit(verb, result["id"])
        return jsonify(dict(result, status="success"))

    return _guarded(run)


@app.route("/api/admin/containers/<ref>", methods=["DELETE"])
@admin_required
@csrf_protect
def api_containers_remove(ref: str):
    def run():
        if ref.startswith("local-nb-"):
            result = _stop_local_notebook_runtime(ref)
            _audit("remove", result["id"], name=result["name"], managed_by=result["managed_by"])
            return jsonify(dict(result, status="success"))
        data = request.get_json(silent=True) or {}
        result = cm.remove(ref, delete_data=data.get("delete_data") is True,
                           confirm_core=data.get("confirm_core") is True)
        if result["managed_by"] == "model_library" and result["model_id"]:
            # Same clean-up as Model Library -> Remove: forget the deployment, stop routing jobs to it.
            from ..helpers import get_db
            from ..helpers import model_deploy as md

            db = get_db()
            # A deploy still running would otherwise create the container (and its record) again.
            md.cancel_deploy(result["model_id"])
            with md._STORE_LOCK:
                if result["model_id"] in md.CATALOG_BY_ID:
                    md.stop_using(db, result["model_id"])
                if result["model_id"] in md.list_deployments(db):
                    md._save_deployment(db, result["model_id"], None)
        _audit("remove", result["id"], name=result["name"], managed_by=result["managed_by"],
               removed_volumes=result["removed_volumes"])
        return jsonify(dict(result, status="success"))

    return _guarded(run)
