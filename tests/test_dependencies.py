"""`phonos deps` (phonos_app/helpers/dependencies.py) and the co-install options of scripts/setup.sh.

    .venv/bin/python -m pytest tests/test_dependencies.py -q
"""
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import dependencies as deps  # noqa: E402


@pytest.fixture
def quiet(monkeypatch):
    """Everything external answers 'fine' unless a test says otherwise."""
    monkeypatch.setattr(deps, "check_redis", lambda base, ensure: deps._item("Redis", True, "managed"))
    monkeypatch.setattr(deps, "check_docker", lambda: deps._item("Docker", True, "ok", False))
    monkeypatch.setattr(deps, "check_gpu", lambda: deps._item("NVIDIA GPU", False, "none", False))


def test_report_ok_when_required_present(tmp_path, quiet, monkeypatch):
    monkeypatch.setattr(deps.importlib.util, "find_spec", lambda name: object())
    rep = deps.report(tmp_path)
    assert rep["ok"] is True
    names = [i["name"] for i in rep["items"]]
    assert names[0] == "Python" and "Redis" in names and "Docker" in names


def test_missing_required_package_fails_with_fix(tmp_path, quiet, monkeypatch):
    monkeypatch.setattr(deps.importlib.util, "find_spec", lambda name: None if name == "rdkit" else object())
    rep = deps.report(tmp_path)
    rd = next(i for i in rep["items"] if i["name"] == "Python package rdkit")
    assert rep["ok"] is False and not rd["ok"] and "pip install -e ." in rd["fix"]


def test_missing_optional_extra_does_not_fail(tmp_path, quiet, monkeypatch):
    monkeypatch.setattr(deps.importlib.util, "find_spec", lambda name: None if name in ("docker", "qiskit") else object())
    rep = deps.report(tmp_path)
    dk = next(i for i in rep["items"] if i["name"] == "Python package docker")
    assert rep["ok"] is True and dk["fix"].endswith("-e '.[docker]'")


def test_redis_ensure_uses_bootstrap(tmp_path, monkeypatch):
    from phonos_app.helpers import redis_bootstrap as rb

    monkeypatch.setattr(rb, "ensure_redis", lambda base, mode: {"backend": "docker", "detail": "127.0.0.1:6381"})
    assert deps.check_redis(tmp_path, True)["ok"] is True
    monkeypatch.setattr(rb, "ensure_redis", lambda base, mode: {"backend": "memory", "detail": "docker: no"})
    item = deps.check_redis(tmp_path, True)
    assert item["ok"] is False and "redis-server" in item["fix"]


def test_gpu_driver_mismatch_says_reboot(monkeypatch):
    monkeypatch.setattr(deps.shutil, "which", lambda name: "/usr/bin/nvidia-smi")
    monkeypatch.setattr(deps.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
        returncode=18, stdout="Failed to initialize NVML: Driver/library version mismatch\n", stderr=""))
    item = deps.check_gpu()
    assert not item["ok"] and "Reboot" in item["fix"]


def test_gpu_absent_is_optional(monkeypatch):
    monkeypatch.setattr(deps.shutil, "which", lambda name: None)
    item = deps.check_gpu()
    assert item["required"] is False and not item["ok"]


def test_print_report_marks(capsys, tmp_path, quiet, monkeypatch):
    monkeypatch.setattr(deps.importlib.util, "find_spec", lambda name: None if name == "geoip2" else object())
    deps.print_report(deps.report(tmp_path))
    out = capsys.readouterr().out
    assert "[OK  ] Python" in out and "[--  ] Python package geoip2" in out and "All required pieces" in out


def test_cli_has_deps_command():
    from phonos_app.cli import build_cli_parser

    args = build_cli_parser().parse_args(["deps", "--ensure", "--json"])
    assert args.cmd == "deps" and args.ensure and args.json_output


def test_setup_script_options():
    script = ROOT / "scripts" / "setup.sh"
    assert subprocess.run(["bash", "-n", str(script)], check=False).returncode == 0
    help_text = subprocess.run(["bash", str(script), "--help"], capture_output=True, text=True, check=False).stdout
    assert "--all-extras" in help_text and "--with-gpu" in help_text and "phonos deps --ensure" in help_text
    text = script.read_text()
    assert 'pip" install -e ".[$EXTRAS]"' in text and 'EXTRAS="docker"' in text
    assert "install_gpu_runtime" in text and "nvidia-ctk runtime configure --runtime=docker" in text
    assert "deps --ensure" in text
    assert "[docker]" in (ROOT / "deploy" / "install-server.sh").read_text()
    assert '".[docker]"' in (ROOT / "scripts" / "setup.ps1").read_text()
