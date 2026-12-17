"""Comprehensive unit tests for FyreFly Cloud GPU P0/P1 hardening fixes.

Covers:
  1. Synchronous forwarder startup before startup_recovery & port churn elimination.
  2. inprocess_runner.wait_for_endpoint() alias resolution & active forwarder healing.
  3. _model_names() alias/Library-card resolution & explicit X-Phonos-* header attribution/quotas.
  4. Leaked model_ondemand_activity counter, dead-PID leases, startup reconciliation, & auto-dynamic preservation.
  5. CellGemma app-context dynamic_timeout, cold-start floors (>= 2700s), & terminal progress/retry cleanup.
  6. Relay forwarder-kill race (_save_vms before clearing deployment), cloud_health.heal() lock & partial-error guard,
     and HF_GATED precheck in cloud_pool.eligible().
  7. _forward_handler() resilience: 429 retry + Retry-After + Idempotency-Key, bounded transient URLError retries,
     client disconnect detection, chunked transfer-encoding decoding, & 300s response-write timeout.
  8. Redis job-update listener exponential-backoff reconnect loop.
  9. backend_router.offered() 20s negative response caching.
 10. Custom endpoint runner, worker retries, OpenFold3 dual score extraction & no ReadTimeout retry,
     Boltz-2 no non-NVIDIA 504 retry + container nested-dict MSA & ligand-keyed affinities,
     AlphaFold2-RE local retries, & cloud_pool.DEFAULTS["max_parallel_per_model"] == 1.
"""
from __future__ import annotations

import http.server
import importlib.util
import io
import json
import os
import socket
import sqlite3
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

import pytest
import redis
import requests


# --------------------------------------------------------------------------- shared lightweight DB fixture
class _MemDB:
    """In-memory SQLite DB with PostgreSQL-compatible %s placeholders & dict-like rows."""

    def __init__(self, with_progress: bool = True):
        from phonos_app.helpers.database import SQLiteCompatCursor

        self._cursor = SQLiteCompatCursor
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "CREATE TABLE lab_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT, updated_at TEXT)"
        )
        progress_col = ", progress TEXT" if with_progress else ""
        self.conn.execute(
            "CREATE TABLE jobs ("
            "job_id TEXT PRIMARY KEY, project_id INTEGER, creator_id INTEGER, pipeline_id INTEGER, pipeline_stage TEXT, "
            "model TEXT, sequence TEXT, status TEXT, message TEXT, policy TEXT, execution_time REAL, "
            "output_file TEXT, output_file_size INTEGER, output_display_name TEXT, metadata TEXT, "
            f"created_at TEXT, updated_at TEXT{progress_col})"
        )
        self.conn.execute(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, storage_used INTEGER DEFAULT 0, storage_quota INTEGER DEFAULT 1000000000)"
        )
        self.conn.execute("INSERT INTO users (id, username) VALUES (10, 'tester')")
        self.conn.execute(
            "CREATE TABLE project_assignments (project_id INTEGER, user_id INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE job_logs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, status TEXT, message TEXT, "
            "created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
        )
        self.conn.execute(
            "CREATE TABLE projects (id INTEGER PRIMARY KEY, team_id INTEGER DEFAULT 1, organization_id INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE user_models ("
            "id INTEGER PRIMARY KEY, user_id INTEGER, model_id TEXT, model_name TEXT, "
            "worker_endpoint_url TEXT, is_active INTEGER DEFAULT 1, is_public INTEGER DEFAULT 1)"
        )
        self.conn.commit()

    def execute(self, sql: str, params=None):
        return self._cursor(self.conn.cursor()).execute(sql, params)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_fake_app(db):
    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    return types.SimpleNamespace(app_context=lambda: _Ctx(), _db=db)


# ===========================================================================
# 1. Forwarder startup ordering & port churn elimination
# ===========================================================================
def test_start_job_update_listener_ensures_forwarders_before_startup_recovery(monkeypatch):
    import sys as _sys
    from phonos_app import database_updater
    from phonos_app.helpers import fyrefly_cloud_client as fcc
    from phonos_app.helpers import remote_links, startup_recovery

    events: List[str] = []
    db = _MemDB()
    fake_app = _make_fake_app(db)

    app_mod = _sys.modules["phonos_app.app"]
    monkeypatch.setattr(app_mod, "app", fake_app)
    monkeypatch.setattr("phonos_app.helpers.database.get_db", lambda: db)
    monkeypatch.setattr(remote_links, "ensure", lambda _db: events.append("remote_links.ensure"))
    monkeypatch.setattr(fcc, "ensure_forwarders", lambda _db: events.append("fcc.ensure_forwarders"))
    monkeypatch.setattr(
        startup_recovery,
        "recover_interrupted_work",
        lambda _app: events.append("startup_recovery.recover") or {"jobs": [], "agent_runs": []},
    )
    monkeypatch.setattr(database_updater, "start_timeout_monitor", lambda: events.append("timeout_monitor"))
    monkeypatch.setattr("phonos_app.helpers.autostart.start_in_background", lambda _app: None)

    class _DummyThread:
        def __init__(self, target=None, daemon=None, **_kw):
            self.target = target

        def start(self):
            events.append("listener_thread.start")

    monkeypatch.setattr(database_updater.threading, "Thread", _DummyThread)
    database_updater.start_job_update_listener()

    assert "remote_links.ensure" in events
    assert "fcc.ensure_forwarders" in events
    assert "startup_recovery.recover" in events
    assert events.index("remote_links.ensure") < events.index("startup_recovery.recover")
    assert events.index("fcc.ensure_forwarders") < events.index("startup_recovery.recover")


def test_fyrefly_url_always_starts_forwarder_even_with_existing_deployment(monkeypatch):
    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import fyrefly_cloud_client as fcc
    from phonos_app.helpers import model_deploy as dep
    from phonos_app.helpers import remote_workers as rw

    db = _MemDB()
    monkeypatch.setattr(fcc, "connected", lambda _db: True)
    monkeypatch.setattr(fcc, "settings", lambda _db: {"url": "http://relay.local:8448"})
    monkeypatch.setattr(fcc, "_key", lambda _db: "ffc_test_key")

    existing_port = _free_port()
    dep._save_deployment(
        db,
        "boltz2",
        {
            "target": fcc.TARGET_ID,
            "status": "running",
            "forward_port": existing_port,
            "url": f"http://127.0.0.1:{existing_port}/biology/mit/boltz2/predict",
        },
    )

    started: List[tuple] = []

    def fake_start(mid, url, key, port=0):
        started.append((mid, url, key, port))
        return port or _free_port()

    monkeypatch.setattr(fcc, "_start_forwarder", fake_start)
    out_url = br.fyrefly_url(db, "boltz2")
    assert started == [("boltz2", "http://relay.local:8448", "ffc_test_key", existing_port)]
    assert out_url == f"http://127.0.0.1:{existing_port}/biology/mit/boltz2/predict"
    assert rw._get(db, br.ROUTES_KEY, {}).get("boltz2") == existing_port

    # If the recorded port raises OSError (in use), fall back to port=0 and sync both ROUTES_KEY & deployment.
    fallback_port = _free_port()
    calls = []

    def flaky_start(mid, url, key, port=0):
        calls.append(port)
        if port == existing_port:
            raise OSError("Address already in use")
        return fallback_port

    monkeypatch.setattr(fcc, "_start_forwarder", flaky_start)
    out_url2 = br.fyrefly_url(db, "boltz2")
    assert calls == [existing_port, 0]
    assert f":{fallback_port}/" in out_url2
    assert rw._get(db, br.ROUTES_KEY, {}).get("boltz2") == fallback_port
    assert dep.list_deployments(db)["boltz2"]["forward_port"] == fallback_port


def test_ensure_forwarders_deduplicates_prefers_deployment_port_and_syncs_routes(monkeypatch):
    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import fyrefly_cloud_client as fcc
    from phonos_app.helpers import model_deploy as dep
    from phonos_app.helpers import remote_workers as rw

    db = _MemDB()
    monkeypatch.setattr(fcc, "connected", lambda _db: True)
    monkeypatch.setattr(fcc, "settings", lambda _db: {"url": "http://relay.local:8448"})
    monkeypatch.setattr(fcc, "_key", lambda _db: "ffc_key")

    dep_port = _free_port()
    stale_route_port = _free_port()
    dyn_port = _free_port()

    # boltz2 has BOTH a model_deployments entry AND a conflicting ROUTES_KEY entry;
    # omegafold has only a ROUTES_KEY entry + dynamic mode.
    dep._save_deployment(db, "boltz2", {"target": fcc.TARGET_ID, "status": "running", "forward_port": dep_port})
    rw._set(db, br.ROUTES_KEY, {"boltz2": stale_route_port, "omegafold": dyn_port})
    br.set_fyrefly_mode(db, "omegafold", "dynamic")

    calls: List[tuple] = []

    def fake_start(mid, url, key, port=0):
        calls.append((mid, port))
        return port

    monkeypatch.setattr(fcc, "_start_forwarder", fake_start)
    fcc.ensure_forwarders(db)

    # Exactly ONE call per model_id; boltz2 uses authoritative dep_port (not stale_route_port)
    assert dict(calls) == {"boltz2": dep_port, "omegafold": dyn_port}
    assert len(calls) == 2
    assert rw._get(db, br.ROUTES_KEY, {})["boltz2"] == dep_port


# ===========================================================================
# 2. inprocess_runner.wait_for_endpoint() alias resolution & active healing
# ===========================================================================
def test_wait_for_endpoint_resolves_builtin_alias_keys(monkeypatch):
    from phonos_app.helpers import inprocess_runner as runner
    from production import nim_endpoints

    # Verify all required built-in alias mappings resolve to their catalog + builtin_ids
    for alias, expected_members in (
        ("type-9", {"type-9", "boltz2", "boltz2-enhanced"}),
        ("type-2", {"type-2", "alphafold2", "alphafold2-re", "alphafold2-re-multimer"}),
        ("type-3", {"type-3", "diffdock", "diffdock-re"}),
        ("type-0", {"type-0", "esmfold", "esmfold-re"}),
        ("type-4", {"type-4", "proteinmpnn", "proteinmpnn-re"}),
        ("type-12", {"type-12", "rfdiffusion"}),
    ):
        assert expected_members.issubset(set(runner._endpoint_candidate_ids(alias)))

    # Override keyed by "type-9" while caller passes "boltz2" (or vice versa): must probe the dead port and fail
    closed_port = _free_port()
    monkeypatch.setattr(
        nim_endpoints,
        "_load",
        lambda: ({"type-9": f"http://127.0.0.1:{closed_port}/biology/mit/boltz2/predict"}, ""),
    )
    nim_endpoints.reset_cache()
    monkeypatch.setattr(runner, "_heal_fyrefly_forwarders", lambda app=None: None)
    monkeypatch.setattr(runner, "_redis", lambda: None)

    # Must NOT return True in 0ms; it must probe 127.0.0.1:closed_port and return False on short timeout
    ok = runner.wait_for_endpoint("boltz2", "job-alias-1", timeout=0.15)
    assert ok is False

    # And when caller passes "type-9" while override is keyed by "boltz2", same behavior!
    monkeypatch.setattr(
        nim_endpoints,
        "_load",
        lambda: ({"boltz2": f"http://127.0.0.1:{closed_port}/biology/mit/boltz2/predict"}, ""),
    )
    nim_endpoints.reset_cache()
    ok2 = runner.wait_for_endpoint("type-9", "job-alias-2", timeout=0.15)
    assert ok2 is False


def test_wait_for_endpoint_heals_refused_fyrefly_forwarder_immediately(monkeypatch):
    from phonos_app.helpers import fyrefly_cloud_client as fcc
    from phonos_app.helpers import inprocess_runner as runner
    from production import nim_endpoints

    port = _free_port()
    db = _MemDB()
    fake_app = _make_fake_app(db)

    monkeypatch.setattr(
        nim_endpoints,
        "_load",
        lambda: ({"type-9": f"http://127.0.0.1:{port}/biology/mit/boltz2/predict"}, ""),
    )
    nim_endpoints.reset_cache()
    monkeypatch.setattr("phonos_app.helpers.database.get_db", lambda: db)

    bound_sock = []
    healed = []

    def fake_ensure(_db):
        healed.append(True)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", port))
        srv.listen(4)
        bound_sock.append(srv)

    monkeypatch.setattr(fcc, "ensure_forwarders", fake_ensure)
    try:
        assert runner.wait_for_endpoint("type-9", "job-heal-1", timeout=2.0, app=fake_app) is True
        assert healed == [True]
    finally:
        for s in bound_sock:
            s.close()


# ===========================================================================
# 3. _model_names(), jobs_tick(), explicit X-Phonos-* headers & loopback-only propagation
# ===========================================================================
def test_model_names_includes_builtin_ids_and_library_user_models():
    from phonos_app.helpers import fyrefly_cloud_client as fcc
    from phonos_app.helpers import remote_workers as rw

    db = _MemDB()
    rw._set(db, "model_custom_ids", {"boltz2": {"id": 42, "owner": 1}, "omegafold": {"id": 77, "owner": 1}})
    db.execute(
        "INSERT INTO user_models (id, user_id, model_id, model_name, worker_endpoint_url, is_active) "
        "VALUES (%s, %s, %s, %s, %s, 1)",
        (88, 1, "omegafold-card", "OmegaFold (FyreFly Cloud)", "http://127.0.0.1:47105/predict"),
    )
    db.execute(
        "INSERT INTO user_models (id, user_id, model_id, model_name, worker_endpoint_url, is_active) "
        "VALUES (%s, %s, %s, %s, %s, 1)",
        (99, 1, "chai1-lib", "Chai-1 (FyreFly Cloud)", "http://127.0.0.1:47106/biology/chai/predict"),
    )
    db.commit()

    b_names = set(fcc._model_names("boltz2", db=db))
    assert {"boltz2", "type-9", "boltz2-enhanced", "user-model-42"}.issubset(b_names)

    af_names = set(fcc._model_names("alphafold2", db=db))
    assert {"alphafold2", "type-2", "alphafold2-re", "alphafold2-re-multimer"}.issubset(af_names)

    rf_names = set(fcc._model_names("rfdiffusion", db=db))
    assert {"rfdiffusion", "type-12"}.issubset(rf_names)

    of_names = set(fcc._model_names("omegafold", db=db))
    assert {"omegafold", "user-model-77", "user-model-88", "omegafold-card"}.issubset(of_names)

    chai_names = set(fcc._model_names("chai1", db=db))
    assert {"chai1", "user-model-99", "chai1-lib"}.issubset(chai_names)


def test_jobs_tick_warms_gpu_for_type9_and_library_user_model_jobs(monkeypatch):
    from phonos_app.helpers import fyrefly_cloud_client as fcc
    from phonos_app.helpers import remote_workers as rw

    db = _MemDB()
    rw._set(db, "model_custom_ids", {"omegafold": {"id": 55, "owner": 1}})
    now_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    db.execute(
        "INSERT INTO jobs (job_id, project_id, creator_id, model, status, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        ("j-b2", 1, 10, "type-9", "submitted", now_ts),
    )
    db.execute(
        "INSERT INTO jobs (job_id, project_id, creator_id, model, status, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        ("j-of", 1, 10, "user-model-55", "submitted", now_ts),
    )
    db.commit()

    monkeypatch.setattr(fcc, "connected", lambda _db: True)
    monkeypatch.setattr(fcc, "cloud_models", lambda _db: ["boltz2", "omegafold"])
    monkeypatch.setattr(fcc, "may_autostart", lambda _db, uid, mid: True)
    monkeypatch.setattr("phonos_app.helpers.database.get_db", lambda: db)
    fcc._SEEN_JOBS.clear()
    warmed: List[str] = []
    monkeypatch.setattr(fcc, "prewarm", lambda _db, mid: warmed.append(mid) or True)
    res = fcc.jobs_tick(_make_fake_app(db))
    assert "boltz2" in warmed and "boltz2" in res
    assert "omegafold" in warmed and "omegafold" in res


def test_forward_handler_uses_explicit_phonos_headers_under_multi_user_concurrency_and_strips_them(monkeypatch):
    from phonos_app.helpers import fyrefly_cloud_client as fcc

    db = _MemDB()
    # Two different users concurrently running type-9 jobs -> _attribute() alone would return {}!
    db.execute(
        "INSERT INTO jobs (job_id, project_id, creator_id, model, status, updated_at) VALUES (%s,%s,%s,%s,%s,%s)",
        ("job-u1", 11, 101, "type-9", "processing", "2026-12-14 08:00:00"),
    )
    db.execute(
        "INSERT INTO jobs (job_id, project_id, creator_id, model, status, updated_at) VALUES (%s,%s,%s,%s,%s,%s)",
        ("job-u2", 22, 202, "type-9", "processing", "2026-12-14 08:00:01"),
    )
    db.commit()

    fake_app = _make_fake_app(db)
    monkeypatch.setattr(fcc, "_app", lambda: fake_app)
    monkeypatch.setattr("phonos_app.helpers.database.get_db", lambda: db)
    # Without headers, _attribute returns {} because 2 users are concurrent
    assert fcc._attribute("boltz2") == {}

    # Set quota so user 101 is over budget while user 202 is allowed
    fcc.save_limits(db, {"users": {"101": 1.00, "202": 50.00}})
    fcc._ensure(db)
    day = time.strftime("%Y-%m-%d", time.gmtime())
    db.execute(
        "INSERT INTO ffc_client_usage (id, at, day, model, user_id, project_id, job_id, gpu_seconds, cost_usd, status, region) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        ("u1-prior", time.time(), day, "boltz2", 101, 11, "job-old", 10.0, 2.50, 200, "eu"),
    )
    db.commit()

    # Deny autostart for user 202 to verify X-FFC-No-Start uses explicit user_id
    monkeypatch.setattr(fcc, "_may_autostart_now", lambda uid, mid: uid != 202)

    captured: List[Dict[str, str]] = []
    booked: List[tuple] = []
    monkeypatch.setattr(fcc, "_book", lambda mid, who, status, rhead: booked.append((mid, dict(who), status)))

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    relay_url = f"http://127.0.0.1:{srv.getsockname()[1]}"
    stop_srv = threading.Event()

    def _serve_relay():
        while not stop_srv.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                break
            try:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
                hdrs = {}
                for ln in head.split("\r\n")[1:]:
                    k, _, v = ln.partition(":")
                    hdrs[k.strip().lower()] = v.strip()
                captured.append(hdrs)
                body = json.dumps({"ok": True}).encode()
                c.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-FFC-Cost-USD: 0.12\r\n"
                    b"Connection: close\r\n" + f"Content-Length: {len(body)}\r\n\r\n".encode() + body
                )
            finally:
                c.close()

    threading.Thread(target=_serve_relay, daemon=True).start()
    try:
        port = fcc._start_forwarder("boltz2", relay_url, "secret_key", 0)
        # 1) User 101 over quota -> blocked with 402 even with concurrent user 202!
        req1 = urllib.request.Request(
            f"http://127.0.0.1:{port}/predict",
            data=b'{"x":1}',
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Phonos-Job-Id": "job-u1",
                "X-Phonos-User-Id": "101",
                "X-Phonos-Project-Id": "11",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(req1, timeout=5)
        assert ei.value.code == 402
        assert len(captured) == 0

        # 2) User 202 allowed -> succeeds, gets X-FFC-Client-Tag=u202/p22 & X-FFC-No-Start=1,
        #    and ALL X-Phonos-* headers are stripped before reaching the relay!
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/predict",
            data=b'{"x":2}',
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Phonos-Job-Id": "job-u2",
                "X-Phonos-User-Id": "202",
                "X-Phonos-Project-Id": "22",
            },
        )
        with urllib.request.urlopen(req2, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read()) == {"ok": True}

        assert len(captured) == 1
        hdrs = captured[0]
        assert hdrs.get("x-ffc-client-tag") == "u202/p22"
        assert hdrs.get("x-ffc-no-start") == "1"
        assert not any(k.startswith("x-phonos-") for k in hdrs)
        assert booked == [("boltz2", {"job_id": "job-u2", "user_id": 202, "project_id": 22}, 200)]
    finally:
        fcc._stop_forwarder("boltz2")
        stop_srv.set()
        srv.close()


def test_loopback_only_job_context_headers_propagation():
    from phonos_app.helpers import custom_endpoint_runner as cer
    from production import nim_endpoints

    try:
        nim_endpoints.set_job_context(job_id="j-77", user_id=5, project_id=9)
        local_hdrs = nim_endpoints.job_context_headers("http://127.0.0.1:47101/predict")
        assert local_hdrs == {
            "X-Phonos-Job-Id": "j-77",
            "X-Phonos-User-Id": "5",
            "X-Phonos-Project-Id": "9",
        }
        assert nim_endpoints.job_context_headers("https://health.api.nvidia.com/v1/biology/mit/boltz2/predict") == {}
        assert nim_endpoints.job_context_headers("https://external.example.com/predict") == {}
    finally:
        nim_endpoints.set_job_context(None)

    # custom_endpoint_runner.build_upstream_request attaches X-Phonos-* & Idempotency-Key ONLY for forwarder URLs
    fwd_model = {
        "id": 10,
        "model_id": "omegafold",
        "worker_endpoint_url": "http://127.0.0.1:47110/predict",
        "auth_type": "none",
    }
    _, fwd_hdrs, _ = cer.build_upstream_request(fwd_model, {"sequence": "ACDE"}, job_id="job-c1", user_id=7, project_id=3)
    assert fwd_hdrs["X-Phonos-Job-Id"] == "job-c1"
    assert fwd_hdrs["X-Phonos-User-Id"] == "7"
    assert fwd_hdrs["X-Phonos-Project-Id"] == "3"
    assert fwd_hdrs["Idempotency-Key"].startswith("byom-job-c1-")

    ext_model = dict(fwd_model, worker_endpoint_url="https://api.example.com/predict")
    _, ext_hdrs, _ = cer.build_upstream_request(ext_model, {"sequence": "ACDE"}, job_id="job-c2", user_id=7, project_id=3)
    assert not any(k.startswith("X-Phonos-") for k in ext_hdrs)
    assert "Idempotency-Key" not in ext_hdrs


# ===========================================================================
# 4. Leaked model_ondemand_activity counter & ondemand <-> fyrefly-cloud
# ===========================================================================
def test_ondemand_note_skips_fyrefly_cloud_and_inprocess_runner_skips_it(monkeypatch):
    from phonos_app.helpers import inprocess_runner as runner
    from phonos_app.helpers import ondemand
    from phonos_app.helpers import remote_workers as rw

    db = _MemDB()
    rw._set(
        db,
        ondemand.SETTINGS_KEY,
        {"models": {"boltz2": {"target": "fyrefly-cloud", "idle_minutes": 10}}},
    )

    # Direct note() must refuse to increment running for fyrefly-cloud
    ondemand.note(db, "boltz2", "start", lease_id="j1")
    act = rw._get(db, ondemand.ACTIVITY_KEY, {})
    assert act.get("boltz2", {}).get("running", 0) == 0

    # inprocess_runner.run_job() must NOT call ondemand.note when target == "fyrefly-cloud"
    note_calls: List[tuple] = []
    monkeypatch.setattr(ondemand, "note", lambda _db, mid, what, **kw: note_calls.append((mid, what)))
    monkeypatch.setattr("phonos_app.helpers.database.get_db", lambda: db)
    monkeypatch.setattr(runner, "_redis", lambda: None)
    monkeypatch.setattr(runner, "wait_for_endpoint", lambda *a, **kw: True)
    monkeypatch.setattr(runner, "_call_worker", lambda model_type, job, wid: {"status": "completed", "result_data": {}})
    monkeypatch.setattr("phonos_app.helpers.listeners.handle_job_status_update", lambda *a, **kw: None)
    monkeypatch.setattr("phonos_app.helpers.process_claims.claim", lambda *a, **kw: None)
    monkeypatch.setattr("phonos_app.helpers.process_claims.release", lambda *a, **kw: None)

    fake_app = _make_fake_app(db)
    runner.run_job(fake_app, {"job_id": "j-od-1", "model": "type-9", "creator_id": 1, "project_id": 1})
    assert note_calls == []


def test_ondemand_dead_pid_lease_self_heals_in_tick_and_waiting_overview(monkeypatch):
    from phonos_app.helpers import model_deploy as dep
    from phonos_app.helpers import ondemand
    from phonos_app.helpers import remote_workers as rw

    db = _MemDB()
    rw._set(
        db,
        ondemand.SETTINGS_KEY,
        {"models": {"esm2": {"target": "local", "idle_minutes": 10}}},
    )
    # Seed a leaked lease from a dead PID (99999999) plus an old last timestamp
    dead_pid = 99999999
    monkeypatch.setattr(ondemand, "_pid_alive", lambda pid: pid != dead_pid)
    rw._set(
        db,
        ondemand.ACTIVITY_KEY,
        {
            "esm2": {
                "running": 1,
                "last": time.time() - 3600,
                "leases": {"dead-job": {"at": time.time() - 3600, "pid": dead_pid}},
            }
        },
    )

    # waiting_overview self-heals dead-PID lease to 0
    monkeypatch.setattr(dep, "list_deployments", lambda _db: {"esm2": {"status": "running", "target": "local"}})
    monkeypatch.setattr(ondemand, "state", lambda _db, mid: "running")
    monkeypatch.setattr("phonos_app.helpers.database.get_db", lambda: db)
    w = ondemand.waiting_overview(db)
    esm_row = next(r for r in w["models"] if r["id"] == "esm2")
    assert esm_row["running_jobs"] == 0

    # tick() stops the idle local container because the dead lease was pruned
    stopped: List[tuple] = []
    monkeypatch.setattr(dep, "container_action", lambda _db, mid, act: stopped.append((mid, act)) or "ok")
    actions = ondemand.tick(_make_fake_app(db))
    assert ("esm2", "stop") in stopped
    assert "esm2" in actions


def test_ondemand_reconcile_on_startup_clears_leaked_counters_via_startup_recovery(monkeypatch):
    from phonos_app.helpers import ondemand, startup_recovery
    from phonos_app.helpers import remote_workers as rw

    db = _MemDB()
    rw._set(
        db,
        ondemand.SETTINGS_KEY,
        {
            "models": {
                "boltz2": {"target": "fyrefly-cloud", "idle_minutes": 10},
                "esm2": {"target": "local", "idle_minutes": 10},
            }
        },
    )
    rw._set(
        db,
        ondemand.ACTIVITY_KEY,
        {
            "boltz2": {"running": 9, "last": time.time() - 100},
            "esm2": {
                "running": 3,
                "last": time.time() - 100,
                "leases": {"old-1": {"at": time.time() - 100, "pid": 99999999}},
            },
        },
    )

    fake_app = _make_fake_app(db)
    monkeypatch.setattr("phonos_app.helpers.database.get_db", lambda: db)
    monkeypatch.setattr(startup_recovery, "recover_jobs", lambda _app: [])
    monkeypatch.setattr(startup_recovery, "recover_agent_runs", lambda _app: [])

    res = startup_recovery.recover_interrupted_work(fake_app)
    assert res == {"jobs": [], "agent_runs": []}  # exact return contract preserved
    act = rw._get(db, ondemand.ACTIVITY_KEY, {})
    assert act["boltz2"]["running"] == 0
    assert act["esm2"]["running"] == 0
    assert act["esm2"].get("leases", {}) == {}


def test_ondemand_save_settings_preserves_untouched_auto_dynamic_models(monkeypatch):
    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import fyrefly_cloud_client as fcc
    from phonos_app.helpers import model_deploy as dep
    from phonos_app.helpers import ondemand

    db = _MemDB()
    monkeypatch.setattr(dep, "list_targets", lambda _db: [dict(dep.LOCAL_TARGET)])
    monkeypatch.setattr(fcc, "connected", lambda _db: True)
    monkeypatch.setattr(br, "apply", lambda _db: {})

    # boltz2 was put into dynamic mode automatically by backend_router (e.g. boot_on_job)
    br.set_fyrefly_mode(db, "boltz2", "dynamic")
    # Admin saves an unrelated ondemand rule for esm2 (local) -> must NOT clobber boltz2's dynamic mode!
    ondemand.save_settings(db, {"models": {"esm2": {"target": "local", "idle_minutes": 15}}})
    assert br.settings(db)["fyrefly"].get("boltz2", {}).get("mode") == "dynamic"

    # Admin enables ondemand for omegafold on fyrefly-cloud, then explicitly removes it (None) -> omegafold cleared, boltz2 kept
    ondemand.save_settings(
        db,
        {
            "models": {
                "esm2": {"target": "local", "idle_minutes": 15},
                "omegafold": {"target": "fyrefly-cloud", "idle_minutes": 10},
            }
        },
    )
    assert br.settings(db)["fyrefly"].get("omegafold", {}).get("mode") == "dynamic"
    ondemand.save_settings(
        db,
        {
            "models": {
                "esm2": {"target": "local", "idle_minutes": 15},
                "omegafold": None,
            }
        },
    )
    assert "omegafold" not in br.settings(db)["fyrefly"]
    assert br.settings(db)["fyrefly"].get("boltz2", {}).get("mode") == "dynamic"


# ===========================================================================
# 5. CellGemma app-context dynamic_timeout, cold-start floors, & terminal/retry cleanup
# ===========================================================================
def test_cellgemma_call_predict_runs_dynamic_timeout_outside_app_context_and_enforces_cold_floor(monkeypatch):
    import sys as _sys
    from phonos_app.helpers import dynamic_timeout
    from phonos_app.routes import api_cellgemma as cg

    db = _MemDB()
    fake_app = _make_fake_app(db)
    app_mod = _sys.modules["phonos_app.app"]
    monkeypatch.setattr(app_mod, "app", fake_app)
    monkeypatch.setattr(cg, "get_db", lambda: db)
    monkeypatch.setattr("phonos_app.helpers.database.get_db", lambda: db)
    monkeypatch.setattr("flask.has_app_context", lambda: False)

    seen_timeout_for: List[Dict[str, Any]] = []
    recorded: List[tuple] = []
    seen_post_timeouts: List[float] = []

    orig_timeout_for = dynamic_timeout.timeout_for

    def spy_timeout_for(_db, model, base, **kw):
        seen_timeout_for.append({"db": _db, "model": model, "base": base, **kw})
        return orig_timeout_for(_db, model, base, **kw)

    def spy_record(_db, model, seconds, ok=True, **kw):
        recorded.append((_db, model, seconds, ok))

    monkeypatch.setattr(dynamic_timeout, "timeout_for", spy_timeout_for)
    monkeypatch.setattr(dynamic_timeout, "record", spy_record)

    def fake_post_sync(url, payload, timeout, headers=None):
        seen_post_timeouts.append(timeout)
        return {"predictions": [{"y": 1}]}

    monkeypatch.setattr(cg, "_post_sync", fake_post_sync)

    # Calling outside Flask app context against a FyreFly Cloud forwarder port (127.0.0.1:47104)
    out = cg.call_predict("http://127.0.0.1:47104/predict", {"smiles": "CCO"}, db=None)
    assert out["predictions"] == [{"y": 1}]
    assert len(seen_timeout_for) == 1
    assert seen_timeout_for[0]["db"] is db
    assert seen_timeout_for[0]["cold"] is True
    assert seen_post_timeouts[0] >= 2700
    assert len(recorded) == 1 and recorded[0][0] is db and recorded[0][1] == "cellgemma"


def test_custom_endpoint_job_timeout_enforces_cold_start_floor_for_fyrefly_forwarder():
    from phonos_app.helpers import custom_endpoint_runner as cer

    # Normal external / local container model retains existing short timeout (30 * 3 = 90)
    assert cer._job_timeout_s({"worker_endpoint_url": "http://127.0.0.1:8113/predict", "estimated_runtime_seconds": 30}) == 90
    # FyreFly Cloud forwarder URL enforces cold-start floor >= 2700s
    assert cer._job_timeout_s({"worker_endpoint_url": "http://127.0.0.1:47102/predict", "estimated_runtime_seconds": 30}) >= 2700


def test_terminal_job_transitions_and_retry_clear_progress_and_execution_time(monkeypatch, tmp_path):
    from phonos_app.helpers import listeners

    db = _MemDB(with_progress=True)
    db.execute("INSERT INTO projects (id, organization_id) VALUES (1, 1)")
    progress_json = json.dumps({"label": "Starting GPU...", "pct": 45})
    for jid in ("j-fail", "j-cancel", "j-done"):
        db.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, model, status, message, policy, execution_time, progress) "
            "VALUES (%s, 1, 10, 'type-9', 'processing', 'running', 'private', 12.5, %s)",
            (jid, progress_json),
        )
    db.commit()

    fake_app = _make_fake_app(db)
    monkeypatch.setattr(listeners, "app", fake_app)
    monkeypatch.setattr(listeners, "get_db", lambda: db)
    monkeypatch.setattr(listeners, "socketio", types.SimpleNamespace(emit=lambda *a, **kw: None))
    monkeypatch.setattr(listeners, "record_job_notification", lambda *a, **kw: set())
    monkeypatch.setattr(listeners, "track_event", lambda *a, **kw: None)
    monkeypatch.setattr(listeners, "get_job_output_path", lambda *a, **kw: str(tmp_path / str(a[-1] if a else "out")))

    # 1) failed clears progress
    listeners.handle_job_status_update({"job_id": "j-fail", "status": "failed", "message": "boom"}, r=None)
    row_fail = db.execute("SELECT status, progress FROM jobs WHERE job_id = 'j-fail'").fetchone()
    assert row_fail["status"] == "failed" and row_fail["progress"] is None

    # 2) cancelled clears progress
    listeners.handle_job_status_update({"job_id": "j-cancel", "status": "cancelled", "message": "stopped"}, r=None)
    row_cancel = db.execute("SELECT status, progress FROM jobs WHERE job_id = 'j-cancel'").fetchone()
    assert row_cancel["status"] == "cancelled" and row_cancel["progress"] is None

    # 3) completed clears progress
    import base64

    os.makedirs(tmp_path / "j-done", exist_ok=True)
    listeners.handle_job_status_update(
        {
            "job_id": "j-done",
            "status": "completed",
            "message": "ok",
            "data": {
                "output_filename": "out.cif",
                "output_file_content": base64.b64encode(b"data_x\n").decode(),
            },
        },
        r=None,
    )
    row_done = db.execute("SELECT status, progress FROM jobs WHERE job_id = 'j-done'").fetchone()
    assert row_done["status"] == "completed" and row_done["progress"] is None

    # 4) retry_job resets execution_time = NULL and progress = NULL
    # Set progress back on j-fail to simulate a stale bar before retry
    db.execute(
        "UPDATE jobs SET progress = %s, execution_time = 99.5, sequence = 'MKTLLV', policy = '{}' WHERE job_id = 'j-fail'",
        (progress_json,),
    )
    db.commit()

    from phonos_app.app import app as real_app
    from phonos_app.routes import api_jobs

    monkeypatch.setattr(api_jobs, "get_db", lambda: db)
    monkeypatch.setattr(api_jobs, "get_project_assignment", lambda _db, _u, _p: "Project Manager")
    monkeypatch.setattr(api_jobs, "denied_response", lambda _db, _u, _m: None)
    monkeypatch.setattr(api_jobs, "get_safe_project_path", lambda _p, _t: str(tmp_path))
    monkeypatch.setattr(api_jobs, "get_model_state", lambda _db, _m: (True, True))
    monkeypatch.setattr(api_jobs, "get_job_branch_path", lambda *a, **kw: str(tmp_path / "j-fail"))
    monkeypatch.setattr(api_jobs, "determine_job_target_queue", lambda *a, **kw: "inprocess")
    monkeypatch.setattr("phonos_app.helpers.inprocess_runner.should_run_in_process", lambda *a, **kw: True)
    monkeypatch.setattr("phonos_app.helpers.inprocess_runner.start", lambda *a, **kw: None)
    os.makedirs(tmp_path / "j-fail", exist_ok=True)

    with real_app.test_request_context("/api/jobs/j-fail/retry", method="POST", headers={"X-CSRF-Token": "tok"}):
        from flask import session

        session["user_id"] = 10
        session["csrf_token"] = "tok"
        resp = api_jobs.retry_job("j-fail")
        if isinstance(resp, tuple):
            resp_obj, code = resp
            assert code == 200
        else:
            assert resp.status_code == 200

    row_retried = db.execute("SELECT status, execution_time, progress FROM jobs WHERE job_id = 'j-fail'").fetchone()
    assert row_retried["status"] == "submitted"
    assert row_retried["execution_time"] is None
    assert row_retried["progress"] is None


# ===========================================================================
# 6. Relay forwarder-kill race, cloud_health.heal() lock & partial-region guard, HF_GATED precheck
# ===========================================================================
def test_cloud_pool_deploy_models_saves_vms_before_clearing_deployment(monkeypatch):
    from phonos_app.helpers import cloud_pool as cp
    from phonos_app.helpers import model_deploy as dep

    db = _MemDB()
    events: List[tuple] = []

    orig_save_vms = cp._save_vms

    def spy_save_vms(_db, data):
        vm0 = data["vm-1"]
        events.append(("save_vms", dict(vm0.get("urls") or {}), dict(vm0.get("forward_ports") or {})))
        return orig_save_vms(_db, data)

    def spy_save_dep(_db, mid, val):
        events.append(("save_deployment", mid, val))

    monkeypatch.setattr(cp, "_save_vms", spy_save_vms)
    monkeypatch.setattr(dep, "_save_deployment", spy_save_dep)
    monkeypatch.setattr(dep, "get_job", lambda jid: {"state": "done", "url": "http://127.0.0.1:47123/biology/mit/boltz2/predict", "port": 8103})
    monkeypatch.setattr(
        dep,
        "list_deployments",
        lambda _db: {"boltz2": {"target": "t-1", "status": "running", "forward_port": 47123, "port": 8103, "url": "http://127.0.0.1:47123/biology/mit/boltz2/predict"}},
    )
    monkeypatch.setattr(cp, "_touch_activity", lambda *a, **kw: None)
    monkeypatch.setattr(cp, "_ledger", lambda *a, **kw: None)

    vm = {"id": "vm-1", "target_id": "t-1", "models": ["boltz2"], "deploy_jobs": {"boltz2": "dj-1"}, "forward_ports": {}, "urls": {}}
    data = {"vm-1": vm}
    cp._deploy_models(_make_fake_app(db), db, vm, data=data)

    save_vms_idx = next(i for i, e in enumerate(events) if e[0] == "save_vms")
    clear_dep_idx = next(i for i, e in enumerate(events) if e[0] == "save_deployment" and e[2] is None)
    assert save_vms_idx < clear_dep_idx
    assert events[save_vms_idx][1]["boltz2"] == "http://127.0.0.1:47123/biology/mit/boltz2/predict"
    assert events[save_vms_idx][2]["boltz2"]["forward"] == 47123


def test_cloud_health_heal_acquires_tick_lock_and_preserves_vms_in_errored_region(monkeypatch):
    from phonos_app.helpers import cloud_health as ch
    from phonos_app.helpers import cloud_pool as cp
    from phonos_app.helpers import remote_links

    db = _MemDB()
    cp._save_vms(
        db,
        {
            "vm-eu": {"id": "vm-eu", "region": "eu-north1", "state": "ready", "models": ["boltz2"], "target_id": "t1"},
            "vm-us": {"id": "vm-us", "region": "us-central1", "state": "ready", "models": ["esm2"], "target_id": "t2"},
            "vm-gone": {"id": "vm-gone", "region": "us-central1", "state": "ready", "models": ["evo2"], "target_id": "t3"},
        },
    )

    monkeypatch.setattr(remote_links, "ensure", lambda _db: None)
    ch._LAST["vm"] = 0.0

    fake_driver = types.SimpleNamespace(
        describe_vms=lambda: [
            {"region": "eu-north1", "error": "transient Nebius API error"},
            {"id": "vm-us", "region": "us-central1"},
        ]
    )
    monkeypatch.setattr(cp, "driver", lambda: fake_driver)

    # 1) When pool tick lock is already held, heal() skips VM pruning cleanly
    class _BusyLock:
        def __enter__(self):
            return False

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(cp, "_TickLock", _BusyLock)
    res_busy = ch.heal(_make_fake_app(db), db)
    assert res_busy.get("skipped") == "pool_busy"
    assert set(cp.vms(db).keys()) == {"vm-eu", "vm-us", "vm-gone"}

    # 2) When lock is free, heal() drops vm-gone (us-central1 succeeded) but KEEPS vm-eu (eu-north1 errored)!
    class _FreeLock:
        def __enter__(self):
            return True

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(cp, "_TickLock", _FreeLock)
    res = ch.heal(_make_fake_app(db), db)
    remaining_ids = set(cp.vms(db).keys())
    assert "vm-eu" in remaining_ids  # preserved because eu-north1 errored!
    assert "vm-us" in remaining_ids
    assert "vm-gone" not in remaining_ids  # genuinely gone in healthy region
    assert any("vm-gone" in a for a in res.get("actions", []))


def test_cloud_pool_eligible_excludes_hf_gated_models_without_token(monkeypatch):
    from phonos_app.helpers import cloud_pool as cp
    from phonos_app.helpers import hf_access

    db = _MemDB()
    monkeypatch.setattr(cp, "settings", lambda _db: dict(cp.DEFAULTS, enabled=True))

    monkeypatch.setattr(hf_access, "token", lambda _db: "")
    res = cp.eligible(db, "openfold3")
    assert res["ok"] is False
    assert "hugging face" in res["reason"].lower()

    monkeypatch.setattr(hf_access, "token", lambda _db: "hf_valid_token")
    res2 = cp.eligible(db, "openfold3")
    assert res2["ok"] is True and res2["reason"] == ""


# ===========================================================================
# 7. _forward_handler() resilience: 429, Idempotency-Key, transient retries, disconnect, chunked, write timeout
# ===========================================================================
def test_forward_handler_retries_429_honoring_retry_after_with_stable_idempotency_key(monkeypatch):
    from phonos_app.helpers import fyrefly_cloud_client as fcc

    monkeypatch.setattr(fcc, "_resolve_caller", lambda headers, mid: {})
    monkeypatch.setattr(fcc, "_limit_problem", lambda who: "")
    monkeypatch.setattr(fcc, "_may_autostart_now", lambda uid, mid: True)
    monkeypatch.setattr(fcc, "_sleep_or_disconnect", lambda conn, sec: sleeps.append(sec) or False)

    sleeps: List[float] = []
    seen_keys: List[str] = []
    attempts = [0]

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    relay_port = srv.getsockname()[1]
    stop_srv = threading.Event()

    def _serve_relay():
        while not stop_srv.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                break
            try:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
                hdrs = {}
                for ln in head.split("\r\n")[1:]:
                    k, _, v = ln.partition(":")
                    hdrs[k.strip().lower()] = v.strip()
                seen_keys.append(hdrs.get("idempotency-key", ""))
                attempts[0] += 1
                if attempts[0] < 3:
                    body = json.dumps({"error": "too_many_parallel"}).encode()
                    resp = (
                        b"HTTP/1.1 429 Too Many Requests\r\nRetry-After: 3\r\n"
                        b"Content-Type: application/json\r\nConnection: close\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode()
                        + body
                    )
                else:
                    body = json.dumps({"status": "ok", "tries": attempts[0]}).encode()
                    resp = (
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode()
                        + body
                    )
                c.sendall(resp)
            finally:
                c.close()

    threading.Thread(target=_serve_relay, daemon=True).start()
    try:
        port = fcc._start_forwarder("boltz2", f"http://127.0.0.1:{relay_port}", "k", 0)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/predict",
            data=b'{"a":1}',
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            assert json.loads(resp.read()) == {"status": "ok", "tries": 3}

        assert sleeps == [3.0, 3.0]
        assert len(seen_keys) == 3 and all(k.startswith("fwd-") for k in seen_keys) and len(set(seen_keys)) == 1
    finally:
        fcc._stop_forwarder("boltz2")
        stop_srv.set()
        srv.close()


def test_forward_handler_retries_bounded_transient_network_errors(monkeypatch):
    from phonos_app.helpers import fyrefly_cloud_client as fcc

    monkeypatch.setattr(fcc, "_resolve_caller", lambda headers, mid: {})
    monkeypatch.setattr(fcc, "_limit_problem", lambda who: "")
    monkeypatch.setattr(fcc, "_may_autostart_now", lambda uid, mid: True)
    monkeypatch.setattr(fcc, "_sleep_or_disconnect", lambda conn, sec: False)

    calls = [0]

    class _FakeResp:
        status = 200
        reason = "OK"
        headers = {"Content-Type": "application/json", "Content-Length": "11"}

        def __init__(self):
            self._buf = io.BytesIO(b'{"ok":true}')

        def read(self, n=-1):
            return self._buf.read(n)

        def close(self):
            pass

    orig_urlopen = fcc.urllib.request.urlopen

    def fake_urlopen(req, timeout=None):
        if "relay.local" not in getattr(req, "full_url", str(req)):
            return orig_urlopen(req, timeout=timeout)
        calls[0] += 1
        if calls[0] <= 2:
            raise urllib.error.URLError("temporary reset")
        return _FakeResp()

    monkeypatch.setattr(fcc.urllib.request, "urlopen", fake_urlopen)
    try:
        port = fcc._start_forwarder("esm2", "http://relay.local:8448", "k", 0)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/predict", data=b"{}", method="POST")
        with orig_urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            assert json.loads(resp.read()) == {"ok": True}
        assert calls[0] == 3
    finally:
        fcc._stop_forwarder("esm2")


def _start_raw_relay(handler):
    """Run a deterministic raw-socket HTTP relay (avoids ThreadingHTTPServer/eventlet poll races)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    srv.settimeout(0.2)
    stop = threading.Event()

    def _serve():
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                head, _, body = buf.partition(b"\r\n\r\n")
                length = 0
                for ln in head.decode("latin-1").split("\r\n")[1:]:
                    if ln.lower().startswith("content-length:"):
                        length = int(ln.split(":", 1)[1].strip() or 0)
                while len(body) < length:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    body += chunk
                conn.sendall(handler(body[:length]))
            finally:
                conn.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()

    def _close():
        stop.set()
        srv.close()
        thread.join(timeout=1.0)

    return srv.getsockname()[1], _close


def test_forward_handler_stops_polling_promptly_on_client_disconnect(monkeypatch):
    from phonos_app.helpers import fyrefly_cloud_client as fcc

    monkeypatch.setattr(fcc, "_resolve_caller", lambda headers, mid: {})
    monkeypatch.setattr(fcc, "_limit_problem", lambda who: "")
    monkeypatch.setattr(fcc, "_may_autostart_now", lambda uid, mid: True)

    hits = [0]
    first_hit = threading.Event()

    def _relay_503(_body: bytes) -> bytes:
        hits[0] += 1
        first_hit.set()
        body = json.dumps({"status": "starting"}).encode()
        return (
            b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 10\r\n"
            b"Content-Type: application/json\r\nConnection: close\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )

    relay_port, close_relay = _start_raw_relay(_relay_503)
    try:
        port = fcc._start_forwarder("omegafold", f"http://127.0.0.1:{relay_port}", "k", 0)
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(
            b"POST /predict HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\n"
            b"Content-Type: application/json\r\n\r\n{}"
        )
        assert first_hit.wait(timeout=3.0)
        # Client disconnects (e.g. timed out or cancelled) while forwarder is in the 503 Retry-After wait
        sock.close()
        time.sleep(0.35)
        # Forwarder detected disconnect and did NOT issue any second upstream request
        assert hits[0] == 1
    finally:
        fcc._stop_forwarder("omegafold")
        close_relay()


def test_forward_handler_decodes_chunked_request_body_and_sets_write_timeout(monkeypatch):
    from phonos_app.helpers import fyrefly_cloud_client as fcc

    monkeypatch.setattr(fcc, "_resolve_caller", lambda headers, mid: {})
    monkeypatch.setattr(fcc, "_limit_problem", lambda who: "")
    monkeypatch.setattr(fcc, "_may_autostart_now", lambda uid, mid: True)
    assert fcc.RESPONSE_WRITE_TIMEOUT == 300

    received_bodies: List[bytes] = []

    def _relay_echo(data: bytes) -> bytes:
        received_bodies.append(data)
        return (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
            + f"Content-Length: {len(data)}\r\n\r\n".encode()
            + data
        )

    relay_port, close_relay = _start_raw_relay(_relay_echo)
    try:
        port = fcc._start_forwarder("chai1", f"http://127.0.0.1:{relay_port}", "k", 0)
        part1 = b'{"seq":"MKT'
        part2 = b'LLV"}'
        chunked_req = (
            b"POST /predict HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
            + f"{len(part1):x}\r\n".encode()
            + part1
            + b"\r\n"
            + f"{len(part2):x}\r\n".encode()
            + part2
            + b"\r\n0\r\n\r\n"
        )
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(chunked_req)
            resp = b""
            while True:
                buf = s.recv(4096)
                if not buf:
                    break
                resp += buf
        assert b"200 OK" in resp.split(b"\r\n", 1)[0]
        assert received_bodies == [b'{"seq":"MKTLLV"}']
        assert resp.endswith(b'{"seq":"MKTLLV"}')
    finally:
        fcc._stop_forwarder("chai1")
        close_relay()


# ===========================================================================
# 8. Redis job-update listener reconnect loop with exponential backoff
# ===========================================================================
def test_redis_listener_reconnects_with_exponential_backoff_and_delivers_updates(monkeypatch):
    from phonos_app.helpers import listeners

    stop = threading.Event()
    waits: List[float] = []
    handled: List[Dict[str, Any]] = []
    attempts = [0]

    class _FakePubSub:
        def __init__(self, attempt: int):
            self.attempt = attempt

        def psubscribe(self, *_a):
            if self.attempt in (1, 2):
                raise redis.exceptions.ConnectionError(f"down #{self.attempt}")

        def subscribe(self, *_a):
            pass

        def listen(self):
            if self.attempt == 3:
                yield {"channel": b"job_status:j1", "data": json.dumps({"job_id": "j1", "status": "processing"})}
                raise redis.exceptions.ConnectionError("mid-stream drop")
            yield {"channel": b"job_status:j2", "data": json.dumps({"job_id": "j2", "status": "completed"})}
            stop.set()

        def close(self):
            pass

    class _FakeRedis:
        def __init__(self, **_kw):
            attempts[0] += 1
            self._attempt = attempts[0]

        def pubsub(self, ignore_subscribe_messages=True):
            return _FakePubSub(self._attempt)

    orig_wait = stop.wait

    def spy_wait(timeout=None):
        waits.append(timeout)
        return stop.is_set()

    monkeypatch.setattr(stop, "wait", spy_wait)
    monkeypatch.setattr(listeners.redis, "Redis", _FakeRedis)
    monkeypatch.setattr(listeners, "handle_job_status_update", lambda data, _r: handled.append(data))

    listeners.listen_for_job_updates(stop_event=stop)
    assert [m["job_id"] for m in handled] == ["j1", "j2"]
    # Failure 1 -> 1.0s, Failure 2 -> 2.0s, Success on attempt 3 resets backoff -> mid-stream drop waits 1.0s!
    assert waits == [1.0, 2.0, 1.0]
    assert orig_wait is not None


# ===========================================================================
# 9. backend_router.offered() 20s negative response caching
# ===========================================================================
def test_backend_router_offered_caches_negative_responses_for_err_ttl(monkeypatch):
    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import fyrefly_cloud_client as fcc

    db = _MemDB()
    monkeypatch.setattr(fcc, "connected", lambda _db: True)
    probes = [0]

    def failing_relay(_db, path, timeout=10):
        probes[0] += 1
        raise RuntimeError("relay unreachable")

    monkeypatch.setattr(fcc, "relay_json", failing_relay)

    # 15 rapid calls in one tick must only probe the relay ONCE thanks to OFFERED_ERR_TTL=20s
    for _ in range(15):
        assert br.offered(db) == []
    assert probes[0] == 1

    # Explicit refresh=True bypasses negative cache
    assert br.offered(db, refresh=True) == []
    assert probes[0] == 2

    # Once relay recovers and refresh=True succeeds, err_at is cleared and models are cached
    from phonos_app.helpers import remote_workers as rw

    monkeypatch.setattr(fcc, "relay_json", lambda _db, path, timeout=10: {"models": [{"id": "boltz2"}]})
    assert br.offered(db, refresh=True) == ["boltz2"]
    assert not rw._get(db, br.OFFERED_KEY, {}).get("err_at")


# ===========================================================================
# 10. Custom endpoint runner, workers, OpenFold3/Boltz-2 parity, & max_parallel_per_model
# ===========================================================================
def test_custom_endpoint_runner_retries_connection_error_429_503_not_timeout_or_504(monkeypatch):
    from phonos_app.helpers import custom_endpoint_runner as cer
    from phonos_app.helpers import inprocess_runner

    model = {
        "id": 1,
        "model_id": "omegafold",
        "worker_endpoint_url": "http://127.0.0.1:47109/predict",
        "auth_type": "none",
        "estimated_runtime_seconds": 30,
    }
    healed = []
    monkeypatch.setattr(inprocess_runner, "wait_for_endpoint", lambda *a, **kw: healed.append(kw.get("url")) or True)
    monkeypatch.setattr(cer.time, "sleep", lambda _s: None)

    class _Resp:
        def __init__(self, code, data, headers=None):
            self.status_code = code
            self.ok = 200 <= code < 300
            self._data = data
            self.headers = headers or {"Content-Type": "application/json"}
            self.text = json.dumps(data)

        def json(self):
            return self._data

    # 1) Retries ConnectionError -> 429 -> 503 -> 200
    seq = [
        requests.exceptions.ConnectionError("refused"),
        _Resp(429, {"error": "busy"}, {"Retry-After": "1"}),
        _Resp(503, {"error": "starting"}),
        _Resp(200, {"pdb": "ATOM"}),
    ]
    calls = [0]

    def fake_post(url, headers=None, json=None, timeout=None):
        calls[0] += 1
        item = seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(cer.requests, "post", fake_post)
    out = cer.invoke_upstream_sync(model, {"sequence": "MKT"}, job_id="job-ce-1", user_id=2, project_id=3)
    assert out["ok"] is True and out["status_code"] == 200
    assert calls[0] == 4
    assert healed == ["http://127.0.0.1:47109/predict"]

    # 2) Does NOT retry ReadTimeout
    rt_calls = [0]

    def raise_rt(*_a, **_kw):
        rt_calls[0] += 1
        raise requests.exceptions.ReadTimeout("slow")

    monkeypatch.setattr(cer.requests, "post", raise_rt)
    with pytest.raises(requests.exceptions.ReadTimeout):
        cer.invoke_upstream_sync(model, {"sequence": "MKT"}, job_id="job-ce-2")
    assert rt_calls[0] == 1

    # 3) Does NOT retry 504
    gw_calls = [0]

    def return_504(*_a, **_kw):
        gw_calls[0] += 1
        return _Resp(504, {"error": "gateway timeout"})

    monkeypatch.setattr(cer.requests, "post", return_504)
    with pytest.raises(RuntimeError, match="HTTP 504"):
        cer.invoke_upstream_sync(model, {"sequence": "MKT"}, job_id="job-ce-3")
    assert gw_calls[0] == 1


def test_nim_endpoints_post_job_retries_local_connection_error_429_503_not_504(monkeypatch):
    from production import nim_endpoints

    monkeypatch.setattr(nim_endpoints.time, "sleep", lambda _s: None)

    class _Reply:
        def __init__(self, code, headers=None):
            self.status_code = code
            self.headers = headers or {}

    seq = [
        requests.exceptions.ConnectionError("refused"),
        _Reply(429, {"Retry-After": "1"}),
        _Reply(200),
    ]
    seen_hdrs = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen_hdrs.append(dict(headers or {}))
        nxt = seq.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    monkeypatch.setattr(requests, "post", fake_post)
    try:
        nim_endpoints.set_job_context(job_id="j-nim", user_id=3, project_id=4)
        r = nim_endpoints.post_job(
            "http://127.0.0.1:47102/biology/esmfold/predict",
            headers={"Content-Type": "application/json"},
            json={"sequence": "MKT"},
            label="ESMFold",
            attempts=3,
        )
        assert r.status_code == 200
        assert len(seen_hdrs) == 3
        assert seen_hdrs[0]["X-Phonos-Job-Id"] == "j-nim"
        assert len({h["Idempotency-Key"] for h in seen_hdrs}) == 1
    finally:
        nim_endpoints.set_job_context(None)

    # 504 on local URL is NEVER retried
    c504 = [0]
    monkeypatch.setattr(requests, "post", lambda *a, **kw: c504.__setitem__(0, c504[0] + 1) or _Reply(504))
    r504 = nim_endpoints.post_job("http://127.0.0.1:47102/predict", headers={}, json={}, label="ESMFold", attempts=3)
    assert r504.status_code == 504 and c504[0] == 1


def test_openfold3_no_retry_on_read_timeout_and_dual_score_extraction(monkeypatch):
    from production import openfold3_worker as of3

    # 1) Dual score extraction: NVIDIA NIM format
    nim_res = {
        "outputs": [
            {
                "structures_with_scores": [
                    {"structure": "data_1", "confidence_score": 0.85, "ptm": 0.81, "iptm": 0.77},
                    {"structure": "data_2", "sample_ranking_score": 0.72, "ptm_score": 0.70, "iptm_score": 0.65},
                ]
            }
        ]
    }
    s_nim = of3._extract_scores_from_api_result(nim_res)
    assert s_nim == {
        "confidence_scores": [0.85, 0.72],
        "ptm_scores": [0.81, 0.70],
        "iptm_scores": [0.77, 0.65],
    }

    # 2) Self-hosted deploy/models/openfold3/server.py format: structures[*].scores
    sh_res = {
        "structures": [
            {"structure": "data_1", "format": "cif", "scores": {"sample_ranking_score": 0.91, "ptm": 0.88, "iptm": 0.84}},
        ],
        "scores": [{"sample_ranking_score": 0.91, "ptm": 0.88, "iptm": 0.84}],
    }
    s_sh = of3._extract_scores_from_api_result(sh_res)
    assert s_sh == {
        "confidence_scores": [0.91],
        "ptm_scores": [0.88],
        "iptm_scores": [0.84],
    }

    # 3) Top-level scores[*] fallback when structures has no scores
    sh_top_only = {
        "structures": [{"structure": "data_1"}],
        "scores": [{"ranking_score": 0.66, "ptm": 0.61, "iptm": 0.55}],
    }
    assert of3._extract_scores_from_api_result(sh_top_only) == {
        "confidence_scores": [0.66],
        "ptm_scores": [0.61],
        "iptm_scores": [0.55],
    }

    # 4) ReadTimeout is NOT retried on call_openfold3_api (prevents double GPU inference)
    monkeypatch.setattr(of3, "NVIDIA_OPENFOLD3_URL", "http://127.0.0.1:47108/biology/openfold/openfold3/predict")
    monkeypatch.setattr(of3.time, "sleep", lambda _s: None)
    calls = [0]

    def fake_post(*_a, **_kw):
        calls[0] += 1
        raise requests.exceptions.ReadTimeout("timed out after inference started")

    monkeypatch.setattr(of3.requests, "post", fake_post)
    with pytest.raises(Exception, match="timed out"):
        of3.call_openfold3_api("MKTLLV", molecule_type="protein")
    assert calls[0] == 1


def test_boltz2_worker_no_504_retry_on_non_nvidia_and_sends_idempotency_key(monkeypatch):
    from production import boltz2_worker as b2

    monkeypatch.setattr(b2.time, "sleep", lambda _s: None)

    class _Reply:
        def __init__(self, code, body="{}"):
            self.status_code = code
            self.text = body
            self.headers = {}

        def json(self):
            return json.loads(self.text)

    # Non-NVIDIA (FyreFly Cloud forwarder): 504 must NOT retry, and Idempotency-Key must be attached
    local_calls = []
    monkeypatch.setattr(b2, "NVIDIA_BOLTZ2_URL", "http://127.0.0.1:47103/biology/mit/boltz2/predict")
    monkeypatch.setattr(
        b2.requests,
        "post",
        lambda url, headers=None, json=None, timeout=None: local_calls.append(dict(headers or {})) or _Reply(504, "gw"),
    )
    with pytest.raises(Exception, match="504"):
        b2.call_boltz2_api([{"id": "A", "molecule_type": "protein", "sequence": "MKTLLV"}])
    assert len(local_calls) == 1
    assert local_calls[0].get("Idempotency-Key", "").startswith("boltz2-")

    # NVIDIA cloud: 504 STILL retries 3 times
    nv_calls = [0]
    monkeypatch.setattr(b2, "NVIDIA_BOLTZ2_URL", "https://health.api.nvidia.com/v1/biology/mit/boltz2/predict")
    monkeypatch.setattr(b2, "NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.setattr(
        b2.requests,
        "post",
        lambda *a, **kw: nv_calls.__setitem__(0, nv_calls[0] + 1) or _Reply(504, "gw"),
    )
    with pytest.raises(Exception, match="504"):
        b2.call_boltz2_api([{"id": "A", "molecule_type": "protein", "sequence": "MKTLLV"}])
    assert nv_calls[0] == 3


def test_alphafold2_re_worker_retries_local_connection_error_and_429_not_504(monkeypatch):
    from production import alphafold2_re_worker as af2

    monkeypatch.setattr(af2, "NVIDIA_ALPHAFOLD2_URL", "http://127.0.0.1:47104/biology/deepmind/alphafold2/predict")
    monkeypatch.setattr(af2.time, "sleep", lambda _s: None)

    class _Reply:
        def __init__(self, code, data=None, headers=None):
            self.status_code = code
            self._data = data or {}
            self.headers = headers or {}
            self.text = json.dumps(self._data)

        def json(self):
            return self._data

    seq = [
        requests.exceptions.ConnectionError("refused"),
        _Reply(429, {"error": "busy"}, {"Retry-After": "1"}),
        _Reply(200, {"pdb": "ATOM"}),
    ]
    seen_hdrs = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen_hdrs.append(dict(headers or {}))
        nxt = seq.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    monkeypatch.setattr(af2.requests, "post", fake_post)
    r = af2.call_alphafold2_re_api("MKTLLV")
    assert r["format"] == "pdb"
    assert len(seen_hdrs) == 3
    assert len({h["Idempotency-Key"] for h in seen_hdrs}) == 1

    # 504 on non-NVIDIA URL must NOT retry
    c504 = [0]
    monkeypatch.setattr(af2.requests, "post", lambda *a, **kw: c504.__setitem__(0, c504[0] + 1) or _Reply(504))
    with pytest.raises(Exception, match="504"):
        af2.call_alphafold2_re_api("MKTLLV")
    assert c504[0] == 1


def test_boltz2_container_accepts_nim_nested_msa_and_formats_ligand_keyed_affinities(tmp_path, monkeypatch):
    server_path = Path(__file__).resolve().parent.parent / "deploy" / "models" / "boltz2" / "server.py"
    fake_ps = types.ModuleType("phonos_server")
    fake_ps.DEVICE = "cpu"
    fake_ps.create_app = lambda *a, **kw: types.SimpleNamespace(post=lambda *_a, **_kw: (lambda fn: fn))
    monkeypatch.setitem(sys.modules, "phonos_server", fake_ps)
    spec_loader = importlib.util.spec_from_file_location("boltz2_container_server_test", server_path)
    srv = importlib.util.module_from_spec(spec_loader)
    spec_loader.loader.exec_module(srv)

    # 1) NVIDIA NIM nested-dict MSA format: {"uniref90": {"a3m": {"alignment": ">q\nMKT\n>h1\nMKT\n", "format": "a3m"}}}
    nim_body = {
        "polymers": [
            {
                "id": "A",
                "molecule_type": "protein",
                "sequence": "MKTLLV",
                "msa": {
                    "uniref90": {
                        "a3m": {"alignment": ">query\nMKTLLV\n>hit1\nMKTLLV\n", "format": "a3m"}
                    }
                },
            }
        ],
        "ligands": [{"id": "LIG1", "smiles": "CCO", "predict_affinity": True}],
    }
    spec = srv.build_spec(nim_body, str(tmp_path))
    msa_path = spec["sequences"][0]["protein"]["msa"]
    assert os.path.isfile(msa_path)
    assert ">query\nMKTLLV\n>hit1\nMKTLLV" in Path(msa_path).read_text()
    assert spec["properties"] == [{"affinity": {"binder": "LIG1"}}]

    # 2) Ligand-keyed affinities compatible with boltz2_worker.py
    aff_out = srv._format_affinities(
        [{"affinity_pred_value": -1.42, "affinity_probability_binary": 0.87}],
        spec,
    )
    assert aff_out == {
        "LIG1": {
            "affinity_pred_value": [-1.42],
            "affinity_probability_binary": [0.87],
        }
    }


def test_cloud_pool_default_max_parallel_per_model_is_one():
    from phonos_app.helpers import cloud_pool as cp

    assert cp.DEFAULTS["max_parallel_per_model"] == 1


def test_nim_endpoints_syncs_job_context_across_module_aliases():
    import nim_endpoints as top_mod
    from production import nim_endpoints as pkg_mod

    assert top_mod is pkg_mod
    try:
        pkg_mod.set_job_context(job_id="j-alias-1", user_id=7, project_id=12)
        hdrs = top_mod.job_context_headers("http://127.0.0.1:47101/predict")
        assert hdrs == {"X-Phonos-Job-Id": "j-alias-1", "X-Phonos-User-Id": "7", "X-Phonos-Project-Id": "12"}
        # Never sent to external hosts
        assert top_mod.job_context_headers("https://health.api.nvidia.com/v1/predict") == {}
    finally:
        pkg_mod.set_job_context(None)


def test_forward_handler_retries_zero_cost_502_connection_refused_with_fresh_idempotency_key(monkeypatch):
    from phonos_app.helpers import fyrefly_cloud_client as fcc

    monkeypatch.setattr(fcc, "_resolve_caller", lambda headers, mid: {})
    monkeypatch.setattr(fcc, "_limit_problem", lambda who: "")
    monkeypatch.setattr(fcc, "_may_autostart_now", lambda uid, mid: True)
    sleeps: List[float] = []
    monkeypatch.setattr(fcc, "_sleep_or_disconnect", lambda conn, sec: sleeps.append(sec) or False)

    seen_keys: List[str] = []
    attempts = [0]

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    relay_port = srv.getsockname()[1]
    stop_srv = threading.Event()

    def _serve_relay():
        while not stop_srv.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                break
            try:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
                hdrs = {}
                for ln in head.split("\r\n")[1:]:
                    k, _, v = ln.partition(":")
                    hdrs[k.strip().lower()] = v.strip()
                seen_keys.append(hdrs.get("idempotency-key", ""))
                attempts[0] += 1
                if attempts[0] < 3:
                    body = json.dumps({
                        "status": "error",
                        "message": "The model did not answer: <urlopen error [Errno 111] Connection refused>",
                        "error": {"code": "upstream_error"},
                    }).encode()
                    resp = (
                        b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\n"
                        b"X-FFC-GPU-Seconds: 0.001\r\nX-FFC-Cost-USD: 0.000000\r\nConnection: close\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode()
                        + body
                    )
                else:
                    body = json.dumps({"status": "ok", "recovered": True}).encode()
                    resp = (
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode()
                        + body
                    )
                c.sendall(resp)
            finally:
                c.close()

    threading.Thread(target=_serve_relay, daemon=True).start()
    try:
        port = fcc._start_forwarder("boltz2", f"http://127.0.0.1:{relay_port}", "k", 0)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/predict",
            data=b'{"a":1}',
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            assert json.loads(resp.read()) == {"status": "ok", "recovered": True}
        assert sleeps == [5, 10]
        # Each retry after a zero-cost 502 MUST rotate Idempotency-Key so the relay never replays cached 502!
        assert len(seen_keys) == 3 and len(set(seen_keys)) == 3
    finally:
        fcc._stop_forwarder("boltz2")
        stop_srv.set()
        srv.close()


def test_forward_handler_does_not_retry_billed_502(monkeypatch):
    from phonos_app.helpers import fyrefly_cloud_client as fcc

    monkeypatch.setattr(fcc, "_resolve_caller", lambda headers, mid: {})
    monkeypatch.setattr(fcc, "_limit_problem", lambda who: "")
    monkeypatch.setattr(fcc, "_may_autostart_now", lambda uid, mid: True)
    monkeypatch.setattr(fcc, "_sleep_or_disconnect", lambda conn, sec: False)
    attempts = [0]

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    relay_port = srv.getsockname()[1]
    stop_srv = threading.Event()

    def _serve():
        while not stop_srv.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                break
            try:
                c.recv(4096)
                attempts[0] += 1
                body = json.dumps({"status": "error", "message": "The model did not answer: Connection refused",
                                   "error": {"code": "upstream_error"}}).encode()
                c.sendall(
                    b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\n"
                    b"X-FFC-GPU-Seconds: 45.2\r\nX-FFC-Cost-USD: 0.017000\r\nConnection: close\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
            finally:
                c.close()

    threading.Thread(target=_serve, daemon=True).start()
    try:
        port = fcc._start_forwarder("evo2", f"http://127.0.0.1:{relay_port}", "k", 0)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/generate", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(req, timeout=10)
        assert excinfo.value.code == 502
        assert attempts[0] == 1  # Never duplicates GPU work that already ran!
    finally:
        fcc._stop_forwarder("evo2")
        stop_srv.set()
        srv.close()


def test_cellgemma_post_captures_job_headers_before_offload_and_parses_fyrefly_error_message(monkeypatch):
    from phonos_app.routes import api_cellgemma as cg
    from production import nim_endpoints

    captured: List[dict] = []

    def fake_offload(fn, url, body, timeout, headers):
        # Verify caller-thread headers were captured BEFORE entering a worker thread!
        captured.append(dict(headers))
        return {"ok": True}

    monkeypatch.setattr(cg, "_offload", fake_offload)
    try:
        nim_endpoints.set_job_context(job_id="cg-job-99", user_id=1, project_id=4)
        res = cg._post("http://127.0.0.1:47103/biology/google/cellgemma/predict", {"smiles": "CCO"}, 2700)
        assert res == {"ok": True}
        assert captured[0]["X-Phonos-Job-Id"] == "cg-job-99"
        assert captured[0]["X-Phonos-User-Id"] == "1"
        assert captured[0]["X-Phonos-Project-Id"] == "4"
    finally:
        nim_endpoints.set_job_context(None)

    assert cg._extract_error_detail(b'{"detail": "A drug perturbation needs smiles."}') == "A drug perturbation needs smiles."
    assert cg._extract_error_detail(
        b'{"status": "error", "message": "The model did not answer: Connection refused", "error": {"code": "upstream_error"}}'
    ) == "The model did not answer: Connection refused"
