"""Phonos Shell: one small, resettable Linux container per administrator, opened as a
terminal drawer at the bottom of the UI.

* Image ``phonos/shell:<content hash>`` is built from ``deploy/shell`` the first time it is
  needed (Alpine + bash + python3, ~40 MB). Editing the recipe changes the tag; **Reset**
  then moves the user onto the new image.
* Container ``phonos-shell-u<user id>`` runs on Docker's bridge network when Phonos listens on all interfaces
  (``PHONOS_URL=http://host.docker.internal:<port>``), else on the host network (``http://127.0.0.1:<port>``). Home lives in the volume ``phonos-shell-u<id>-home``.
* The ``phonos`` command inside authenticates with ``X-Phonos-Shell: <token>``. The token is
  an HMAC of the user id and a random nonce kept as a container label, so it dies with the
  container: **Reset** (container + home volume removed, fresh one created) revokes it.
  Requests carrying it run as that user, with that user's normal permissions — every route
  the user could call from the browser, and nothing more.
* The terminal is a ``docker exec`` with a TTY whose raw stream is relayed over Socket.IO.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from . import container_manager as cm

logger = logging.getLogger(__name__)

HEADER = "X-Phonos-Shell"
RECIPE = "deploy/shell"
IMAGE_REPO = "phonos/shell"
LABEL = "phonos.shell"
NONCE_LABEL = "phonos.shell.nonce"
USER_LABEL = "phonos.shell.user"
MEMORY = 512 * 1024 * 1024
NANO_CPUS = 1_000_000_000
PIDS = 256
TOKEN_CACHE_TTL = 20.0
SHELL_CMD = ["/bin/bash"]

_nonce_cache: Dict[int, Tuple[Optional[str], float]] = {}
_build_lock = threading.Lock()


# --------------------------------------------------------------------------- names
def container_name(user_id: int) -> str:
    return f"phonos-shell-u{int(user_id)}"


def volume_name(user_id: int) -> str:
    return f"phonos-shell-u{int(user_id)}-home"


def recipe_digest() -> str:
    """Hash of the recipe files' contents (not mtimes), so the tag changes only with the recipe."""
    root = os.path.join(cm.REPO_ROOT, RECIPE)
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for f in sorted(filenames):
            full = os.path.join(dirpath, f)
            h.update(os.path.relpath(full, root).encode() + b"\0")
            with open(full, "rb") as fh:
                h.update(fh.read())
    return h.hexdigest()[:12]


def image_ref() -> str:
    return f"{IMAGE_REPO}:{recipe_digest()}"


# --------------------------------------------------------------------------- tokens
def _secret() -> bytes:
    try:
        from flask import current_app
        key = current_app.secret_key
    except RuntimeError:
        key = None
    return str(key or os.environ.get("SECRET_KEY") or cm._secret()).encode()


def _sign(user_id: int, nonce: str) -> str:
    return hmac.new(_secret(), f"phonos-shell:{int(user_id)}:{nonce}".encode(), hashlib.sha256).hexdigest()


def make_token(user_id: int, nonce: str) -> str:
    return f"ps1.{int(user_id)}.{nonce}.{_sign(user_id, nonce)}"


def _current_nonce(user_id: int) -> Optional[str]:
    hit = _nonce_cache.get(user_id)
    if hit and time.monotonic() - hit[1] < TOKEN_CACHE_TTL:
        return hit[0]
    try:
        info = cm.client().json("GET", f"/containers/{container_name(user_id)}/json")
        nonce = ((info or {}).get("Config") or {}).get("Labels", {}).get(NONCE_LABEL)
    except cm.DockerError:
        nonce = None
    except cm.DockerUnavailable:
        return hit[0] if hit else None
    _nonce_cache[user_id] = (nonce, time.monotonic())
    return nonce


def forget(user_id: int) -> None:
    _nonce_cache.pop(int(user_id), None)


def verify_token(token: str) -> Optional[int]:
    """User id for a valid token of a shell container that still exists, else ``None``."""
    parts = (token or "").split(".")
    if len(parts) != 4 or parts[0] != "ps1" or not parts[1].isdigit():
        return None
    user_id, nonce, sig = int(parts[1]), parts[2], parts[3]
    if not hmac.compare_digest(sig, _sign(user_id, nonce)):
        return None
    current = _current_nonce(user_id)
    if not current or not hmac.compare_digest(current, nonce):
        return None
    return user_id


# --------------------------------------------------------------------------- container
def _inspect(user_id: int) -> Optional[Dict[str, Any]]:
    try:
        return cm.client().json("GET", f"/containers/{container_name(user_id)}/json")
    except cm.DockerError as exc:
        if exc.status == 404:
            return None
        raise


def status(user_id: int) -> Dict[str, Any]:
    docker = cm.status()
    out: Dict[str, Any] = {"docker": docker, "image": image_ref(), "image_present": False,
                           "state": "missing", "outdated": False}
    if not docker.get("available"):
        return out
    out["image_present"] = cm._image_present(out["image"])
    info = _inspect(user_id)
    if info:
        out["state"] = (info.get("State") or {}).get("Status", "unknown")
        out["id"] = cm._short(info.get("Id", ""))
        out["outdated"] = (info.get("Config") or {}).get("Image") != out["image"]
    return out


def ensure_image(progress: Optional[Callable[[str], None]] = None) -> str:
    image = image_ref()
    with _build_lock:
        if cm._image_present(image):
            return image
        if progress:
            progress(f"Building the Phonos Shell image {image} (first start only, ~1 minute)…")

        def line(msg):
            text = (msg.get("stream") or msg.get("status") or "").strip()
            if progress and text:
                progress(text[:200])

        try:
            cm.client().stream("POST", "/build", params={"t": image, "pull": "1", "rm": "1", "forcerm": "1"},
                               data=cm._recipe_tar(RECIPE), content_type="application/x-tar",
                               timeout=cm.BUILD_TIMEOUT, on_line=line)
        except cm.DockerError as exc:
            raise cm.DockerError(exc.status, f"Building the shell image failed: {exc}"[:600]) from exc
    return image


def network_mode() -> str:
    """"bridge" when Phonos listens on every interface (the CLI reaches it as host.docker.internal), else "host".

    Security review 2026-12-19: on the host network the shell reached every loopback service of the PC, including
    the FyreFly Cloud relay on 127.0.0.1:5051, whose operator API needs no login from the LAN. On the bridge it
    sees only what listens on the Docker gateway. PHONOS_SHELL_NETWORK=host|bridge overrides the choice."""
    forced = os.environ.get("PHONOS_SHELL_NETWORK", "").strip().lower()
    if forced in ("host", "bridge"):
        return forced
    bind = os.environ.get("PHONOS_BIND_HOST_EFFECTIVE", "").strip()
    return "bridge" if bind in ("0.0.0.0", "::", "[::]") else "host"


def _url_host() -> str:
    return "host.docker.internal" if network_mode() == "bridge" else "127.0.0.1"


def create_body(user_id: int, username: str, image: str, nonce: str, phonos_url: str) -> Dict[str, Any]:
    mode = network_mode()
    body = {
        "Image": image,
        "Env": [f"PHONOS_URL={phonos_url}", f"PHONOS_SHELL_TOKEN={make_token(user_id, nonce)}",
                f"PHONOS_USER={username}"],
        "Labels": {LABEL: str(int(user_id)), NONCE_LABEL: nonce, USER_LABEL: username[:64]},
        "HostConfig": {
            # bridge: Phonos at host.docker.internal (it listens on 0.0.0.0); host only for a loopback-bound Phonos
            "NetworkMode": mode,
            "Memory": MEMORY,
            "MemorySwap": MEMORY,
            "NanoCpus": NANO_CPUS,
            "PidsLimit": PIDS,
            "CapDrop": ["NET_RAW", "MKNOD", "AUDIT_WRITE", "SYS_CHROOT"],
            "RestartPolicy": {"Name": "no"},  # started on demand; Docker never starts it by itself
            "Mounts": [{"Type": "volume", "Source": volume_name(user_id), "Target": "/home/phonos"}],
            "LogConfig": {"Type": "json-file", "Config": {"max-size": "1m", "max-file": "1"}},
        },
    }
    if mode == "bridge":
        body["HostConfig"]["ExtraHosts"] = ["host.docker.internal:host-gateway"]
    return body


def ensure(user_id: int, username: str, phonos_url: str,
           progress: Optional[Callable[[str], None]] = None) -> str:
    """Start (creating if needed) the user's shell container and return its id."""
    info = _inspect(user_id)
    api = cm.client()
    have = ((info or {}).get("HostConfig") or {}).get("NetworkMode") or ""
    if info is not None and have and have != network_mode():
        # made before the network change: recreate it (the home volume stays)
        if progress:
            progress("Updating your Phonos Shell container (network)…")
        api.json("DELETE", f"/containers/{info['Id']}", params={"force": "1"}, ok=(204, 404))
        forget(user_id)
        info = None
    if info is None:
        image = ensure_image(progress)
        if progress:
            progress("Creating your Phonos Shell container…")
        nonce = secrets.token_hex(12)
        created = api.json("POST", "/containers/create", params={"name": container_name(user_id)},
                           body=create_body(user_id, username, image, nonce, phonos_url))
        cid = created["Id"]
        forget(user_id)
    else:
        cid = info["Id"]
    if info is None or not (info.get("State") or {}).get("Running"):
        api.json("POST", f"/containers/{cid}/start", ok=(204, 304))
    return cid


def restart(user_id: int) -> Dict[str, Any]:
    info = _inspect(user_id)
    if info is None:
        return {"restarted": False}
    cm.client().json("POST", f"/containers/{info['Id']}/restart", params={"t": 2}, ok=(204,))
    return {"restarted": True}


def reset(user_id: int) -> Dict[str, Any]:
    """Remove the container *and* its home volume. The next terminal open builds a fresh one."""
    api = cm.client()
    removed = False
    info = _inspect(user_id)
    if info is not None:
        api.json("DELETE", f"/containers/{info['Id']}", params={"force": "1", "v": "1"}, ok=(204, 404))
        removed = True
    api.json("DELETE", f"/volumes/{volume_name(user_id)}", params={"force": "1"}, ok=(204, 404))
    forget(user_id)
    return {"reset": True, "removed": removed}


# --------------------------------------------------------------------------- terminal
def exec_create(cid: str, user_id: int, username: str, phonos_url: str, cols: int, rows: int) -> str:
    info = cm.client().json("GET", f"/containers/{cid}/json")
    nonce = ((info.get("Config") or {}).get("Labels") or {}).get(NONCE_LABEL, "")
    body = {
        "AttachStdin": True, "AttachStdout": True, "AttachStderr": True, "Tty": True,
        "Cmd": SHELL_CMD, "WorkingDir": "/home/phonos",
        "Env": [f"PHONOS_URL={phonos_url}", f"PHONOS_SHELL_TOKEN={make_token(user_id, nonce)}",
                f"PHONOS_USER={username}", "TERM=xterm-256color", f"COLUMNS={cols}", f"LINES={rows}"],
        "ConsoleSize": [max(rows, 1), max(cols, 1)],
    }
    return cm.client().json("POST", f"/containers/{cid}/exec", body=body, ok=(201,))["Id"]


def exec_resize(exec_id: str, cols: int, rows: int) -> None:
    try:
        cm.client().json("POST", f"/exec/{exec_id}/resize", params={"h": max(rows, 1), "w": max(cols, 1)},
                         ok=(200, 201))
    except (cm.DockerError, cm.DockerUnavailable) as exc:
        logger.debug("Shell resize failed: %s", exc)


def _raw_socket() -> socket.socket:
    api = cm.client()
    if api.kind == "tcp":
        h, _, p = api.address.rpartition(":")
        return socket.create_connection((h or api.address, int(p) if p.isdigit() else 2375), timeout=15)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(15)
    s.connect(api.address)
    return s


def exec_attach(exec_id: str, sock_factory: Callable[[], socket.socket] = _raw_socket) -> Tuple[socket.socket, bytes]:
    """Start the exec with a hijacked connection; return the raw socket and any bytes read past the headers."""
    body = b'{"Detach":false,"Tty":true}'
    s = sock_factory()
    s.sendall((f"POST /exec/{exec_id}/start HTTP/1.1\r\nHost: docker\r\nContent-Type: application/json\r\n"
               f"Connection: Upgrade\r\nUpgrade: tcp\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            s.close()
            raise cm.DockerUnavailable("Docker closed the terminal connection.")
        buf += chunk
        if len(buf) > 65536:
            s.close()
            raise cm.DockerUnavailable("Docker sent an oversized answer.")
    head, rest = buf.split(b"\r\n\r\n", 1)
    status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
    code = status_line.split(" ")[1] if " " in status_line else ""
    if code not in ("101", "200"):
        s.close()
        raise cm.DockerError(int(code) if code.isdigit() else 500, f"exec start: {status_line} {rest[:200]!r}")
    s.settimeout(None)
    return s, rest


def phonos_url(environ: Dict[str, Any]) -> str:
    """How the container (host network) reaches this Phonos: loopback + the port it is served on."""
    override = os.environ.get("PHONOS_SHELL_URL", "").strip()
    if override:
        return override.rstrip("/")
    orig = environ.get("werkzeug.proxy_fix.orig") or {}
    scheme = orig.get("wsgi.url_scheme") or environ.get("wsgi.url_scheme") or "http"
    port = str(orig.get("SERVER_PORT") or environ.get("SERVER_PORT") or "5000")
    if not port.isdigit():
        port = "5000"
    return f"{scheme}://{_url_host()}:{port}"


def own_url() -> str:
    """:func:`phonos_url` without a request (a turn resumed after a restart): the port the launcher bound, else ""."""
    override = os.environ.get("PHONOS_SHELL_URL", "").strip()
    if override:
        return override.rstrip("/")
    port = str(os.environ.get("PHONOS_PORT_EFFECTIVE") or "").strip()
    if not port.isdigit():
        return ""
    try:
        from .tls import https_enabled

        scheme = "https" if https_enabled() else "http"
    except Exception:  # noqa: BLE001
        scheme = "http"
    return f"{scheme}://{_url_host()}:{port}"


# --------------------------------------------------------------------------- request auth
def register_shell_auth(app) -> None:
    """Accept ``X-Phonos-Shell`` tokens: the request runs as the shell's owner, without CSRF."""
    from flask import g, jsonify, request, session

    @app.before_request
    def phonos_shell_auth():  # noqa: ANN202
        token = request.headers.get(HEADER)
        if not token:
            return None
        user_id = verify_token(token)
        if user_id is None:
            return jsonify({"status": "error", "message": "Phonos Shell token is invalid or was reset."}), 401
        from .database import get_db
        from .lab_accounts import get_user_auth_state
        db = get_db()
        state = get_user_auth_state(db, user_id)
        if not state.get("exists") or not state.get("active"):
            return jsonify({"status": "error", "message": "Account is deactivated."}), 401
        row = db.execute("SELECT username FROM users WHERE id = %s", (user_id,)).fetchone()
        session.clear()
        session["user_id"] = user_id
        session["username"] = (row["username"] if row else "") or f"user{user_id}"
        session["is_admin"] = bool(state.get("is_admin"))
        session["system_role"] = state.get("system_role")
        g.is_notebook_request = True  # same CSRF exemption as kernel tokens: no browser involved
        g.is_shell_request = True
        return None

    @app.after_request
    def phonos_shell_no_cookie(response):  # noqa: ANN202
        if getattr(g, "is_shell_request", False):
            # The CLI never stores cookies; don't hand out a browser session for a token request.
            session.clear()
            session.modified = False
        return response
