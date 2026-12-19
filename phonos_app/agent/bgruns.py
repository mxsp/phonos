"""Background runs: a Pandora turn that keeps working when the browser goes away.

The turn runs in a worker thread and pushes its events into a :class:`Run`
buffer; the chat's SSE response only *reads* that buffer.  Closing the tab,
losing the network or reloading no longer stops a long research turn: it
finishes, every message is saved as before, and the chat shows it when it is
opened again (``GET /api/agent/chats/<id>/run`` reports the state, readable from
any worker process because it lives in ``phonos_agent_runs``).

Stopping a turn is still explicit (the Stop button, or the cancel route).  With
the setting ``background_runs: off`` a disconnect stops the turn as before.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Callable, Iterable

from ..helpers import process_claims
from . import runlog
from .concurrency import _eventlet_mode, pause
from .db import as_dict, ensure_schema, independent_db

KEEP_FINISHED_S = 600
STALE_AFTER_S = 3 * 3600
STATUS_EVERY_S = 1.5
_RUNS: dict[int, "Run"] = {}
_LOCK = threading.Lock()
_draining = False


def drain(timeout=10.0):
    """Refuse new work and allow active turns a bounded time to commit."""
    global _draining
    with _LOCK:
        _draining = True
        pending = list(_RUNS.values())
    deadline = time.monotonic() + timeout
    while any(not run.done for run in pending) and time.monotonic() < deadline:
        pause(0.1)


def allow_starts():
    global _draining
    with _LOCK:
        _draining = False


# Events that describe progress, kept (briefly) in the run's status row.
_STATUS_TYPES = {"tool_call", "tool_result", "approval", "plan", "artifact", "error", "done", "subagent_start",
                 "subagent_done", "verifier"}


class Run:
    def __init__(self, chat_id: int, user_id: int, run_id: int | None):
        self.chat_id = chat_id
        self.user_id = user_id
        self.id = run_id
        self.stats = {}
        self.events: list[dict] = []
        self.done = False
        self.stopping = False
        self.status = "running"
        self.error = ""
        self.finished_at: float | None = None
        self.readers = 0
        self._cond = threading.Condition()
        self._last_status = 0.0
        self.recent: list[dict] = []

    def push(self, event: dict) -> None:
        with self._cond:
            self.events.append(event)
            if event.get("type") == "done":
                metrics = {**(event.get("stats") or {}), **event}
                self.stats.update({k: metrics[k] for k in runlog.STATS
                                   if type(metrics.get(k)) in (int, float, bool)})
            if event.get("type") in _STATUS_TYPES:
                self.recent = (self.recent + [_brief(event)])[-12:]
            if event.get("type") == "error":
                self.error = str(event.get("detail") or event.get("message") or "")[:500]
            self._cond.notify_all()

    def finish(self, status: str) -> None:
        with self._cond:
            self.done = True
            self.stopping = False
            self.status = status
            self.finished_at = time.monotonic()
            self._cond.notify_all()

    def wait(self, index: int, timeout: float) -> tuple[list[dict], bool]:
        """Events from ``index`` on (waiting up to ``timeout`` for new ones) and whether the run ended.

        Under eventlet (no monkey-patching) every request shares one OS thread, so blocking on the
        ``threading.Condition`` here froze the whole server while an answer streamed: the Stop request
        (and every other page request) waited until the answer was finished. There the wait polls with
        cooperative sleeps instead; the run's own worker is a real thread and keeps pushing events.
        """
        if _eventlet_mode():
            deadline = time.monotonic() + max(0.0, timeout)
            while True:
                with self._cond:
                    if index < len(self.events) or self.done:
                        return self.events[index:], self.done
                if time.monotonic() >= deadline:
                    with self._cond:
                        return self.events[index:], self.done
                pause(0.05)
        with self._cond:
            if index >= len(self.events) and not self.done:
                self._cond.wait(timeout)
            return self.events[index:], self.done


def _brief(event: dict) -> dict:
    kind = event.get("type")
    out = {"type": kind}
    for key in ("name", "ok", "summary", "detail", "title"):
        if event.get(key) not in (None, ""):
            out[key] = str(event[key])[:200] if isinstance(event[key], str) else event[key]
    return out


def get(chat_id: int) -> Run | None:
    with _LOCK:
        _sweep()
        return _RUNS.get(chat_id)


def _sweep() -> None:
    now = time.monotonic()
    for chat_id, run in list(_RUNS.items()):
        if run.done and run.finished_at and now - run.finished_at > KEEP_FINISHED_S and not run.readers:
            _RUNS.pop(chat_id, None)


def _record_start(chat_id: int, user_id: int, prompt: str) -> int | None:
    try:
        with independent_db() as db:
            ensure_schema(db)
            cursor = db.execute("INSERT INTO phonos_agent_runs (chat_id, user_id, status, prompt, input_id) "
                                "VALUES (%s, %s, %s, %s, 0)", (chat_id, user_id, "running", prompt[:500]))
            db.commit()
            # This process runs it: if the process stops first, the next start marks it interrupted
            # (helpers/startup_recovery.py) instead of leaving a ghost "running" row.
            process_claims.claim(db, process_claims.AGENT_RUN, cursor.lastrowid)
            return cursor.lastrowid
    except Exception:  # noqa: BLE001 - status tracking is best effort
        return None


def _record(run: Run, *, final: bool = False) -> None:
    if run.id is None:
        return
    try:
        with independent_db() as db:
            db.execute(
                "UPDATE phonos_agent_runs SET status = %s, events = %s, event_count = %s, error = %s, stats = COALESCE(%s, stats)"
                + (", finished_at = CURRENT_TIMESTAMP" if final else "") + " WHERE id = %s",
                (run.status, json.dumps(run.recent, ensure_ascii=False, default=str), len(run.events),
                 run.error or None, json.dumps(run.stats) if run.stats else None, run.id))
            db.commit()
            if final:
                process_claims.release(db, process_claims.AGENT_RUN, run.id)
    except Exception:  # noqa: BLE001
        pass


def start(app, *, chat_id: int, user_id: int, prompt: str, produce: Callable[[], Iterable[dict]],
          on_exit: Callable[[], None], after: Callable[[], None] | None = None) -> Run:
    """Run ``produce()`` (the turn's event generator) in a worker thread.

    ``after`` runs once the run is finished and the chat is free again: the place to start the next queued message.
    """
    with _LOCK:
        if _draining:
            raise RuntimeError("Pandora is restarting")
        run = Run(chat_id, user_id, _record_start(chat_id, user_id, prompt))
        if run.id is None:
            raise RuntimeError("Unable to persist the turn")
        _sweep()
        _RUNS[chat_id] = run

    def worker() -> None:
        status = "done"
        binding = runlog.current.set(run.id)
        try:
            with app.app_context():
                for event in produce():
                    run.push(event)
                    if event.get("type") == "error":
                        status = "error"
                    elif event.get("type") == "done" and event.get("stopped"):
                        status = "stopped"
                    now = time.monotonic()
                    if now - run._last_status > STATUS_EVERY_S and event.get("type") in _STATUS_TYPES:
                        run._last_status = now
                        _record(run)
        except Exception as exc:  # noqa: BLE001
            status = "error"
            run.push({"type": "error", "detail": f"The assistant run failed: {exc}"})
        finally:
            runlog.current.reset(binding)
            try:
                on_exit()
            except Exception:
                app.logger.exception("Failed to release Pandora chat %s", chat_id)
                status = "error"
                run.push({"type": "error", "detail": "The chat could not be released cleanly."})
            run.status = status
            _record(run, final=True)
            if after is not None:
                try:
                    after()
                except Exception:  # noqa: BLE001 - a queued message must never break the run that just ended
                    pass
            run.finish(status)

    try:
        thread = threading.Thread(target=worker, daemon=True, name=f"copilot-run-{chat_id}")
        thread.start()
    except Exception:
        run.push({"type": "error", "detail": "The assistant worker could not start."})
        run.finish("error")
        _record(run, final=True)
        raise
    return run


def _age_s(value) -> float:
    from datetime import datetime, timezone

    try:
        started = value if isinstance(value, datetime) else datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return 0.0
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - started).total_seconds()


def latest(db, chat_id: int) -> dict | None:
    """The chat's most recent run as stored (any worker process)."""
    ensure_schema(db)
    row = as_dict(db.execute("SELECT id, status, event_count, events, error, started_at, finished_at "
                             "FROM phonos_agent_runs WHERE chat_id = %s ORDER BY id DESC LIMIT 1", (chat_id,)).fetchone())
    if not row:
        return None
    try:
        recent = json.loads(row.get("events") or "[]")
    except ValueError:
        recent = []
    live = get(chat_id)
    status = row["status"]
    if live is not None and live.id == row["id"]:
        status, recent = live.status, live.recent
    elif status == "running" and _age_s(row.get("started_at")) > STALE_AFTER_S:
        status = "interrupted"  # the process that ran it went away
    return {"id": row["id"], "status": status, "events": int(row.get("event_count") or 0), "recent": recent,
            "error": row.get("error") or "", "started_at": str(row.get("started_at") or "")[:19],
            "finished_at": str(row.get("finished_at") or "")[:19] or None,
            "attached": bool(live and not live.done and live.readers),
            "stopping": bool(live and not live.done and live.stopping)}


def running_chat_ids(db, user_id: int) -> set[int]:
    """Chat IDs owned by ``user_id`` that currently have an active Pandora run."""
    active: set[int] = set()
    finished_here: set[int] = set()
    with _LOCK:
        _sweep()
        for cid, run in _RUNS.items():
            if run.user_id != user_id:
                continue
            if not run.done:
                active.add(int(cid))
            else:
                finished_here.add(int(cid))
    try:
        ensure_schema(db)
        rows = db.execute(
            "SELECT DISTINCT chat_id, started_at FROM phonos_agent_runs "
            "WHERE user_id = %s AND status = 'running'",
            (int(user_id),),
        ).fetchall()
        for raw in rows:
            item = as_dict(raw) or {}
            cid = item.get("chat_id")
            if cid is None:
                continue
            cid_int = int(cid)
            if cid_int in finished_here:
                continue
            if _age_s(item.get("started_at")) <= STALE_AFTER_S:
                active.add(cid_int)
    except Exception:  # noqa: BLE001 - best-effort status hint
        pass
    return active
