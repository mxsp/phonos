"""Out-of-the-box Redis (phonos_app/helpers/redis_bootstrap.py). Redis and Docker are mocked.

    .venv/bin/python -m pytest tests/test_redis_bootstrap.py -q
"""
import json
import os
import stat
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from phonos_app.helpers import container_manager as cm  # noqa: E402
from phonos_app.helpers import redis_bootstrap as rb  # noqa: E402

REDIS_VARS = ("REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD", "REDIS_DB", "PHONOS_REDIS_MODE", "PHONOS_MANAGED_REDIS",
              "PHONOS_IN_DOCKER")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in REDIS_VARS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(rb, "_configured", lambda: None)  # ignore the developer's .env
    monkeypatch.setattr(rb, "_port_free", lambda port: True)
    monkeypatch.setattr(rb, "WAIT_S", 0.2)


class Pings:
    """Fake PING: answers True for (host, port, password) triples marked up."""

    def __init__(self):
        self.up = set()

    def __call__(self, host, port, password, timeout=2.0):
        ok = (host, int(port), password) in self.up
        return ok, "ok" if ok else "ConnectionError"


def test_disabled_modes_leave_config_alone(tmp_path, monkeypatch):
    for var, val in (("PHONOS_REDIS_MODE", "memory"), ("PHONOS_MANAGED_REDIS", "0"), ("PHONOS_IN_DOCKER", "1")):
        monkeypatch.setenv(var, val)
        assert rb.ensure_redis(tmp_path, "production")["backend"] == "skipped"
        monkeypatch.delenv(var)
    assert not (tmp_path / "redis.json").exists()


def test_working_configured_redis_is_used(tmp_path, monkeypatch):
    pings = Pings()
    pings.up.add(("redis.lab", 6379, "pw"))
    monkeypatch.setattr(rb, "_ping", pings)
    monkeypatch.setattr(rb, "_configured", lambda: {"host": "redis.lab", "port": 6379, "password": "pw"})
    out = rb.ensure_redis(tmp_path, "production")
    assert out["backend"] == "configured"
    assert os.environ["REDIS_HOST"] == "redis.lab" and os.environ["REDIS_PASSWORD"] == "pw"
    assert "REDIS_DB" not in os.environ


def test_unusable_configured_redis_falls_back_to_managed_docker(tmp_path, monkeypatch):
    """The real case here: .env says localhost:6379, but that Redis wants a password Phonos does not know."""
    pings = Pings()
    monkeypatch.setattr(rb, "_ping", pings)
    monkeypatch.setattr(rb, "_configured", lambda: {"host": "localhost", "port": 6379, "password": None})

    def fake_docker(state):
        pings.up.add(("127.0.0.1", state["port"], state["password"]))
        return True, "created container"

    monkeypatch.setattr(rb, "_start_docker", fake_docker)
    out = rb.ensure_redis(tmp_path, "playground")
    state = json.loads((tmp_path / "redis.json").read_text())
    assert out["backend"] == "docker" and state["backend"] == "docker"
    assert stat.S_IMODE(os.stat(tmp_path / "redis.json").st_mode) == 0o600
    assert os.environ["REDIS_HOST"] == "127.0.0.1" and os.environ["REDIS_PORT"] == str(state["port"])
    assert os.environ["REDIS_PASSWORD"] == state["password"] and len(state["password"]) >= 24
    assert os.environ["REDIS_DB"] == "1"  # playground
    assert state["port"] != 6379


def test_running_managed_redis_is_reused_and_dbs_split(tmp_path, monkeypatch):
    rb.save_state(tmp_path, {"port": 6385, "password": "secret-pw", "backend": "docker"})
    pings = Pings()
    pings.up.add(("127.0.0.1", 6385, "secret-pw"))
    monkeypatch.setattr(rb, "_ping", pings)
    monkeypatch.setattr(rb, "_start_docker", lambda state: pytest.fail("must not start a second Redis"))
    assert rb.ensure_redis(tmp_path, "production")["detail"].endswith("(already running)")
    assert os.environ["REDIS_DB"] == "0"
    # Child process of `phonos both`: the parent already exported the managed settings.
    monkeypatch.setattr(rb, "_configured", lambda: {"host": "127.0.0.1", "port": 6385, "password": "secret-pw"})
    assert rb.ensure_redis(tmp_path, "playground")["backend"] == "managed"
    assert os.environ["REDIS_DB"] == "1"


def test_binary_used_when_docker_unavailable(tmp_path, monkeypatch):
    pings = Pings()
    monkeypatch.setattr(rb, "_ping", pings)
    monkeypatch.setattr(rb, "_start_docker", lambda state: (False, "Docker not available"))

    def fake_binary(state, base):
        pings.up.add(("127.0.0.1", state["port"], state["password"]))
        return True, "started redis-server"

    monkeypatch.setattr(rb, "_start_binary", fake_binary)
    assert rb.ensure_redis(tmp_path, "production")["backend"] == "binary"


def test_nothing_available_reports_memory_with_reasons(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "_ping", Pings())
    monkeypatch.setattr(rb, "_start_docker", lambda state: (False, "Docker not available"))
    monkeypatch.setattr(rb, "_start_binary", lambda state, base: (False, "redis-server is not installed"))
    out = rb.ensure_redis(tmp_path, "production")
    assert out["backend"] == "memory"
    assert "Docker not available" in out["detail"] and "redis-server is not installed" in out["detail"]
    assert "REDIS_HOST" not in os.environ


def test_started_but_never_answering_counts_as_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "_ping", Pings())
    monkeypatch.setattr(rb, "_start_docker", lambda state: (True, "created container"))
    monkeypatch.setattr(rb, "_start_binary", lambda state, base: (False, "redis-server is not installed"))
    out = rb.ensure_redis(tmp_path, "production")
    assert out["backend"] == "memory" and "did not answer" in out["detail"]


def test_binary_config_keeps_password_off_the_command_line(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(rb.shutil, "which", lambda name: "/usr/bin/redis-server")

    def fake_run(cmd, **_):
        seen["cmd"] = cmd
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(rb.subprocess, "run", fake_run)
    ok, _ = rb._start_binary({"port": 6382, "password": "s3cret"}, tmp_path)
    conf = tmp_path / "redis" / "redis.conf"
    assert ok and "s3cret" not in " ".join(seen["cmd"])
    text = conf.read_text()
    assert "requirepass s3cret" in text and "bind 127.0.0.1" in text and "port 6382" in text
    assert stat.S_IMODE(os.stat(conf).st_mode) == 0o600


# --------------------------------------------------------------------------- Docker path (fake Engine API)
from tests.test_container_manager import FakeDocker  # noqa: E402


@pytest.fixture
def docker():
    fake = FakeDocker()
    fake.images.add("redis:7-alpine")
    cm.set_client(fake)
    yield fake
    cm.set_client(None)


def test_docker_backend_creates_labelled_core_container(docker):
    state = {"port": 6383, "password": "pw-123456"}
    ok, why = rb._start_docker(state)
    c = docker._find("phonos-db-core")
    assert ok and why == "created container"
    assert c["Labels"]["phonos.core"] == "true" and c["State"] == "running"
    assert "REDIS_PASSWORD=pw-123456" in c["body"]["Env"]
    assert c["body"]["HostConfig"]["PortBindings"]["6379/tcp"] == [{"HostIp": "127.0.0.1", "HostPort": "6383"}]
    # Second start: container exists and runs -> nothing new
    assert rb._start_docker(state) == (True, "container already running")
    c["State"] = "exited"
    assert rb._start_docker(state) == (True, "started existing container")


def test_docker_backend_recreates_when_credentials_changed(docker):
    rb._start_docker({"port": 6383, "password": "old-password"})
    rb._start_docker({"port": 6383, "password": "new-password"})
    new = docker._find("phonos-db-core")
    assert "REDIS_PASSWORD=new-password" in new["body"]["Env"]
    assert sum(1 for c in docker.containers.values() if c["Names"] == ["/phonos-db-core"]) == 1
    assert ("DELETE", "/containers/phonosdbcore0000", {"force": "1"}, None) in docker.calls
    assert new["body"]["HostConfig"]["Mounts"][0]["Source"] == "phonos-db-core-data"  # data volume kept


def test_docker_backend_refuses_foreign_container_with_same_name(docker):
    docker.add("ffffffffffff0000", "phonos-db-core", {"com.example": "x"})
    ok, why = rb._start_docker({"port": 6383, "password": "pw"})
    assert not ok and "not created by Phonos" in why


def test_core_redis_cannot_be_removed_or_reconfigured_from_the_panel(docker):
    rb._start_docker({"port": 6383, "password": "pw-123456"})
    with pytest.raises(ValueError, match="Phonos itself uses"):
        cm.remove("phonos-db-core")
    with pytest.raises(ValueError, match="cannot be changed"):
        cm.current_config("phonos-db-core")
    listed = cm.list_containers()["containers"]["database"]
    assert [c["core"] for c in listed if c["name"] == "phonos-db-core"] == [True]
    # Removal only with explicit confirmation; the next start creates it again.
    out = cm.remove("phonos-db-core", confirm_core=True)
    assert out["core"] is True and docker._find("phonos-db-core") is None


def test_docker_unavailable(monkeypatch, tmp_path):
    cm.set_client(cm.DockerAPI(("unix", str(tmp_path / "none.sock"))))
    try:
        ok, why = rb._start_docker({"port": 6383, "password": "pw"})
        assert not ok and "not installed or not running" in why
    finally:
        cm.set_client(None)


def test_launcher_runs_bootstrap_with_base_dir(tmp_path, monkeypatch):
    from phonos_app import launcher

    seen = []
    with patch("phonos_app.helpers.redis_bootstrap.ensure_redis",
               side_effect=lambda base, mode: seen.append((base, mode)) or {"backend": "skipped", "detail": ""}):
        launcher._ensure_redis(tmp_path, "production")
    assert seen == [(tmp_path, "production")]
