"""SQLite state: client API keys and jobs. One file, WAL mode, safe across threads."""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    max_concurrent INTEGER NOT NULL DEFAULT 2,
    budget_usd REAL NOT NULL DEFAULT 0,      -- 0 = no budget left / disabled
    spent_usd REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    key_id TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,                     -- queued|booting|running|done|failed
    input_json TEXT,                          -- deleted when the job finishes (kept for spot retries)
    result_pubkey TEXT NOT NULL,
    result_envelope TEXT,                     -- ciphertext only
    error TEXT,
    agent_token_hash TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    vm_id TEXT,
    vm_region TEXT,
    vm_platform TEXT,
    price_per_hour REAL,
    vm_started_at REAL,
    last_heartbeat REAL,
    cost_usd REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
"""

ACTIVE = ("queued", "booting", "running")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    def __init__(self, path: str):
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def _q(self, sql: str, params: tuple = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    # ------------------------------------------------------------------ api keys
    def create_key(self, name: str, budget_usd: float, max_concurrent: int = 2) -> str:
        token = "pmb_" + secrets.token_urlsafe(32)
        self._q("INSERT INTO api_keys (id,name,key_hash,max_concurrent,budget_usd,created_at) VALUES (?,?,?,?,?,?)",
                ("k-" + uuid.uuid4().hex[:10], name[:80], _hash(token), max_concurrent, budget_usd, time.time()))
        return token

    def key_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        rows = self._q("SELECT * FROM api_keys WHERE key_hash=? AND revoked=0", (_hash(token or ""),))
        return dict(rows[0]) if rows else None

    def list_keys(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT id,name,max_concurrent,budget_usd,spent_usd,revoked FROM api_keys")]

    def revoke_key(self, key_id: str) -> None:
        self._q("UPDATE api_keys SET revoked=1 WHERE id=?", (key_id,))

    def add_spend(self, key_id: str, usd: float) -> None:
        self._q("UPDATE api_keys SET spent_usd=spent_usd+? WHERE id=?", (usd, key_id))

    # ------------------------------------------------------------------ jobs
    def create_job(self, key_id: str, model: str, payload: Any, result_pubkey: str) -> str:
        jid = uuid.uuid4().hex
        now = time.time()
        self._q("INSERT INTO jobs (id,key_id,model,status,input_json,result_pubkey,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)", (jid, key_id, model, "queued", json.dumps(payload), result_pubkey, now, now))
        return jid

    def get(self, jid: str) -> Optional[Dict[str, Any]]:
        rows = self._q("SELECT * FROM jobs WHERE id=?", (jid,))
        return dict(rows[0]) if rows else None

    def update(self, jid: str, **fields) -> None:
        fields["updated_at"] = time.time()
        cols = ",".join(f"{k}=?" for k in fields)
        self._q(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), jid))

    def jobs_with_status(self, *statuses: str) -> List[Dict[str, Any]]:
        marks = ",".join("?" * len(statuses))
        return [dict(r) for r in self._q(f"SELECT * FROM jobs WHERE status IN ({marks}) ORDER BY created_at", statuses)]

    def active_count(self, key_id: Optional[str] = None) -> int:
        sql = "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','booting','running')"
        rows = self._q(sql + " AND key_id=?", (key_id,)) if key_id else self._q(sql)
        return int(rows[0][0])

    def vm_count(self) -> int:
        return int(self._q("SELECT COUNT(*) FROM jobs WHERE vm_id IS NOT NULL AND status IN ('booting','running')")[0][0])

    def issue_agent_token(self, jid: str) -> str:
        token = secrets.token_urlsafe(32)
        self.update(jid, agent_token_hash=_hash(token))
        return token

    def check_agent_token(self, jid: str, token: str) -> Optional[Dict[str, Any]]:
        job = self.get(jid)
        if not job or not job.get("agent_token_hash") or not token:
            return None
        return job if secrets.compare_digest(job["agent_token_hash"], _hash(token)) else None

    def purge_finished(self, older_than_s: float) -> int:
        """Drop finished jobs (and their ciphertext) after the retention window."""
        cutoff = time.time() - older_than_s
        with self._lock:
            cur = self._db.execute("DELETE FROM jobs WHERE status IN ('done','failed') AND updated_at<?", (cutoff,))
            return cur.rowcount
