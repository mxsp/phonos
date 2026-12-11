"""Which server process runs a piece of in-process work, so a restart can find what it cut off.

Built-in model jobs (``helpers/inprocess_runner``) and Copilot background runs (``agent/bgruns``)
run in threads of the server process. When that process stops, the threads die with it and the
database keeps saying "processing"/"running". Each such piece of work therefore *claims* a row
here with its owner, ``host:pid/image:start`` of the process running it, and releases it when it ends.
At startup :mod:`helpers.startup_recovery` treats a claim whose owner process is gone as cut off.

Liveness is only judged on the same host: a claim from another host (several servers on one
PostgreSQL database) is never treated as dead. On Linux the process start time from ``/proc``
guards against a reused pid; without ``/proc`` only this process counts as alive. The in-app restart
(``helpers/restart``) re-executes the server under the same pid *and* start time, so ``image``, a random id
that does not survive exec, tells the running server from the one it replaced.
"""
from __future__ import annotations

import logging
import os
import socket
import sys
import uuid

logger = logging.getLogger(__name__)

TABLE = "phonos_process_claims"
INPROCESS_JOB = "inprocess_job"  # a built-in model job run by helpers/inprocess_runner
AGENT_RUN = "agent_run"  # a Copilot background run (agent/bgruns), ref = phonos_agent_runs.id
_DDL = (f"CREATE TABLE IF NOT EXISTS {TABLE} (kind TEXT NOT NULL, ref TEXT NOT NULL, owner TEXT NOT NULL, "
        "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (kind, ref))")


# Kept on ``sys`` so that a second copy of this module in the same process agrees on it.
if not hasattr(sys, "_phonos_process_image"):
    sys._phonos_process_image = uuid.uuid4().hex[:8]
IMAGE = sys._phonos_process_image


def _start_ticks(pid: int | str) -> str | None:
    """The process start time (clock ticks since boot) from /proc, or None when unknown."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as handle:
            stat = handle.read()
        # comm (field 2) may hold spaces and parentheses: fields after the last ')' are plain.
        return stat.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def owner_token() -> str:
    """``host:pid/image:start`` of the calling process (computed per call: gunicorn forks workers)."""
    pid = os.getpid()
    return f"{socket.gethostname()}:{pid}/{IMAGE}:{_start_ticks(pid) or '0'}"


def owner_alive(owner: str) -> bool:
    """Whether the process named by ``owner`` may still be running (unknown counts as alive)."""
    parts = str(owner or "").rsplit(":", 2)
    if len(parts) != 3:
        return True  # not ours to judge
    host, pid, start = parts
    if host != socket.gethostname():
        return True
    if owner == owner_token():
        return True
    pid = pid.partition("/")[0]
    if pid == str(os.getpid()):
        return False  # this pid, but not this program image: the server this one replaced
    if not os.path.isdir("/proc"):
        return False  # no way to check another process here; at startup it is a previous one
    current = _start_ticks(pid)
    return current is not None and current == start


def ensure_table(db) -> None:
    db.execute(_DDL)


def claim(db, kind: str, ref) -> None:
    """Record that this process runs ``kind``/``ref`` (best effort, never raises)."""
    try:
        ensure_table(db)
        db.execute(f"DELETE FROM {TABLE} WHERE kind = %s AND ref = %s", (kind, str(ref)))
        db.execute(f"INSERT INTO {TABLE} (kind, ref, owner) VALUES (%s, %s, %s)", (kind, str(ref), owner_token()))
        db.commit()
    except Exception:  # noqa: BLE001 - tracking must never break the work itself
        logger.debug("Could not claim %s %s", kind, ref, exc_info=True)
        _rollback(db)


def release(db, kind: str, ref) -> None:
    try:
        ensure_table(db)
        db.execute(f"DELETE FROM {TABLE} WHERE kind = %s AND ref = %s", (kind, str(ref)))
        db.commit()
    except Exception:  # noqa: BLE001
        logger.debug("Could not release %s %s", kind, ref, exc_info=True)
        _rollback(db)


def claims(db, kind: str) -> dict[str, str]:
    """``ref -> owner`` of every open claim of ``kind``."""
    ensure_table(db)
    rows = db.execute(f"SELECT ref, owner FROM {TABLE} WHERE kind = %s", (kind,)).fetchall()
    return {str(row["ref"]): str(row["owner"]) for row in rows}


def _rollback(db) -> None:
    try:
        db.rollback()
    except Exception:  # noqa: BLE001
        pass
