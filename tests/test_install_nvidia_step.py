"""deploy/install-server.sh: the optional NVIDIA Container Toolkit step, run with stubbed system commands."""
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "install-server.sh"


def _function_text():
    text = SCRIPT.read_text()
    return re.search(r"# --- nvidia toolkit begin\n(.*?)# --- nvidia toolkit end", text, re.S).group(1)


def _stub(dirpath, name, body):
    path = dirpath / name
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def run_step(tmp_path, *, gpu=True, runtime=False, apt_ok=True, skip_nvidia=0, skip_docker=0):
    stubs, log = tmp_path / "stubs", tmp_path / "calls.log"
    stubs.mkdir()
    configured = tmp_path / "configured"
    if runtime:
        configured.touch()
    _stub(stubs, "nvidia-smi", "exit 0" if gpu else "exit 1")
    _stub(stubs, "docker", f'if [ -e {configured} ]; then echo \'{{"nvidia":{{}},"runc":{{}}}}\'; else echo \'{{"runc":{{}}}}\'; fi')
    _stub(stubs, "apt-get", f'echo "apt-get $*" >> {log}; exit {0 if apt_ok else 1}')
    _stub(stubs, "gpg", f'echo "gpg $*" >> {log}; cat > "${{@: -1}}"')
    _stub(stubs, "curl", 'echo "deb https://nvidia.github.io/libnvidia-container/stable/deb/ /"')
    _stub(stubs, "nvidia-ctk", f'echo "nvidia-ctk $*" >> {log}')
    _stub(stubs, "systemctl", f'echo "systemctl $*" >> {log}; touch {configured}')
    script = f"""set -euo pipefail
warn() {{ echo "Warning: $*" >&2; }}
SKIP_NVIDIA={skip_nvidia}; SKIP_DOCKER={skip_docker}
export PHONOS_NVIDIA_KEYRING={tmp_path}/keyring.gpg PHONOS_NVIDIA_APT_LIST={tmp_path}/nvidia.list
{_function_text()}
install_nvidia_toolkit
echo "STATE=$NVIDIA_STATE"
"""
    env = dict(os.environ, PATH=f"{stubs}:/usr/bin:/bin")
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30)
    calls = log.read_text().splitlines() if log.exists() else []
    state = re.search(r"STATE=(.*)", out.stdout)
    return out, state.group(1) if state else None, calls


def test_installs_enables_and_restarts_docker_once(tmp_path):
    out, state, calls = run_step(tmp_path)
    assert out.returncode == 0 and state == "enabled", out.stderr
    assert any(c.startswith("apt-get install") and "nvidia-container-toolkit" in c for c in calls)
    assert "nvidia-ctk runtime configure --runtime=docker" in calls
    assert calls.count("systemctl restart docker") == 1
    assert "signed-by=" in (tmp_path / "nvidia.list").read_text()  # apt source pinned to the NVIDIA key


@pytest.mark.parametrize("kwargs,state", [
    ({"gpu": False}, "not needed"),
    ({"runtime": True}, "already set up"),
    ({"skip_nvidia": 1}, "skipped"),
    ({"skip_docker": 1}, "not needed"),
])
def test_leaves_docker_alone_when_not_needed(tmp_path, kwargs, state):
    out, got, calls = run_step(tmp_path, **kwargs)
    assert out.returncode == 0 and got == state, out.stderr
    assert calls == []  # no install, no configure, no Docker restart


def test_a_failed_install_warns_but_never_fails_the_installer(tmp_path):
    out, state, calls = run_step(tmp_path, apt_ok=False)
    assert out.returncode == 0 and state == "failed"
    assert "Warning:" in out.stderr and "systemctl restart docker" not in calls
