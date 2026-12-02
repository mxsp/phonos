"""Phonos Shell: the terminal drawer at the bottom of the UI (admins only).

REST:      /api/shell/status, /api/shell/restart, /api/shell/reset   (browser, admin)
           /api/shell/whoami, /api/shell/routes                     (used by the `phonos` CLI)
Socket.IO: namespace ``/shell`` — ``start`` {cols, rows}, ``input`` str, ``resize`` {cols, rows};
           server emits ``output`` str, ``ready``, ``exit`` {reason}, ``shell_error`` {message}.

The container work lives in :mod:`phonos_app.helpers.shell_container`.
"""
from __future__ import annotations

import codecs
import inspect
import logging
import queue
import threading
from typing import Any, Dict

from flask import jsonify, request, session
from flask_socketio import disconnect

from ..app import app, socketio
from ..helpers import admin_required, login_required
from ..helpers import container_manager as cm
from ..helpers import shell_container as sc
from ..helpers.security import csrf_protect

logger = logging.getLogger(__name__)

NS = "/shell"
_terminals: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()


def _blocking(fn, *a, **kw):
    """Run blocking I/O (Docker HTTP, the exec socket) off the eventlet hub.

    The server runs Socket.IO on eventlet without monkey-patching, so a plain blocking
    ``recv`` would freeze every request and socket until the shell printed something.
    """
    if getattr(socketio, "async_mode", "") == "eventlet":
        try:
            from eventlet import tpool

            return tpool.execute(fn, *a, **kw)
        except ImportError:  # pragma: no cover - eventlet mode implies eventlet
            pass
    return fn(*a, **kw)


def _err(msg: str, code: int = 400):
    return jsonify({"status": "error", "message": msg}), code


def _audit(action: str, result: str = "success", **details) -> None:
    try:
        from ..helpers.audit_log import log_audit_event

        log_audit_event("admin.shell", action, result=result, resource_type="container",
                        resource_id=sc.container_name(session.get("user_id") or 0), details=details or None)
    except Exception as exc:  # noqa: BLE001 - auditing must never break the action
        logger.warning("Shell audit log failed (%s): %s", action, exc)


def _guarded(fn):
    try:
        return fn()
    except cm.DockerUnavailable as exc:
        return jsonify({"status": "error", "docker": {"available": False, "detail": str(exc)},
                        "message": str(exc)}), 503
    except cm.DockerError as exc:
        return _err(f"Docker error: {exc}", 502)
    except ValueError as exc:
        return _err(str(exc), 400)


def _close_user_terminals(user_id: int, reason: str) -> None:
    with _lock:
        sids = [sid for sid, t in _terminals.items() if t["user_id"] == user_id]
    for sid in sids:
        _close(sid)
        socketio.emit("exit", {"reason": reason}, to=sid, namespace=NS)


# --------------------------------------------------------------------------- REST
@app.route("/api/shell/status", methods=["GET"])
@admin_required
def api_shell_status():
    return _guarded(lambda: jsonify({"status": "success", **sc.status(int(session["user_id"]))}))


@app.route("/api/shell/restart", methods=["POST"])
@admin_required
@csrf_protect
def api_shell_restart():
    def run():
        uid = int(session["user_id"])
        _close_user_terminals(uid, "restart")
        out = _blocking(sc.restart, uid)
        _audit("restart")
        return jsonify({"status": "success", **out})
    return _guarded(run)


@app.route("/api/shell/reset", methods=["POST"])
@admin_required
@csrf_protect
def api_shell_reset():
    def run():
        uid = int(session["user_id"])
        _close_user_terminals(uid, "reset")
        out = _blocking(sc.reset, uid)
        _audit("reset")
        return jsonify({"status": "success", **out})
    return _guarded(run)


@app.route("/api/shell/whoami", methods=["GET"])
@login_required
def api_shell_whoami():
    return jsonify({"status": "success", "user_id": session.get("user_id"), "username": session.get("username"),
                    "is_admin": bool(session.get("is_admin")), "system_role": session.get("system_role"),
                    "via_shell": bool(request.headers.get(sc.HEADER))})


def route_catalog() -> list:
    """Every endpoint of this Phonos (all blueprints, all modules), for ``phonos routes``."""
    out = []
    for rule in app.url_map.iter_rules():
        if rule.endpoint == "static" or rule.rule.startswith("/static"):
            continue
        methods = sorted(m for m in (rule.methods or ()) if m not in ("HEAD", "OPTIONS"))
        if not methods:
            continue
        fn = app.view_functions.get(rule.endpoint)
        doc = ""
        if fn is not None:
            doc = inspect.getdoc(inspect.unwrap(fn)) or ""
            doc = "\n".join(doc.splitlines()[:20])
        out.append({"endpoint": rule.endpoint, "path": rule.rule, "methods": methods,
                    "admin": "/admin" in rule.rule, "api": rule.rule.startswith("/api/"), "doc": doc})
    out.sort(key=lambda r: (not r["api"], r["path"], r["endpoint"]))
    return out


@app.route("/api/shell/routes", methods=["GET"])
@login_required
def api_shell_routes():
    return jsonify({"status": "success", "routes": route_catalog()})


# --------------------------------------------------------------------------- terminal
def _is_admin_session() -> bool:
    if "user_id" not in session:
        return False
    try:
        from ..helpers.database import get_db
        from ..helpers.lab_accounts import get_user_auth_state

        state = get_user_auth_state(get_db(), session["user_id"])
        return bool(state.get("exists") and state.get("active") and state.get("is_admin"))
    except Exception:  # noqa: BLE001
        return bool(session.get("is_admin"))


def _close(sid: str) -> None:
    with _lock:
        t = _terminals.pop(sid, None)
    if t and t.get("sock") is not None:
        try:
            t["sock"].close()
        except OSError:
            pass


def _size(data: Any) -> tuple:
    data = data if isinstance(data, dict) else {}
    try:
        cols = max(10, min(500, int(data.get("cols") or 120)))
        rows = max(3, min(200, int(data.get("rows") or 24)))
    except (TypeError, ValueError):
        cols, rows = 120, 24
    return cols, rows


def _run_terminal(sid: str, user_id: int, username: str, url: str, cols: int, rows: int) -> None:
    def say(msg: str) -> None:
        socketio.emit("output", f"\x1b[2m{msg}\x1b[0m\r\n", to=sid, namespace=NS)

    # Container start (and the first-time image build) runs in an OS thread; its progress
    # lines come back through a queue so only this green thread talks to Socket.IO.
    lines: "queue.Queue[str]" = queue.Queue()
    result: Dict[str, Any] = {}

    def work() -> None:
        try:
            with app.app_context():
                cid = sc.ensure(user_id, username, url, progress=lines.put)
                exec_id = sc.exec_create(cid, user_id, username, url, cols, rows)
                sock, rest = sc.exec_attach(exec_id)
                result.update(cid=cid, exec_id=exec_id, sock=sock, rest=rest)
        except Exception as exc:  # noqa: BLE001 - reported to the browser below
            result["error"] = exc
        finally:
            result["done"] = True

    socketio.start_background_task(_blocking, work)
    while True:
        try:
            while True:
                say(lines.get_nowait())
        except queue.Empty:
            pass
        if result.get("done"):
            break
        socketio.sleep(0.15)
    exc = result.get("error")
    if exc is not None:
        logger.warning("Phonos Shell start failed for user %s: %s", user_id, exc)
        socketio.emit("shell_error", {"message": str(exc)}, to=sid, namespace=NS)
        _close(sid)
        return
    cid, exec_id, sock, rest = result["cid"], result["exec_id"], result["sock"], result["rest"]
    with _lock:
        t = _terminals.get(sid)
        if t is None:  # browser left while the container was starting
            sock.close()
            return
        t.update(sock=sock, exec_id=exec_id)
    socketio.emit("ready", {"container": cm._short(cid)}, to=sid, namespace=NS)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    if rest:
        socketio.emit("output", decoder.decode(rest), to=sid, namespace=NS)
    reason = "exit"
    try:
        while True:
            chunk = _blocking(sock.recv, 65536)
            if not chunk:
                break
            text = decoder.decode(chunk)
            if text:
                socketio.emit("output", text, to=sid, namespace=NS)
    except OSError:
        reason = "closed"
    with _lock:
        still_ours = _terminals.get(sid, {}).get("sock") is sock
    if still_ours:
        _close(sid)
        socketio.emit("exit", {"reason": reason}, to=sid, namespace=NS)


@socketio.on("connect", namespace=NS)
def shell_connect(auth=None):  # noqa: ANN001
    if not _is_admin_session():
        return False
    return None


@socketio.on("start", namespace=NS)
def shell_start(data=None):  # noqa: ANN001
    if not _is_admin_session():
        disconnect()
        return
    sid = request.sid
    _close(sid)
    cols, rows = _size(data)
    user_id = int(session["user_id"])
    username = str(session.get("username") or f"user{user_id}")
    url = sc.phonos_url(request.environ)
    with _lock:
        _terminals[sid] = {"user_id": user_id, "sock": None, "exec_id": None}
    _audit("open")
    socketio.start_background_task(_run_terminal, sid, user_id, username, url, cols, rows)


@socketio.on("input", namespace=NS)
def shell_input(data=None):  # noqa: ANN001
    with _lock:
        t = _terminals.get(request.sid)
    if not t or t.get("sock") is None or not isinstance(data, str):
        return
    try:
        _blocking(t["sock"].sendall, data.encode("utf-8"))
    except OSError:
        _close(request.sid)
        socketio.emit("exit", {"reason": "closed"}, to=request.sid, namespace=NS)


@socketio.on("resize", namespace=NS)
def shell_resize(data=None):  # noqa: ANN001
    with _lock:
        t = _terminals.get(request.sid)
    if t and t.get("exec_id"):
        cols, rows = _size(data)
        _blocking(sc.exec_resize, t["exec_id"], cols, rows)


@socketio.on("disconnect", namespace=NS)
def shell_disconnect(*_args):  # noqa: ANN002
    _close(request.sid)
