"""Explicit start (helpers/autostart.py): Docker starts nothing of Phonos by itself; Phonos starts only
what is in autostart, only when Phonos starts, and never deploys or builds anything by itself."""
from __future__ import annotations

import pytest

from phonos_app.helpers import autostart
from phonos_app.helpers import container_manager as cm
from phonos_app.helpers import dep_installer
from phonos_app.helpers import resource_guard as rg
from tests.test_resource_guard import GIB, GuardDocker


class StartDocker(GuardDocker):
    def json(self, method, path, params=None, body=None, timeout=None, ok=None):
        parts = path.strip("/").split("/")
        if parts[0] == "containers" and len(parts) == 3 and parts[2] == "start":
            c = self._by(parts[1])
            c["State"]["Running"] = True
            self.calls.append((method, path, body))
            return None
        if parts[0] == "containers" and len(parts) == 3 and parts[2] == "json" and parts[1] not in self.containers:
            c = self._by(parts[1])
            return {**c, "Config": {"Labels": c["Labels"]}}
        return super().json(method, path, params, body, timeout, ok)

    def _by(self, ref):
        for c in self.containers.values():
            if c["Id"] == ref or c["Name"].lstrip("/") == ref:
                return c
        raise cm.DockerError(404, "No such container")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("PHONOS_RESERVED_MEMORY_GB", raising=False)
    fake = StartDocker()
    cm.set_client(fake)
    rg.EVENTS.clear()
    yield fake
    cm.set_client(None)
    rg.EVENTS.clear()


def test_registry_round_trip(env):
    assert autostart.names() == []
    autostart.set_enabled("phonos-db-pg", True, actor="admin")
    assert autostart.enabled("phonos-db-pg") and autostart.names() == ["phonos-db-pg"]
    autostart.forget("phonos-db-pg")
    assert not autostart.enabled("phonos-db-pg")


def test_migration_turns_docker_restart_off_and_keeps_databases_only(env):
    db = env.add("phonos-db-pg", {"phonos.managed": "true", "phonos.kind": "database"}, memory=GIB, swap=GIB,
                 running=False)
    model = env.add("phonos-model-cellgemma", {"phonos.model": "cellgemma"}, memory=0, running=False)
    shell = env.add("phonos-shell-u1", {"phonos.shell": "1"}, policy="unless-stopped", running=False)
    redis = env.add("phonos-db-redis", {"phonos.managed": "true", "phonos.kind": "database", "phonos.core": "true"})
    other = env.add("someone-else", {}, policy="always")
    changed = autostart.migrate_restart_policies()
    assert set(changed) == {"phonos-db-pg", "phonos-model-cellgemma", "phonos-shell-u1", "phonos-db-redis"}
    for cid in (db, model, shell, redis):
        assert env.containers[cid]["HostConfig"]["RestartPolicy"] == {"Name": "no"}
    assert env.containers[other]["HostConfig"]["RestartPolicy"] == {"Name": "always"}  # not ours
    assert autostart.names() == ["phonos-db-pg"]  # the model, the shell and core Redis are not kept


def test_phonos_start_starts_only_the_autostart_list(env):
    pg = env.add("phonos-db-pg", {"phonos.managed": "true", "phonos.kind": "database"}, memory=GIB, swap=GIB,
                 policy="no", running=False)
    model = env.add("phonos-model-esm2", {"phonos.model": "esm2"}, memory=4 * GIB, swap=4 * GIB, policy="no",
                    running=False)
    autostart.set_enabled("phonos-db-pg", True)
    out = autostart.on_phonos_start()
    assert out["started"] == ["phonos-db-pg"]
    assert env.containers[pg]["State"]["Running"] and not env.containers[model]["State"]["Running"]


def test_autostart_respects_the_memory_budget(env):
    env.add("phonos-model-big", {"phonos.model": "big"}, memory=20 * GIB, swap=20 * GIB, policy="no")
    small = env.add("phonos-model-esm2", {"phonos.model": "esm2"}, memory=8 * GIB, swap=8 * GIB, policy="no",
                    running=False)
    autostart.set_enabled("phonos-model-esm2", True)
    assert autostart.start_local() == []
    assert not env.containers[small]["State"]["Running"]
    assert rg.EVENTS[0]["kind"] == "autostart_failed"


def test_helper_containers_are_stopped(env):
    sbx = env.add("phonos-sbx-u1", {"phonos.sandbox": "1"}, memory=2 * GIB, swap=2 * GIB, policy="no")
    model = env.add("phonos-model-x", {"phonos.model": "x"}, memory=2 * GIB, swap=2 * GIB, policy="no")
    assert autostart.stop_helpers("test") == ["phonos-sbx-u1"]
    assert not env.containers[sbx]["State"]["Running"] and env.containers[model]["State"]["Running"]


def test_launcher_relaunch_starts_only_autostart_and_never_redeploys(monkeypatch):
    calls = []
    monkeypatch.setattr(dep_installer, "_docker_ok", lambda: True)
    monkeypatch.setattr(dep_installer, "_rebind", lambda: None)
    from phonos_app.helpers import redis_bootstrap

    monkeypatch.setattr(redis_bootstrap, "ensure_redis", lambda base, mode: {"backend": "memory", "detail": ""})
    listing = {"containers": {"database": [
        {"name": "phonos-db-pg", "state": "exited", "autostart": True, "ports": []},
        {"name": "phonos-db-scratch", "state": "exited", "autostart": False, "ports": []}],
        "model": [{"name": "phonos-model-x", "state": "exited", "autostart": False, "ports": []}]}}
    monkeypatch.setattr(cm, "list_containers", lambda: listing)
    monkeypatch.setattr(cm, "action", lambda ref, verb: calls.append((ref, verb)))
    monkeypatch.setattr(dep_installer, "_relaunch_models", lambda say, app, explicit=True: calls.append(("models", explicit)) or [])
    dep_installer.relaunch(None, ".", None, lambda *a, **k: None, explicit=False)
    assert calls == [("phonos-db-pg", "start"), ("models", False)]
    calls.clear()
    dep_installer.relaunch(None, ".", None, lambda *a, **k: None, explicit=True)
    # "Relaunch services" / "Fix" starts stopped services, but never a model server outside autostart.
    assert ("phonos-db-scratch", "start") in calls and ("phonos-model-x", "start") not in calls


def test_relaunch_models_never_redeploys(monkeypatch):
    from phonos_app.helpers import model_deploy as dep

    deployed = []
    monkeypatch.setattr(dep, "reconcile_deployments", lambda db: {
        "esm2": {"status": "missing"}, "boltz2": {"status": "stopped", "autostart": False},
        "chai1": {"status": "stopped", "autostart": True}})
    monkeypatch.setattr(dep, "start_deploy", lambda *a, **k: deployed.append(a) or "job")
    monkeypatch.setattr(dep, "container_action", lambda db, mid, action, **k: deployed.append((mid, action)))

    class App:
        def app_context(self):
            import contextlib
            return contextlib.nullcontext()

    monkeypatch.setattr("phonos_app.helpers.database.get_db", lambda: None)
    lines = []
    started = dep_installer._relaunch_models(lambda line="", **k: lines.append(line), App(), explicit=False)
    assert started == ["chai1"] and deployed == [("chai1", "start")]
    assert any("Re-deploy it from Model Library" in line for line in lines)
    deployed.clear()
    started = dep_installer._relaunch_models(lambda line="", **k: lines.append(line), App(), explicit=True)
    assert started == ["chai1"] and deployed == [("chai1", "start")]  # boltz2 (stopped, no autostart) stays off


def test_no_phonos_container_recipe_asks_docker_to_restart_it():
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1] / "phonos_app" / "helpers"
    for name in ("container_manager.py", "shell_container.py", "browser_container.py", "sandbox_container.py",
                 "voice_container.py", "model_deploy.py", "resource_guard.py"):
        text = (root / name).read_text()
        assert '"unless-stopped"' not in text.replace('"always", "unless-stopped"', ""), name
