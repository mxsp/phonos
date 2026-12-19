"""HTTP surface of Phonos Pandora: page, JSON API and the SSE chat stream."""

from __future__ import annotations

import json
import os
import threading
import time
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
from . import approvals, autonomy, chat_graph_sync, jobtokens, llm_access, locks, msgqueue, notes, page_context, routing, tiers, ui_prefs
from . import settings as agent_settings
from . import limits as agent_limits
from . import project_scope, session_graph, shell_exec, store, transcripts, viewer_context, workspace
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

_ACTIVE: dict[int, locks.TurnEvent] = {}
_ACTIVE_LOCK = threading.Lock()


@agent_bp.before_request
def _copilot_gate():
    """Pandora is opt-in: users see it once it is enabled; admins can always open it to set it up.

    The knowledge graph (``/api/agent/graph...``) stays available either way: the Project page's
    Graph tab shows jobs, files and models and needs no model. Pandora's own graph tools still do.
    """
    if not request.path.startswith(("/agent", "/api/agent")):
        return None
    if request.path == "/api/agent/graph" or request.path.startswith("/api/agent/graph/"):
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
    return _user_by_id(db, session.get("user_id"))


def _user_by_id(db, uid) -> dict:
    row = db.execute(
        "SELECT u.id, u.username, u.plan, u.is_admin, u.storage_quota, "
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
    user = _user(db)
    ensure_schema(db)
    settings = agent_settings.public_settings(db)
    shown = llm_access.redact_settings(settings, user)
    return _json({
        "status": "ok",
        "tools": tool_summary(),
        "model": shown.get("model"),
        "provider": shown.get("provider_label"),
        "api_key_set": bool(settings.get("api_key_set")),
        "web_enabled": bool(settings.get("web_enabled")),
    })


# ---------------------------------------------------------------------------
# settings and provider
# ---------------------------------------------------------------------------
def _tier_payload(db, settings: dict, user: dict) -> dict:
    orch = routing.orchestrator_default(db, settings)
    plan = tiers.resolve_plan(db, settings, orch)
    from . import model_aliases
    desc = tiers.describe(plan)
    desc["bindings"] = llm_access.filter_aliases(db, settings, user, model_aliases.tier_bindings(settings))
    if not user.get("is_admin"):
        red = llm_access.redact_routes(
            settings, user,
            {"helios": desc.get("helios"), "agents": {"prometheus": desc.get("prometheus")}},
        )
        desc["helios"] = red.get("helios")
        desc["prometheus"] = (red.get("agents") or {}).get("prometheus")
    return desc


@agent_bp.route("/api/agent/tiers/preview", methods=["POST"])
@login_required
@csrf_protect
def preview_tiers():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    settings = agent_settings.read_settings(db)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _error("Expected tier settings.", 400)
    try:
        changes = agent_settings.tier_updates(db, payload, settings["model_aliases"])
    except agent_settings.SettingsError as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "tiers": _tier_payload(db, {**settings, **changes}, user)})


@agent_bp.route("/api/agent/tiers", methods=["GET"])
@login_required
def tier_status():
    db = get_db()
    user = _user(db)
    ensure_schema(db)
    settings = agent_settings.read_settings(db)
    return _json({"status": "success", "tiers": _tier_payload(db, settings, user)})


@agent_bp.route("/api/agent/config", methods=["GET"])
@login_required
def config():
    db = get_db()
    user = _user(db)
    ensure_schema(db)
    settings = agent_settings.public_settings(db)
    shown = llm_access.redact_settings(settings, user)
    execution = shell_exec.execution_settings(settings, user)
    if "model_aliases" in shown:
        shown["model_aliases"] = llm_access.filter_aliases(db, settings, user, settings.get("model_aliases"))
    return _json({
        "status": "success",
        "user": {
            "id": user.get("id"),
            "username": user.get("username"),
            "email": user.get("email"),
            "plan": user.get("plan"),
            "is_admin": bool(user.get("is_admin")),
            "storage_quota": user.get("storage_quota"),
            "storage_used": user.get("storage_used"),
        },
        "settings": shown,
        "routes": llm_access.redact_routes(settings, user, routing.describe(db, settings)),
        "tiers": _tier_payload(db, settings, user),
        "presets": agent_settings.preset_list() if not shown.get("provider_hidden") else [],
        "profiles": llm_access.redact_profiles(
            settings, user, llm_access.filter_profiles(db, settings, user, agent_settings.list_profiles(db))),
        "shell": shell_exec.availability(bool(user.get("is_admin"))),
        "execution": {**execution, "available": execution["shell_enabled"] and bool(shell_exec.availability(
            bool(user.get("is_admin")), execution["exec_backend"], users_allowed=execution["sandbox_users"]
        ).get("available"))},
        "efforts": list(agent_settings.EFFORTS),
        "permission_modes": list(agent_settings.PERMISSION_MODES),
        "privilege_levels": list(agent_settings.PRIVILEGE_LEVELS),
        "work_modes": list(agent_settings.WORK_MODES),
        "tool_modes": list(agent_settings.TOOL_MODES),
        "keys": agent_settings.key_status(db) if user.get("is_admin") else [],
        "tools": tool_summary(),
        "limits": {
            "max_steps": agent_settings.MAX_STEPS_LIMIT,
            "max_message_chars": agent_limits.get("message_chars"),
            "max_history": 120,
            "max_text_chars": 24000,
        },
    })


@agent_bp.route("/api/agent/settings", methods=["GET"])
@login_required
def read_settings():
    db = get_db()
    user = _user(db)
    ensure_schema(db)
    settings = agent_settings.public_settings(db)
    shown = llm_access.redact_settings(settings, user)
    if "model_aliases" in shown:
        shown["model_aliases"] = llm_access.filter_aliases(db, settings, user, settings.get("model_aliases"))
    return _json({"status": "success", "settings": shown})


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
    return _json({"status": "success", "settings": saved, "routes": routing.describe(db, saved), "tiers": _tier_payload(db, saved, user)})


@agent_bp.route("/api/agent/models", methods=["GET"])
@login_required
def models():
    db = get_db()
    user = _user(db)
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
    result = llm_access.filter_models(db, agent_settings.read_settings(db), user, profile, result)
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
        "limits_spec": agent_limits.spec_public(),
        "limits": agent_limits.parse(settings.get("harness_limits")),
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
    from . import bgruns

    project_id = request.args.get("project", type=int)
    settings = agent_settings.read_settings(db)
    running_ids = bgruns.running_chat_ids(db, user["id"])
    chats = []
    for c in store.list_chats(db, user["id"], project_id=project_id):
        redacted = llm_access.redact_chat(settings, user, c)
        if isinstance(redacted, dict):
            redacted = {**redacted, "running": int(redacted.get("id") or 0) in running_ids}
        chats.append(redacted)
    return _json({"status": "success", "chats": chats})


@agent_bp.route("/api/agent/chats", methods=["POST"])
@login_required
@csrf_protect
def create_chat():
    db = get_db()
    user = _user(db)
    payload = request.get_json(silent=True) or {}
    settings = agent_settings.read_settings(db)
    # What the composer picked (endpoint profile / model / alias:<id>) wins; the rest is the admin's orchestrator default.
    from . import model_aliases

    raw_provider = str(payload.get("provider") or "").strip()
    raw_model = str(payload.get("model") or "").strip()
    start = routing.new_chat_route(db, settings, raw_provider, raw_model)
    if not llm_access.is_allowed(db, settings, user, start.profile, start.model):
        return _error("Your administrator has not made this model available. Pick another one.", 403)
    picked_alias = bool(start.alias_id) and (
        raw_provider == model_aliases.ALIAS_PROFILE or model_aliases.is_alias_ref(raw_model)
        or (not raw_provider and not raw_model and model_aliases.is_alias_ref(settings.get("orchestrator_model")))
    )
    if picked_alias:
        stored_model = model_aliases.alias_ref(start.alias_id)
        stored_provider = model_aliases.ALIAS_PROFILE
        profile = model_aliases.ALIAS_PROFILE
    else:
        stored_model = start.model
        profile = start.profile if start.profile != agent_settings.DEFAULT_PROFILE else ""
        stored_provider = profile or (settings.get("provider_label") or "")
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
        model=stored_model,
        provider=stored_provider,
        project_id=project_id,
    )
    start_prefs = dict(ui_prefs.get(db, user["id"]).get("defaults") or {})
    # New chats start in the server's default work mode (Baller unless the admin changed it); a user's own
    # saved check-in choice wins, and the payload may ask for one chat without it.
    wanted_mode = str(payload.get("work_mode") or "").strip().lower()
    if wanted_mode in agent_settings.WORK_MODES:
        start_prefs["work_mode"] = wanted_mode
    elif "work_mode" not in start_prefs:
        start_prefs["work_mode"] = settings.get("work_mode_default") or "baller"
    if profile:
        start_prefs["profile"] = profile
    if start_prefs:
        store.set_prefs(db, user["id"], chat["id"], start_prefs)
    _warm_sandbox_for(db, user, chat, prefs=start_prefs)
    shown_chat = llm_access.redact_chat(settings, user, chat, profile=profile)
    shown_prefs = llm_access.redact_prefs(settings, user, _public_prefs(store.get_prefs(db, chat["id"])))
    return _json({"status": "success", "chat": shown_chat, "prefs": shown_prefs}, 201)


def _warm_sandbox_for(db, user: dict, chat: dict, *, prefs: dict | None = None,
                      force_baller: bool = False) -> None:
    """Opening a chat or activating Baller mode auto-deploys the needed containers in the background
    (code sandbox and, when enabled in Baller mode, the integrated browser sidecar)."""
    try:
        settings = agent_settings.read_settings(db)
        eff_prefs = prefs if prefs is not None else store.get_prefs(db, chat["id"])
        is_baller = bool(force_baller or autonomy.resolve(settings, eff_prefs, chat, user).baller)
        project_id = chat.get("project_id")
        execution = shell_exec.execution_settings(settings, user, project=bool(project_id))
        if (execution["shell_enabled"] and execution["exec_backend"] == "sandbox"
                and (settings.get("sandbox_deploy") == "session" or is_baller)
                and (not project_id or project_scope.resolve(db, user, project_id).writable)):
            from ..helpers import sandbox_container as sbx

            sbx.configure(settings)
            sbx.warm(int(user["id"]), network=execution["sandbox_network"],
                     project_id=int(project_id) if project_id else None, force=is_baller)
        if is_baller and settings.get("browser_enabled") and settings.get("web_enabled"):
            from ..helpers import browser_container as bc

            bc.warm(build=True)
    except Exception:  # noqa: BLE001 - Docker missing etc.: the chat opens all the same
        pass


@agent_bp.route("/api/agent/chats/<int:chat_id>", methods=["GET"])
@login_required
def get_chat(chat_id: int):
    db = get_db()
    user = _user(db)
    chat = store.get_chat(db, user["id"], chat_id)
    if not chat:
        return _error("Chat not found.", 404)
    raw_prefs = store.get_prefs(db, chat_id)
    _warm_sandbox_for(db, user, chat, prefs=raw_prefs)
    settings = agent_settings.read_settings(db)
    shown_chat = llm_access.redact_chat(settings, user, chat, profile=raw_prefs.get("profile"))
    shown_prefs = llm_access.redact_prefs(settings, user, _public_prefs(raw_prefs))
    shown_messages = llm_access.redact_messages(settings, user, store.messages_for(db, chat_id))
    return _json({
        "status": "success",
        "chat": shown_chat,
        "prefs": shown_prefs,
        "messages": shown_messages,
    })


@agent_bp.route("/api/agent/chats/<int:chat_id>", methods=["PATCH"])
@login_required
@csrf_protect
def patch_chat(chat_id: int):
    db = get_db()
    user = _user(db)
    payload = request.get_json(silent=True) or {}
    settings = agent_settings.read_settings(db)
    if payload.get("follow_default") is True:
        chat = store.update_chat(db, user["id"], chat_id, model="", provider="")
        if not chat:
            return _error("Chat not found.", 404)
        prefs = store.set_prefs(db, user["id"], chat_id, {"profile": ""})
        return _json({"status": "success", "chat": llm_access.redact_chat(settings, user, chat),
                      "prefs": llm_access.redact_prefs(settings, user, _public_prefs(prefs))})
    if payload.get("model"):
        current = store.get_chat(db, user["id"], chat_id)
        if not current:
            return _error("Chat not found.", 404)
        prefs_now = store.get_prefs(db, chat_id)
        profile = payload.get("provider") or prefs_now.get("profile") or current.get("provider") or ""
        if not llm_access.is_allowed(db, settings, user, profile, payload.get("model")):
            return _error("Your administrator has not made this model available. Pick another one.", 403)
    chat = store.update_chat(
        db, user["id"], chat_id,
        title=payload.get("title"),
        model=payload.get("model"),
        provider=payload.get("provider"),
        write_mode=payload.get("write_mode"),
    )
    if not chat:
        return _error("Chat not found.", 404)
    return _json({"status": "success", "chat": llm_access.redact_chat(settings, user, chat)})


@agent_bp.route("/api/agent/chats/<int:chat_id>", methods=["DELETE"])
@login_required
@csrf_protect
def delete_chat(chat_id: int):
    db = get_db()
    user = _user(db)
    chat = store.get_chat(db, user["id"], chat_id)
    if not store.soft_delete(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    try:
        chat_graph_sync.remove_chat(db, chat or {})
    except Exception:  # noqa: BLE001 - the chat is deleted either way
        db.rollback()
    return _json({"status": "success", "deleted": True})


def _chat_busy(chat_id: int) -> bool:
    with _ACTIVE_LOCK:
        if chat_id in _ACTIVE:
            return True
    return locks.is_active(chat_id)


def _claim(chat_id: int) -> locks.TurnEvent | None:
    event = locks.acquire(chat_id)
    if event is None:
        return None
    with _ACTIVE_LOCK:
        if chat_id not in _ACTIVE:
            _ACTIVE[chat_id] = event
            return event
    locks.release(chat_id, event.owner)
    return None


def _unclaim(chat_id: int, event: locks.TurnEvent) -> None:
    with _ACTIVE_LOCK:
        if _ACTIVE.get(chat_id) is event:
            _ACTIVE.pop(chat_id)
    locks.release(chat_id, event.owner)


def _cancel_running(chat_id: int, *, db=None) -> bool:
    """Ask the running turn of the chat (in any worker) to stop; ``False`` when nothing runs.

    If a previous process left behind a stale Redis lock with no live run row, clear that lock
    so the chat cannot stay wedged for 15 minutes.
    """
    from . import bgruns

    with _ACTIVE_LOCK:
        event = _ACTIVE.get(chat_id)
    live = bgruns.get(chat_id)
    if live is not None and not live.done:
        live.stopping = True
    if event is not None:
        event.set()
        locks.cancel(chat_id, event.owner)
        return True
    owner = locks.current_owner(chat_id)
    if not owner:
        return False
    if db is not None:
        latest = bgruns.latest(db, chat_id)
        if not latest or latest.get("status") != "running":
            if locks.release_abandoned(chat_id):
                return False
    return locks.cancel(chat_id, owner)


def _begin_turn(flask_app, user: dict, chat: dict, prompt: str, context: dict | None, extras: dict,
                cancel: locks.TurnEvent, db):
    """Start the turn of a claimed chat in a background run; returns ``(run, background)``.

    When the run ends and the chat is free again, the next queued message (if any) starts.
    """
    from . import bgruns
    from .settings import read_settings

    chat_id = chat["id"]
    token = locks.CancelToken(chat_id, cancel)
    background = str(read_settings(db).get("background_runs") or "on") != "off"

    def produce() -> Iterator[dict]:
        with token.heartbeat(flask_app), independent_db() as stream_db:
            yield from run_stream(db=stream_db, user=user, chat=chat, prompt=prompt, context=context,
                                  cancel_event=token, extras=extras, app=flask_app)

    def release() -> None:
        _unclaim(chat_id, cancel)

    def advance() -> None:
        # A failure before storing the input left the same item pending.
        # Do not recursively spawn threads to retry a persistent failure.
        if "_queued_id" in extras:
            with flask_app.app_context(), independent_db() as check_db:
                if msgqueue.get(check_db, chat_id, extras["_queued_id"]):
                    return
        _kick(flask_app, chat_id)

    # The turn runs in its own thread; the chat's SSE response only follows it. Closing the page does not stop
    # the turn unless background runs are switched off.
    run = bgruns.start(flask_app, chat_id=chat_id, user_id=user["id"], prompt=prompt, produce=produce,
                       on_exit=release, after=advance)
    return run, background


def _kick(flask_app, chat_id: int) -> bool:
    """Start the next queued message of an idle chat. ``True`` when a turn was started.

    A database hiccup (a locked database under load) is retried a few times: a message that is queued but never
    started would otherwise wait until the page asks for the run again.
    """
    for attempt in range(3):
        result = _kick_once(flask_app, chat_id)
        if result is not None:
            return result
        time.sleep(0.25 * (attempt + 1))
    return False


def _kick_once(flask_app, chat_id: int) -> bool | None:
    """One try of :func:`_kick`: ``True`` started, ``False`` nothing to do, ``None`` failed (try again)."""
    try:
        with flask_app.app_context(), independent_db() as db:
            if not msgqueue.pending(db, chat_id):
                return False  # nothing waits: do not touch the chat's lock (a new message may be arriving)
    except Exception:  # noqa: BLE001
        return None
    cancel = _claim(chat_id)
    if cancel is None:
        return False  # still running: its own end will call this again
    started = False
    try:
        with flask_app.app_context(), independent_db() as db:
            item = msgqueue.peek_next(db, chat_id)
            if item is None:
                return False
            user = _user_by_id(db, item["user_id"])
            chat = store.get_chat(db, item["user_id"], chat_id)
            if not chat:
                return False
            _begin_turn(flask_app, user, chat, item["prompt"], item["context"],
                        {**item["extras"], "_queued_id": item["id"]}, cancel, db)
            started = True
            return True
    except Exception:  # noqa: BLE001 - never lose the claim on the chat
        flask_app.logger.exception("Could not start the queued Pandora message of chat %s", chat_id)
        return None
    finally:
        if not started:
            _unclaim(chat_id, cancel)


def resume_turn(flask_app, chat_id: int, user_id: int, expected_run=None) -> bool:
    """Finish a turn that a server restart cut off, as if it had never stopped (startup_recovery).

    No new user message is saved; the model gets a note only it sees (``runner.RESUME_NOTE``). ``True`` when started.
    """
    cancel = _claim(chat_id)
    if cancel is None:
        return False  # something already runs in this chat
    started = False
    try:
        with flask_app.app_context(), independent_db() as db:
            user = _user_by_id(db, user_id)
            chat = store.get_chat(db, user_id, chat_id)
            last = store.last_user_message(db, chat_id)
            if not user or not chat or not last:
                return False
            from ..helpers import shell_container as _sc

            if expected_run is not None:
                latest = db.execute("SELECT id,input_id,status FROM phonos_agent_runs WHERE chat_id=%s "
                                    "AND user_id=%s ORDER BY id DESC LIMIT 1", (chat_id, user_id)).fetchone()
                if (not latest or latest["id"] != expected_run or latest["status"] != "interrupted"
                        or latest["input_id"] != last["id"]):
                    return False
            extras = {"resume": True, "_resume_input_id": last["id"]}
            if _sc.own_url():
                extras["phonos_url"] = _sc.own_url()  # no request here: the shell tools need the server's address
            _begin_turn(flask_app, user, chat, last.get("content") or "", None, extras, cancel, db)
            started = True
            return True
    except Exception:  # noqa: BLE001
        flask_app.logger.exception("Could not resume the interrupted Pandora turn of chat %s", chat_id)
        return False
    finally:
        if not started:
            _unclaim(chat_id, cancel)


def _queue_message(db, flask_app, user: dict, chat_id: int, prompt: str, context: dict | None, extras: dict, *,
                   interrupt: bool = False):
    item = msgqueue.add(db, chat_id, user["id"], prompt, context, extras, priority=1 if interrupt else 0)
    if item is None:
        return _error(f"{msgqueue.MAX_QUEUED} messages are already waiting in this chat. Wait for them or remove "
                      "some.", 429)
    if interrupt:
        _cancel_running(chat_id)
    # The running turn may have ended between the check and now; then nobody would start this message.
    _kick(flask_app, chat_id)
    return _json({"status": "queued", "queued": {"id": item["id"]},
                  "queue": msgqueue.listing(db, chat_id, user_id=user["id"])}, 202)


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
    from . import attachments as attach_mod

    try:
        attached = attach_mod.clean_paths(payload.get("attachments"))
    except attach_mod.AttachmentError as exc:
        return _error(str(exc), 422)
    if not prompt and attached:
        prompt = "Please look at the attached file" + ("s." if len(attached) > 1 else ".")
    if not prompt:
        return _error("The message is empty.", 422)
    msg_cap = agent_limits.get("message_chars")
    if len(prompt) > msg_cap:
        return _error(f"The message is longer than {msg_cap:,} characters (Settings → Harness → Limits).", 413)
    context = page_context.sanitize(payload.get("context"))
    from ..helpers import shell_container as _sc

    extras = {"phonos_url": _sc.phonos_url(request.environ)}
    if attached:
        extras["attachments"] = attached
    flask_app = current_app._get_current_object()
    cancel = _claim(chat_id)
    if cancel is None:
        # An answer is running (maybe one the user left the page during): keep the message for the next turn.
        return _queue_message(db, flask_app, user, chat_id, prompt, context, extras,
                              interrupt=bool(payload.get("interrupt")))
    try:
        run, background = _begin_turn(flask_app, user, chat, prompt, context, extras, cancel, db)
    except Exception:
        _unclaim(chat_id, cancel)
        flask_app.logger.exception("Pandora worker startup failed for chat %s", chat_id)
        return _error("The assistant could not start. Please retry.", 503)
    settings_snapshot = agent_settings.read_settings(db)

    def events() -> Iterator[str]:
        index = 0
        run.readers += 1
        try:
            yield ": ping\n\n"
            while True:
                batch, done = run.wait(index, timeout=10)
                for event in batch:
                    yield _sse(llm_access.redact_sse_event(settings_snapshot, user, event))
                index += len(batch)
                if done and index >= len(run.events):
                    break
                if not batch:
                    yield ": ping\n\n"
        except GeneratorExit:  # client disconnected
            if not background:
                cancel.set()
            raise
        finally:
            run.readers -= 1

    response = Response(
        stream_with_context(events()),
        mimetype="text/event-stream",
    )
    response.headers["Cache-Control"] = "no-cache, no-store"
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["Content-Security-Policy"] = "default-src 'none'"
    return response


@agent_bp.route("/api/agent/chats/<int:chat_id>/runs/<int:run_id>/control", methods=["POST"])
@login_required
@csrf_protect
def control_run(chat_id: int, run_id: int):
    db = get_db()
    uid = _user(db)["id"]
    if not store.get_chat(db, uid, chat_id):
        return _error("Chat not found.", 404)
    data = request.get_json(silent=True) or {}
    action = data.get("action") if isinstance(data, dict) else None
    if action not in ("pause", "resume", "stop"):
        return _error("Unknown action.", 422)
    cur = db.execute("UPDATE phonos_agent_runs SET control=%s WHERE id=%s AND user_id=%s AND chat_id=%s "
                     "AND status='running' AND (control IS NULL OR control <> 'stop')",
                     (None if action == "resume" else action, run_id, uid, chat_id))
    db.commit()
    if not cur.rowcount:
        return _error("Run is no longer active.", 409)
    return _json({"status": "success"})


@agent_bp.route("/api/agent/chats/<int:chat_id>/runs", methods=["GET"])
@login_required
def inspect_runs(chat_id: int):
    from . import runlog
    db = get_db()
    uid = _user(db)["id"]
    if not store.get_chat(db, uid, chat_id):
        return _error("Chat not found.", 404)
    result = runlog.inspect(db, chat_id, uid, request.args.get("run", type=int))
    checkpoint = store.get_prefs(db, chat_id).get("checkpoint") or {}
    if result["run"] and checkpoint.get("run_id") == result["run"]["id"]:
        result["checkpoint"] = {k: checkpoint.get(k) for k in ("steps", "reason", "ts", "open_steps")}
    return _json({"status": "success", **result})


@agent_bp.route("/api/agent/chats/<int:chat_id>/cancel", methods=["POST"])
@login_required
@csrf_protect
def cancel_chat(chat_id: int):
    from . import bgruns

    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    payload = request.get_json(silent=True) or {}
    clear_queue = bool(payload.get("clear_queue"))
    cancelled = _cancel_running(chat_id, db=db)
    cleared = 0
    if not cancelled:
        # Clean up any ghost DB 'running' row that has no active worker/lock
        latest = bgruns.latest(db, chat_id)
        if latest and latest.get("status") == "running" and not bgruns.get(chat_id) and not locks.is_active(chat_id):
            db.execute(
                "UPDATE phonos_agent_runs SET status = 'stopped', finished_at = CURRENT_TIMESTAMP "
                "WHERE id = %s AND status = 'running'",
                (latest["id"],),
            )
            db.commit()
    if clear_queue or not cancelled:
        # If no turn is running (or user asked to stop all), also clear stuck queued messages
        cleared = msgqueue.clear(db, chat_id, user["id"])
    return _json({
        "status": "success",
        "cancelled": cancelled,
        "cleared_queue": cleared,
        "queue": msgqueue.listing(db, chat_id, user_id=user["id"]),
    })


@agent_bp.route("/api/agent/chats/<int:chat_id>/queue", methods=["GET"])
@login_required
def get_queue(chat_id: int):
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    return _json({"status": "success", "queue": msgqueue.listing(db, chat_id, user_id=user["id"]),
                  "running": _chat_busy(chat_id)})


@agent_bp.route("/api/agent/chats/<int:chat_id>/queue", methods=["DELETE"])
@login_required
@csrf_protect
def clear_queue(chat_id: int):
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    return _json({"status": "success", "removed": msgqueue.clear(db, chat_id, user["id"]), "queue": []})


@agent_bp.route("/api/agent/chats/<int:chat_id>/queue/<int:item_id>", methods=["DELETE"])
@login_required
@csrf_protect
def remove_queued(chat_id: int, item_id: int):
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    removed = msgqueue.remove(db, chat_id, user["id"], item_id)
    return _json({"status": "success", "removed": removed,
                  "queue": msgqueue.listing(db, chat_id, user_id=user["id"])})


@agent_bp.route("/api/agent/chats/<int:chat_id>/queue/<int:item_id>/now", methods=["POST"])
@login_required
@csrf_protect
def queued_now(chat_id: int, item_id: int):
    """Move a queued message to the front and stop the running turn so it starts now."""
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    if not msgqueue.prioritise(db, chat_id, user["id"], item_id):
        return _error("That message is no longer queued.", 404)
    _cancel_running(chat_id)
    _kick(current_app._get_current_object(), chat_id)
    return _json({"status": "success", "queue": msgqueue.listing(db, chat_id, user_id=user["id"])})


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
    try:
        chat = store.get_chat(db, user["id"], chat_id)
        if chat:
            session_graph.rebuild_graph(
                db, chat, store.messages_for(db, chat_id), store.get_prefs(db, chat_id),
            )
            if store.get_prefs(db, chat_id).get("transcript"):
                chat_graph_sync.sync_chat(db, chat)
    except Exception:  # noqa: BLE001
        db.rollback()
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
                             shell_enabled=shell_exec.execution_settings(settings, user)["shell_enabled"])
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
            "ui_call": True,
            "phonos_url": _sc.phonos_url(request.environ),
            "username": user.get("username"),
            **shell_exec.execution_settings(settings, user, project=bool(payload.get("project_id"))),
            "web_enabled": bool(settings.get("web_enabled")),
            **routing.tool_extras(db, settings, routing.orchestrator_default(db, settings)),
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
    # Keys starting with "_" are runner side-channels (e.g. the artifact event).
    result = {key: value for key, value in result.items() if not str(key).startswith("_")}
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
    chat_id = request.args.get("chat_id", type=int)
    if chat_id is not None and not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    raw_stats = store.stats(db, user["id"], days, chat_id=chat_id)
    shown_stats = llm_access.redact_stats(agent_settings.read_settings(db), user, raw_stats)
    return _json({"status": "success", **shown_stats})


@agent_bp.route("/api/agent/harness/lessons", methods=["GET"])
@login_required
def harness_lessons_list():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    from . import lessons as agent_lessons

    rows = agent_lessons.all_rows(db)
    active_ids = {row.get("id") for row in agent_lessons.active(db, limit=agent_lessons.MAX_ROWS)}
    for row in rows:
        row["active"] = row.get("id") in active_ids
    return _json({"status": "success", "lessons": rows, "active_count": len(active_ids)})


@agent_bp.route("/api/agent/harness/lessons/<int:lesson_id>/undo", methods=["POST"])
@login_required
@csrf_protect
def undo_lesson(lesson_id):
    from . import lessons
    db = get_db()
    denied = _require_admin(_user(db))
    if denied:
        return denied
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("expected"), str):
        return _error("Specify the current lesson.", 422)
    if not lessons.undo(db, lesson_id, data["expected"]):
        return _error("Lesson changed or no earlier revision exists.", 409)
    return _json({"status": "success"})


@agent_bp.route("/api/agent/harness/lessons", methods=["DELETE"])
@agent_bp.route("/api/agent/harness/lessons/<int:lesson_id>", methods=["DELETE"])
@login_required
@csrf_protect
def harness_lessons_delete(lesson_id: int | None = None):
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    from . import lessons as agent_lessons

    removed = agent_lessons.clear(db, lesson_id)
    return _json({"status": "success", "removed": removed})


@agent_bp.route("/api/agent/harness/propose", methods=["POST"])
@login_required
@csrf_protect
def harness_propose_diff():
    """Run Harness2 Propose-Probe-Compose (read-only) and return candidate additions + unified diff."""
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    from pathlib import Path
    from . import harness_edit, hindsight as agent_hindsight, lessons as agent_lessons
    from .llm import stream_completion

    active_lessons = agent_lessons.active(db, limit=12)
    if not active_lessons:
        return _json({
            "status": "success", "notes": "KEEP_BASE: no repeated or high-confidence lessons yet.",
            "decisions": [], "diff": "", "lessons_used": 0,
        })
    harness_path = Path(__file__).resolve().with_name("harness.py")
    lines = harness_path.read_text(encoding="utf-8").splitlines()
    section_names = list(harness_edit.sections(lines).keys())
    settings = agent_settings.read_settings(db)
    orch = routing.orchestrator_default(db, settings)
    chosen = agent_hindsight.route(db, settings, orch) or orch
    if not chosen or not chosen.model:
        return _error("No judge or orchestrator model is configured for Harness2 Propose.", 400)
    lesson_lines = "\n".join(
        f"- [{item.get('confidence')}, hits={item.get('hits')}] when: {item.get('cue')} -> {item.get('lesson')}"
        for item in active_lessons
    )
    sys_prompt = (
        "You are the Harness2 Proposer for Phonos Pandora. Given recurring lessons from backpropagation "
        f"judge reviews and the section names of DEFAULT_HARNESS, propose at most {harness_edit.cap('MAX_ADDITIONS')} "
        "concise one-sentence rule additions — or an empty list if KEEP_BASE is best. Reply with ONE JSON object only: "
        '{"additions": [{"section": "<exact section title>", "text": "<20-'
        + str(harness_edit.cap("MAX_ADDITION_CHARS")) + ' char rule>", "cues": ["..."]}]}'
    )
    user_prompt = (
        "Existing DEFAULT_HARNESS section titles:\n" + "\n".join(f"- {s}" for s in section_names)
        + "\n\nActive Harness2 lessons:\n" + lesson_lines
    )
    try:
        info = agent_settings.provider(db, chosen.profile_arg)
        parts: list[str] = []
        for ev in stream_completion(
            db=db, model=chosen.model, info=info, profile_id=chosen.profile_arg,
            messages=[{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            temperature=0.0, timeout_s=90, max_tokens=2048, deadline_s=90,
        ):
            if ev.get("type") == "text":
                parts.append(ev.get("text") or "")
        raw = "".join(parts)
    except Exception as exc:  # noqa: BLE001
        return _error(f"Harness2 proposer model failed: {exc}", 502)
    additions = []
    for obj in agent_hindsight._json_objects(raw):  # noqa: SLF001
        if isinstance(obj.get("additions"), list):
            additions = obj["additions"]
            break
    candidate, decisions, notes = harness_edit.apply_additions(lines, additions)
    diff = harness_edit.render_diff(lines, candidate) if any(d.kept for d in decisions) else ""
    return _json({
        "status": "success",
        "model": chosen.model,
        "notes": notes or f"Proposed {sum(1 for d in decisions if d.kept)} verified addition(s).",
        "decisions": [
            {"section": d.section, "text": d.text, "cues": d.cues, "kept": d.kept, "reason": d.reason}
            for d in decisions
        ],
        "diff": diff,
        "lessons_used": len(active_lessons),
    })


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
    validation, output path and queueing are not duplicated here.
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
        # The token is only issued for runs the chat's level allows; a chat set back to "ask" since then loses it.
        free = autonomy.resolve(agent_settings.read_settings(db), store.get_prefs(db, chat_id), chat, user) if chat else None
        rule = free.rule("propose_job", "jobs") if free is not None else ""
        if free is None or rule == "ask" or (free.permission == "ask" and rule != "auto"):
            return _error("Auto-run is not enabled for this chat.", 403)
        if not jobtokens.verify(auto_token, user["id"], chat_id, draft):
            return _error("The auto-run permission expired or does not match this job.", 403)
    # Support BYOM custom model jobs (user-model-<id>, user_model_<id>, custom-<id>,
    # 16-char model_id slug, Model Library catalog key, or name) directly from Pandora.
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
        from ..helpers.model_access import denied_message

        denied = denied_message(db, user["id"], canonical_model, custom_item.get("model_name") or "")
        if denied:
            return _error(denied, 403)
        import uuid as _uuid
        from datetime import datetime as _dt, timezone as _tz
        from ..helpers.custom_endpoint_runner import ensure_byom_schema, execute_custom_model_job_async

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

        req_credits = 0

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
            "source": "hosted" if cm.get("is_library_managed") else "custom",
            "library_id": cm.get("library_id"),
            "is_library_managed": bool(cm.get("is_library_managed")),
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
        {
            "id": "crispr-knockout-meta",
            "title": "CRISPR-GPT Meta-Mode (Step-by-Step Knockout)",
            "category": "CRISPR",
            "prompt": "Start a CRISPR-GPT Meta-Mode knockout design session. Load the crispr tool pack, check local sgRNA libraries with crispr_list_libraries, and guide me step-by-step starting with biosafety screening, Cas system selection (SpCas9 / enCas12a / SaCas9 / SpRYCas9), target gene & exon confirmation, sgRNA design, and CRISPRitz off-target planning.",
        },
        {
            "id": "crispr-auto-design",
            "title": "CRISPR-GPT Auto-Mode (End-to-End Gene Editing)",
            "category": "CRISPR",
            "prompt": "Run a CRISPR-GPT Auto-Mode workflow: ask for my target gene, species, editing modality (knockout / base / prime / CRISPRi / CRISPRa) and delivery constraints, then run crispr_safety_check, select the Cas system, design sgRNAs (library lookup or Ensembl + PAM scan), generate a CRISPRitz off-target plan, and offer a CellGemma CRISPR perturbation prediction.",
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


@agent_bp.route("/api/agent/page-context", methods=["PUT"])
@login_required
@csrf_protect
def write_page_context():
    """The page reports what it shows whenever that changes, so Pandora's see_page is live."""
    from . import live_view

    db = get_db()
    user = _user(db)
    clean = live_view.put_page(user["id"], request.get_json(silent=True) or {})
    if clean is not None:
        try:  # FyreFly Cloud: opening a cloud model's page starts its GPU (task 57 round 3)
            from ..helpers import fyrefly_cloud_client as fcc

            fcc.prewarm_from_page(db, clean, user["id"])
        except Exception:  # noqa: BLE001 - never break the page context over a warm-up
            pass
    return _json({"status": "success", "stored": clean is not None})


@agent_bp.route("/api/agent/page-capture", methods=["POST"])
@login_required
@csrf_protect
def write_page_capture():
    """A picture of the page (3D view, plot, chart) that see_page asked for."""
    from . import live_view

    user = _user(get_db())
    try:
        meta = live_view.put_capture(user["id"], request.get_json(silent=True) or {})
    except ValueError as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "capture": meta})


@agent_bp.route("/api/agent/ui-pilot/result", methods=["POST"])
@login_required
@csrf_protect
def write_ui_pilot_result():
    """Receive the browser's execution result for a Level 3 UI Pilot tool call."""
    from . import ui_pilot_tools

    user = _user(get_db())
    payload = request.get_json(silent=True) or {}
    call_id = str(payload.get("call_id") or "").strip()
    if not call_id:
        return _error("call_id is required.", 400)
    stored = ui_pilot_tools.put_result(user["id"], call_id, payload)
    return _json({"status": "success", "result": {"call_id": stored["call_id"], "ok": stored["ok"]}})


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
    settings = agent_settings.read_settings(db)
    return _json({"status": "success", "prefs": llm_access.redact_prefs(settings, user, _public_prefs(store.get_prefs(db, chat_id)))})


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
            return _error("permission must be smart, ask or auto.", 422)
        if mode == "auto" and not user.get("is_admin"):
            return _error("Only administrators can let commands run without approval.", 403)
        updates["permission"] = mode
    if "privilege_level" in payload:
        lvl = str(payload.get("privilege_level") or autonomy.DEFAULT_LEVEL).strip().lower()
        if lvl not in agent_settings.PRIVILEGE_LEVELS:
            return _error("privilege_level must be smart, ask, auto, or ui_pilot.", 422)
        if lvl not in autonomy.allowed_levels(agent_settings.read_settings(db), user):
            return _error("Your operator has not enabled this level for your account.", 403)
        updates["privilege_level"] = lvl
        updates["permission"] = lvl if lvl in ("smart", "ask") else "auto"
        store.update_chat(db, user["id"], chat_id, write_mode=lvl in ("auto", "ui_pilot"))
    if "superadmin" in payload:
        want_sa = bool(payload.get("superadmin"))
        if want_sa and not user.get("is_admin"):
            return _error("Only administrators can enable Superadmin mode.", 403)
        updates["superadmin"] = want_sa
    if "tour_mode" in payload:
        tm = str(payload.get("tour_mode") or "").strip().lower()
        if tm == "guide":
            tm = ""  # the page-guide mode was removed (2026-12-18); an old page asking for it gets a normal chat
        if tm not in ("", "onboarding"):
            return _error("tour_mode must be empty or onboarding.", 422)
        updates["tour_mode"] = tm
    if "work_mode" in payload:
        wm = str(payload.get("work_mode") or "semi").strip().lower()  # an explicit "" switches Baller off
        if wm not in agent_settings.WORK_MODES:
            return _error("work_mode must be interactive, semi, or baller.", 422)
        updates["work_mode"] = wm
    if "frontier_calls" in payload:
        value = payload["frontier_calls"]
        limit = int(agent_settings.read_settings(db)["tier_frontier_calls"])
        if value in ("", None):
            updates["frontier_calls"] = ""
        elif str(value) in {str(n) for n in range(limit + 1)}:
            updates["frontier_calls"] = str(value)
        else:
            return _error(f"Choose between 0 and {limit} escalations per turn.", 422)
    if "sub_profile" in payload or "sub_model" in payload:
        sub_profile = str(payload.get("sub_profile") or "").strip()
        if sub_profile and sub_profile not in (agent_settings.DEFAULT_PROFILE, "alias") and not agent_settings.get_profile(db, sub_profile):
            return _error("Unknown endpoint profile for the subagents.", 422)
        # A model id belongs to its endpoint, so the two are always set (or cleared) together.
        updates["sub_profile"] = sub_profile
        updates["sub_model"] = str(payload.get("sub_model") or "").strip()[:160] if sub_profile else ""
        if sub_profile and not llm_access.is_allowed(db, agent_settings.read_settings(db), user,
                                                     sub_profile, updates["sub_model"]):
            return _error("Your administrator has not made this model available for agents.", 403)
    if "judge_profile" in payload or "judge_model" in payload:
        judge_profile = str(payload.get("judge_profile") or "").strip()
        judge_model = str(payload.get("judge_model") or "").strip()[:160]
        if judge_profile.lower() == "off" or judge_model.lower() == "off":
            updates["judge_profile"] = "off"
            updates["judge_model"] = ""
        else:
            if judge_profile and judge_profile not in (agent_settings.DEFAULT_PROFILE, "alias") and not agent_settings.get_profile(db, judge_profile):
                return _error("Unknown endpoint profile for the backpropagation judge.", 422)
            updates["judge_profile"] = judge_profile
            updates["judge_model"] = judge_model if judge_profile else ""
            if judge_profile and not llm_access.is_allowed(db, agent_settings.read_settings(db), user,
                                                           judge_profile, updates["judge_model"]):
                return _error("Your administrator has not made this model available for the judge.", 403)
    if "effort" in payload:
        effort = str(payload.get("effort") or "")
        if effort not in agent_settings.EFFORTS:
            return _error("effort must be empty, off, low, medium or high.", 422)
        updates["effort"] = effort
    if "profile" in payload:
        profile = str(payload.get("profile") or "")
        if profile and profile not in (agent_settings.DEFAULT_PROFILE, "alias") and not agent_settings.get_profile(db, profile):
            return _error("Unknown endpoint profile.", 422)
        updates["profile"] = profile
        store.update_chat(db, user["id"], chat_id, provider=profile or "")
    if payload.get("clear_plan"):
        updates["plan"] = None
        updates["checkpoint"] = None
    if "agent_graph" in payload:
        updates["agent_graph"] = bool(payload.get("agent_graph"))
    if "helios" in payload:
        hmode = str(payload.get("helios") or "auto").strip().lower()
        if hmode not in ("auto", "always", "off"):
            return _error("helios must be auto, always, or off.", 422)
        updates["helios"] = hmode
    if "helios_profile" in payload or "helios_model" in payload:
        h_profile = str(payload.get("helios_profile") or "").strip()
        h_model = str(payload.get("helios_model") or "").strip()[:160]
        if h_profile.lower() == "off" or h_model.lower() == "off":
            updates["helios"] = "off"
            updates["helios_profile"] = ""
            updates["helios_model"] = ""
        else:
            if h_profile and h_profile not in (agent_settings.DEFAULT_PROFILE, "alias") and not agent_settings.get_profile(db, h_profile):
                return _error("Unknown endpoint profile for Helios.", 422)
            updates["helios_profile"] = h_profile
            updates["helios_model"] = h_model if h_profile else ""
            if h_profile and not llm_access.is_allowed(db, agent_settings.read_settings(db), user,
                                                       h_profile, updates["helios_model"]):
                return _error("Your administrator has not made this model available for Helios.", 403)
    prefs = store.set_prefs(db, user["id"], chat_id, updates)
    settings = agent_settings.read_settings(db)
    fresh_chat = store.get_chat(db, user["id"], chat_id)
    if updates.get("work_mode") == "baller" and fresh_chat:
        _warm_sandbox_for(db, user, fresh_chat, prefs=prefs, force_baller=True)
    shown_chat = llm_access.redact_chat(settings, user, fresh_chat, profile=prefs.get("profile"))
    shown_prefs = llm_access.redact_prefs(settings, user, _public_prefs(prefs))
    return _json({"status": "success", "prefs": shown_prefs, "chat": shown_chat})


@agent_bp.route("/api/agent/chats/<int:chat_id>/helios", methods=["POST"])
@login_required
@csrf_protect
def run_chat_helios(chat_id: int):
    """On-demand Helios Session Visualizer: synthesize or refresh the Apple-HIG Session Canvas."""
    from . import artifacts as agent_artifacts
    from . import helios

    db = get_db()
    user = _user(db)
    chat = store.get_chat(db, user["id"], chat_id)
    if not chat:
        return _error("Chat not found.", 404)
    payload = request.get_json(silent=True) or {}
    focus = str(payload.get("focus") or "").strip()[:240]
    prefs = store.get_prefs(db, chat_id)
    raw_settings = agent_settings.read_settings(db)
    orch = routing.chat_route(db, raw_settings, chat, prefs)
    h_route = helios.route(db, raw_settings, orch, prefs={**prefs, "helios": "always"})
    msgs = store.messages_for(db, chat_id)[-80:]
    last_user = ""
    last_answer = ""
    tool_calls: list[dict] = []
    for m in msgs:
        role = m.get("role")
        if role == "user":
            txt = str(m.get("content") or "").strip()
            if txt and not txt.startswith("[harness]"):
                last_user = txt
        elif role == "assistant":
            txt = str(m.get("content") or "").strip()
            if txt:
                last_answer = txt
        elif role == "tool":
            raw_c = str(m.get("content") or "")
            try:
                parsed_c = json.loads(raw_c) if raw_c.strip().startswith("{") else {}
            except ValueError:
                parsed_c = {}
            tool_calls.append({
                "tool": m.get("name") or "tool",
                "ok": bool(parsed_c.get("ok", True)) if isinstance(parsed_c, dict) else True,
                "summary": str(parsed_c.get("summary") or parsed_c.get("error") or raw_c[:180]) if isinstance(parsed_c, dict) else raw_c[:180],
            })
    existing_uid = str(prefs.get("helios_artifact_uid") or "").strip() or None
    existing_art = agent_artifacts.get(db, user["id"], existing_uid) if existing_uid else None
    other_arts = [a for a in agent_artifacts.list_for_chat(db, user["id"], chat_id) if a.get("uid") != existing_uid]
    digest = helios.build_session_digest(
        chat_title=chat.get("title") or "Session",
        request=last_user or chat.get("title") or "Visualize this session",
        answer=last_answer,
        tool_calls=tool_calls,
        plan=prefs.get("plan"),
        artifacts_list=other_arts,
        focus=focus,
    )
    h_res = helios.visualize(
        db, h_route, digest=digest,
        existing_title=str((existing_art or {}).get("title") or ""),
        session_id=f"phonos-helios-{chat_id}",
        allow_fallback=True,
    )
    if not h_res.html:
        return _error(h_res.detail or "Helios could not generate a visual canvas.", 500)
    item, ev = helios.save_canvas(
        db, user_id=user["id"], chat_id=chat_id, project_id=chat.get("project_id"),
        title=h_res.title, html_doc=h_res.html,
        model_label=h_res.alias_name or h_res.model or "Helios",
        existing_uid=existing_uid,
    )
    h_res.uid = str(item.get("uid") or "")
    h_res.version = int(item.get("version") or 1)
    if h_res.uid and h_res.uid != existing_uid:
        store.set_prefs(db, user["id"], chat_id, {"helios_artifact_uid": h_res.uid})
    return _json({"status": "success", "artifact": item, "helios": h_res.as_event(), "event": ev})


# ---------------------------------------------------------------------------
# session agent graph database (opt-in interactive Agent Graph)
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/chats/<int:chat_id>/session-graph", methods=["GET"])
@login_required
def get_chat_session_graph(chat_id: int):
    db = get_db()
    user = _user(db)
    chat = store.get_chat(db, user["id"], chat_id)
    if not chat:
        return _error("Chat not found.", 404)
    # The browser polls while a turn runs: nothing new costs one small query and no payload.
    lite = request.args.get("lite") in ("1", "true")
    since = request.args.get("since") or ""
    if since and since == session_graph.version(db, chat_id):
        return _json({"status": "success", "unchanged": True, "version": since})
    messages = store.messages_for(db, chat_id)
    prefs = store.get_prefs(db, chat_id)
    graph = session_graph.get_graph(db, chat, messages=messages, prefs=prefs)
    if lite:
        graph = session_graph.lite(graph)
    graph = llm_access.redact_session_graph(agent_settings.read_settings(db), user, graph)
    return _json({"status": "success", "graph": graph, "version": session_graph.version(db, chat_id)})


@agent_bp.route("/api/agent/chats/<int:chat_id>/session-graph/nodes/<path:node_key>", methods=["GET"])
@login_required
def get_chat_session_graph_node(chat_id: int, node_key: str):
    """One node with its full arguments, results and texts (the graph itself is sent without them)."""
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    node = session_graph.read_node(db, chat_id, node_key)
    if not node:
        return _error("Node not found.", 404)
    node = llm_access.redact_session_graph_node(agent_settings.read_settings(db), user, node)
    return _json({"status": "success", "node": node})


@agent_bp.route("/api/agent/chats/<int:chat_id>/session-graph/rebuild", methods=["POST"])
@login_required
@csrf_protect
def rebuild_chat_session_graph(chat_id: int):
    db = get_db()
    user = _user(db)
    chat = store.get_chat(db, user["id"], chat_id)
    if not chat:
        return _error("Chat not found.", 404)
    messages = store.messages_for(db, chat_id)
    prefs = store.get_prefs(db, chat_id)
    graph = session_graph.rebuild_graph(db, chat, messages=messages, prefs=prefs)
    graph = llm_access.redact_session_graph(agent_settings.read_settings(db), user, graph)
    return _json({"status": "success", "graph": graph})


@agent_bp.route("/api/agent/chats/<int:chat_id>/session-graph/nodes/<path:node_key>", methods=["PATCH"])
@login_required
@csrf_protect
def patch_chat_session_graph_node(chat_id: int, node_key: str):
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    payload = request.get_json(silent=True) or {}
    tags = payload.get("user_tags")
    if tags is not None and not isinstance(tags, list):
        return _error("user_tags must be a list of strings.", 422)
    node = session_graph.annotate_node(
        db, chat_id, node_key,
        user_note=payload.get("user_note") if "user_note" in payload else None,
        user_tags=tags,
        pinned_pos=payload.get("pinned_pos") if "pinned_pos" in payload else None,
        unpin=bool(payload.get("unpin")),
        collapsed=payload.get("collapsed") if "collapsed" in payload else None,
    )
    if not node:
        return _error("Graph node not found.", 404)
    return _json({"status": "success", "node": node})


@agent_bp.route("/api/agent/chats/<int:chat_id>/session-graph/nodes", methods=["POST"])
@login_required
@csrf_protect
def create_chat_session_graph_node(chat_id: int):
    db = get_db()
    user = _user(db)
    chat = store.get_chat(db, user["id"], chat_id)
    if not chat:
        return _error("Chat not found.", 404)
    payload = request.get_json(silent=True) or {}
    label = str(payload.get("label") or "").strip()
    if not label:
        return _error("label is required.", 422)
    session_graph.ensure_session_node(db, chat, commit=False)
    created = session_graph.add_custom_node(
        db, chat_id, label=label,
        note=str(payload.get("note") or ""),
        connect_to=payload.get("connect_to") or None,
        pos=payload.get("pos") if isinstance(payload.get("pos"), dict) else None,
    )
    return _json({"status": "success", **created}, 201)


@agent_bp.route("/api/agent/chats/<int:chat_id>/session-graph/edges", methods=["POST"])
@login_required
@csrf_protect
def create_chat_session_graph_edge(chat_id: int):
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    payload = request.get_json(silent=True) or {}
    edge = session_graph.add_custom_edge(
        db, chat_id,
        source_key=str(payload.get("source_key") or "").strip(),
        target_key=str(payload.get("target_key") or "").strip(),
        label=str(payload.get("label") or "linked").strip(),
    )
    if not edge:
        return _error("Both source_key and target_key must exist in this session graph.", 422)
    return _json({"status": "success", "edge": edge}, 201)


@agent_bp.route("/api/agent/chats/<int:chat_id>/session-graph/items", methods=["DELETE"])
@login_required
@csrf_protect
def delete_chat_session_graph_item(chat_id: int):
    db = get_db()
    user = _user(db)
    if not store.get_chat(db, user["id"], chat_id):
        return _error("Chat not found.", 404)
    payload = request.get_json(silent=True) or {}
    deleted = session_graph.delete_custom_item(
        db, chat_id,
        node_key=payload.get("node_key") or request.args.get("node_key"),
        edge_key=payload.get("edge_key") or request.args.get("edge_key"),
    )
    if not deleted:
        return _error("Only user-created notes and links can be deleted.", 404)
    return _json({"status": "success", "deleted": True})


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


@agent_bp.route("/api/agent/attachments/limits", methods=["GET"])
@login_required
def attachment_limits():
    """Limits the composer checks before it uploads attached files."""
    from . import attachments as attach_mod

    return _json({"status": "success", "max_upload_bytes": workspace.MAX_UPLOAD_BYTES,
                  "max_upload_label": workspace.size_label(workspace.MAX_UPLOAD_BYTES),
                  "max_attachments": attach_mod.MAX_ATTACHMENTS, "folder": attach_mod.FOLDER})


@agent_bp.route("/api/agent/workspace/upload", methods=["POST"])
@login_required
@csrf_protect
def workspace_upload():
    # The app-wide request cap (MAX_CONTENT_LENGTH, 100 MB) is lower than the workspace's per-file limit:
    # lift it for this route only (the page sends one file per request). Must happen before the form is read.
    request.max_content_length = workspace.MAX_UPLOAD_BYTES + 16 * 1024 * 1024
    db = get_db()
    folder = request.form.get("path") or ""
    stored = []
    try:
        user_id = _ws_owner()
        for upload in request.files.getlist("files"):
            name = (upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
            if not name:
                continue
            rel = (folder.rstrip("/") + "/" + name) if folder else name
            stored.append(workspace.store_stream(db, user_id, rel, upload.stream, tool="upload",
                                                 size_hint=upload.content_length or None))
    except (workspace.WorkspaceError, project_scope.ScopeError) as exc:
        return _ws_error(exc)
    if not stored:
        return _error("No file was uploaded.", 422)
    return _json({"status": "success", "files": stored,
                  "limit_bytes": workspace.MAX_UPLOAD_BYTES})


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
    project_id = request.args.get("project", type=int)
    items = notes.search(db, int(session["user_id"]), request.args.get("q") or "", limit=500, project_id=project_id)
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
                          tags=payload.get("tags"), pinned=payload.get("pinned"), note_id=note_id,
                          everywhere=payload.get("everywhere"),
                          project_id=project_scope.resolve(db, _user(db), payload["project_id"]).project_id
                          if payload.get("project_id") else None)
    except notes.NoteError as exc:
        return _error(str(exc), 422)
    except project_scope.ScopeError as exc:
        return _error(str(exc), 403)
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



@agent_bp.route("/api/agent/runtime/sandbox/<any(deploy, remove):action>", methods=["POST"])
@login_required
@csrf_protect
def runtime_sandbox_action(action):
    """Operator controls for the caller's (or a project's) code container: ``deploy`` now or ``remove`` now."""
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    if action not in ("deploy", "remove"):
        return _error("Unknown sandbox action.", 404)
    project_id = request.args.get("project", type=int)
    try:
        from ..helpers import sandbox_container as sbx

        settings = agent_settings.read_settings(db)
        sbx.configure(settings)
        if action == "remove":
            removed = sbx.remove(sbx.owner_of(int(user["id"]), project_id))
            result = {"state": "removed" if removed else "missing"}
        else:
            # "deploy" works in both modes: the operator asked for it explicitly.
            image_ok = True
            try:
                sbx.ensure_image(build=True)
            except sbx.SandboxPreparing:
                image_ok = False
            if image_ok:
                sbx.ensure(int(user["id"]), network=bool(settings.get("sandbox_network")), project_id=project_id)
                result = {"state": "running"}
            else:
                result = {"state": "preparing"}
    except Exception as exc:  # noqa: BLE001 - Docker missing etc.
        return _error(f"The sandbox could not {action}: {exc}", 502)
    return _json({"status": "success", **result})


# ---------------------------------------------------------------------------
# code sandbox and browser images: built only when an admin asks (no automatic builds)
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/runtime/status", methods=["GET"])
@login_required
def runtime_status():
    db = get_db()
    user = _user(db)
    out = {}
    try:
        from ..helpers import sandbox_container as sbx

        sbx.configure(agent_settings.read_settings(db))
        out["sandbox"] = sbx.status(int(user["id"]), request.args.get("project", type=int))
    except Exception as exc:  # noqa: BLE001
        out["sandbox"] = {"error": str(exc)}
    try:
        from ..helpers import browser_container as bc

        ext = bc.external()
        out["browser"] = {"external": bool(ext), "image": bc.image_ref(),
                          "image_present": bool(ext) or bc.cm._image_present(bc.image_ref()),
                          "building": bool(bc._building.get("thread") and bc._building["thread"].is_alive()),
                          "error": bc._building.get("error") or ""}
    except Exception as exc:  # noqa: BLE001
        out["browser"] = {"error": str(exc)}
    try:
        from ..helpers import voice_container as vc

        out["voice"] = vc.status()
    except Exception as exc:  # noqa: BLE001
        out["voice"] = {"error": str(exc)}
    return _json({"status": "success", **out})


@agent_bp.route("/api/agent/runtime/<kind>/prepare", methods=["POST"])
@login_required
@csrf_protect
def runtime_prepare(kind):
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    try:
        if kind == "sandbox":
            from ..helpers import sandbox_container as sbx

            sbx.configure(agent_settings.read_settings(db))
            result = sbx.prepare()
        elif kind == "browser":
            from ..helpers import browser_container as bc

            result = bc.prepare()
        elif kind == "voice":
            from ..helpers import voice_container as vc

            result = vc.prepare()
        else:
            return _error("Unknown runtime.", 404)
    except Exception as exc:  # noqa: BLE001 - Docker missing etc.
        return _error(f"Could not prepare the {kind}: {exc}", 502)
    return _json({"status": "success", **result})


# ---------------------------------------------------------------------------
# projects: picker data and .mxt transcripts
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/projects", methods=["GET"])
@login_required
def projects_list():
    """Projects the user actually has access to, with their role and whether Pandora may write there.

    Matches ``GET /api/projects``: even administrators only see their own assigned/shared-team projects
    by default (pass ``?scope=all_lab`` as admin to explicitly inspect every lab project).
    """
    db = get_db()
    ensure_schema(db)
    user = _user(db)
    scope_mode = str(request.args.get("scope") or "").strip().lower()
    include_archived = str(request.args.get("include_archived") or "").strip().lower() in ("1", "true", "yes")
    all_lab = bool(user.get("is_admin")) and scope_mode == "all_lab"
    archive_clause = "" if include_archived else " AND COALESCE(p.is_archived, 0) = 0"
    if all_lab:
        rows = db.execute(
            "SELECT p.id, p.name, p.is_archived, p.updated_at FROM projects p "
            "WHERE 1=1" + archive_clause + " ORDER BY p.updated_at DESC, p.id DESC LIMIT 300"
        ).fetchall()
    else:
        uid = user["id"]
        rows = db.execute(
            "SELECT DISTINCT p.id, p.name, p.is_archived, p.updated_at FROM projects p "
            "LEFT JOIN project_assignments pa ON pa.project_id = p.id AND pa.user_id = %s "
            "LEFT JOIN teams t ON t.id = COALESCE(p.team_id, p.organization_id) "
            "LEFT JOIN team_members tm ON tm.team_id = COALESCE(p.team_id, p.organization_id) AND tm.user_id = %s "
            "AND (t.slug IS NULL OR (t.slug NOT LIKE 'personal-%%' AND t.slug NOT LIKE 'user-%%-personal')) "
            "WHERE (p.creator_id = %s OR pa.user_id IS NOT NULL OR tm.user_id IS NOT NULL)" + archive_clause + " "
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
            scope = project_scope.resolve(db, user, item["id"], allow_admin_override=all_lab)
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
        return _error(f"This file cannot be opened in Pandora: {exc}", 422)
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
