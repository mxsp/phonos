"""Server Settings → Model Library: catalog, hardware detection, auto-detection, deploy jobs."""
from __future__ import annotations

from flask import jsonify, request, session

from ..app import app
from ..helpers import admin_required, get_db
from ..helpers.security import csrf_protect
from ..helpers import model_catalog as cat
from ..helpers import model_deploy as dep


def _err(msg: str, code: int = 400):
    return jsonify({"status": "error", "message": msg}), code


def _overrides(db) -> dict:
    from ..helpers.model_providers import ensure_provider_schema

    ensure_provider_schema(db)
    out = {}
    try:
        for r in db.execute("SELECT model_id, endpoint_url FROM phonos_model_endpoint_overrides").fetchall():
            d = dict(r) if hasattr(r, "keys") else {"model_id": r[0], "endpoint_url": r[1]}
            out[d["model_id"]] = d["endpoint_url"]
    except Exception:  # noqa: BLE001
        pass
    return out


@app.route("/api/admin/models", methods=["GET"])
@admin_required
def api_model_library():
    db = get_db()
    hw = cat.detect_local_hardware()
    overrides = _overrides(db)
    deployments = dep.reconcile_deployments(db)
    models = []
    for m in cat.public_catalog():
        active = next((overrides[b] for b in m["builtin_ids"] if b in overrides), None)
        models.append(dict(
            m,
            fit_local=cat.fit_for(m, hw),
            deployment=deployments.get(m["id"]),
            active_url=active,
            job_id=dep.active_job_for(m["id"]),
        ))
    return jsonify({
        "status": "success",
        "hardware": hw,
        "targets": dep.list_targets(db),
        "scan_hosts": dep.get_scan_hosts(db),
        "models": models,
    })


@app.route("/api/admin/models/scan", methods=["POST"])
@admin_required
@csrf_protect
def api_model_scan():
    return jsonify({"status": "success", "found": dep.scan(get_db())})


@app.route("/api/admin/models/<model_id>/deploy", methods=["POST"])
@admin_required
@csrf_protect
def api_model_deploy(model_id: str):
    data = request.get_json(silent=True) or {}
    gpu = data.get("gpu")
    try:
        job_id = dep.start_deploy(
            app, get_db(), model_id, str(data.get("target") or "local"),
            expose_lan=bool(data.get("expose_lan")),
            use_gpu=None if gpu in (None, "", "auto") else bool(gpu),
            port=int(data["port"]) if data.get("port") else None,
            actor_id=session.get("user_id"),
        )
    except (ValueError, KeyError) as exc:
        return _err(str(exc))
    return jsonify({"status": "success", "job_id": job_id})


@app.route("/api/admin/models/jobs/<job_id>", methods=["GET"])
@admin_required
def api_model_job(job_id: str):
    job = dep.get_job(job_id)
    if not job:
        return _err("Job not found (the server may have restarted).", 404)
    return jsonify({"status": "success", "job": job})


@app.route("/api/admin/models/<model_id>/action", methods=["POST"])
@admin_required
@csrf_protect
def api_model_action(model_id: str):
    action = str((request.get_json(silent=True) or {}).get("action") or "")
    try:
        result = dep.container_action(get_db(), model_id, action)
    except (ValueError, RuntimeError) as exc:
        return _err(str(exc))
    except Exception as exc:  # noqa: BLE001 - docker unreachable etc.
        return _err(f"Docker error: {exc}", 502)
    key = "logs" if action == "logs" else "detail"
    return jsonify({"status": "success", key: result})


@app.route("/api/admin/models/<model_id>/use", methods=["POST"])
@admin_required
@csrf_protect
def api_model_use(model_id: str):
    if model_id not in cat.CATALOG_BY_ID:
        return _err("Unknown model.")
    base = str((request.get_json(silent=True) or {}).get("base_url") or "").strip()
    try:
        url = dep.use_endpoint(get_db(), model_id, base, session.get("user_id"))
    except ValueError as exc:
        return _err(str(exc))
    return jsonify({"status": "success", "url": url, "restart_required": True})


@app.route("/api/admin/models/<model_id>/unuse", methods=["POST"])
@admin_required
@csrf_protect
def api_model_unuse(model_id: str):
    if model_id not in cat.CATALOG_BY_ID:
        return _err("Unknown model.")
    dep.stop_using(get_db(), model_id)
    return jsonify({"status": "success", "restart_required": True})


@app.route("/api/admin/model-targets", methods=["POST"])
@admin_required
@csrf_protect
def api_model_target_add():
    data = request.get_json(silent=True) or {}
    try:
        t = dep.save_target(get_db(), data.get("name", ""), data.get("docker_host", ""), data.get("address", ""))
    except ValueError as exc:
        return _err(str(exc))
    return jsonify({"status": "success", "target": t, "docker": cat.docker_info(t["docker_host"])})


@app.route("/api/admin/model-targets/<target_id>", methods=["DELETE"])
@admin_required
@csrf_protect
def api_model_target_delete(target_id: str):
    try:
        dep.delete_target(get_db(), target_id)
    except ValueError as exc:
        return _err(str(exc))
    return jsonify({"status": "success"})


@app.route("/api/admin/model-targets/<target_id>/check", methods=["POST"])
@admin_required
@csrf_protect
def api_model_target_check(target_id: str):
    t = dep.get_target(get_db(), target_id)
    if not t:
        return _err("Unknown target.", 404)
    return jsonify({"status": "success", "docker": cat.docker_info(t.get("docker_host", ""))})


@app.route("/api/admin/model-scan-hosts", methods=["POST"])
@admin_required
@csrf_protect
def api_model_scan_hosts():
    hosts = (request.get_json(silent=True) or {}).get("hosts") or []
    if isinstance(hosts, str):
        hosts = hosts.replace("\n", ",").split(",")
    return jsonify({"status": "success", "hosts": dep.set_scan_hosts(get_db(), hosts)})
