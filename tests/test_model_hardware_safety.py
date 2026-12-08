"""Hardware safety of the self-hosted model containers.

A CellGemma container on an AVX-only Xeon died with exit 132 (SIGILL) inside Intel MKL's AVX-512 ``sCos`` kernel,
in the middle of the first request. The shared model server now caps MKL to the CPU, proves the math libraries work
in a child process before loading weights, checks the GPU's compute capability, and Phonos explains crash codes.
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from phonos_app.helpers import container_manager as cm
from phonos_app.helpers import model_deploy as md
from phonos_app.helpers import resource_guard as rg
from phonos_app.helpers.model_catalog import CATALOG_BY_ID, compute_capability_tuple, fit_for, gpu_compute_problem

ROOT = Path(__file__).resolve().parents[1]

AVX_ONLY = {"sse2", "lm", "sse4_2", "avx", "f16c"}                      # Xeon E5-2660 v2 (Ivy Bridge)
AVX2 = AVX_ONLY | {"avx2", "fma", "bmi2"}
AVX512 = AVX2 | {"avx512f", "avx512bw", "avx512dq", "avx512vl", "avx512cd"}


@pytest.fixture()
def server(monkeypatch):
    if "fastapi" not in sys.modules:  # the container's web framework is not needed for the hardware helpers
        try:
            import fastapi  # noqa: F401
        except ImportError:
            stub = types.ModuleType("fastapi")
            stub.Body = stub.FastAPI = stub.HTTPException = object
            responses = types.ModuleType("fastapi.responses")
            responses.JSONResponse = object
            monkeypatch.setitem(sys.modules, "fastapi", stub)
            monkeypatch.setitem(sys.modules, "fastapi.responses", responses)
    for key in ("MKL_ENABLE_INSTRUCTIONS", "ONEDNN_MAX_CPU_ISA", "ATEN_CPU_CAPABILITY", "PHONOS_MIN_COMPUTE_CAPABILITY"):
        monkeypatch.delenv(key, raising=False)
    spec = importlib.util.spec_from_file_location("phonos_server_hw", ROOT / "deploy/models/common/phonos_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for key in ("MKL_ENABLE_INSTRUCTIONS", "ONEDNN_MAX_CPU_ISA", "ATEN_CPU_CAPABILITY"):
        monkeypatch.delenv(key, raising=False)  # what the import itself decided for this test machine
    return module


# ---------------------------------------------------------------------------
# CPU tier and MKL cap
# ---------------------------------------------------------------------------
def test_cpu_isa_tiers(server):
    assert server.cpu_isa(AVX512) == "avx512"
    assert server.cpu_isa(AVX2) == "avx2"
    assert server.cpu_isa(AVX_ONLY) == "avx"
    assert server.cpu_isa({"sse2", "lm", "sse4_2"}) == "sse4_2"
    assert server.cpu_isa({"sse2", "lm"}) == "baseline"
    assert server.cpu_isa({"asimd", "fp"}) == "unknown"          # ARM: nothing to cap
    assert server.cpu_isa({"sse2", "lm", "avx", "avx2"}) == "avx"  # AVX2 without FMA is not the AVX2 tier


def test_avx_only_cpu_is_pinned_to_sse42(server):
    env = {}
    decision = server.apply_cpu_safety(AVX_ONLY, env)
    assert env["MKL_ENABLE_INSTRUCTIONS"] == "SSE4_2"
    assert decision == {"isa": "avx", "mkl_cap": "SSE4_2", "avx2": False}


@pytest.mark.parametrize("flags", [AVX2, AVX512, {"asimd"}])
def test_modern_and_arm_cpus_keep_full_speed(server, flags):
    env = {}
    server.apply_cpu_safety(flags, env)
    assert "MKL_ENABLE_INSTRUCTIONS" not in env


def test_an_operator_setting_is_never_overridden(server):
    env = {"MKL_ENABLE_INSTRUCTIONS": "AVX2"}
    assert server.apply_cpu_safety(AVX_ONLY, env)["mkl_cap"] == "AVX2"
    assert env["MKL_ENABLE_INSTRUCTIONS"] == "AVX2"


# ---------------------------------------------------------------------------
# Self-test before the weights load
# ---------------------------------------------------------------------------
def test_canary_runs_in_a_child_and_passes_here(server):
    ok, detail = server.run_cpu_canary()
    assert ok, detail                     # without torch it is skipped, with torch every op must work


def test_canary_reports_a_killed_child_as_sigill(server, monkeypatch):
    done = types.SimpleNamespace(returncode=-4, stdout="", stderr="Fatal Python error: Illegal instruction\n")
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: done)
    ok, detail = server.run_cpu_canary()
    assert not ok and detail.startswith("SIGILL") and "Illegal instruction" in detail


def test_preflight_relaxes_the_math_libraries_when_the_canary_dies(server, monkeypatch):
    calls = []

    def fake(extra_env=None, timeout=240):
        calls.append(dict(extra_env or {}))
        return (True, "CANARY_OK") if extra_env else (False, "SIGILL")

    monkeypatch.setattr(server, "run_cpu_canary", fake)
    server.cpu_preflight()
    cpu = server.HARDWARE["cpu"]
    assert cpu["canary"] == "ok (compatibility mode)" and cpu["first_failure"] == "SIGILL"
    assert calls[0] == {} and calls[1]["MKL_ENABLE_INSTRUCTIONS"] == "SSE4_2"
    assert server.os.environ["MKL_ENABLE_INSTRUCTIONS"] == "SSE4_2"   # the model loads with the working setting


def test_preflight_fails_with_a_readable_message_instead_of_crashing_later(server, monkeypatch):
    monkeypatch.setattr(server, "run_cpu_canary", lambda extra_env=None, timeout=240: (False, "SIGILL"))
    with pytest.raises(RuntimeError, match="crashes the math libraries.*AVX2 or on an NVIDIA GPU"):
        server.cpu_preflight()
    assert server.HARDWARE["cpu"]["canary"] == "failed"


def test_preflight_on_a_healthy_cpu_changes_nothing(server, monkeypatch):
    monkeypatch.setattr(server, "run_cpu_canary", lambda extra_env=None, timeout=240: (True, "CANARY_OK"))
    server.cpu_preflight()
    assert server.HARDWARE["cpu"]["canary"] == "ok" and "MKL_ENABLE_INSTRUCTIONS" not in server.os.environ


# ---------------------------------------------------------------------------
# GPU containers: a GPU must exist and be new enough
# ---------------------------------------------------------------------------
def test_gpu_container_without_a_visible_gpu_says_how_to_fix_it(server, monkeypatch):
    monkeypatch.setattr(server, "gpu_info", lambda: [])
    with pytest.raises(RuntimeError, match="no NVIDIA GPU is visible.*Container Toolkit"):
        server.gpu_preflight()


def test_gpu_compute_capability_is_enforced_in_the_container(server, monkeypatch):
    monkeypatch.setattr(server, "gpu_info", lambda: [{"name": "Tesla P40", "compute_capability": "6.1", "vram_gb": 24}])
    monkeypatch.setenv("PHONOS_MIN_COMPUTE_CAPABILITY", "8.0")
    with pytest.raises(RuntimeError, match=r"compute capability 8\.0 or higher.*Tesla P40 \(6\.1\)"):
        server.gpu_preflight()
    monkeypatch.setattr(server, "gpu_info", lambda: [{"name": "A100", "compute_capability": "8.0", "vram_gb": 40}])
    server.gpu_preflight()
    assert server.HARDWARE["gpu"][0]["name"] == "A100"


def test_hardware_preflight_picks_the_check_for_the_device(server, monkeypatch):
    seen = []
    monkeypatch.setattr(server, "gpu_preflight", lambda: seen.append("gpu"))
    monkeypatch.setattr(server, "cpu_preflight", lambda: seen.append("cpu"))
    monkeypatch.setattr(server, "DEVICE", "cuda")
    server.hardware_preflight()
    monkeypatch.setattr(server, "DEVICE", "cpu")
    server.hardware_preflight()
    assert seen == ["gpu", "cpu"]


def test_every_model_server_runs_the_preflight_before_load():
    source = (ROOT / "deploy/models/common/phonos_server.py").read_text()
    assert source.index("hardware_preflight()") < source.index("            load()")
    assert "faulthandler.enable()" in source


# ---------------------------------------------------------------------------
# Phonos side: catalog, deploy and container status
# ---------------------------------------------------------------------------
def test_compute_capability_helpers():
    assert compute_capability_tuple("8.9") == (8, 9) and compute_capability_tuple("9") == (9, 0)
    assert compute_capability_tuple("") is None and compute_capability_tuple("n/a") is None
    evo2 = CATALOG_BY_ID["evo2"]
    assert evo2["min_compute_capability"] == "8.0"
    old = [{"name": "GTX 1080", "vram_gb": 8, "compute_capability": "6.1"}]
    assert "compute capability 8.0 or higher" in gpu_compute_problem(evo2, old)
    assert gpu_compute_problem(evo2, [{"name": "L4", "vram_gb": 24, "compute_capability": "8.9"}]) == ""
    assert gpu_compute_problem(evo2, [{"name": "old driver", "vram_gb": 24}]) == ""  # unknown: the container checks
    assert gpu_compute_problem(CATALOG_BY_ID["esmfold"], old) == ""                   # no requirement


def test_an_old_gpu_is_not_offered_for_a_model_that_needs_ampere():
    hw = {"max_vram_gb": 24, "ram_gb": 64, "gpus": [{"name": "Tesla P40", "vram_gb": 24, "compute_capability": "6.1"}]}
    fit = fit_for(CATALOG_BY_ID["evo2"], hw)
    assert fit["level"] == "no" and "compute capability 8.0" in fit["reason"]
    hw["gpus"][0]["compute_capability"] = "8.9"
    assert fit_for(CATALOG_BY_ID["evo2"], hw)["level"] == "good"


def test_exit_codes_are_explained():
    assert "illegal CPU instruction" in rg.explain_exit_code(132)
    assert "out of memory" in rg.explain_exit_code(137)
    assert "segmentation fault" in rg.explain_exit_code(139)
    assert rg.explain_exit_code(0) == "" and rg.explain_exit_code(1) == ""


def test_container_status_carries_the_crash_reason(monkeypatch):
    base = {"Id": "a" * 64, "Name": "/phonos-model-cellgemma", "Config": {"Image": "phonos/model-cellgemma", "Labels": {}},
            "HostConfig": {}, "Mounts": []}
    state = {}
    monkeypatch.setattr(cm, "_inspect_managed", lambda ref, allow_other=False: {**base, "State": state})
    state.update({"Status": "exited", "ExitCode": 132})
    assert "illegal CPU instruction" in cm.inspect("phonos-model-cellgemma")["exit_reason"]
    state.update({"Status": "running", "ExitCode": 0})
    assert cm.inspect("phonos-model-cellgemma")["exit_reason"] == ""


def test_deploy_log_shows_what_the_container_found(monkeypatch):
    lines = []
    monkeypatch.setattr(md, "_log", lambda job, line, **kw: lines.append(line))
    md._log_hardware("j", {"hardware": {"cpu": {"isa": "avx", "canary": "ok", "mkl_cap": "SSE4_2"}, "gpu": []}})
    md._log_hardware("j", {"hardware": {"cpu": {"isa": "avx", "canary": "ok (compatibility mode)",
                                                "mode": "MKL cap SSE4.2"}, "gpu": []}})
    md._log_hardware("j", {"hardware": {"cpu": {}, "gpu": [{"name": "L4", "compute_capability": "8.9", "vram_gb": 24}]}})
    md._log_hardware("j", {})
    assert "no AVX2" in lines[0] and "compatibility mode" in lines[1] and "L4 (compute capability 8.9" in lines[2]
    assert len(lines) == 3


def test_deploy_passes_the_gpu_requirement_into_the_container():
    source = (ROOT / "phonos_app/helpers/model_deploy.py").read_text()
    assert "PHONOS_MIN_COMPUTE_CAPABILITY" in source and "gpu_compute_problem(model, detect_gpus())" in source
    assert "resource_guard.explain_exit_code" in source
