"""Model Library -> Ollama: install the engine, download open language models, try them, use them in Copilot.

Administrators only; every change also needs the CSRF token. The work is done by
:mod:`phonos_app.helpers.ollama_engine`. Ollama itself is never reachable from the browser.
"""
from __future__ import annotations

import json
import logging

from flask import Response, jsonify, request, session, stream_with_context

from ..agent.concurrency import offload
from ..app import app
from ..helpers import admin_required, get_db, library_storage
from ..helpers import container_manager as cm
from ..helpers import ollama_catalog as catalog
from ..helpers import ollama_engine as engine
from ..helpers.library_templates import ollama_port
from ..helpers.security import csrf_protect

logger = logging.getLogger(__name__)


def _err(message: str, code: int = 400, **extra):
    return jsonify({"status": "error", "message": message, **extra}), code


def _actor() -> str:
    return str(session.get("username") or session.get("user_id") or "")


def _audit(action: str, ref: str = engine.NAME, **details) -> None:
    try:
        from ..helpers.audit_log import log_audit_event

        log_audit_event("admin.ollama", action, result="success", resource_type="ollama", resource_id=ref,
                        details=details or None)
    except Exception as exc:  # noqa: BLE001 - auditing must never break the action
        logger.warning("Ollama audit log failed (%s): %s", action, exc)


def _guarded(fn):
    try:
        return fn()
    except engine.EngineNotRunning as exc:
        return _err(str(exc), 409)
    except engine.EngineError as exc:
        return _err(str(exc), 502)
    except cm.ContainerNotManaged:
        return _err("Ollama is not installed.", 404)
    except library_storage.NotEnoughSpace as exc:
        return _err(str(exc), 507)
    except ValueError as exc:
        return _err(str(exc), 400)
    except cm.DockerUnavailable as exc:
        return _err(str(exc), 503)
    except cm.DockerError as exc:
        return _err(f"Docker error: {exc}", 502)


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _overview() -> dict:
    """Engine, installed models, the catalog with a "does it fit here" verdict, downloads and free space."""
    state = engine.status()
    installed, problem = [], ""
    if state["ready"]:
        try:
            installed = engine.models()
        except engine.EngineError as exc:
            problem = str(exc)
    config = state.get("config") or state.get("defaults") or {}
    context = int((config.get("settings") or {}).get("context_length") or 8192)
    limit = int(config.get("memory_mb") or 0) * 1024 ** 2
    cap = int(state.get("cap_bytes") or 0)
    use_gpu = bool(config.get("gpu"))
    vram = max((int(float(g.get("vram_gb") or 0) * 1024 ** 3) for g in state.get("gpus") or []), default=0) if use_gpu else 0
    have = {m["name"] for m in installed}
    fit = lambda size: catalog.fit(size, context, limit, cap, vram)  # noqa: E731
    for m in installed:
        m["fit"] = fit(m["size_bytes"])
    rows = [dict(m, installed=m["name"] in have, fit=fit(m["size_bytes"])) for m in catalog.CATALOG]
    tpl = cm.get_template(engine.TEMPLATE) or {}
    folder = str((config.get("settings") or {}).get("models_dir") or "") if state["installed"] else ""
    return {
        "engine": state, "models": installed, "models_error": problem, "catalog": rows, "pulls": engine.pulls(),
        "disk": library_storage.usage(folder) if state["docker"]["available"] else None,
        "memory_presets": [mb for mb in tpl.get("memory_mb") or [] if not cap or mb * 1024 ** 2 <= cap],
        "settings_schema": [{k: v for k, v in st.items() if k != "apply"} for st in tpl.get("settings") or []],
    }


def _copilot_state(db) -> dict:
    """Which installed model Copilot uses right now, if it is one of these."""
    from ..agent import providers, settings as agent_settings

    current = agent_settings.public_settings(db)
    local = providers.flavor_for(current.get("base_url") or "") == "ollama" \
        and str(current.get("base_url") or "").startswith(f"http://127.0.0.1:{ollama_port()}/")
    return {"uses_engine": local, "model": current.get("model") if local else "",
            "env_locked": bool(current.get("env_locked"))}


@app.route("/api/admin/ollama", methods=["GET"])
@admin_required
def api_ollama_overview():
    def run():
        data = offload(_overview)
        from ..helpers import model_licenses as lic

        db = get_db()
        accepted = lic.acceptances(db)
        for m in data["catalog"]:
            m["license_accepted"] = bool((accepted.get("ollama:" + m["name"]) or {}).get("current"))
        resp = jsonify({"status": "success", "copilot": _copilot_state(db), **data})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    return _guarded(run)


@app.route("/api/admin/ollama/engine", methods=["POST"])
@admin_required
@csrf_protect
def api_ollama_install():
    def run():
        body = _body()
        values = {k: body.get(k) for k in ("memory_mb", "gpu", "settings", "autostart")}
        job_id = offload(engine.install, values, _actor())
        _audit("install engine", memory_mb=values["memory_mb"], gpu=values["gpu"])
        return jsonify({"status": "success", "job_id": job_id}), 202

    return _guarded(run)


@app.route("/api/admin/ollama/engine", methods=["PUT"])
@admin_required
@csrf_protect
def api_ollama_settings():
    def run():
        result = offload(engine.reconfigure, _body(), _actor())
        if result["mode"] != "none":
            _audit("change engine settings", mode=result["mode"])
        return jsonify({"status": "success", **result}), (202 if result["mode"] == "recreate" else 200)

    return _guarded(run)


@app.route("/api/admin/ollama/engine/<verb>", methods=["POST"])
@admin_required
@csrf_protect
def api_ollama_engine_action(verb: str):
    def run():
        if verb == "update":
            job_id = offload(engine.update, _actor())
            _audit("update engine")
            return jsonify({"status": "success", "job_id": job_id}), 202
        if verb == "autostart":
            on = _body().get("autostart")
            result = offload(cm.set_autostart, engine.NAME, on, _actor())
            _audit("autostart engine", enabled=bool(on))
            return jsonify({"status": "success", **result})
        if verb not in ("start", "stop", "restart"):
            return _err("Unknown action.", 404)
        result = offload(cm.action, engine.NAME, verb)
        _audit(f"{verb} engine")
        return jsonify({"status": "success", **result})

    return _guarded(run)


@app.route("/api/admin/ollama/engine", methods=["DELETE"])
@admin_required
@csrf_protect
def api_ollama_remove():
    def run():
        delete_models = _body().get("delete_models") is True
        result = offload(engine.remove, delete_models)
        from ..agent import settings as agent_settings

        agent_settings.delete_profile(get_db(), engine.PROFILE_ID)  # the endpoint no longer answers
        _audit("remove engine", deleted_models=delete_models, removed_volumes=result["removed_volumes"])
        return jsonify({"status": "success", **result})

    return _guarded(run)


def _register_profile(db, model: str) -> None:
    """Make the engine selectable in Copilot (for a chat or for sub-agents) without changing the default."""
    from ..agent import settings as agent_settings

    try:
        known = agent_settings.get_profile(db, engine.PROFILE_ID) or {}
        base = engine.base_url() + "/v1"
        if known.get("model") and known.get("base_url") == base:
            return
        agent_settings.save_profile(db, int(session.get("user_id") or 0), {
            "id": engine.PROFILE_ID, "label": "Ollama in Phonos", "base_url": base, "models_url": base + "/models",
            "model": known.get("model") or model})
    except Exception as exc:  # noqa: BLE001 - the download matters more than the Copilot entry
        logger.warning("Could not register Ollama as a Copilot endpoint: %s", exc)


@app.route("/api/admin/ollama/models", methods=["POST"])
@admin_required
@csrf_protect
def api_ollama_pull():
    def run():
        from ..helpers import model_licenses as lic

        body = _body()
        name = catalog.clean_name(body.get("name"))
        db = get_db()
        try:
            lic.require_acceptance(db, catalog.license_record(name), body.get("accept_license") is True,
                                   session.get("user_id"), str(session.get("username") or ""))
        except lic.LicenseNotAccepted as exc:
            return _err(str(exc), 409, license=exc.payload)
        pull = offload(engine.start_pull, name)
        _register_profile(db, name)
        _audit("download model", name)
        return jsonify({"status": "success", "pull": pull}), 202

    return _guarded(run)


@app.route("/api/admin/ollama/models/cancel", methods=["POST"])
@admin_required
@csrf_protect
def api_ollama_pull_cancel():
    def run():
        name = str(_body().get("name") or "")
        stopped = engine.cancel_pull(name)
        if not stopped:
            engine.dismiss_pull(name)
        return jsonify({"status": "success", "cancelled": stopped})

    return _guarded(run)


@app.route("/api/admin/ollama/models", methods=["DELETE"])
@admin_required
@csrf_protect
def api_ollama_delete():
    def run():
        name = catalog.clean_name(_body().get("name"))
        offload(engine.delete, name)
        _audit("delete model", name)
        return jsonify({"status": "success"})

    return _guarded(run)


@app.route("/api/admin/ollama/copilot", methods=["POST"])
@admin_required
@csrf_protect
def api_ollama_use_in_copilot():
    """Make an installed model Copilot's default. Nothing is saved unless the model really answers."""
    from ..agent import settings as agent_settings
    from ..agent import setup

    def run():
        name = catalog.clean_name(_body().get("name"))
        offload(engine.load, name)  # the first start reads gigabytes from disk; do not count that as "no answer"
        base = offload(engine.base_url) + "/v1"
        try:
            result = setup.connect(get_db(), int(session.get("user_id") or 0),
                                   {"provider": engine.PROFILE_ID, "base_url": base, "model": name})
        except agent_settings.SettingsError as exc:
            return _err(str(exc), 422)
        _audit("use in Copilot", name)
        return jsonify({"status": "success", "model": result["model"]})

    return _guarded(run)


@app.route("/api/admin/ollama/chat", methods=["POST"])
@admin_required
@csrf_protect
def api_ollama_chat():
    """Try a model: one JSON object per line. Nothing of this chat is stored."""
    def run():
        body = _body()
        events = offload(engine.chat, body.get("name"), engine.clean_messages(body.get("messages")))

        def lines():
            try:
                while True:
                    event = offload(next, events, None)
                    if event is None:
                        return
                    yield json.dumps(event) + "\n"
            finally:
                try:
                    events.close()  # the browser stopped reading: Ollama stops generating
                except ValueError:  # it is waiting for the next word in another thread and ends with that
                    pass

        resp = Response(stream_with_context(lines()), mimetype="application/x-ndjson")
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Accel-Buffering"] = "no"
        return resp

    return _guarded(run)
