"""On-demand model containers (owner 2026-12-12): listed while stopped, started when a job runs, stopped after idle.

    .venv/bin/python -m pytest tests/test_ondemand.py -q
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import model_deploy as dep  # noqa: E402
from phonos_app.helpers import ondemand  # noqa: E402
from tests.test_cloud_workers import capp  # noqa: E402,F401
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401
from tests.test_fyrefly_cloud import fapp  # noqa: E402,F401
from tests.test_remote_workers import app, data_dir  # noqa: E402,F401


def _db():
    from phonos_app.helpers.database import get_db

    return get_db()


@pytest.fixture()
def odapp(fapp, monkeypatch):  # noqa: F811
    from phonos_app.helpers.lab_accounts import set_lab_setting

    def clear():
        with fapp.app_context():
            for k in (ondemand.SETTINGS_KEY, ondemand.ACTIVITY_KEY):
                set_lab_setting(_db(), k, "{}")
            _db().commit()
    clear()
    monkeypatch.setattr(ondemand.time, "sleep", lambda s: None)
    yield fapp
    clear()


def test_settings_validation(odapp):
    with odapp.app_context():
        db = _db()
        with pytest.raises(ValueError):
            ondemand.save_settings(db, {"models": {"nope": {"target": "local"}}})
        with pytest.raises(ValueError):
            ondemand.save_settings(db, {"models": {"boltz2": {"target": "mars"}}})
        with pytest.raises(ValueError):
            ondemand.save_settings(db, {"models": {"boltz2": {"target": "local", "idle_minutes": 0, "start_timeout_min": 999}}})
        st = ondemand.save_settings(db, {"default_idle_minutes": 10, "models": {"boltz2": {"target": "local"}}})
        assert st["models"]["boltz2"] == {"target": "local", "idle_minutes": 10, "start_timeout_min": 20,
                                          "deploy_if_missing": False}
        assert ondemand.config_for(db, "type-9")["model_id"] == "boltz2"  # built-in id of Boltz-2
        ondemand.save_settings(db, {"models": {"boltz2": None}})
        assert ondemand.config_for(db, "boltz2") is None


def test_stopped_container_is_started_and_waited_for(odapp, monkeypatch):
    rec = {"target": "local", "status": "stopped", "url": "http://127.0.0.1:47123/biology/mit/boltz2/predict"}
    actions = []

    def action(db, mid, what, keep_cache=False):
        actions.append((mid, what))
        rec.update(status="running", live_state="running")
        return "ok"
    monkeypatch.setattr(dep, "list_deployments", lambda db: {"boltz2": rec})
    monkeypatch.setattr(dep, "container_action", action)
    monkeypatch.setattr(dep, "reconcile_deployments", lambda db: {"boltz2": rec})
    monkeypatch.setattr(dep, "active_job_for", lambda mid: None)
    answers = iter([False, False, True])
    monkeypatch.setattr(ondemand, "_answers", lambda url, timeout=3.0: next(answers))
    seen = []
    with odapp.app_context():
        ondemand.save_settings(_db(), {"models": {"boltz2": {"target": "local"}}})
        assert ondemand.state(_db(), "boltz2") == "stopped"
        url = ondemand.ensure_started(odapp, _db(), "boltz2", seen.append)
    assert url == rec["url"] and actions == [("boltz2", "start")] and "Starting" in seen[0]


def test_missing_container_is_built_only_if_allowed(odapp, monkeypatch):
    monkeypatch.setattr(dep, "list_deployments", lambda db: {})
    monkeypatch.setattr(dep, "active_job_for", lambda mid: None)
    built = []
    monkeypatch.setattr(dep, "start_deploy", lambda app_, db, mid, target, **kw: built.append((mid, target)) or "j1")
    with odapp.app_context():
        ondemand.save_settings(_db(), {"models": {"boltz2": {"target": "local", "start_timeout_min": 1}}})
        with pytest.raises(RuntimeError, match="not deployed"):
            ondemand.ensure_started(odapp, _db(), "boltz2")
        assert built == []
        ondemand.save_settings(_db(), {"models": {"boltz2": {"target": "local", "start_timeout_min": 1,
                                                             "deploy_if_missing": True}}})
        clock = {"t": 1000.0}
        monkeypatch.setattr(ondemand, "_now", lambda: clock.__setitem__("t", clock["t"] + 30) or clock["t"])
        with pytest.raises(RuntimeError, match="did not come up|not ready"):
            ondemand.ensure_started(odapp, _db(), "boltz2")
        assert built == [("boltz2", "local")]


def test_idle_containers_are_stopped_and_busy_ones_kept(odapp, monkeypatch):
    rec = {"target": "local", "status": "running", "url": "http://127.0.0.1:1/x"}
    stopped = []
    monkeypatch.setattr(dep, "list_deployments", lambda db: {"boltz2": rec})
    monkeypatch.setattr(dep, "active_job_for", lambda mid: None)
    monkeypatch.setattr(dep, "container_action", lambda db, mid, what, keep_cache=False: stopped.append((mid, what)))
    clock = {"t": 10_000.0}
    monkeypatch.setattr(ondemand, "_now", lambda: clock["t"])
    with odapp.app_context():
        ondemand.save_settings(_db(), {"models": {"boltz2": {"target": "local", "idle_minutes": 5}}})
        ondemand.note(_db(), "boltz2", "start")
    clock["t"] += 3600
    assert ondemand.tick(odapp) == []  # a job is running
    with odapp.app_context():
        ondemand.note(_db(), "boltz2", "end")
    clock["t"] += 200
    assert ondemand.tick(odapp) == []  # idle 200 s < 5 min
    clock["t"] += 200
    assert ondemand.tick(odapp) == ["boltz2"] and stopped == [("boltz2", "stop")]


def test_on_demand_models_are_listed_as_available(odapp):
    with odapp.app_context():
        ondemand.save_settings(_db(), {"models": {"boltz2": {"target": "local"}}})
        models = ondemand.mark_available(_db(), [{"id": "type-9", "available": False, "is_active": False},
                                                 {"id": "type-0", "available": False}])
    assert models[0]["available"] and models[0]["on_demand"]["where"] == "this server"
    assert models[1]["available"] is False


def test_waiting_overview_lists_on_demand_and_dynamic(odapp, monkeypatch):
    from phonos_app.helpers import backend_router as br

    recs = {"boltz2": {"target": "local", "status": "stopped", "url": "http://127.0.0.1:9/x"}}
    monkeypatch.setattr(dep, "list_deployments", lambda db: recs)
    monkeypatch.setattr(dep, "active_job_for", lambda mid: None)
    monkeypatch.setattr(ondemand, "_now", lambda: 10_000.0)
    with odapp.app_context():
        ondemand.save_settings(_db(), {"models": {"boltz2": {"target": "local", "idle_minutes": 5}}})
    monkeypatch.setattr(br, "settings", lambda db: {"fyrefly": {"esm2": {"mode": "dynamic", "keep_minutes": 0}}})
    with odapp.app_context():
        w = ondemand.waiting_overview(_db())
    rows = {r["id"]: r for r in w["models"]}
    assert rows["boltz2"]["state"] == "asleep" and rows["boltz2"]["target_name"] == "This server"
    assert rows["boltz2"]["idle_minutes"] == 5
    assert rows["esm2"]["state"] == "cloud" and rows["esm2"]["how"] == "gpu"
    assert w["counts"] == {"total": 2, "waiting": 2, "starting": 0, "awake": 0}


def test_cancel_action_removes_waiting(odapp):
    from phonos_app.helpers import backend_router as br

    a = _client(odapp, 1)
    a.put("/api/admin/model-ondemand", json={"models": {"boltz2": {"target": "local"}}})
    with odapp.app_context():
        br.set_fyrefly_mode(_db(), "boltz2", "dynamic")
        br.set_fyrefly_mode(_db(), "esm2", "dynamic")  # dynamic without an on-demand setting
    assert a.post("/api/admin/model-ondemand/boltz2/cancel").status_code == 200
    assert a.post("/api/admin/model-ondemand/esm2/cancel").status_code == 200
    with odapp.app_context():
        assert "boltz2" not in ondemand.settings(_db())["models"]
        assert "boltz2" not in br.settings(_db())["fyrefly"]
        assert "esm2" not in br.settings(_db())["fyrefly"]


def test_admin_api(odapp):
    a = _client(odapp, 1)
    r = a.get("/api/admin/model-ondemand").get_json()
    assert any(m["id"] == "boltz2" for m in r["models"]) and any(t["id"] == "local" for t in r["targets"])
    assert r["waiting"] == {"models": [], "counts": {"total": 0, "waiting": 0, "starting": 0, "awake": 0}}
    r = a.put("/api/admin/model-ondemand", json={"models": {"boltz2": {"target": "local", "idle_minutes": 7}}})
    assert r.status_code == 200 and next(m for m in r.get_json()["models"] if m["id"] == "boltz2")["on_demand"]["idle_minutes"] == 7
    assert a.put("/api/admin/model-ondemand", json={"models": {"boltz2": {"target": "x"}}}).status_code == 400
    assert a.post("/api/admin/model-ondemand/esm2/start").status_code == 404
    assert _client(odapp, 2).get("/api/admin/model-ondemand").status_code == 403


def test_ensure_started_evicts_lru_idle_container_on_memory_cap(odapp, monkeypatch):
    """When starting an on-demand container hits the target memory budget, LRU idle containers are evicted first."""
    from phonos_app.helpers import resource_guard

    recs = {
        "p2rank": {"target": "local", "status": "running", "url": "http://127.0.0.1:8129/p"},
        "admet-ai": {"target": "local", "status": "running", "url": "http://127.0.0.1:8124/a"},
        "dnabert2": {"target": "local", "status": "stopped", "url": "http://127.0.0.1:8125/d"},
    }
    now = [2000.0]
    evicted = []
    monkeypatch.setattr(ondemand, "_now", lambda: now[0])
    monkeypatch.setattr(dep, "list_deployments", lambda db: recs)
    monkeypatch.setattr(dep, "reconcile_deployments", lambda db: recs)
    monkeypatch.setattr(dep, "active_job_for", lambda mid: None)
    monkeypatch.setattr(ondemand, "_answers", lambda url, timeout=3.0: url.endswith("/d"))

    def fake_action(db, mid, action, **_kw):
        if action == "stop":
            evicted.append(mid)
            recs[mid]["status"] = "stopped"
            return "Done."
        if action == "start" and mid == "dnabert2":
            if recs["p2rank"]["status"] == "running":
                raise resource_guard.ResourceError(
                    "Running model containers already reserve 20.0 GB of the 23.5 GB Phonos allows; this one needs 8.0 GB more. Stop another model first."
                )
            recs[mid]["status"] = "running"
            return "Done."
        return "Done."

    monkeypatch.setattr(dep, "container_action", fake_action)
    with odapp.app_context():
        db = _db()
        ondemand.save_settings(db, {"models": {
            "p2rank": {"target": "local", "idle_minutes": 10},
            "admet-ai": {"target": "local", "idle_minutes": 10},
            "dnabert2": {"target": "local", "idle_minutes": 10},
        }})
        # p2rank is older idle (t=1000); admet-ai has an active job (must NOT be evicted)
        now[0] = 1000.0
        ondemand.note(db, "p2rank", "ready")
        now[0] = 1500.0
        lease = ondemand.note(db, "admet-ai", "start")
        now[0] = 2000.0
        url = ondemand.ensure_started(odapp, db, "dnabert2")
        ondemand.note(db, "admet-ai", "end", lease_id=lease)
    assert url == "http://127.0.0.1:8125/d"
    assert evicted == ["p2rank"]
    assert recs["admet-ai"]["status"] == "running"
