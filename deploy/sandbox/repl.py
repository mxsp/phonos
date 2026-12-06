#!/usr/bin/env python3
"""Persistent Python session for Phonos Copilot (runs inside the Phonos Sandbox).

``python_session`` keeps variables between calls, like a notebook kernel, without
Jupyter or ZeroMQ: one long-lived server process holds the namespace and listens
on a Unix socket in /tmp; each call runs this script as a short-lived client.

    repl.py run CELL.py [--timeout S] [--reset]   run a cell file, print its output
    repl.py reset                                  forget all variables
    repl.py serve                                  (internal) the session server

The client prints the cell's stdout/stderr, the value of a trailing expression
(like a notebook), a traceback on error, and a last line ``[session] {json}``
with the cell number, saved figures and defined names.  Open matplotlib figures
are saved to ``figures/cell<N>_<k>.png`` in the working directory (the Copilot
workspace) and closed.  A cell that exceeds its timeout kills the server: the
session is lost and the client says so.

Standard library only; the server is started on demand in its own session so it
outlives the ``docker exec`` that started it.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import signal
import socket
import subprocess
import sys
import time
import traceback

_DIR = os.environ.get("PHONOS_REPL_DIR", "/tmp")
SOCK = os.path.join(_DIR, "phonos-repl.sock")
PID_FILE = os.path.join(_DIR, "phonos-repl.pid")
LOG = os.path.join(_DIR, "phonos-repl.log")
MAX_OUTPUT = 60000


# --------------------------------------------------------------------------- server
def _save_figures(cell: int) -> list[str]:
    plt = sys.modules.get("matplotlib.pyplot")
    if plt is None:
        return []
    saved = []
    try:
        numbers = list(plt.get_fignums())
        if numbers:
            os.makedirs("figures", exist_ok=True)
        for index, number in enumerate(numbers, start=1):
            path = f"figures/cell{cell}_{index}.png"
            plt.figure(number).savefig(path, dpi=110, bbox_inches="tight")
            saved.append(path)
        plt.close("all")
    except Exception:  # noqa: BLE001 - a figure problem must not lose the cell's output
        pass
    return saved


def _run_cell(ns: dict, path: str, cell: int) -> dict:
    out = io.StringIO()
    error = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            with open(path, encoding="utf-8") as fh:
                source = fh.read()
            tree = ast.parse(source, path)
            last = None
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                last = ast.Expression(tree.body.pop().value)
            exec(compile(tree, path, "exec"), ns)  # noqa: S102 - this is the sandbox's purpose
            if last is not None:
                value = eval(compile(last, path, "eval"), ns)  # noqa: S307
                if value is not None:
                    print(repr(value)[:20000])
        except SystemExit:
            pass
        except BaseException:  # noqa: BLE001
            error = traceback.format_exc(limit=8)
    text = out.getvalue()
    if len(text) > MAX_OUTPUT:
        text = text[: MAX_OUTPUT // 2] + "\n… (output truncated) …\n" + text[-MAX_OUTPUT // 2:]
    names = sorted(k for k in ns if not k.startswith("_") and k not in ("In", "Out"))
    return {"ok": error is None, "output": text, "error": error, "cell": cell,
            "figures": _save_figures(cell), "names": names[:200]}


def serve() -> None:
    namespace: dict = {"__name__": "__main__"}
    with contextlib.suppress(FileNotFoundError):
        os.unlink(SOCK)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(SOCK)
    os.chmod(SOCK, 0o600)
    server.listen(1)
    with open(PID_FILE, "w") as fh:
        fh.write(str(os.getpid()))
    cell = 0
    while True:
        conn, _ = server.accept()
        with conn:
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            try:
                request = json.loads(data or b"{}")
            except ValueError:
                request = {}
            if request.get("op") == "ping":
                conn.sendall(b'{"ok": true}\n')
                continue
            cell += 1
            cwd = request.get("cwd")
            if cwd and os.path.isdir(cwd):
                os.chdir(cwd)
            response = _run_cell(namespace, str(request.get("path") or ""), cell)
            conn.sendall(json.dumps(response).encode("utf-8") + b"\n")


# --------------------------------------------------------------------------- client
def _server_pid() -> int | None:
    try:
        with open(PID_FILE) as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def _kill_server() -> bool:
    pid = _server_pid()
    killed = False
    if pid:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
            killed = True
    for path in (SOCK, PID_FILE):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
    return killed


def _connect(timeout: float) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(SOCK)
    return sock


def _ensure_server() -> bool:
    """Connect to the running server or start one; returns True when it was (re)started."""
    try:
        sock = _connect(2)
        sock.sendall(b'{"op": "ping"}\n')
        sock.recv(64)
        sock.close()
        return False
    except OSError:
        _kill_server()
    with open(LOG, "ab") as log:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "serve"], cwd=os.getcwd(),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    for _ in range(100):
        if os.path.exists(SOCK):
            return True
        time.sleep(0.05)
    raise SystemExit("[session] the Python session could not be started (see /tmp/phonos-repl.log)")


def run(path: str, timeout: float, reset: bool) -> int:
    if reset:
        _kill_server()
    fresh = _ensure_server()
    sock = _connect(timeout)
    sock.sendall(json.dumps({"path": os.path.abspath(path), "cwd": os.getcwd()}).encode() + b"\n")
    data = b""
    try:
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    except socket.timeout:
        _kill_server()
        print(f"[session] the cell ran longer than {int(timeout)} s and was stopped; the session was reset "
              "(all variables are lost). Re-run the setup cells.")
        return 124
    finally:
        sock.close()
    if not data:
        _kill_server()
        print("[session] the Python session crashed (out of memory?) and was reset; variables are lost.")
        return 1
    response = json.loads(data)
    if response.get("output"):
        print(response["output"], end="" if response["output"].endswith("\n") else "\n")
    if response.get("error"):
        print(response["error"], end="")
    meta = {"cell": response.get("cell"), "fresh_session": fresh, "figures": response.get("figures") or [],
            "names": response.get("names") or []}
    print("[session] " + json.dumps(meta))
    return 0 if response.get("ok") else 1


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    command = argv[0]
    if command == "serve":
        serve()
        return 0
    if command == "reset":
        print("[session] reset" if _kill_server() else "[session] no session was running")
        return 0
    if command == "run" and len(argv) >= 2:
        timeout, reset = 120.0, False
        rest = argv[2:]
        if "--reset" in rest:
            reset = True
        if "--timeout" in rest:
            with contextlib.suppress(ValueError, IndexError):
                timeout = max(1.0, float(rest[rest.index("--timeout") + 1]))
        return run(argv[1], timeout, reset)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
