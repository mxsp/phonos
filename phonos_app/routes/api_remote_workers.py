"""Local Remote Workers: discovery, pairing and heartbeat for ``phonos_local_worker.py``; admin approval.

Worker-facing routes take no login (the worker has no account): pairing only creates a request an
admin must approve after comparing the code, and heartbeats need the token issued at approval.
"""
from __future__ import annotations

import logging
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

from flask import Response, jsonify, request, send_file, session

from ..app import app
from ..helpers import admin_required, get_db
from ..helpers import remote_links
from ..helpers import remote_workers as rw
from ..helpers.security import csrf_protect

logger = logging.getLogger(__name__)
API = "/api/remote-workers/v1"
_CONTAINER_RE = re.compile(r"^phonos-model-[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")


def _err(msg: str, code: int = 400):
    return jsonify({"status": "error", "message": msg}), code


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _links(db) -> None:
    """Keep the local link listeners / model forwarders in step with the records (never fails a request)."""
    try:
        remote_links.ensure(db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Remote worker links could not be updated: %s", exc)


def _audit(action: str, ref: str, result: str = "success", **details) -> None:
    try:
        from ..helpers.audit_log import log_audit_event

        log_audit_event("admin.remote_worker", action, result=result, resource_type="remote_worker",
                        resource_id=ref, details=details or None)
    except Exception as exc:  # noqa: BLE001 - auditing must never break the action
        logger.warning("Remote worker audit log failed (%s %s): %s", action, ref, exc)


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
        code = 429 if "Too many" in str(exc) else (403 if str(exc) == rw.INTERNET_REFUSED else 400)
        return _err(str(exc), code)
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
    db = get_db()
    try:
        res = rw.heartbeat(db, token, request.get_json(silent=True) or {}, request.remote_addr or "")
    except rw.Revoked as exc:
        return _err(str(exc), 401)
    _links(db)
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
    db = get_db()
    _links(db)
    return jsonify({"status": "success", **rw.remote_machines(db)})


@app.route("/api/admin/remote-workers/allow-internet", methods=["PUT"])
@admin_required
@csrf_protect
def api_admin_remote_workers_allow_internet():
    """Phonos-side opt-in for remote workers over the internet (Cloudflare Tunnel). Off by default."""
    on = (request.get_json(silent=True) or {}).get("allow")
    if not isinstance(on, bool):
        return _err("allow must be true or false.")
    remote_links.set_allow_internet(get_db(), on)
    _audit("allow_internet", "settings", allow=on, by=str(session.get("username") or session.get("user_id") or ""))
    return jsonify({"status": "success", "allow_internet": on})


@app.route("/api/admin/remote-workers/requests/<rid>/approve", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_remote_worker_approve(rid: str):
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        target = rw.approve_request(db, rid, data.get("name"))
    except rw.PairingError as exc:
        return _err(str(exc), 404 if "Unknown" in str(exc) else 400)
    _links(db)
    _audit("approve", target["id"], name=target["name"], address=target["address"])
    return jsonify({"status": "success", "target": target})


# --------------------------------------------------------------------------- containers on workers
def _worker_containers(target) -> dict:
    from ..helpers import model_deploy as dep

    try:
        return {"containers": dep.docker_ps(target)}
    except Exception as exc:  # noqa: BLE001
        return {"containers": [], "error": str(exc)[:200]}


@app.route("/api/admin/remote-workers/containers", methods=["GET"])
@admin_required
def api_admin_remote_worker_containers():
    """Server Settings → Containers: Phonos model containers on every paired worker."""
    from ..helpers import model_deploy as dep

    db = get_db()
    _links(db)
    status = rw.worker_status(db)
    deps = dep.list_deployments(db)
    workers = [t for t in dep.list_targets(db) if t.get("kind") == "worker"]
    out = []
    jobs = {}
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(workers)))) as pool:
        for t in workers:
            st = status.get(t["id"], {})
            if st.get("online") and st.get("link_state") in ("lan", "up"):
                jobs[t["id"]] = pool.submit(_worker_containers, t)
        for t in workers:
            st = status.get(t["id"], {"online": False})
            row = {"id": t["id"], "name": t["name"], "address": t["address"], "online": st.get("online"),
                   "link": st.get("link", "lan"), "tunnel_mode": st.get("tunnel_mode"), "link_state": st.get("link_state"),
                   "docker": st.get("docker") or {}, "containers": []}
            fut = jobs.get(t["id"])
            if fut is not None:
                try:
                    res = fut.result(timeout=20)
                except FutureTimeout:
                    res = {"containers": [], "error": "The worker did not answer in time."}
                for c in res["containers"]:
                    d = deps.get(c.get("model_id") or "") or {}
                    c["deployed"] = d.get("target") == t["id"]
                    c["forward_port"] = d.get("forward_port") if c["deployed"] else None
                row["containers"] = res["containers"]
                if res.get("error"):
                    row["error"] = res["error"]
            elif not st.get("online"):
                row["error"] = "Offline"
            elif st.get("link_state") == "blocked":
                row["error"] = "Internet link blocked: remote workers over the internet are not allowed."
            out.append(row)
    return jsonify({"status": "success", "workers": out})


@app.route("/api/admin/remote-workers/<tid>/containers/<name>/<verb>", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_remote_worker_container_action(tid: str, name: str, verb: str):
    from ..helpers import model_deploy as dep

    if verb not in ("start", "stop", "restart", "logs", "remove") or not _CONTAINER_RE.match(name):
        return _err("Unknown action or container.", 404)
    db = get_db()
    target = dep.get_target(db, tid)
    if not target or target.get("kind") != "worker":
        return _err("Unknown remote worker.", 404)
    from ..helpers.model_catalog import CATALOG_BY_ID

    model_id = name[len("phonos-model-"):]
    d = dep.list_deployments(db).get(model_id) or {}
    ours = d.get("target") == tid and (d.get("container") or f"phonos-model-{model_id}") == name
    try:
        if ours and model_id in CATALOG_BY_ID:
            result = dep.container_action(db, model_id, verb)  # keeps the deployment record and endpoints in step
        else:
            args = ("logs", "--tail", "200", name) if verb == "logs" else (("rm", "-f", name) if verb == "remove" else (verb, name))
            out = subprocess.run(dep._docker(target, *args), capture_output=True, text=True, timeout=120, check=False)  # noqa: SLF001
            if out.returncode != 0 and verb != "logs":
                return _err((out.stderr or out.stdout or "docker failed").strip()[:400], 502)
            result = (out.stdout + out.stderr)[-20000:] if verb == "logs" else "Done."
            if ours and verb == "remove":
                dep._save_deployment(db, model_id, None)  # noqa: SLF001
    except (ValueError, RuntimeError) as exc:
        return _err(str(exc))
    except Exception as exc:  # noqa: BLE001
        return _err(f"Docker error: {exc}", 502)
    _links(db)
    if verb != "logs":
        _audit(f"container_{verb}", f"{tid}/{name}")
    return jsonify({"status": "success", ("logs" if verb == "logs" else "detail"): result})


@app.route("/api/admin/remote-workers/requests/<rid>/reject", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_remote_worker_reject(rid: str):
    try:
        rw.reject_request(get_db(), rid)
    except rw.PairingError as exc:
        return _err(str(exc), 404)
    return jsonify({"status": "success"})
