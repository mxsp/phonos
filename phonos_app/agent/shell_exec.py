"""Run commands for the assistant inside the user's Phonos Shell container.

This is the bridge between Pandora and the terminal drawer: the same per-admin
container (``phonos-shell-u<id>``), the same ``phonos`` CLI, the same user
permissions.  Nothing runs on the Phonos host itself.

A command run:

1. starts the container if needed (the terminal does the same),
2. copies the Pandora workspace in as ``~/copilot`` (tar over the Docker API),
3. runs ``bash -lc`` in ``~/copilot`` with a hard ``timeout -s KILL``, without a
   TTY, collecting stdout/stderr (capped),
4. copies ``~/copilot`` back, so files the command wrote appear in the
   workspace and in the Changes list (undoable).

Every run is approved by the user in the chat unless the chat's permission mode
is *auto*, and each run is written to the audit log.

Backends: ``backend="sandbox"`` (the default for model-written code, and the only one in a
project chat) runs in the project's own container, the Phonos Sandbox (``helpers/sandbox_container.py``: scientific Python, no
network by default, no Phonos token, read-only root filesystem);
``backend="shell"`` runs in the Phonos Shell as before (needed for the
``phonos`` CLI, which calls the Phonos API with the user's token).
"""

from __future__ import annotations

import json
import logging
import socket
import time
from typing import Callable

from ..helpers import container_manager as cm
from ..helpers import sandbox_container as sbx
from ..helpers import shell_container as sc
from . import workspace

logger = logging.getLogger(__name__)

MAX_OUTPUT = 64 * 1024
DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 900
WORKDIR = "/home/phonos/copilot"
SHELL_UID = 1000
CLEAN = f"mkdir -p {WORKDIR} && find {WORKDIR} -mindepth 1 -delete"


class ShellUnavailable(Exception):
    """The shell cannot be used (not an admin, no Docker, …)."""


def execution_settings(settings: dict, user: dict, *, project: bool = False) -> dict:
    """Resolve the same worker policy for chat, direct tools and session warmup."""
    admin = bool(user.get("is_admin"))
    users_allowed = bool(settings.get("sandbox_users", True))
    return {
        "shell_enabled": bool(settings.get("shell_enabled", True)) and (admin or users_allowed),
        "exec_backend": "sandbox" if project or not admin else settings.get("exec_backend") or "sandbox",
        "sandbox_network": bool(settings.get("sandbox_network" if admin else "sandbox_users_network")),
        "sandbox_users": users_allowed,
    }


def availability(is_admin: bool, backend: str = "shell", users_allowed: bool = True) -> dict:
    """Can this user run code? The Phonos Shell (``backend="shell"``, carries the user's Phonos token and the
    phonos CLI) is for administrators only. The isolated sandbox (``backend="sandbox"``: no network for
    non-admins, no Phonos token, read-only root, resource limits) is open to every signed-in user unless the
    admin switched that off (``users_allowed`` = the Pandora setting ``sandbox_users``)."""
    if not is_admin and backend != "sandbox":
        return {"available": False, "reason": "The Phonos Shell is available to administrators only."}
    if not is_admin and not users_allowed:
        return {"available": False, "reason": "Code execution is switched off for non-admin users in the Pandora settings."}
    try:
        docker = cm.status()
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": f"Docker status failed: {exc}"}
    if not docker.get("available"):
        return {"available": False, "reason": docker.get("detail") or "Docker is not available on this server."}
    return {"available": True, "reason": ""}


def _put_archive(cid: str, data: bytes, path: str = "/home/phonos") -> None:
    api = cm.client()
    conn = api._conn(120)
    try:
        conn.request("PUT", f"/containers/{cid}/archive?path={path}", body=data,
                     headers={"Content-Type": "application/x-tar"})
        resp = conn.getresponse()
        body = resp.read()
    except OSError as exc:
        raise cm.DockerUnavailable(f"Docker daemon not reachable: {exc}") from exc
    finally:
        conn.close()
    if resp.status != 200:
        raise cm.DockerError(resp.status, f"Copying the workspace failed: {body[:200]!r}")


def _get_archive(cid: str, path: str = WORKDIR) -> bytes | None:
    status, raw = cm.client().request("GET", f"/containers/{cid}/archive", params={"path": path}, timeout=120)
    if status == 404:
        return None
    if status != 200:
        raise cm.DockerError(status, f"Reading the workspace back failed: {raw[:200]!r}")
    return raw


class _OutputWindow:
    """Capture the beginning and the actual end with bounded memory."""

    def __init__(self, limit: int):
        self.limit = limit
        self.total = 0
        self.head = bytearray()
        self.tail = bytearray()

    def append(self, chunk: bytes) -> None:
        self.total += len(chunk)
        take = min(len(chunk), self.limit // 2 - len(self.head))
        self.head.extend(chunk[:take])
        self.tail.extend(chunk[take:])
        excess = len(self.tail) - (self.limit - self.limit // 2)
        if excess > 0:
            del self.tail[:excess]

    @property
    def truncated(self) -> bool:
        return self.total > self.limit

    def text(self) -> str:
        separator = "\n… (output truncated) …\n".encode() if self.truncated else b""
        return (self.head + separator + self.tail).decode("utf-8", "replace")


def _demux(buffer: bytearray, out: list[bytes] | _OutputWindow) -> bytearray:
    """Split Docker's multiplexed stream frames (8-byte header) into payloads."""
    while len(buffer) >= 8:
        stream_type = buffer[0]
        size = int.from_bytes(buffer[4:8], "big")
        if stream_type not in (0, 1, 2) or size > 16 * 1024 * 1024:
            # Not a multiplexed stream (TTY or a proxy): treat the rest as raw.
            out.append(bytes(buffer))
            return bytearray()
        if len(buffer) < 8 + size:
            break
        out.append(bytes(buffer[8:8 + size]))
        del buffer[:8 + size]
    return buffer


def _shell_env(cid: str, user_id: int, username: str, phonos_url: str) -> list[str]:
    info = cm.client().json("GET", f"/containers/{cid}/json")
    nonce = ((info.get("Config") or {}).get("Labels") or {}).get(sc.NONCE_LABEL, "")
    return [f"PHONOS_URL={phonos_url}", f"PHONOS_SHELL_TOKEN={sc.make_token(user_id, nonce)}",
            f"PHONOS_USER={username}", "TERM=dumb", "NO_COLOR=1", "PHONOS_COPILOT=1"]


SANDBOX_ENV = ["HOME=/home/phonos", "TERM=dumb", "NO_COLOR=1", "PHONOS_COPILOT=1", "MPLBACKEND=Agg",
               "MPLCONFIGDIR=/tmp/matplotlib", "PYTHONUNBUFFERED=1"]


def _exec(cid: str, user_id: int, username: str, phonos_url: str, command: str, timeout_s: int,
          should_stop: Callable[[], bool] | None = None, env: list[str] | None = None) -> dict:
    body = {
        "AttachStdin": False, "AttachStdout": True, "AttachStderr": True, "Tty": False,
        "Cmd": ["timeout", "-s", "KILL", str(int(timeout_s)), "/bin/bash", "-lc", command],
        "WorkingDir": WORKDIR,
        "Env": env if env is not None else _shell_env(cid, user_id, username, phonos_url),
    }
    exec_id = cm.client().json("POST", f"/containers/{cid}/exec", body=body, ok=(201,))["Id"]
    sock = sc._raw_socket()
    payload = b'{"Detach":false,"Tty":false}'
    expires_at = time.monotonic() + timeout_s
    sock.sendall((f"POST /exec/{exec_id}/start HTTP/1.1\r\nHost: docker\r\nContent-Type: application/json\r\n"
                  f"Connection: Upgrade\r\nUpgrade: tcp\r\nContent-Length: {len(payload)}\r\n\r\n").encode()
                 + payload)
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(4096)
        if not chunk:
            sock.close()
            raise cm.DockerUnavailable("Docker closed the exec connection.")
        head += chunk
        if len(head) > 65536:
            sock.close()
            raise cm.DockerUnavailable("Docker sent an oversized answer.")
    header, rest = head.split(b"\r\n\r\n", 1)
    status_line = header.split(b"\r\n", 1)[0].decode("latin-1")
    code = status_line.split(" ")[1] if " " in status_line else ""
    if code not in ("101", "200"):
        sock.close()
        raise cm.DockerError(500, f"exec start: {status_line}")
    # Keep draining the socket even after hitting the display budget. Closing it
    # early loses the final diagnostic and can race the workspace sync.
    output = _OutputWindow(MAX_OUTPUT)
    pending = _demux(bytearray(rest), output)
    expired = False
    deadline = expires_at + 15
    stopped = False
    sock.settimeout(1.0)
    try:
        while time.monotonic() < deadline:
            if should_stop and should_stop():
                stopped = True
                break
            try:
                data = sock.recv(65536)
            except socket.timeout:
                continue
            if not data:
                break
            pending.extend(data)
            pending = _demux(pending, output)
        else:
            expired = True
    finally:
        sock.close()
    exit_code = None
    for _ in range(10):
        state = cm.client().json("GET", f"/exec/{exec_id}/json")
        if not state.get("Running"):
            exit_code = state.get("ExitCode")
            break
        time.sleep(0.2)
    # SIGKILL can also be an OOM kill. An early exit 137 is not a timeout.
    timed_out = not stopped and (expired or (exit_code == 137 and time.monotonic() >= expires_at - 0.5))
    return {"exit_code": exit_code, "output": output.text(), "truncated": output.truncated or bool(pending),
            "output_bytes": output.total,
            "timed_out": timed_out, "stopped": stopped}


def run(db, *, user_id: int, username: str, phonos_url: str, command: str, timeout_s: int = DEFAULT_TIMEOUT,
        sync: bool = True, chat_id: int | None = None, should_stop: Callable[[], bool] | None = None,
        owner=None, backend: str = "shell", network: bool = False) -> dict:
    """``owner`` is the workspace owner (a project scope or the user id).

    ``backend`` is ``"sandbox"`` or ``"shell"``; ``network`` only applies to the sandbox.
    May raise ``sandbox_container.SandboxPreparing`` while the sandbox image is built.
    """
    owner = owner if owner is not None else user_id
    command = str(command or "").strip()
    if not command:
        raise ValueError("The command is empty.")
    if len(command) > 16000:
        raise ValueError("The command is longer than 16,000 characters; write a script to the workspace instead.")
    timeout_s = max(5, min(int(timeout_s or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    started = time.monotonic()
    sandbox = backend == "sandbox"
    project_id = getattr(owner, "project_id", None)
    if project_id is not None and not sandbox:
        raise ValueError("Code of a project runs in the project's own container only.")
    in_project = {} if project_id is None else {"project_id": int(project_id)}
    box = sbx.owner_of(user_id, project_id)
    with sbx.running(box if sandbox else ("shell", user_id)) as alone:
        if sandbox:
            cid = sbx.ensure(user_id, network=network, **in_project)
            env = list(SANDBOX_ENV)
        else:
            cid = sc.ensure(user_id, username, phonos_url)
            env = None
        pushed: set[str] = set()
        since = None
        if sync:
            pushed = workspace.snapshot(owner)
            if sandbox and alone:
                # The container shows exactly the workspace: nothing from earlier runs is left to come back.
                _exec(cid, user_id, username, phonos_url, CLEAN, 60, env=env)
            else:
                since = int(time.time())
            _put_archive(cid, workspace.pack(owner, uid=SHELL_UID, gid=SHELL_UID))
        else:
            # Make sure the working directory exists even without a sync.
            _put_archive(cid, _empty_dir_tar())
        result = _exec(cid, user_id, username, phonos_url, command, timeout_s, should_stop, env=env)
        if sandbox:
            sbx.touch(user_id, **in_project)
        synced = {"changed": [], "deleted": [], "skipped": []}
        if sync:
            data = _get_archive(cid)
            if data:
                synced = workspace.unpack(db, owner, data, chat_id=chat_id, pushed=pushed, since=since)
    result.update({
        "command": command,
        "duration_s": round(time.monotonic() - started, 2),
        "workdir": "~/copilot",
        "backend": "sandbox" if sandbox else "shell",
        "network": bool(network) if sandbox else True,
        "files_changed": synced.get("changed", []),
        "files_deleted": synced.get("deleted", []),
        "files_skipped": synced.get("skipped", []),
    })
    _audit(user_id, command, result, container=sbx.container_name(box) if sandbox else sc.container_name(user_id))
    return result


def _empty_dir_tar() -> bytes:
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo("copilot")
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        info.uid = info.gid = SHELL_UID
        tar.addfile(info)
    return buffer.getvalue()


def _audit(user_id: int, command: str, result: dict, container: str = "") -> None:
    try:
        from ..helpers.audit_log import log_audit_event

        log_audit_event(
            "agent.shell", "run_command", user_id=user_id,
            result="success" if result.get("exit_code") == 0 and not (
                result.get("timed_out") or result.get("stopped")) else "failure",
            resource_type="container", resource_id=container or sc.container_name(user_id),
            details={"command": command[:500], "exit_code": result.get("exit_code"),
                     "backend": result.get("backend"),
                     "duration_s": result.get("duration_s"),
                     "files_changed": len(result.get("files_changed") or [])},
        )
    except Exception as exc:  # noqa: BLE001 - auditing must never break the run
        logger.debug("Pandora shell audit failed: %s", json.dumps(str(exc)))
