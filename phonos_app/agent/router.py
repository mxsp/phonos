"""HTTP surface of Phonos Copilot: page, JSON API and the SSE chat stream."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    render_template,
    request,
    send_file,
    session,
    stream_with_context,
)

from ..helpers import get_db, login_required
from ..helpers.security import csrf_protect
from . import approvals, jobtokens, locks, notes, page_context
from . import settings as agent_settings
from . import project_scope, shell_exec, store, transcripts, viewer_context, workspace
from .db import ensure_schema, independent_db
from .runner import run_stream
from .tools import (
    ToolContext,
    ToolError,
    _job_artifacts,
    _require_job,
    _require_project,
    execute_tool,
    public_catalog,
    tool_summary,
)

agent_bp = Blueprint("agent", __name__, url_prefix="")

_ACTIVE: dict[int, threading.Event] = {}
_ACTIVE_LOCK = threading.Lock()


@agent_bp.before_request
def _copilot_gate():
    """Copilot is opt-in: users see it once it is enabled; admins can always open it to set it up."""
    if not request.path.startswith(("/agent", "/api/agent")):
        return None
    if session.get("user_id") is None:
        return None  # login_required answers
    if agent_settings.copilot_enabled():
        return None
    if session.get("is_admin"):
        return None
    abort(404)


def _sse(event: dict) -> str:
    if event.get("type") == "ping":
        return ": ping\n\n"
    name = event.get("type") or "message"
    data = json.dumps(event, ensure_ascii=False, default=str)
    return f"event: {name}\ndata: {data}\n\n"


def _user(db) -> dict:
    uid = session.get("user_id")
    row = db.execute(
        "SELECT u.id, u.username, u.plan, u.credits, u.is_admin, u.storage_quota, "
        "u.storage_used, uc.email "
        "FROM users u LEFT JOIN user_credentials uc ON uc.id = u.user_credential_id "
        "WHERE u.id = %s",
        (uid,),
    ).fetchone()
    if not row:
        return {"id": uid, "username": "unknown", "is_admin": False, "plan": "unknown"}
    item = dict(row)
    item["is_admin"] = bool(item.get("is_admin"))
    return item


def _json(payload, status: int = 200):
    response = jsonify(payload)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def _error(message: str, status: int = 400):
    return _json({"status": "error", "message": message}, status)


def _require_admin(user: dict):
    if not user.get("is_admin"):
        return _error("Administrator privileges are required.", 403)
    return None


# ---------------------------------------------------------------------------
# page + health
# ---------------------------------------------------------------------------
@agent_bp.route("/agent", methods=["GET"])
@login_required
def agent_page():
    db = get_db()
    user = _user(db)
    response = Response(
        render_template(
            "agent.html",
            current_user=user,
            agent_mode="page",
        ),
        mimetype="text/html",
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Permissions-Policy"] = "microphone=(self)"
    return response


@agent_bp.route("/api/agent/health", methods=["GET"])
@login_required
def health():
    db = get_db()
    ensure_schema(db)
    settings = agent_settings.read_settings(db)
    return _json({
        "status": "ok",
        "tools": tool_summary(),
        "model": settings.get("model"),
        "provider": settings.get("provider_label"),
        "api_key_set": bool(settings.get("api_key_set")),
        "web_enabled": bool(settings.get("web_enabled")),
    })


# ---------------------------------------------------------------------------
# settings and provider
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/config", methods=["GET"])
@login_required
def config():
    db = get_db()
    user = _user(db)
    ensure_schema(db)
    settings = agent_settings.public_settings(db)
    return _json({
        "status": "success",
        "user": {
            "id": user.get("id"),
            "username": user.get("username"),
            "email": user.get("email"),
            "plan": user.get("plan"),
            "is_admin": bool(user.get("is_admin")),
            "credits": user.get("credits"),
            "storage_quota": user.get("storage_quota"),
            "storage_used": user.get("storage_used"),
        },
        "settings": settings,
        "presets": agent_settings.preset_list(),
        "profiles": agent_settings.list_profiles(db),
        "shell": shell_exec.availability(bool(user.get("is_admin"))),
        "efforts": list(agent_settings.EFFORTS),
        "permission_modes": list(agent_settings.PERMISSION_MODES),
        "tool_modes": list(agent_settings.TOOL_MODES),
        "keys": agent_settings.key_status(db) if user.get("is_admin") else [],
        "tools": tool_summary(),
        "limits": {
            "max_steps": 40,
            "max_history": 120,
            "max_text_chars": 24000,
        },
    })


@agent_bp.route("/api/agent/settings", methods=["GET"])
@login_required
def read_settings():
    db = get_db()
    ensure_schema(db)
    return _json({"status": "success", "settings": agent_settings.public_settings(db)})


@agent_bp.route("/api/agent/settings", methods=["PUT"])
@login_required
@csrf_protect
def write_settings():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    payload = request.get_json(silent=True) or {}
    try:
        saved = agent_settings.save_settings(db, user["id"], payload)
    except agent_settings.SettingsError as exc:
        return _error(str(exc), 400)
    agent_settings.model_cache_clear()
    return _json({"status": "success", "settings": saved})


@agent_bp.route("/api/agent/models", methods=["GET"])
@login_required
def models():
    db = get_db()
    truthy = ("1", "true", "yes")
    try:
        profile = request.args.get("profile") or None
        if profile == agent_settings.DEFAULT_PROFILE:
            profile = None
        result = agent_settings.fetch_models_full(
            db, refresh=request.args.get("refresh") in truthy, profile_id=profile,
            include_all=request.args.get("all") in truthy,
        )
    except agent_settings.SettingsError as exc:
        return _error(str(exc), 502)
    return _json({"status": "success", **result})


@agent_bp.route("/api/agent/provider/test", methods=["POST"])
@login_required
@csrf_protect
def test_provider():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    payload = request.get_json(silent=True) or {}
    profile = str(payload.get("profile") or "") or None
    if profile == agent_settings.DEFAULT_PROFILE:
        profile = None
    try:
        result = agent_settings.test_provider(db, profile)
    except agent_settings.SettingsError as exc:
        return _error(str(exc), 502)
    return _json({"status": "success", **result})


# ---------------------------------------------------------------------------
# provider API keys (Settings → API keys)
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/keys", methods=["GET"])
@login_required
def list_keys():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    return _json({"status": "success", "keys": agent_settings.key_status(db)})


@agent_bp.route("/api/agent/keys/<provider_id>", methods=["PUT"])
@login_required
@csrf_protect
def save_key(provider_id: str):
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    payload = request.get_json(silent=True) or {}
    try:
        row = agent_settings.save_vault_key(db, user["id"], provider_id, payload.get("api_key") or "")
    except agent_settings.SettingsError as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "key": row, "keys": agent_settings.key_status(db),
                  "settings": agent_settings.public_settings(db)})


@agent_bp.route("/api/agent/keys/<provider_id>", methods=["DELETE"])
@login_required
@csrf_protect
def delete_key(provider_id: str):
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    agent_settings.delete_vault_key(db, provider_id)
    return _json({"status": "success", "keys": agent_settings.key_status(db),
                  "settings": agent_settings.public_settings(db)})


@agent_bp.route("/api/agent/keys/<provider_id>/test", methods=["POST"])
@login_required
@csrf_protect
def test_key(provider_id: str):
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    payload = request.get_json(silent=True) or {}
    try:
        result = agent_settings.test_vault_key(db, provider_id, payload.get("api_key") or None)
    except agent_settings.SettingsError as exc:
        return _error(str(exc), 502)
    return _json({"status": "success", **result})


# ---------------------------------------------------------------------------
# harness (system instruction)
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/harness", methods=["GET"])
@login_required
def harness_info():
    """The default and current harness instruction plus the assembled system prompt."""
    from . import harness
    from .runner import system_prompt
    from .tools import schemas_for

    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    settings = agent_settings.read_settings(db)
    chat = {"id": 0, "model": settings.get("model")}
    chat_id = request.args.get("chat", type=int)
    prefs: dict = {}
    if chat_id:
        found = store.get_chat(db, user["id"], chat_id)
        if found:
            chat = found
            prefs = store.get_prefs(db, chat_id)
    tools = schemas_for(web_enabled=bool(settings.get("web_enabled")), is_admin=True,
                        shell_enabled=bool(settings.get("shell_enabled", True)))
    text_tools = settings.get("tool_mode") == "text"
    try:
        preview = system_prompt(db, user, chat, None, prefs=prefs, shell_ready=False, scope=None,
                                tools=tools, text_tools=text_tools, settings=settings,
                                model=chat.get("model") or settings.get("model") or "")
    except Exception as exc:  # noqa: BLE001
        preview = f"(preview failed: {exc})"
    return _json({
        "status": "success",
        "default": harness.DEFAULT_HARNESS,
        "custom": settings.get("harness_prompt") or "",
        "operator": settings.get("system_prompt") or "",
        "placeholders": harness.PLACEHOLDERS,
        "preview": preview,
        "preview_chars": len(preview),
        "tools": len(tools),
    })


# ---------------------------------------------------------------------------
# chats
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/chats", methods=["GET"])
@login_required
def chats():
    db = get_db()
    user = _user(db)
    ensure_schema(db)
    project_id = request.args.get("project", type=int)
    return _json({"status": "success", "chats": store.list_chats(db, user["id"], project_id=project_id)})


@agent_bp.route("/api/agent/chats", methods=["POST"])
@login_required
@csrf_protect
def create_chat():
    db = get_db()
    user = _user(db)
    payload = request.get_json(silent=True) or {}
    settings = agent_settings.read_settings(db)
    provider = str(payload.get("provider") or "")
    profile = agent_settings.get_profile(db, provider) if provider else None
    default_model = (profile or {}).get("model") or settings.get("model") or ""
    project_id = payload.get("project_id")
    if project_id not in (None, ""):
        try:
            project_id = project_scope.resolve(db, user, project_id).project_id
        except project_scope.ScopeError as exc:
            return _error(str(exc), 403)
    else:
        project_id = None
    chat = store.create_chat(
        db,
        user["id"],
        title=payload.get("title") or "",
        model=payload.get("model") or default_model,
        provider=provider if profile else (settings.get("provider_label") or ""),
        project_id=project_id,
    )
    if profile:
        store.set_prefs(db, user["id"], chat["id"], {"profile": provider})
    return _json({"status": "success", "chat": chat}, 201)


@agent_bp.route("/api/agent/chats/<int:chat_id>", methods=["GET"])
@login_required
def get_chat(chat_id: int):
    db = get_db()
    user = _user(db)
    chat = store.get_chat(db, user["id"], chat_id)
    if not chat:
        return _error("Chat not found.", 404)
    return _json({
        "status": "success",
        "chat": chat,
        "prefs": _public_prefs(store.get_prefs(db, chat_id)),
        "messages": store.messages_for(db, chat_id),
    })


@agent_bp.route("/api/agent/chats/<int:chat_id>", methods=["PATCH"])
@login_required
@csrf_protect
def patch_chat(chat_id: int):
    db = get_db()
    user = _user(db)
    payload = request.get_json(silent=True) or {}
    chat = store.update_chat(
        db, user["id"], chat_id,
        title=payload.get("title"),
        model=payload.get("model"),
        provider=payload.get("provider"),
        write_mode=payload.get("write_mode"),
    )
    if not chat:
        return _error("Chat not found.", 404)
    return _json({"status": "success", "chat": chat})


@agent_bp.route("/api/agent/chats/<int:chat_id>", methods=["DELETE"])
@login_required
@csrf_protect
def delete_chat(chat_id: int):
    db = get_db()
    user = _user(db)
    if not store.soft_delete(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    return _json({"status": "success", "deleted": True})


@agent_bp.route("/api/agent/chats/<int:chat_id>/messages", methods=["POST"])
@login_required
@csrf_protect
def post_message(chat_id: int):
    db = get_db()
    user = _user(db)
    chat = store.get_chat(db, user["id"], chat_id)
    if not chat:
        return _error("Chat not found.", 404)
    payload = request.get_json(silent=True) or {}
    prompt = str(payload.get("message") or payload.get("content") or "").strip()
    if not prompt:
        return _error("The message is empty.", 422)
    if len(prompt) > 32000:
        return _error("The message is longer than 32,000 characters.", 413)
    context = page_context.sanitize(payload.get("context"))
    if not locks.acquire(chat_id):
        return _error("An answer is already running in this chat.", 409)
    with _ACTIVE_LOCK:
        if chat_id in _ACTIVE:
            locks.release(chat_id)
            return _error("An answer is already running in this chat.", 409)
        cancel = threading.Event()
        _ACTIVE[chat_id] = cancel
    token = locks.CancelToken(chat_id, cancel)
    from ..helpers import shell_container as _sc

    extras = {"phonos_url": _sc.phonos_url(request.environ)}
    flask_app = current_app._get_current_object()

    def events() -> Iterator[str]:
        try:
            yield ": ping\n\n"
            with independent_db() as stream_db:
                for event in run_stream(
                    db=stream_db,
                    user=user,
                    chat=chat,
                    prompt=prompt,
                    context=context,
                    cancel_event=token,
                    extras=extras,
                    app=flask_app,
                ):
                    yield _sse(event)
        except GeneratorExit:  # client disconnected
            cancel.set()
            raise
        except Exception as exc:  # noqa: BLE001
            yield _sse({"type": "error", "detail": f"The assistant run failed: {exc}"})
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE.pop(chat_id, None)
            locks.release(chat_id)
            locks.clear_cancel(chat_id)

    response = Response(
        stream_with_context(events()),
        mimetype="text/event-stream",
    )
    response.headers["Cache-Control"] = "no-cache, no-store"
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["Content-Security-Policy"] = "default-src 'none'"
    return response


@agent_bp.route("/api/agent/chats/<int:chat_id>/cancel", methods=["POST"])
@login_required
@csrf_protect
def cancel_chat(chat_id: int):
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    with _ACTIVE_LOCK:
        event = _ACTIVE.get(chat_id)
    if event is not None:
        event.set()
        locks.cancel(chat_id)
        return _json({"status": "success", "cancelled": True})
    locks.cancel(chat_id)
    return _json({"status": "success", "cancelled": True})


@agent_bp.route("/api/agent/chats/<int:chat_id>/rewind", methods=["POST"])
@login_required
@csrf_protect
def rewind(chat_id: int):
    db = get_db()
    user = _user(db)
    payload = request.get_json(silent=True) or {}
    try:
        message_id = int(payload.get("message_id"))
    except (TypeError, ValueError):
        return _error("message_id is required.", 422)
    result = store.rewind(db, user["id"], chat_id, message_id)
    if not result.get("ok"):
        return _error(result.get("error") or "Rewind failed.", 404)
    return _json({"status": "success", **result})


# ---------------------------------------------------------------------------
# tools and stats
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/tools", methods=["GET"])
@login_required
def tools():
    db = get_db()
    user = _user(db)
    settings = agent_settings.read_settings(db)
    catalog = public_catalog(web_enabled=bool(settings.get("web_enabled")),
                             is_admin=bool(user.get("is_admin")),
                             shell_enabled=bool(settings.get("shell_enabled", True)))
    return _json({
        "status": "success",
        "tools": catalog,
        "summary": tool_summary(),
    })


@agent_bp.route("/api/agent/tools/<name>/run", methods=["POST"])
@login_required
@csrf_protect
def run_tool(name: str):
    db = get_db()
    user = _user(db)
    payload = request.get_json(silent=True) or {}
    context = page_context.sanitize(payload.get("context"))
    settings = agent_settings.read_settings(db)
    from ..helpers import shell_container as _sc

    ctx = ToolContext(
        db=db,
        user_id=user["id"],
        is_admin=bool(user.get("is_admin")),
        context=context,
        user=user,
        extras={
            "phonos_url": _sc.phonos_url(request.environ),
            "username": user.get("username"),
            "shell_enabled": bool(settings.get("shell_enabled", True)),
            "web_enabled": bool(settings.get("web_enabled")),
            "sub_profile": settings.get("subagent_profile") or None,
            "sub_model": settings.get("subagent_model") or settings.get("model"),
        },
    )
    if payload.get("project_id") not in (None, ""):
        try:
            scope = project_scope.resolve(db, user, payload.get("project_id"))
        except project_scope.ScopeError as exc:
            return _json({"status": "error", "message": str(exc), "result": {"ok": False}}, 403)
        ctx.extras["scope"] = scope
        ctx.context = dict(ctx.context or {})
        ctx.context.setdefault("entity", {"type": "project", "id": scope.project_id, "label": scope.name})
    try:
        result = execute_tool(
            ctx, name, payload.get("arguments") or {},
            web_enabled=bool(settings.get("web_enabled")),
        )
    except ToolError as exc:
        return _json({"status": "error", "message": str(exc), "result": {"ok": False}}, 400)
    return _json({"status": "success", "result": result})


@agent_bp.route("/api/agent/stats", methods=["GET"])
@login_required
def stats():
    db = get_db()
    user = _user(db)
    try:
        days = int(request.args.get("days", "30"))
    except (TypeError, ValueError):
        days = 30
    return _json({"status": "success", **store.stats(db, user["id"], days)})


@agent_bp.route("/api/agent/context", methods=["POST"])
@login_required
@csrf_protect
def echo_context():
    """Debug/diagnostic endpoint: show exactly what the server would send."""
    payload = request.get_json(silent=True) or {}
    context = page_context.sanitize(payload.get("context"))
    return _json({
        "status": "success",
        "context": context,
        "rendered": page_context.render(context).strip(),
    })


@agent_bp.route("/api/agent/jobs", methods=["POST"])
@login_required
@csrf_protect
def submit_agent_job():
    """Run a bio-model job after the user confirmed the draft in the chat.

    The heavy lifting stays in the existing submission path
    (``routes.api_jobs._handle_job_submission``): role check, model state,
    credit debit, validation, output path and queueing are not duplicated here.
    """
    db = get_db()
    user = _user(db)
    payload = request.get_json(silent=True) or {}
    draft = payload.get("draft") if isinstance(payload.get("draft"), dict) else payload
    try:
        project_id = int(draft.get("project_id") or payload.get("project_id"))
    except (TypeError, ValueError):
        return _error("project_id is required.", 422)
    ctx = ToolContext(db=db, user_id=user["id"], is_admin=bool(user.get("is_admin")))
    try:
        _require_project(ctx, project_id)
    except ToolError as exc:
        return _error(str(exc), 403)

    model = str(draft.get("model") or draft.get("model_id") or "").strip()
    if not model:
        return _error("model is required.", 422)

    # Auto-run is a per-chat permission. A token is issued only when that
    # permission is on; without a valid token the job still needs the user's
    # click in the confirmation modal.
    auto_token = str(payload.get("auto_token") or "")
    if auto_token:
        chat_id = payload.get("chat_id")
        try:
            chat_id = int(chat_id)
        except (TypeError, ValueError):
            return _error("chat_id is required for an automatic run.", 422)
        chat = store.get_chat(db, user["id"], chat_id)
        if not chat or not chat.get("write_mode"):
            return _error("Auto-run is not enabled for this chat.", 403)
        if not jobtokens.verify(auto_token, user["id"], chat_id, draft):
            return _error("The auto-run permission expired or does not match this job.", 403)
    # Support BYOM custom model jobs (user-model-<id>, user_model_<id>, custom-<id>,
    # 16-char model_id slug, Model Library catalog key, or name) directly from Copilot.
    from ..helpers.models import canonical_model_id
    from config import Config as _Cfg
    from . import model_tools

    is_builtin = bool(_Cfg.get_model_definition(canonical_model_id(model)))
    custom_item = None if is_builtin else model_tools.resolve_custom_model(ctx, model, include_inactive=True)
    if custom_item is not None or model.startswith(("user-model-", "user_model_", "custom-", "custom_")):
        if custom_item is None:
            return _error("Custom model not found or access denied.", 404)
        if not custom_item.get("is_active"):
            return _error(f"Custom model '{custom_item['model_name']}' is currently inactive.", 400)

        custom_db_id = int(custom_item["id"])
        canonical_model = f"user-model-{custom_db_id}"
        import uuid as _uuid
        from datetime import datetime as _dt, timezone as _tz
        from ..helpers.custom_endpoint_runner import ensure_byom_schema, execute_custom_model_job_async
        from ..helpers.usage_limits import charge_credits, has_enough_credits

        ensure_byom_schema(db)
        mdict = model_tools._runner_row(custom_item)
        inputs = dict(draft.get("custom_params")) if isinstance(draft.get("custom_params"), dict) else {}
        if draft.get("sequence") and "sequence" not in inputs:
            seq_field = next(
                (f.get("name") for f in (custom_item.get("input_schema") or [])
                 if isinstance(f, dict) and (f.get("type") == "sequence" or f.get("name") in ("sequence", "prompt"))),
                "sequence",
            )
            inputs[seq_field] = draft["sequence"]
        if draft.get("file_id") not in (None, ""):
            file_fields = [
                f.get("name") for f in (custom_item.get("input_schema") or [])
                if isinstance(f, dict) and f.get("type") == "file" and f.get("name")
            ]
            if file_fields and file_fields[0] not in inputs:
                inputs[file_fields[0]] = draft["file_id"]

        # Validate required input_schema fields
        for field in (custom_item.get("input_schema") or []):
            if not isinstance(field, dict) or not field.get("name"):
                continue
            fname = field["name"]
            if field.get("required") and inputs.get(fname) in (None, ""):
                if field.get("default") is not None:
                    inputs[fname] = field["default"]
                else:
                    return _error(f"Missing required field: {field.get('label') or fname}", 400)

        # Credit check & debit (0 for local/self-hosted or disabled credits)
        req_credits = model_tools.effective_custom_cost(db, mdict)
        avail_credits = int(user.get("credits") or 0)
        if req_credits > 0 and not has_enough_credits(db, avail_credits, req_credits):
            return _error(f"Insufficient credits. Required: {req_credits}, Available: {avail_credits}", 402)
        if req_credits > 0:
            charge_credits(db, user["id"], req_credits)

        job_id = str(_uuid.uuid4())
        jname = str(draft.get("name") or f"{mdict.get('model_name')} Run")[:120]
        job_payload = {
            "job_id": job_id,
            "model_id": custom_db_id,
            "model_name": mdict.get("model_name"),
            "input_data": inputs,
            "created_at": _dt.now(_tz.utc).isoformat(),
        }
        try:
            from encryption_util import encrypt as _enc

            job_data_blob = _enc(json.dumps(job_payload).encode("utf-8"))
        except Exception:  # noqa: BLE001
            job_data_blob = json.dumps(job_payload).encode("utf-8")

        cur = db.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, cost, job_data, created_at) "
            "VALUES (%s, %s, %s, %s, %s, 'queued', %s, %s, CURRENT_TIMESTAMP) RETURNING id",
            (job_id, project_id, user["id"], jname, canonical_model, req_credits, job_data_blob),
        )
        jf = cur.fetchone()
        job_db_id = int((jf["id"] if isinstance(jf, dict) or hasattr(jf, "keys") else jf[0]) if jf else cur.lastrowid)
        db.execute(
            "INSERT INTO external_job_queue (job_id, user_model_id, status, created_at) VALUES (%s, %s, 'pending', CURRENT_TIMESTAMP)",
            (job_db_id, custom_db_id),
        )
        db.commit()

        endpoint_url = str(mdict.get("worker_endpoint_url") or "").strip()
        endpoint_mode = str(mdict.get("endpoint_mode") or ("direct_http" if endpoint_url else "webhook_bridge")).strip().lower()
        dispatched_direct = bool(endpoint_url and endpoint_mode in ("direct_http", "nvidia_nim", "openai_compat", "huggingface"))
        if dispatched_direct:
            from ..app import app as _flask_app, socketio as _sio

            execute_custom_model_job_async(
                app=_flask_app,
                socketio=_sio,
                job_id=job_id,
                job_db_id=job_db_id,
                project_id=project_id,
                user_id=user["id"],
                model_row=mdict,
                input_data=inputs,
            )
        return _json({
            "status": "success",
            "job": {
                "job_id": job_id,
                "name": jname,
                "model": canonical_model,
                "model_name": mdict.get("model_name") or canonical_model,
                "endpoint_mode": endpoint_mode,
                "status": "running" if dispatched_direct else "queued",
                "cost": req_credits,
                "project_id": project_id,
            },
        }, 202)

    submit_payload = {
        "model": model,
        "name": str(draft.get("name") or "")[:120],
        "sequence": str(draft.get("sequence") or "")[:100000],
    }
    if draft.get("file_id") not in (None, ""):
        submit_payload["file_id"] = draft.get("file_id")
    if isinstance(draft.get("custom_params"), dict):
        submit_payload["custom_params"] = draft["custom_params"]

    try:
        from ..routes.api_jobs import _handle_job_submission

        response = _handle_job_submission(project_id, submit_payload, user_id=user["id"])
    except ImportError:
        return _error("Job submission is unavailable on this server.", 503)
    if isinstance(response, tuple):
        flask_response, status = response[0], response[1]
    else:
        flask_response, status = response, getattr(response, "status_code", 200)
    data = flask_response.get_json(silent=True) or {}
    if status >= 400 or data.get("status") == "error":
        return _error(data.get("message") or "The job could not be submitted.", status if status >= 400 else 400)
    job_id = data.get("job_id")
    if not job_id:
        return _error("The job was accepted but no job id was returned.", 502)
    return _json({
        "status": "success",
        "job": {
            "job_id": job_id,
            "name": data.get("name"),
            "model": data.get("model"),
            "status": data.get("status"),
            "cost": data.get("cost"),
            "project_id": data.get("project_id"),
        },
    }, 202)


@agent_bp.route("/api/agent/jobs/<job_id>", methods=["GET"])
@login_required
def agent_job_status(job_id: str):
    """Poll one job for the run card: status, artifacts and input file."""
    db = get_db()
    user = _user(db)
    ctx = ToolContext(db=db, user_id=user["id"], is_admin=bool(user.get("is_admin")))
    try:
        job = _require_job(ctx, job_id)
        project = _require_project(ctx, job.get("project_id"))
    except ToolError as exc:
        return _error(str(exc), 404)
    artifacts = _job_artifacts(project, job)
    input_file = None
    if job.get("input_file_id"):
        row = db.execute("SELECT id, name, size, project_id FROM files WHERE id = %s", (job["input_file_id"],)).fetchone()
        input_file = dict(row) if row else None
    return _json({
        "status": "success",
        "job": {
            "job_id": job.get("job_id"),
            "name": job.get("name"),
            "model": job.get("model"),
            "status": job.get("status"),
            "message": job.get("message"),
            "created_at": job.get("created_at"),
            "updated_at": job.get("updated_at"),
            "execution_time": job.get("execution_time"),
            "cost": job.get("cost"),
            "project_id": job.get("project_id"),
            "input_file_id": job.get("input_file_id"),
            "output_display_name": job.get("output_display_name"),
            "input_file": input_file,
        },
        "artifacts": [
            {"name": item["name"], "size": item["size"]}
            for item in artifacts[:100]
        ],
    })


@agent_bp.route("/api/agent/model-catalog", methods=["GET"])
@login_required
def model_catalog():
    """The bio-model catalog for the UI: built-in models, custom BYOM models, and Model Library deployments."""
    from ..helpers import model_deploy as dep
    from ..helpers import model_io
    from ..helpers.model_location import annotate_models
    from . import bio_tools, model_tools
    from .tools import _model_brief, _model_defs

    db = get_db()
    user = _user(db)
    defs = _model_defs()
    try:
        annotate_models(defs)
    except Exception:  # noqa: BLE001
        pass

    models = []
    for item in defs:
        brief = _model_brief(item)
        brief["accepts"] = list(model_io.MODEL_INPUT_KINDS.get(item.get("id"), ()))
        brief["accepts_labels"] = [
            model_io.KIND_LABELS.get(kind, kind) for kind in brief["accepts"]
        ]
        brief["active"] = bool(item.get("is_active")) and not bool(item.get("retired"))
        models.append(brief)

    ctx = ToolContext(db=db, user_id=user["id"], is_admin=bool(user.get("is_admin")))
    custom_models = []
    for cm in model_tools.accessible_custom_models(ctx, include_inactive=True):
        accepts = bio_tools._custom_accepts_kinds(cm.get("input_schema") or [])
        custom_models.append({
            "id": cm["agent_model_id"],
            "custom_id": cm["id"],
            "name": cm["model_name"],
            "short_name": cm["model_name"],
            "description": cm["model_description"],
            "source": "custom",
            "library_id": cm.get("library_id"),
            "endpoint_mode": cm["endpoint_mode"],
            "runs_on": cm["runs_on"],
            "output_extension": cm["output_format"],
            "credit_cost": cm["effective_credit_cost"],
            "active": bool(cm["is_active"]),
            "accepts": accepts,
            "accepts_labels": [model_io.KIND_LABELS.get(k, k) for k in accepts],
            "total_jobs_run": cm["total_jobs_run"],
        })

    deployed_library = []
    try:
        for mid, rec in sorted(dep.list_deployments(db).items()):
            deployed_library.append({
                "id": mid,
                "status": rec.get("status"),
                "device": rec.get("device"),
            })
    except Exception:  # noqa: BLE001
        pass

    return _json({
        "status": "success",
        "models": models,
        "custom_models": custom_models,
        "deployed_library": deployed_library,
        "kinds": [
            {"id": kind, "label": model_io.KIND_LABELS.get(kind, kind)}
            for kind in model_io.ALL_KINDS
        ],
        "delivery": dict(model_io.KIND_DELIVERY),
    })


@agent_bp.route("/api/agent/routines", methods=["GET"])
@login_required
def discovery_routines():
    """Gimel-style multi-step Molecular Discovery Playbooks / Routines."""
    routines = [
        {
            "id": "target-triage",
            "title": "Target-to-Structure Rapid Triage",
            "category": "Structure",
            "prompt": "Inspect my current project, analyse the target sequence composition/MW/pI, check active structure models (Boltz-2, OpenFold3, deployed Model Library and custom BYOM endpoints via list_models and check_model_providers), and propose the optimal structure prediction run.",
        },
        {
            "id": "plddt-loop-redesign",
            "title": "3D Confidence Audit & Loop Redesign",
            "category": "Design",
            "prompt": "Run structure_confidence_plddt and analyze_structure_deep on the live 3D viewer structure (or latest completed structure job), identify low-confidence segments (<70 pLDDT) and pockets, and propose a stabilizing mutation scan or ProteinMPNN/LigandMPNN redesign.",
        },
        {
            "id": "complex-interaction-audit",
            "title": "Protein-Ligand Interaction & Pocket Audit",
            "category": "3D",
            "prompt": "Run analyze_protein_ligand_interactions and analyze_structure_deep on the open complex (or latest Boltz-2/OpenFold3/DiffDock job), summarise H-bonds, hydrophobic contacts, salt bridges and pi-stacking by residue, and suggest medicinal chemistry optimizations.",
        },
        {
            "id": "lead-admet-screen",
            "title": "Lead Optimization & Lipinski/QED Screen",
            "category": "Chemistry",
            "prompt": "Profile our candidate SMILES ligands with admet_lipinski_profile, rank them by QED and Lipinski/Veber compliance, and recommend the top lead for DiffDock or GNINA molecular docking.",
        },
        {
            "id": "denovo-binder",
            "title": "De Novo Protein Binder Pipeline",
            "category": "Pipeline",
            "prompt": "Plan an end-to-end binder discovery pipeline: RFdiffusion backbone generation -> ProteinMPNN/LigandMPNN sequence design -> Boltz-2/Chai-1 complex validation, including input/output handoffs via ws_import_job_output.",
        },
        {
            "id": "custom-endpoint-bench",
            "title": "Custom BYOM & Model Library Fleet Check",
            "category": "Models",
            "prompt": "Call check_model_providers, list_custom_models, and list_model_library to audit our server's bio-model readiness (local containers, NVIDIA NIM key, custom BYOM endpoints), test custom endpoint reachability if needed, and help me prepare a run.",
        },
    ]
    return _json({"status": "success", "routines": routines})


@agent_bp.route("/api/agent/viewer-context", methods=["GET"])
@login_required
def read_viewer_context():
    user = _user(get_db())
    return _json({"status": "success", "viewer": viewer_context.summary(user["id"])})


@agent_bp.route("/api/agent/viewer-context", methods=["PUT"])
@login_required
@csrf_protect
def write_viewer_context():
    user = _user(get_db())
    payload = request.get_json(silent=True) or {}
    summary = viewer_context.put(user["id"], payload)
    return _json({"status": "success", "viewer": summary})


@agent_bp.route("/api/agent/viewer-context", methods=["DELETE"])
@login_required
@csrf_protect
def clear_viewer_context():
    user = _user(get_db())
    viewer_context.clear(user["id"])
    return _json({"status": "success", "viewer": {"attached": False}})



# ---------------------------------------------------------------------------
# cowork: enable switch, chat prefs, approvals
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/enabled", methods=["POST"])
@login_required
@csrf_protect
def set_enabled():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    if agent_settings.enabled_source() == "environment":
        return _error("ENABLE_COPILOT is set in the server environment; change it there.", 409)
    payload = request.get_json(silent=True) or {}
    settings = agent_settings.save_settings(db, user["id"], {"enabled": bool(payload.get("enabled"))})
    return _json({"status": "success", "enabled": settings.get("enabled")})


@agent_bp.route("/api/agent/chats/<int:chat_id>/prefs", methods=["GET"])
@login_required
def chat_prefs(chat_id: int):
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    return _json({"status": "success", "prefs": _public_prefs(store.get_prefs(db, chat_id))})


@agent_bp.route("/api/agent/chats/<int:chat_id>/prefs", methods=["PUT"])
@login_required
@csrf_protect
def update_chat_prefs(chat_id: int):
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    payload = request.get_json(silent=True) or {}
    updates = {}
    if "permission" in payload:
        mode = str(payload.get("permission") or "")
        if mode and mode not in agent_settings.PERMISSION_MODES:
            return _error("permission must be ask or auto.", 422)
        if mode == "auto" and not user.get("is_admin"):
            return _error("Only administrators can let commands run without approval.", 403)
        updates["permission"] = mode
    if "effort" in payload:
        effort = str(payload.get("effort") or "")
        if effort not in agent_settings.EFFORTS:
            return _error("effort must be empty, low, medium or high.", 422)
        updates["effort"] = effort
    if "profile" in payload:
        profile = str(payload.get("profile") or "")
        if profile and profile != agent_settings.DEFAULT_PROFILE and not agent_settings.get_profile(db, profile):
            return _error("Unknown endpoint profile.", 422)
        updates["profile"] = profile
        store.update_chat(db, user["id"], chat_id, provider=profile or "")
    if payload.get("clear_plan"):
        updates["plan"] = None
    prefs = store.set_prefs(db, user["id"], chat_id, updates)
    return _json({"status": "success", "prefs": _public_prefs(prefs), "chat": store.get_chat(db, user["id"], chat_id)})


@agent_bp.route("/api/agent/approvals/<approval_id>", methods=["POST"])
@login_required
@csrf_protect
def decide_approval(approval_id: str):
    db = get_db()
    user = _user(db)
    payload = request.get_json(silent=True) or {}
    try:
        chat_id = int(payload.get("chat_id"))
    except (TypeError, ValueError):
        return _error("chat_id is required.", 422)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    decision = str(payload.get("decision") or "").lower()
    if not approvals.decide(approval_id, chat_id, decision):
        return _error("This approval is unknown, expired or already decided.", 409)
    return _json({"status": "success", "decision": decision})


# ---------------------------------------------------------------------------
# cowork: workspace files and change log
# ---------------------------------------------------------------------------
def _public_prefs(prefs: dict) -> dict:
    """Chat prefs for the browser: no server-side file paths."""
    out = dict(prefs or {})
    transcript = out.get("transcript")
    if isinstance(transcript, dict):
        out["transcript"] = {k: v for k, v in transcript.items() if k != "path"}
    return out


def _ws_error(exc: Exception):
    return _error(str(exc), 400)


def _ws_owner():
    """``?project=`` / ``project_id`` selects the project's copilot folder, else the personal one."""
    payload = request.get_json(silent=True) if request.is_json else None
    project_id = request.args.get("project") or request.form.get("project_id") or (payload or {}).get("project_id")
    if project_id in (None, ""):
        return int(session["user_id"])
    db = get_db()
    return project_scope.resolve(db, _user(db), project_id)


@agent_bp.route("/api/agent/workspace", methods=["GET"])
@login_required
def workspace_list():
    try:
        owner = _ws_owner()
        data = workspace.list_dir(owner, request.args.get("path") or "",
                                  recursive=request.args.get("recursive") in ("1", "true"))
    except (workspace.WorkspaceError, project_scope.ScopeError) as exc:
        return _ws_error(exc)
    extra = {}
    if not isinstance(owner, int):
        extra = {"project": {"id": owner.project_id, "name": owner.name, "role": owner.role,
                             "writable": owner.writable, "folder": "copilot"}}
    return _json({"status": "success", **data, "usage": workspace.usage(owner), **extra})


@agent_bp.route("/api/agent/workspace/file", methods=["GET"])
@login_required
def workspace_read():
    path = request.args.get("path") or ""
    try:
        user_id = _ws_owner()
        if request.args.get("download") in ("1", "true"):
            full, clean = workspace.resolve(user_id, path)
            if not clean or not os.path.isfile(full):
                return _error("No such file.", 404)
            return send_file(full, as_attachment=True, download_name=clean.rsplit("/", 1)[-1])
        data = workspace.read_text(user_id, path, max_chars=400000)
    except (workspace.WorkspaceError, project_scope.ScopeError) as exc:
        return _ws_error(exc)
    return _json({"status": "success", **data})


@agent_bp.route("/api/agent/workspace/file", methods=["PUT"])
@login_required
@csrf_protect
def workspace_write():
    db = get_db()
    payload = request.get_json(silent=True) or {}
    try:
        user_id = _ws_owner()
        data = workspace.write_text(db, user_id, payload.get("path") or "", str(payload.get("content") or ""),
                                    tool="user_edit")
    except (workspace.WorkspaceError, project_scope.ScopeError) as exc:
        return _ws_error(exc)
    return _json({"status": "success", **data})


@agent_bp.route("/api/agent/workspace/file", methods=["DELETE"])
@login_required
@csrf_protect
def workspace_delete():
    db = get_db()
    payload = request.get_json(silent=True) or {}
    try:
        user_id = _ws_owner()
        data = workspace.delete(db, user_id, payload.get("path") or request.args.get("path") or "")
    except (workspace.WorkspaceError, project_scope.ScopeError) as exc:
        return _ws_error(exc)
    return _json({"status": "success", **data})


@agent_bp.route("/api/agent/workspace/folder", methods=["POST"])
@login_required
@csrf_protect
def workspace_mkdir():
    payload = request.get_json(silent=True) or {}
    try:
        user_id = _ws_owner()
        if not isinstance(user_id, int) and not user_id.writable:
            return _error("Your role in this project is read-only.", 403)
        full, clean = workspace.resolve(user_id, payload.get("path") or "")
        if not clean:
            return _error("A folder name is required.", 422)
        os.makedirs(full, exist_ok=True)
    except (workspace.WorkspaceError, project_scope.ScopeError) as exc:
        return _ws_error(exc)
    return _json({"status": "success", "path": clean})


@agent_bp.route("/api/agent/workspace/upload", methods=["POST"])
@login_required
@csrf_protect
def workspace_upload():
    db = get_db()
    folder = request.form.get("path") or ""
    stored = []
    try:
        user_id = _ws_owner()
        for upload in request.files.getlist("files"):
            name = (upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
            if not name:
                continue
            data = upload.read(workspace.MAX_UPLOAD_BYTES + 1)
            rel = (folder.rstrip("/") + "/" + name) if folder else name
            stored.append(workspace.store_bytes(db, user_id, rel, data, tool="upload"))
    except (workspace.WorkspaceError, project_scope.ScopeError) as exc:
        return _ws_error(exc)
    if not stored:
        return _error("No file was uploaded.", 422)
    return _json({"status": "success", "files": stored})


@agent_bp.route("/api/agent/changes", methods=["GET"])
@login_required
def changes_list():
    db = get_db()
    try:
        owner = _ws_owner()
    except project_scope.ScopeError as exc:
        return _error(str(exc), 403)
    chat_id = request.args.get("chat_id", type=int)
    return _json({"status": "success", "changes": workspace.list_changes(db, owner, chat_id=chat_id)})


@agent_bp.route("/api/agent/changes/<int:change_id>/revert", methods=["POST"])
@login_required
@csrf_protect
def changes_revert(change_id: int):
    db = get_db()
    try:
        data = workspace.revert(db, _ws_owner(), change_id)
    except (workspace.WorkspaceError, project_scope.ScopeError) as exc:
        return _error(str(exc), 409)
    return _json({"status": "success", **data})


# ---------------------------------------------------------------------------
# cowork: memory notes
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/notes", methods=["GET"])
@login_required
def notes_list():
    db = get_db()
    items = notes.search(db, int(session["user_id"]), request.args.get("q") or "", limit=500)
    return _json({"status": "success", "notes": items})


@agent_bp.route("/api/agent/notes/<int:note_id>", methods=["GET"])
@login_required
def notes_get(note_id: int):
    db = get_db()
    note = notes.get_by_id(db, int(session["user_id"]), note_id)
    if not note:
        return _error("Note not found.", 404)
    return _json({"status": "success", "note": note})


@agent_bp.route("/api/agent/notes", methods=["POST"])
@agent_bp.route("/api/agent/notes/<int:note_id>", methods=["PUT"])
@login_required
@csrf_protect
def notes_save(note_id: int | None = None):
    db = get_db()
    payload = request.get_json(silent=True) or {}
    try:
        note = notes.save(db, int(session["user_id"]), payload.get("title"), payload.get("content") or "",
                          tags=payload.get("tags"), pinned=payload.get("pinned"), note_id=note_id)
    except notes.NoteError as exc:
        return _error(str(exc), 422)
    return _json({"status": "success", "note": note}, 200 if note_id else 201)


@agent_bp.route("/api/agent/notes/<int:note_id>", methods=["DELETE"])
@login_required
@csrf_protect
def notes_delete(note_id: int):
    db = get_db()
    if not notes.delete(db, int(session["user_id"]), note_id=note_id):
        return _error("Note not found.", 404)
    return _json({"status": "success", "deleted": True})


# ---------------------------------------------------------------------------
# cowork: endpoint profiles and terminal status
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/profiles", methods=["GET"])
@login_required
def profiles_list():
    db = get_db()
    return _json({"status": "success", "profiles": agent_settings.list_profiles(db)})


@agent_bp.route("/api/agent/profiles", methods=["POST"])
@login_required
@csrf_protect
def profiles_save():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    try:
        profile = agent_settings.save_profile(db, user["id"], request.get_json(silent=True) or {})
    except agent_settings.SettingsError as exc:
        return _error(str(exc), 422)
    return _json({"status": "success", "profile": profile, "profiles": agent_settings.list_profiles(db)})


@agent_bp.route("/api/agent/profiles/<profile_id>", methods=["DELETE"])
@login_required
@csrf_protect
def profiles_delete(profile_id: str):
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    if not agent_settings.delete_profile(db, profile_id):
        return _error("Profile not found (the main endpoint cannot be deleted).", 404)
    return _json({"status": "success", "profiles": agent_settings.list_profiles(db)})


@agent_bp.route("/api/agent/profiles/<profile_id>/test", methods=["POST"])
@login_required
@csrf_protect
def profiles_test(profile_id: str):
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    try:
        result = agent_settings.test_provider(db, None if profile_id == agent_settings.DEFAULT_PROFILE else profile_id)
    except agent_settings.SettingsError as exc:
        return _error(str(exc), 502)
    return _json({"status": "success", **result})


@agent_bp.route("/api/agent/shell/status", methods=["GET"])
@login_required
def shell_status():
    db = get_db()
    user = _user(db)
    settings = agent_settings.read_settings(db)
    info = shell_exec.availability(bool(user.get("is_admin")))
    info["enabled"] = bool(settings.get("shell_enabled", True))
    if info["available"]:
        try:
            from ..helpers import shell_container as _sc

            info["container"] = _sc.status(int(user["id"]))
        except Exception as exc:  # noqa: BLE001
            info["container"] = {"error": str(exc)}
    return _json({"status": "success", **info})



# ---------------------------------------------------------------------------
# projects: picker data and .mxt transcripts
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/projects", methods=["GET"])
@login_required
def projects_list():
    """Projects the user can open, with their role and whether Copilot may write there."""
    db = get_db()
    ensure_schema(db)
    user = _user(db)
    if user.get("is_admin"):
        rows = db.execute(
            "SELECT p.id, p.name, p.is_archived, p.updated_at FROM projects p "
            "ORDER BY p.updated_at DESC, p.id DESC LIMIT 300"
        ).fetchall()
    else:
        uid = user["id"]
        rows = db.execute(
            "SELECT DISTINCT p.id, p.name, p.is_archived, p.updated_at FROM projects p "
            "LEFT JOIN project_assignments pa ON pa.project_id = p.id AND pa.user_id = %s "
            "LEFT JOIN team_members tm ON tm.team_id = p.team_id AND tm.user_id = %s "
            "WHERE p.creator_id = %s OR pa.user_id IS NOT NULL OR tm.user_id IS NOT NULL "
            "ORDER BY p.updated_at DESC, p.id DESC LIMIT 300",
            (uid, uid, uid),
        ).fetchall()
    out = []
    counts = {}
    for row in db.execute(
        "SELECT project_id, COUNT(*) AS n FROM phonos_agent_chats WHERE user_id = %s AND deleted_at IS NULL "
        "AND project_id IS NOT NULL GROUP BY project_id", (user["id"],)
    ).fetchall():
        item = dict(row)
        counts[item["project_id"]] = item["n"]
    for row in rows:
        item = dict(row)
        try:
            scope = project_scope.resolve(db, user, item["id"])
        except project_scope.ScopeError:
            continue
        out.append({"id": item["id"], "name": item.get("name"), "archived": bool(item.get("is_archived")),
                    "role": scope.role or ("admin" if scope.is_admin else None), "writable": scope.writable,
                    "chats": counts.get(item["id"], 0)})
    return _json({"status": "success", "projects": out})


def _sqlite() -> bool:
    from .db import _is_sqlite

    return _is_sqlite()


@agent_bp.route("/agent/transcript/<int:file_id>", methods=["GET"])
@login_required
def open_transcript(file_id: int):
    """Open a ``.mxt`` from the project's files: resume the chat if it is yours, else import a copy."""
    from flask import redirect

    db = get_db()
    user = _user(db)
    row = transcripts.file_row(db, file_id)
    if not row:
        return _error("File not found.", 404)
    try:
        scope = project_scope.resolve(db, user, row["project_id"])
    except project_scope.ScopeError as exc:
        return _error(str(exc), 403)
    from ..helpers import resolve_file_path

    path = resolve_file_path(row.get("path") or "") or row.get("path")
    try:
        data = transcripts.load_file(path)
    except (OSError, ValueError) as exc:
        return _error(f"This file cannot be opened in Copilot: {exc}", 422)
    chat_id = data.get("chat_id")
    own = store.get_chat(db, user["id"], int(chat_id)) if str(chat_id or "").isdigit() else None
    if own and own.get("project_id") == scope.project_id:
        return redirect(f"/agent?project={scope.project_id}&chat={own['id']}")
    chat = transcripts.import_copy(db, user, data, scope.project_id)
    return redirect(f"/agent?project={scope.project_id}&chat={chat['id']}")


@agent_bp.route("/api/agent/chats/<int:chat_id>/transcript", methods=["POST"])
@login_required
@csrf_protect
def save_transcript(chat_id: int):
    """Write the chat's .mxt into its project now (it is also written after every turn)."""
    db = get_db()
    user = _user(db)
    chat = store.get_chat(db, user["id"], chat_id)
    if not chat:
        return _error("Chat not found.", 404)
    if not chat.get("project_id"):
        return _error("Only project chats are saved as .mxt files.", 422)
    try:
        scope = project_scope.resolve(db, user, chat["project_id"])
    except project_scope.ScopeError as exc:
        return _error(str(exc), 403)
    info = transcripts.save(db, chat, scope, user.get("username") or "")
    if not info:
        return _error("Your role in this project is read-only; the transcript cannot be written.", 403)
    return _json({"status": "success", "transcript": {"file_id": info["file_id"], "name": info["name"],
                                                      "folder": project_scope.CHAT_DIR}})
