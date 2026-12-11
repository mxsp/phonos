"""A small Model Context Protocol client over stdio.

It speaks the part of MCP that tool use needs (``initialize``, ``tools/list``, ``tools/call``) with no
third-party dependency, so it works on every Phonos install.

Isolation (the project boundary, see ``boundary.py``):

* a server process is keyed by ``(scope, server)``, where ``scope`` is the project id of the chat, or the
  user for a personal chat; **two projects never share a process**, so nothing a server keeps in memory can
  cross from one project to another;
* the process starts in an empty private directory, with a minimal environment (no Phonos configuration,
  database path, API keys or tokens) and, for the bundled servers, a memory cap;
* a call that exceeds its time limit kills the process; the next call starts a fresh one;
* idle processes are closed after ``IDLE_S`` seconds and at most ``MAX_PROCESSES`` run at once.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
STARTUP_TIMEOUT_S = 30.0
CALL_TIMEOUT_S = 120.0
IDLE_S = 600.0
MAX_PROCESSES = 12
MAX_MESSAGE_BYTES = 64 * 1024 * 1024


class McpError(Exception):
    """A server could not be started, did not answer, or answered with a protocol error."""


@dataclass
class McpProcess:
    key: tuple
    command: list[str]
    env: dict
    label: str = ""
    process: subprocess.Popen | None = None
    workdir: str = ""
    last_used: float = field(default_factory=time.monotonic)
    server_info: dict = field(default_factory=dict)
    _pending: dict = field(default_factory=dict)
    _next_id: int = 0
    _write_lock: threading.Lock = field(default_factory=threading.Lock)
    _state_lock: threading.Lock = field(default_factory=threading.Lock)
    _call_lock: threading.Lock = field(default_factory=threading.Lock)
    _stderr: list = field(default_factory=list)

    # -- lifecycle -----------------------------------------------------------------------------------
    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self) -> None:
        self.workdir = tempfile.mkdtemp(prefix="phonos-mcp-")
        env = {**self.env, "HOME": self.workdir, "TMPDIR": self.workdir, "MPLCONFIGDIR": os.path.join(self.workdir, "mpl")}
        try:
            self.process = subprocess.Popen(
                self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=self.workdir, env=env, close_fds=True, bufsize=0)
        except OSError as exc:
            self.close()
            raise McpError(f"Could not start {self.label or self.command[0]}: {exc}") from exc
        threading.Thread(target=self._read_stdout, daemon=True, name="mcp-out").start()
        threading.Thread(target=self._read_stderr, daemon=True, name="mcp-err").start()
        try:
            info = self.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                "clientInfo": {"name": "phonos-copilot", "version": "1"}}, timeout=STARTUP_TIMEOUT_S)
            self.server_info = info.get("serverInfo") or {}
            self.notify("notifications/initialized")
        except McpError:
            self.close()
            raise

    def close(self) -> None:
        proc, self.process = self.process, None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            except OSError:
                pass
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass
        with self._state_lock:
            waiting = list(self._pending.values())
            self._pending.clear()
        for slot in waiting:
            slot.put({"error": {"message": "The server stopped."}})
        if self.workdir:
            shutil.rmtree(self.workdir, ignore_errors=True)
            self.workdir = ""

    # -- wire ----------------------------------------------------------------------------------------
    def _read_stdout(self) -> None:
        proc = self.process
        try:
            while proc is not None:
                line = proc.stdout.readline(MAX_MESSAGE_BYTES)
                if not line:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                ident = message.get("id")
                if ident is not None and ("result" in message or "error" in message):
                    with self._state_lock:
                        slot = self._pending.pop(ident, None)
                    if slot is not None:
                        slot.put(message)
                elif ident is not None and message.get("method"):
                    # A request from the server (sampling, roots, …): this client offers none of it.
                    self._send({"jsonrpc": "2.0", "id": ident,
                                "error": {"code": -32601, "message": "Not supported by this client."}})
        except (OSError, ValueError):
            pass
        finally:
            with self._state_lock:
                waiting = list(self._pending.values())
                self._pending.clear()
            for slot in waiting:
                slot.put({"error": {"message": "The server closed the connection."}})

    def _read_stderr(self) -> None:
        proc = self.process
        try:
            while proc is not None:
                chunk = proc.stderr.readline(4096)
                if not chunk:
                    break
                self._stderr.append(chunk.decode("utf-8", "replace").rstrip())
                del self._stderr[:-40]
        except (OSError, ValueError):
            pass

    def stderr_tail(self, lines: int = 6) -> str:
        return "\n".join(self._stderr[-lines:])[-1200:]

    def _send(self, message: dict) -> None:
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            with self._write_lock:
                self.process.stdin.write(data)
                self.process.stdin.flush()
        except (OSError, ValueError, AttributeError) as exc:
            raise McpError("The server is not running.") from exc

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    def request(self, method: str, params: dict | None = None, *, timeout: float = CALL_TIMEOUT_S) -> dict:
        slot: queue.Queue = queue.Queue(maxsize=1)
        with self._state_lock:
            self._next_id += 1
            ident = self._next_id
            self._pending[ident] = slot
        try:
            self._send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}})
            try:
                reply = slot.get(timeout=timeout)
            except queue.Empty as exc:
                raise McpError(f"No answer from the server within {timeout:.0f} s.") from exc
        finally:
            with self._state_lock:
                self._pending.pop(ident, None)
        if "error" in reply:
            raise McpError(str((reply["error"] or {}).get("message") or "The server reported an error."))
        return reply.get("result") or {}

    # -- tools ---------------------------------------------------------------------------------------
    def list_tools(self) -> list[dict]:
        tools, cursor = [], None
        for _ in range(20):
            result = self.request("tools/list", {"cursor": cursor} if cursor else {}, timeout=STARTUP_TIMEOUT_S)
            tools += [t for t in result.get("tools") or [] if isinstance(t, dict) and t.get("name")]
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict, *, timeout: float = CALL_TIMEOUT_S) -> dict:
        """One tool call; on a timeout the process is killed so a stuck server cannot hold the slot."""
        with self._call_lock:
            self.last_used = time.monotonic()
            try:
                return self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
            except McpError as exc:
                if "No answer" in str(exc) or not self.alive():
                    tail = self.stderr_tail()
                    self.close()
                    raise McpError(f"{exc}" + (f" Server output: {tail}" if tail else "")) from exc
                raise
            finally:
                self.last_used = time.monotonic()


# ---------------------------------------------------------------------------
# process pool
# ---------------------------------------------------------------------------
class Pool:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[tuple, McpProcess] = {}

    def acquire(self, key: tuple, command: list[str], env: dict, label: str = "") -> McpProcess:
        """The running process for ``key``, started when needed."""
        with self._lock:
            self._reap()
            item = self._items.get(key)
            if item is not None and item.alive():
                item.last_used = time.monotonic()
                return item
            if item is not None:
                item.close()
            if len(self._items) >= MAX_PROCESSES:
                oldest = min(self._items.values(), key=lambda p: p.last_used)
                self._items.pop(oldest.key, None)
                oldest.close()
            item = McpProcess(key=key, command=command, env=env, label=label)
            item.start()
            self._items[key] = item
            return item

    def _reap(self) -> None:
        now = time.monotonic()
        for key, item in list(self._items.items()):
            if not item.alive() or now - item.last_used > IDLE_S:
                self._items.pop(key, None)
                item.close()

    def drop(self, key: tuple) -> None:
        with self._lock:
            item = self._items.pop(key, None)
        if item is not None:
            item.close()

    def drop_scope(self, scope: str) -> int:
        """Stop every process of one project or personal scope (e.g. when its server list changes)."""
        with self._lock:
            keys = [k for k in self._items if k and k[0] == scope]
            items = [self._items.pop(k) for k in keys]
        for item in items:
            item.close()
        return len(items)

    def close_all(self) -> None:
        with self._lock:
            items, self._items = list(self._items.values()), {}
        for item in items:
            item.close()

    def status(self) -> list[dict]:
        with self._lock:
            now = time.monotonic()
            return [{"scope": k[0], "server": k[1] if len(k) > 1 else "", "alive": p.alive(),
                     "idle_s": round(now - p.last_used)} for k, p in self._items.items()]


POOL = Pool()
atexit.register(POOL.close_all)


def minimal_env(extra: dict | None = None) -> dict:
    """The environment a server gets: a path, a locale and nothing of Phonos."""
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
           "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1", "MPLBACKEND": "Agg"}
    if sys.platform == "win32":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")
    env.update({str(k): str(v) for k, v in (extra or {}).items()})
    return env


def python_command(module: str) -> list[str]:
    """``python -m <module>`` with the interpreter that runs Phonos (a frozen build has none to spawn)."""
    if getattr(sys, "frozen", False):
        raise McpError("Servers cannot be spawned from a packaged build; they run in-process there.")
    return [sys.executable, "-P", "-m", module]
