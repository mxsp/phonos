"""Memory guard for model / sandbox containers (helpers/resource_guard.py) and its use in the deploy paths."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from phonos_app.helpers import container_manager as cm
from phonos_app.helpers import resource_guard as rg
from phonos_app.helpers.model_catalog import CATALOG_BY_ID

GIB = rg.GIB
ROOT = Path(__file__).resolve().parents[1]


class GuardDocker:
    """Just enough of the Docker API for the guard: /info, list, inspect, update, stop, stats."""

    def __init__(self, total=32 * GIB, ncpu=8):
        self.total, self.ncpu = total, ncpu
        self.containers = {}
        self.calls = []

    def add(self, name, labels, *, memory=0, swap=0, policy="unless-stopped", running=True, restarts=0, usage=0):
        cid = (name.replace("-", "") + "0" * 64)[:64]
        self.containers[cid] = {"Id": cid, "Name": "/" + name, "Labels": labels, "RestartCount": restarts,
                                "HostConfig": {"Memory": memory, "MemorySwap": swap,
                                               "RestartPolicy": {"Name": policy}},
                                "State": {"Running": running}, "usage": usage}
        return cid

    def json(self, method, path, params=None, body=None, timeout=None, ok=None):
        self.calls.append((method, path, body))
        if path == "/info":
            return {"MemTotal": self.total, "NCPU": self.ncpu}
        if path == "/containers/json":
            rows = [c for c in self.containers.values() if params.get("all") == "1" or c["State"]["Running"]]
            return [{"Id": c["Id"], "Names": [c["Name"]], "Labels": c["Labels"]} for c in rows]
        parts = path.strip("/").split("/")
        c = self.containers[parts[1]]
        if parts[2] == "json":
            return {**c, "Config": {"Labels": c["Labels"]}}
        if parts[2] == "update":
            if "RestartPolicy" in body:
                c["HostConfig"]["RestartPolicy"] = body["RestartPolicy"]
            if "Memory" in body:
                c["HostConfig"].update(Memory=body["Memory"], MemorySwap=body["MemorySwap"])
            return {}
        if parts[2] == "stop":
            c["State"]["Running"] = False
            return None
        if parts[2] == "stats":
            return {"memory_stats": {"usage": c["usage"], "stats": {"inactive_file": 0}}}
        raise AssertionError(path)


@pytest.fixture
def docker(monkeypatch):
    fake = GuardDocker()
    cm.set_client(fake)
    rg.EVENTS.clear()
    monkeypatch.delenv("PHONOS_RESERVED_MEMORY_GB", raising=False)
    yield fake
    cm.set_client(None)
    rg.EVENTS.clear()


def test_reserve_keeps_room_for_the_system(monkeypatch):
    monkeypatch.delenv("PHONOS_RESERVED_MEMORY_GB", raising=False)
    assert rg.safe_cap(16 * GIB) == 12 * GIB
    assert rg.safe_cap(32 * GIB) == 24 * GIB
    assert rg.safe_cap(128 * GIB) == 120 * GIB  # reserve is at most 8 GB
    assert rg.safe_cap(6 * GIB) == 4 * GIB      # and at least 2 GB
    monkeypatch.setenv("PHONOS_RESERVED_MEMORY_GB", "4")
    assert rg.safe_cap(32 * GIB) == 28 * GIB


def test_cellgemma_is_refused_on_a_small_pc_and_limited_on_a_large_one():
    model = CATALOG_BY_ID["cellgemma"]
    with pytest.raises(rg.ResourceError, match="freeze the machine"):
        rg.plan_memory(model, 16 * GIB, gpu=False)
    plan = rg.plan_memory(model, 32 * GIB, gpu=False, ncpu=8)
    assert plan["limit"] <= rg.safe_cap(32 * GIB) and plan["limit"] >= 18 * GIB
    assert plan["cpus"] == 7.0
    gpu = rg.plan_memory(model, 16 * GIB, gpu=True)
    assert gpu["limit"] == 10 * GIB  # 8 GB host RAM need with a GPU, +25 %


def test_explicit_limit_is_capped_and_the_budget_is_shared():
    model = CATALOG_BY_ID["cellgemma"]
    with pytest.raises(rg.ResourceError, match="more than this Docker host"):
        rg.plan_memory(model, 32 * GIB, gpu=False, requested_gb=30)
    plan = rg.plan_memory(model, 32 * GIB, gpu=False, requested_gb=12)
    assert plan["limit"] == 12 * GIB and "may be stopped" in plan["warning"]
    with pytest.raises(rg.ResourceError, match="Stop another model first"):
        rg.plan_memory(model, 64 * GIB, gpu=False, committed=40 * GIB)
    unknown = rg.plan_memory(model, 0, gpu=False)
    assert unknown["limit"] == 25 * GIB and unknown["warning"]


def test_run_flags_limit_memory_without_swap_and_disable_autostart():
    args = rg.docker_run_args({"limit": 20 * GIB, "cpus": 7.0})
    joined = " ".join(args)
    assert "--memory 20480m --memory-swap 20480m" in joined
    assert "--restart no" in joined and "--oom-score-adj 500" in joined and "--cpus 7" in joined
    # autostart is Phonos' job, never Docker's
    assert "--restart no" in " ".join(rg.docker_run_args({"limit": GIB}, autostart=True))
    cfg = rg.host_config(4 * GIB, model=True)
    assert cfg["MemorySwap"] == cfg["Memory"] and cfg["RestartPolicy"] == {"Name": "no"}
    assert rg.host_config(GIB, model=False)["RestartPolicy"] == {"Name": "no"}


def test_model_containers_from_the_containers_page_are_guarded():
    spec = cm.validate_create({"template": "model-cellgemma", "name": "cg"})
    body, _ = cm.build_create_body(spec)
    hc = body["HostConfig"]
    assert hc["Memory"] == hc["MemorySwap"] == spec["memory_mb"] * 1024 * 1024
    assert hc["RestartPolicy"] == {"Name": "no"} and hc["OomScoreAdj"] == 500
    db = cm.validate_create({"template": "postgres-16", "name": "pg"})
    hc = cm.build_create_body(db)[0]["HostConfig"]
    assert hc["RestartPolicy"] == {"Name": "no"} and hc["MemorySwap"] == hc["Memory"]


def test_check_local_refuses_limits_beyond_the_host(docker):
    with pytest.raises(rg.ResourceError):
        rg.check_local(30 * GIB, name="phonos-model-x")
    docker.add("phonos-model-a", {"phonos.model": "a"}, memory=20 * GIB, swap=20 * GIB, policy="no")
    with pytest.raises(rg.ResourceError, match="Stop another model"):
        rg.check_local(8 * GIB, name="phonos-model-b")
    rg.check_local(8 * GIB, name="phonos-model-a")  # replacing itself is fine
    rg.check_local(2 * GIB, name="phonos-db", model=False)


def test_startup_hardening_fixes_old_unsafe_model_containers(docker):
    old = docker.add("phonos-model-cellgemma", {"phonos.model": "cellgemma"}, memory=0)
    auto = docker.add("phonos-model-esm2", {"phonos.model": "esm2", "phonos.autostart": "true"},
                      memory=4 * GIB, swap=8 * GIB)
    other = docker.add("phonos-postgres", {"phonos.managed": "true", "phonos.kind": "database"}, memory=0)
    changed = rg.harden_existing()
    hc = docker.containers[old]["HostConfig"]
    assert hc["Memory"] == hc["MemorySwap"] == 24 * GIB
    auto_hc = docker.containers[auto]["HostConfig"]
    assert auto_hc["MemorySwap"] == 4 * GIB
    assert docker.containers[other]["HostConfig"]["Memory"] == 0  # not a guarded container
    assert {e["container"] for e in changed} == {"phonos-model-cellgemma", "phonos-model-esm2"}


def test_watchdog_stops_the_biggest_container_under_memory_pressure(docker):
    small = docker.add("phonos-sbx-u1", {"phonos.sandbox": "1"}, memory=2 * GIB, usage=1 * GIB, policy="no")
    big = docker.add("phonos-model-cellgemma", {"phonos.model": "cellgemma"}, memory=24 * GIB, usage=20 * GIB,
                     policy="no")
    calm = rg.watchdog_tick(meminfo=lambda: {"total": 32 * GIB, "available": 8 * GIB})
    assert calm == [] and docker.containers[big]["State"]["Running"]
    events = rg.watchdog_tick(meminfo=lambda: {"total": 32 * GIB, "available": GIB // 2})
    assert not docker.containers[big]["State"]["Running"] and docker.containers[small]["State"]["Running"]
    assert events[0]["kind"] == "stopped" and "low on memory" in events[0]["detail"]


def test_watchdog_stops_crash_looping_models(docker):
    loop = docker.add("phonos-model-x", {"phonos.model": "x"}, memory=4 * GIB, restarts=5, policy="on-failure")
    rg.watchdog_tick(meminfo=lambda: {})
    c = docker.containers[loop]
    assert not c["State"]["Running"] and c["HostConfig"]["RestartPolicy"] == {"Name": "no"}
    assert "crash loop" in rg.EVENTS[0]["detail"]


def test_meminfo_parser(tmp_path):
    path = tmp_path / "meminfo"
    path.write_text("MemTotal:       16384000 kB\nMemFree: 1 kB\nMemAvailable:    4096000 kB\n")
    assert rg.read_meminfo(str(path)) == {"total": 16384000 * 1024, "available": 4096000 * 1024}
    assert rg.read_meminfo(str(tmp_path / "missing")) == {}


def test_model_server_refuses_to_load_what_does_not_fit(monkeypatch, tmp_path):
    import sys
    import types

    if "fastapi" not in sys.modules:  # the container's web framework is not needed for these helpers
        stub = types.ModuleType("fastapi")
        stub.Body = stub.FastAPI = stub.HTTPException = object
        responses = types.ModuleType("fastapi.responses")
        responses.JSONResponse = object
        monkeypatch.setitem(sys.modules, "fastapi", stub)
        monkeypatch.setitem(sys.modules, "fastapi.responses", responses)
    spec = importlib.util.spec_from_file_location("phonos_server_t", ROOT / "deploy/models/common/phonos_server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setattr(server, "memory_limit_bytes", lambda: 16 * GIB)
    with pytest.raises(MemoryError, match="may use only 16.0 GB"):
        server.require_memory(18 * GIB, "CellGemma")
    server.require_memory(8 * GIB, "small")
    with pytest.raises(OSError, match="free disk"):
        server.require_disk(str(tmp_path), 1 << 60, "Download")


def test_cellgemma_recipe_uses_bfloat16_on_cpu():
    source = (ROOT / "deploy/models/cellgemma/server.py").read_text()
    assert "require_memory" in source and "low_cpu_mem_usage=True" in source
    assert '"bfloat16"' in source and "CELLGEMMA_CPU_DTYPE=bfloat16" in (ROOT / "deploy/models/cellgemma/Dockerfile").read_text()
    deploy = (ROOT / "phonos_app/helpers/model_deploy.py").read_text()
    assert '"--restart", "unless-stopped"' not in deploy and "resource_guard.docker_run_args" in deploy


def test_chai1_and_boltz2_cloud_gpu_gets_64gb_and_local_keeps_variable_with_recommendation(monkeypatch):
    monkeypatch.delenv("PHONOS_MODEL_MEMORY_GB", raising=False)
    monkeypatch.delenv("PHONOS_MODEL_MEMORY_GB_CHAI1", raising=False)
    monkeypatch.delenv("PHONOS_MODEL_MEMORY_GB_BOLTZ2", raising=False)

    for mid in ("chai1", "boltz2"):
        model = CATALOG_BY_ID[mid]
        # Cloud GPU (e.g. 218 GB Nebius VM) automatically allocates 64 GB even when co-located
        cloud = rg.plan_memory(model, 218 * GIB, gpu=True, committed=64 * GIB, cloud_gpu=True)
        assert cloud["limit"] == 64 * GIB
        assert cloud["recommendation"] == ""

        # Cloud GPU with tighter remaining headroom gracefully caps to remaining space above default need
        tight = rg.plan_memory(model, 96 * GIB, gpu=True, committed=48 * GIB, cloud_gpu=True)
        assert tight["limit"] == 40 * GIB  # safe_cap(96) = 88, avail = 40 >= default 20

        # Local desktop keeps safe 20 GB default and surfaces 64 GB recommendation
        local = rg.plan_memory(model, 64 * GIB, gpu=True, cloud_gpu=False)
        assert local["limit"] == 20 * GIB
        assert local["recommended_gb"] == 64
        assert "64 GB RAM is recommended" in local["recommendation"]

        # Local explicit variable override works and clears recommendation once >= 64 GB
        local_custom = rg.plan_memory(model, 96 * GIB, gpu=True, requested_gb=64, cloud_gpu=False)
        assert local_custom["limit"] == 64 * GIB
        assert local_custom["recommendation"] == ""

    # Per-model and global local env vars work for variable local limits
    monkeypatch.setenv("PHONOS_MODEL_MEMORY_GB", "36")
    assert rg.plan_memory(CATALOG_BY_ID["boltz2"], 96 * GIB, gpu=True)["limit"] == 36 * GIB
    monkeypatch.setenv("PHONOS_MODEL_MEMORY_GB_CHAI1", "48")
    assert rg.plan_memory(CATALOG_BY_ID["chai1"], 96 * GIB, gpu=True)["limit"] == 48 * GIB
    assert rg.plan_memory(CATALOG_BY_ID["boltz2"], 96 * GIB, gpu=True)["limit"] == 36 * GIB
