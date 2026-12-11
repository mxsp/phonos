"""HTTP surface of Phonos Copilot: page, JSON API and the SSE chat stream."""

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
from . import approvals, autonomy, chat_graph_sync, jobtokens, locks, msgqueue, notes, page_context, routing, ui_prefs
from . import settings as agent_settings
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

_ACTIVE: dict[int, threading.Event] = {}
_ACTIVE_LOCK = threading.Lock()


@agent_bp.before_request
def _copilot_gate():
    """Copilot is opt-in: users see it once it is enabled; admins can always open it to set it up.

    The knowledge graph (``/api/agent/graph...``) stays available either way: the Project page's
    Graph tab shows jobs, files and models and needs no model. Copilot's own graph tools still do.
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
            "storage_quota": user.get("storage_quota"),
            "storage_used": user.get("storage_used"),
        },
        "settings": settings,
        "routes": routing.describe(db, settings),
        "presets": agent_settings.preset_list(),
        "profiles": agent_settings.list_profiles(db),
        "shell": shell_exec.availability(bool(user.get("is_admin"))),
        "efforts": list(agent_settings.EFFORTS),
        "permission_modes": list(agent_settings.PERMISSION_MODES),
        "privilege_levels": list(agent_settings.PRIVILEGE_LEVELS),
        "work_modes": list(agent_settings.WORK_MODES),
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
    return _json({"status": "success", "settings": saved, "routes": routing.describe(db, saved)})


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
    # What the composer picked (endpoint profile / model) wins; the rest is the admin's orchestrator default.
    start = routing.new_chat_route(db, settings, payload.get("provider"), payload.get("model"))
    profile = start.profile if start.profile != agent_settings.DEFAULT_PROFILE else ""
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
        model=start.model,
        provider=profile or (settings.get("provider_label") or ""),
        project_id=project_id,
    )
    start_prefs = dict(ui_prefs.get(db, user["id"]).get("defaults") or {})
    if profile:
        start_prefs["profile"] = profile
    if start_prefs:
        store.set_prefs(db, user["id"], chat["id"], start_prefs)
    return _json({"status": "success", "chat": chat, "prefs": _public_prefs(store.get_prefs(db, chat["id"]))}, 201)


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


def _claim(chat_id: int) -> threading.Event | None:
    """Take the chat for one turn: its cancel event, or ``None`` when an answer is already running."""
    if not locks.acquire(chat_id):
        return None
    with _ACTIVE_LOCK:
        if chat_id in _ACTIVE:
            locks.release(chat_id)
            return None
        cancel = threading.Event()
        _ACTIVE[chat_id] = cancel
    locks.clear_cancel(chat_id)  # a Stop pressed while nothing ran must not stop this turn
    return cancel


def _unclaim(chat_id: int) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE.pop(chat_id, None)
    locks.release(chat_id)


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
        locks.cancel(chat_id)
        return True
    if locks.is_active(chat_id):
        if db is not None:
            latest = bgruns.latest(db, chat_id)
            if not latest or latest.get("status") != "running":
                # Ghost Redis lock from a dead process — release it immediately.
                locks.release(chat_id)
                locks.clear_cancel(chat_id)
                return False
        locks.cancel(chat_id)
        return True
    return False


def _begin_turn(flask_app, user: dict, chat: dict, prompt: str, context: dict | None, extras: dict,
                cancel: threading.Event, db):
    """Start the turn of a claimed chat in a background run; returns ``(run, background)``.

    When the run ends and the chat is free again, the next queued message (if any) starts.
    """
    from . import bgruns
    from .settings import read_settings

    chat_id = chat["id"]
    token = locks.CancelToken(chat_id, cancel)
    background = str(read_settings(db).get("background_runs") or "on") != "off"

    def produce() -> Iterator[dict]:
        with independent_db() as stream_db:
            yield from run_stream(db=stream_db, user=user, chat=chat, prompt=prompt, context=context,
                                  cancel_event=token, extras=extras, app=flask_app)

    def release() -> None:
        with _ACTIVE_LOCK:
            _ACTIVE.pop(chat_id, None)
        locks.release(chat_id)
        locks.clear_cancel(chat_id)

    # The turn runs in its own thread; the chat's SSE response only follows it. Closing the page does not stop
    # the turn unless background runs are switched off.
    run = bgruns.start(flask_app, chat_id=chat_id, user_id=user["id"], prompt=prompt, produce=produce,
                       on_exit=release, after=lambda: _kick(flask_app, chat_id))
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
            item = msgqueue.pop_next(db, chat_id)
            if item is None:
                return False
            user = _user_by_id(db, item["user_id"])
            chat = store.get_chat(db, item["user_id"], chat_id)
            if not chat:
                return False
            _begin_turn(flask_app, user, chat, item["prompt"], item["context"], item["extras"], cancel, db)
            started = True
            return True
    except Exception:  # noqa: BLE001 - never lose the claim on the chat
        flask_app.logger.exception("Could not start the queued Copilot message of chat %s", chat_id)
        return None
    finally:
        if not started:
            _unclaim(chat_id)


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
    if len(prompt) > 32000:
        return _error("The message is longer than 32,000 characters.", 413)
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
    run, background = _begin_turn(flask_app, user, chat, prompt, context, extras, cancel, db)

    def events() -> Iterator[str]:
        index = 0
        run.readers += 1
        try:
            yield ": ping\n\n"
            while True:
                batch, done = run.wait(index, timeout=10)
                for event in batch:
                    yield _sse(event)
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
            "ui_call": True,
            "phonos_url": _sc.phonos_url(request.environ),
            "username": user.get("username"),
            "shell_enabled": bool(settings.get("shell_enabled", True)),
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
        if free is None or free.permission == "ask":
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
    """The page reports what it shows whenever that changes, so Copilot's see_page is live."""
    from . import live_view

    user = _user(get_db())
    clean = live_view.put_page(user["id"], request.get_json(silent=True) or {})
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
            return _error("permission must be smart, ask or auto.", 422)
        if mode == "auto" and not user.get("is_admin"):
            return _error("Only administrators can let commands run without approval.", 403)
        updates["permission"] = mode
    if "privilege_level" in payload:
        lvl = str(payload.get("privilege_level") or autonomy.DEFAULT_LEVEL).strip().lower()
        if lvl not in agent_settings.PRIVILEGE_LEVELS:
            return _error("privilege_level must be smart, ask, auto, or ui_pilot.", 422)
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
        if tm not in ("", "onboarding", "guide"):
            return _error("tour_mode must be empty, onboarding or guide.", 422)
        updates["tour_mode"] = tm
    if "work_mode" in payload:
        wm = str(payload.get("work_mode") or "semi").strip().lower()
        if wm not in agent_settings.WORK_MODES:
            return _error("work_mode must be interactive, semi, or baller.", 422)
        updates["work_mode"] = wm
    if "sub_profile" in payload or "sub_model" in payload:
        sub_profile = str(payload.get("sub_profile") or "").strip()
        if sub_profile and sub_profile != agent_settings.DEFAULT_PROFILE and not agent_settings.get_profile(db, sub_profile):
            return _error("Unknown endpoint profile for the subagents.", 422)
        # A model id belongs to its endpoint, so the two are always set (or cleared) together.
        updates["sub_profile"] = sub_profile
        updates["sub_model"] = str(payload.get("sub_model") or "").strip()[:160] if sub_profile else ""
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
        updates["checkpoint"] = None
    if "agent_graph" in payload:
        updates["agent_graph"] = bool(payload.get("agent_graph"))
    prefs = store.set_prefs(db, user["id"], chat_id, updates)
    return _json({"status": "success", "prefs": _public_prefs(prefs), "chat": store.get_chat(db, user["id"], chat_id)})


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
    return _json({"status": "success", "graph": graph, "version": session_graph.version(db, chat_id)})


@agent_bp.route("/api/agent/chats/<int:chat_id>/session-graph/nodes/<path:node_key>", methods=["GET"])
@login_required
def get_chat_session_graph_node(chat_id: int, node_key: str):
    """One node with its full arguments, results and texts (the graph itself is sent without them)."""
    db = get_db()
    if not store.get_chat(db, _user(db)["id"], chat_id):
        return _error("Chat not found.", 404)
    node = session_graph.read_node(db, chat_id, node_key)
    return _json({"status": "success", "node": node}) if node else _error("Node not found.", 404)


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
