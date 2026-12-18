"""Server Settings → Model Library: catalog, hardware detection, auto-detection, deploy jobs."""
from __future__ import annotations

import logging

from flask import jsonify, request, session

from ..app import app
from ..api_cache import invalidate_api_cache
from ..helpers import admin_required, get_db
from ..helpers import fyrefly_cloud_client as fcc
from ..helpers.security import csrf_protect
from ..helpers import model_catalog as cat
from ..helpers import model_deploy as dep
from ..helpers import hf_access
from ..helpers import model_licenses as lic
from ..helpers import remote_workers as rw

logger = logging.getLogger(__name__)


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


def _allow_internet(db) -> bool:
    from ..helpers import remote_links

    return remote_links.allow_internet(db)


def _deployment_health(db, deployments: dict) -> dict:
    """Live /v1/health/ready of each running deployment: ready | loading | error | down."""
    from concurrent.futures import ThreadPoolExecutor

    targets = {t["id"]: t for t in dep.list_targets(db)}
    out: dict = {}
    items = []
    for mid, d in deployments.items():
        if d.get("target_unreachable"):
            out[mid] = {
                "state": "down",
                "reason": "server_offline",
                "error": d.get("target_error") or "Target server is shut down or unreachable.",
            }
            continue
        tid = d.get("target") or "local"
        if targets.get(tid) and d.get("status") == "running" and d.get("port"):
            # Models on a Local Remote Worker are reached through Phonos's local forwarder (encrypted link).
            base = (f"http://127.0.0.1:{d['forward_port']}" if d.get("forward_port")
                    else f"http://{targets[tid]['address']}:{d['port']}")
            items.append((mid, base, targets[tid]))
    if not items:
        return out

    def one(item):
        mid, base, target = item
        status, body = dep.probe_status(base, timeout=6 if target.get("kind") == "worker" else 1.5)
        if status is not None and 200 <= status < 300:
            return mid, {"state": "ready", "device": body.get("device") or ""}
        if status == 503:
            err = str(body.get("error") or "")[:300]
            res = {"state": "error" if err else "loading", "error": err}
            if not err:
                prog = body.get("progress") if isinstance(body.get("progress"), dict) else None
                if not prog:
                    prog = dep.cache_download_progress(target, mid)
                if prog:
                    res["progress"] = prog
            return mid, res
        return mid, {
            "state": "down",
            "reason": "not_answering" if status is None else "http_error",
            "error": (f"Model server on {base} is not answering (it may have been shut down or crashed)."
                      if status is None else f"Model server returned HTTP {status}."),
        }

    def _run_pool():
        with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
            return dict(pool.map(one, items))

    out.update(dep._offload_io(_run_pool))
    return out


def _other_downloads() -> list:
    """Language models and databases being installed, for the one progress strip above all subtabs."""
    from ..helpers import local_databases, ollama_engine

    rows = []
    try:
        for p in ollama_engine.active_pulls():
            rows.append(dict(p, kind="ollama", model_id=p["name"], model_name=p["label"], category="", job_id=None, detail=""))
        for p in local_databases.downloads():
            rows.append(dict(p, kind="database", model_id=p["id"], model_name=p["name"], category="", job_id=None, detail=""))
    except Exception as exc:  # noqa: BLE001 - the library page must load regardless
        logger.warning("Could not read the running downloads: %s", exc)
    return rows


@app.route("/api/admin/models", methods=["GET"])
@admin_required
def api_model_library():
    db = get_db()
    hw = dep._offload_io(cat.detect_local_hardware)
    overrides = _overrides(db)
    custom_urls = dep.active_custom_urls(db)
    try:
        from ..helpers import remote_links

        remote_links.ensure(db)  # link listeners / model forwarders for remote workers
    except Exception:  # noqa: BLE001 - the library page must load regardless
        pass
    deployments = dep.reconcile_deployments(db)
    health = _deployment_health(db, deployments)
    active_jobs = {j["model_id"]: j for j in dep.list_active_jobs()}
    targets_by_id = {t["id"]: t for t in dep.list_targets(db)}
    models = []
    downloads = []
    accepted = lic.acceptances(db)
    for m in cat.public_catalog():
        has_builtin = bool(m["builtin_ids"])
        active = next((overrides[b] for b in m["builtin_ids"] if b in overrides), None) or custom_urls.get(m["id"])
        m_health = health.get(m["id"])
        m_job = active_jobs.get(m["id"])
        models.append(dict(
            m,
            fit_local=cat.fit_for(m, hw),
            deployment=deployments.get(m["id"]),
            health=m_health,
            active_url=active,
            has_builtin=has_builtin,
            job_id=m_job["id"] if m_job else dep.active_job_for(m["id"]),
            license_accepted=accepted.get(m["id"]),
        ))
        if m_job:
            prog = None
            if "downloading" in (m_job.get("step") or "").lower():
                t_obj = targets_by_id.get(m_job.get("target") or "local") or {"id": "local"}
                prog = dep.cache_download_progress(t_obj, m["id"])
            downloads.append({
                "kind": "deploy",
                "model_id": m["id"],
                "model_name": m["name"],
                "category": m.get("category") or "",
                "job_id": m_job["id"],
                "phase": (prog or {}).get("phase") or m_job.get("step") or "Deploying…",
                "percent": (prog or {}).get("percent") if (prog and prog.get("percent") is not None) else m_job.get("percent"),
                "downloaded_bytes": (prog or {}).get("downloaded_bytes", 0),
                "total_bytes": (prog or {}).get("total_bytes", 0),
                "detail": m_job.get("last_line") or "",
                "started_at": m_job.get("started_at"),
            })
        elif m_health and m_health.get("state") == "loading":
            prog = m_health.get("progress") or {}
            downloads.append({
                "kind": "loading",
                "model_id": m["id"],
                "model_name": m["name"],
                "category": m.get("category") or "",
                "job_id": None,
                "phase": prog.get("phase") or "Loading model weights…",
                "percent": prog.get("percent"),
                "downloaded_bytes": prog.get("downloaded_bytes", 0),
                "total_bytes": prog.get("total_bytes", 0),
                "detail": prog.get("detail") or "",
            })
    downloads += dep._offload_io(_other_downloads)
    return jsonify({
        "status": "success",
        "categories": cat.CATEGORIES,
        "hf": hf_access.status(models, db),
        "terms_version": lic.TERMS_VERSION,
        "hardware": hw,
        "targets": rw.annotate_targets(db, dep.list_targets(db)) + _cloud_target(db),
        "remote_worker_requests": rw.pending_requests(db),
        "remote_allow_internet": _allow_internet(db),
        "scan_hosts": dep.get_scan_hosts(db),
        "downloads": downloads,
        "models": models,
    })


@app.route("/api/admin/models/scan", methods=["POST"])
@admin_required
@csrf_protect
def api_model_scan():
    return jsonify({"status": "success", "found": dep.scan(get_db())})


def _cloud_target(db) -> list:
    try:
        from ..helpers import fyrefly_cloud_client as fcc

        t = fcc.virtual_target(db)
        return [t] if t else []
    except Exception:  # noqa: BLE001 - the picker must load without it
        return []


@app.route("/api/admin/models/<model_id>/deploy", methods=["POST"])
@admin_required
@csrf_protect
def api_model_deploy(model_id: str):
    data = request.get_json(silent=True) or {}
    gpu = data.get("gpu")
    db = get_db()
    model = cat.CATALOG_BY_ID.get(model_id)
    if model:  # unknown ids fall through to start_deploy's own error
        try:
            lic.require_acceptance(db, model, data.get("accept_license") is True, session.get("user_id"),
                                   str(session.get("username") or ""))
        except lic.LicenseNotAccepted as exc:
            return jsonify({"status": "error", "message": str(exc), "license": exc.payload}), 409
        except ValueError as exc:
            return _err(str(exc), 500)
    try:
        job_id = dep.start_deploy(
            app, db, model_id, str(data.get("target") or "local"),
            expose_lan=bool(data.get("expose_lan")),
            use_gpu=None if gpu in (None, "", "auto") else bool(gpu),
            port=int(data["port"]) if data.get("port") else None,
            actor_id=session.get("user_id"),
            options=data.get("options"),
            autostart=data.get("autostart") is True,
            memory_gb=data.get("memory_gb"),
            start=data.get("start") if data.get("start") in ("manual", "phonos", "job") else None,
        )
    except (ValueError, KeyError) as exc:
        return _err(str(exc))
    except fcc.RelayError as exc:
        # A relay refusal (e.g. model not enabled on this relay) or an unreachable relay is a
        # configuration/upstream failure, not an internal server error: show its message.
        code = int(getattr(exc, "code", 0) or 0)
        return _err(str(exc), 400 if 400 <= code < 500 else 502)
    return jsonify({"status": "success", "job_id": job_id})


@app.route("/api/admin/models/<model_id>/autostart", methods=["PUT"])
@admin_required
@csrf_protect
def api_model_autostart(model_id: str):
    on = (request.get_json(silent=True) or {}).get("autostart")
    try:
        return jsonify({"status": "success", **dep.set_autostart(get_db(), model_id, on)})
    except ValueError as exc:
        return _err(str(exc))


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
    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or "")
    try:
        result = dep.container_action(
            get_db(),
            model_id,
            action,
            keep_cache=bool(body.get("keep_cache")),
            force=bool(body.get("force")),
        )
    except dep.TargetUnreachableError as exc:
        return jsonify({
            "status": "error",
            "code": "server_unreachable",
            "can_force_remove": action == "remove",
            "message": str(exc),
        }), 503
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
    invalidate_api_cache("workers:*")
    has_builtin = bool(cat.CATALOG_BY_ID[model_id]["builtin_ids"])
    return jsonify({"status": "success", "url": url, "restart_required": has_builtin, "has_builtin": has_builtin})


@app.route("/api/admin/models/<model_id>/unuse", methods=["POST"])
@admin_required
@csrf_protect
def api_model_unuse(model_id: str):
    if model_id not in cat.CATALOG_BY_ID:
        return _err("Unknown model.")
    dep.stop_using(get_db(), model_id)
    invalidate_api_cache("workers:*")
    has_builtin = bool(cat.CATALOG_BY_ID[model_id]["builtin_ids"])
    return jsonify({"status": "success", "restart_required": has_builtin, "has_builtin": has_builtin})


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
    return jsonify({"status": "success", "docker": dep.target_docker_info(t)})


@app.route("/api/admin/model-scan-hosts", methods=["POST"])
@admin_required
@csrf_protect
def api_model_scan_hosts():
    hosts = (request.get_json(silent=True) or {}).get("hosts") or []
    if isinstance(hosts, str):
        hosts = hosts.replace("\n", ",").split(",")
    return jsonify({"status": "success", "hosts": dep.set_scan_hosts(get_db(), hosts)})


# --------------------------------------------------------------------------- Endpoints tab
def _nim_base(db) -> str:
    try:
        row = db.execute("SELECT base_url FROM phonos_model_providers WHERE provider_id = %s", ("nvidia-nim",)).fetchone()
        val = (dict(row) if hasattr(row, "keys") else {"base_url": row[0]}).get("base_url") if row else ""
        return str(val or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001
        return ""


@app.route("/api/admin/endpoints", methods=["GET"])
@admin_required
def api_admin_endpoints():
    """Where every built-in model runs: effective URL, why (env / override / base / default), live vs pending."""
    from config import Config
    from ..helpers.model_location import endpoint_table
    from ..helpers.worker_runtime import apply_runtime_status_to_models

    db = get_db()
    models = [dict(m) for m in getattr(Config, "SUPPORTED_MODELS", []) if m.get("id") and not m.get("retired")]
    try:
        models = apply_runtime_status_to_models(models)
    except Exception:  # noqa: BLE001 - worker counts are a nice-to-have
        pass
    table = endpoint_table(models, cat.CATALOG, dep.list_deployments(db), overrides=_overrides(db), base=_nim_base(db))
    return jsonify(dict(table, status="success"))


@app.route("/api/admin/endpoints/test", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_endpoint_test():
    """Reachability check for an endpoint URL. Self-hosted servers answer /v1/health/ready;
    the NVIDIA cloud needs the API key, so only DNS/TLS reachability is checked there."""
    import time
    import urllib.error
    import urllib.request

    from ..helpers.model_location import _host_kind, split_url
    from ..helpers.model_providers import validate_endpoint_url

    url = str((request.get_json(silent=True) or {}).get("url") or "").strip()
    try:
        url = validate_endpoint_url(url, allow_private=True)
    except ValueError as exc:
        return _err(str(exc))
    parts = split_url(url)
    kind = _host_kind(url)
    t0 = time.monotonic()
    if kind == "nvidia":
        try:
            req = urllib.request.Request(parts["origin"] + "/", method="HEAD", headers={"User-Agent": "phonos-endpoint-test/1.0"})
            urllib.request.urlopen(req, timeout=6)  # nosec B310 - fixed NVIDIA host
            code = 200
        except urllib.error.HTTPError as exc:
            code = exc.code
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "kind": kind, "detail": f"NVIDIA cloud not reachable from this server: {type(exc).__name__}"})
        return jsonify({"ok": True, "kind": kind, "ms": int((time.monotonic() - t0) * 1000),
                        "detail": f"NVIDIA cloud reachable (HTTP {code}). Jobs also need the NVIDIA API key (API Keys tab)."})
    if kind == "google":
        import socket
        import ssl
        from urllib.parse import urlparse as _urlparse

        parsed = _urlparse(url)
        host = parsed.hostname or "gdmscience.googleapis.com"
        port = parsed.port or 443
        try:
            ctx = ssl.create_default_context()
            with socket.create_connection((host, port), timeout=6) as sock:
                with ctx.wrap_socket(sock, server_hostname=host):
                    pass
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "kind": kind, "detail": f"Google DeepMind AlphaGenome API not reachable from this server: {type(exc).__name__}"})
        return jsonify({"ok": True, "kind": kind, "ms": int((time.monotonic() - t0) * 1000),
                        "detail": f"Google DeepMind AlphaGenome API ({host}:{port}) reachable over TLS. Jobs also need the AlphaGenome API key (API Keys tab)."})
    status, body = dep.probe_status(parts["origin"], timeout=4)
    ms = int((time.monotonic() - t0) * 1000)
    if status is None:
        return jsonify({"ok": False, "kind": kind, "ms": ms, "detail": f"No answer from {parts['origin']}."})
    if 200 <= status < 300:
        name = body.get("model") or ""
        return jsonify({"ok": True, "kind": kind, "ms": ms, "model": name,
                        "detail": f"Ready{(' · ' + name) if name else ''} · {ms} ms"})
    if status == 503:
        return jsonify({"ok": False, "kind": kind, "ms": ms, "loading": True,
                        "detail": "Server answers but is still loading the model." + (f" {body.get('error')}" if body.get("error") else "")})
    return jsonify({"ok": False, "kind": kind, "ms": ms, "detail": f"Server answered HTTP {status} on /v1/health/ready."})


@app.route("/api/admin/hf/status", methods=["GET"])
@admin_required
def api_hf_status():
    """Token state and per-model access for gated Hugging Face repos (``?fresh=1`` skips the 5 min cache)."""
    models = [m for m in cat.public_catalog()]
    return jsonify(dict(hf_access.status(models, get_db(), fresh=request.args.get("fresh") == "1"), status="success"))


# ---------------------------------------------------------------------------
# On-demand model containers (helpers/ondemand, owner 2026-12-12)
# ---------------------------------------------------------------------------
@app.route("/api/admin/model-ondemand", methods=["GET"])
@admin_required
def api_admin_model_ondemand():
    from ..helpers import ondemand

    resp = jsonify({"status": "success", **ondemand.overview(get_db())})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/admin/model-ondemand", methods=["PUT"])
@admin_required
@csrf_protect
def api_admin_model_ondemand_save():
    from ..helpers import ondemand

    db = get_db()
    try:
        ondemand.save_settings(db, request.get_json(silent=True) or {})
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    invalidate_api_cache()  # model lists show on-demand models as available
    return jsonify({"status": "success", **ondemand.overview(db)})


@app.route("/api/admin/model-ondemand/<mid>/<action>", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_model_ondemand_action(mid: str, action: str):
    """Start now (in the background: building can take long), stop now, or cancel (remove) the waiting for a first job."""
    import threading

    from ..helpers import ondemand

    db = get_db()
    if action == "cancel":
        # "Remove waiting": the model no longer starts on a submitted job. A build that is still running is
        # cancelled; an existing container/deployment is kept (and can still be started by hand).
        from ..helpers import backend_router as br

        dep.cancel_deploy(mid)
        try:
            br.set_fyrefly_mode(db, mid, "off")
        except ValueError:
            pass
        ondemand.save_settings(db, {"models": {mid: None}})
        invalidate_api_cache()
        return jsonify({"status": "success", "state": ondemand.state(db, mid)})
    if mid not in ondemand.settings(db)["models"]:
        return jsonify({"status": "error", "message": "This model is not set to start on demand."}), 404
    if action == "stop":
        try:
            dep.container_action(db, mid, "stop")
        except Exception as exc:  # noqa: BLE001
            return jsonify({"status": "error", "message": str(exc)}), 400
        return jsonify({"status": "success", "state": ondemand.state(db, mid)})
    if action != "start":
        return jsonify({"status": "error", "message": "Action must be start, stop or cancel."}), 400

    def run():
        from ..helpers.database import get_db as _gdb

        with app.app_context():
            try:
                ondemand.ensure_started(app, _gdb(), mid)
            except Exception as exc:  # noqa: BLE001
                app.logger.warning("On-demand start of %s failed: %s", mid, exc)
    threading.Thread(target=run, daemon=True, name=f"ondemand-start-{mid}").start()
    return jsonify({"status": "success", "state": "starting"})
