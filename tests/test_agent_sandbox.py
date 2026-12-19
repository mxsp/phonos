"""Copilot code sandbox (helpers/sandbox_container.py, deploy/sandbox, python_session).

Docker is never contacted: the FakeDocker from test_phonos_shell stands in.
The REPL server (deploy/sandbox/repl.py) is exercised as a real local process.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from phonos_app.agent import cowork_tools, shell_exec
from phonos_app.agent.tools import ToolContext, ToolError
from phonos_app.helpers import container_manager as cm
from phonos_app.helpers import sandbox_container as sbx
from tests.test_phonos_shell import FakeDocker

SANDBOX_DIR = Path(__file__).resolve().parents[1] / "deploy" / "sandbox"


@pytest.fixture
def docker(monkeypatch):
    fake = FakeDocker()
    cm.set_client(fake)
    monkeypatch.setattr(sbx, "_shared", lambda: None)  # no shared (Redis) clock in these tests
    sbx._last_used.clear()
    sbx._building.update({"thread": None, "error": "", "image": ""})
    sbx.configure({})
    yield fake
    cm.set_client(None)
    sbx._last_used.clear()
    sbx.configure({})


def test_recipe_is_scientific_python_and_ships_the_repl():
    dockerfile = (SANDBOX_DIR / "Dockerfile").read_text()
    assert "FROM python:3.12" in dockerfile and "COPY repl.py" in dockerfile and "USER phonos" in dockerfile
    reqs = (SANDBOX_DIR / "requirements.txt").read_text()
    for package in ("numpy", "pandas", "matplotlib", "biopython", "rdkit",
                    "openmm", "mdanalysis", "ase", "parmed", "qiskit", "qiskit-aer"):
        assert package in reqs
    assert "xtb" in dockerfile  # xTB binary comes from Debian apt (no Python 3.12 wheel)
    assert sbx.image_ref().startswith("phonos/sandbox:")


def test_create_body_is_locked_down():
    body = sbx.create_body(7, "phonos/sandbox:x")
    hc = body["HostConfig"]
    assert hc["NetworkMode"] == "none" and body["NetworkDisabled"] is True
    assert hc["ReadonlyRootfs"] is True and hc["CapDrop"] == ["ALL"]
    assert "no-new-privileges:true" in hc["SecurityOpt"] and hc["Privileged"] is False
    assert body["User"] == "1000:1000" and hc["PidsLimit"] and hc["Memory"] == hc["MemorySwap"]
    assert not any("TOKEN" in item for item in body["Env"])
    assert hc["RestartPolicy"] == {"Name": "no"}
    networked = sbx.create_body(7, "img", network=True)["HostConfig"]["NetworkMode"]
    assert networked == "bridge"  # never "host"


def test_nothing_is_built_until_an_admin_prepares_it(docker):
    sbx.configure({"sandbox_deploy": "on_demand"})  # the operator turned automatic deployment off
    with pytest.raises(sbx.SandboxNotPrepared, match="Prepare sandbox"):
        sbx.ensure(3)
    assert docker.builds == []  # explicit start: no automatic image build
    assert sbx.prepare()["state"] == "building"
    sbx._building["thread"].join(5)
    assert docker.builds == [sbx.image_ref()]
    cid = sbx.ensure(3)
    container = docker.containers["phonos-sbx-u3"]
    assert container["Id"] == cid and container["State"]["Running"]
    assert container["body"]["HostConfig"]["NetworkMode"] == "none"


def test_network_change_recreates_and_idle_sandboxes_are_reaped(docker):
    docker.images.add(sbx.image_ref())
    first = sbx.ensure(4)
    second = sbx.ensure(4, network=True)
    assert docker.containers["phonos-sbx-u4"]["body"]["HostConfig"]["NetworkMode"] == "bridge"
    assert first == second  # same name → same fake id; but it was deleted and created again
    assert [c for c in docker.calls if c[0] == "DELETE"]
    reaped = sbx.reap_idle(now=sbx._last_used[4] + sbx.IDLE_SECONDS + 1)
    assert reaped == [4] and "phonos-sbx-u4" not in docker.containers


def test_sandbox_runs_carry_no_phonos_token(monkeypatch):
    seen = {}
    monkeypatch.setattr(shell_exec.sbx, "ensure", lambda user_id, network=False: "cid-sbx")
    monkeypatch.setattr(shell_exec.sbx, "touch", lambda user_id: None)
    monkeypatch.setattr(shell_exec, "_put_archive", lambda cid, data, path="/home/phonos": None)
    monkeypatch.setattr(shell_exec, "_get_archive", lambda cid, path=shell_exec.WORKDIR: None)
    monkeypatch.setattr(shell_exec, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(shell_exec.workspace, "snapshot", lambda owner: set())
    monkeypatch.setattr(shell_exec.workspace, "pack", lambda owner, uid=1000, gid=1000: b"")

    def fake_exec(cid, user_id, username, phonos_url, command, timeout_s, should_stop=None, env=None):
        seen.update(cid=cid, env=env, command=command)
        return {"exit_code": 0, "output": "ok", "truncated": False, "timed_out": False, "stopped": False}

    monkeypatch.setattr(shell_exec, "_exec", fake_exec)
    result = shell_exec.run(None, user_id=1, username="a", phonos_url="http://x", command="python3 -V",
                            backend="sandbox")
    assert seen["cid"] == "cid-sbx" and result["backend"] == "sandbox" and result["network"] is False
    assert not any("PHONOS_SHELL_TOKEN" in item or "PHONOS_URL" in item for item in seen["env"])


def _ctx(extras=None):
    return ToolContext(db=None, user_id=1, is_admin=True, chat_id=5,
                       extras={"exec_backend": "sandbox", "phonos_url": "http://x", **(extras or {})})


def test_python_session_parses_session_meta_and_phonos_cli_uses_the_shell(monkeypatch):
    calls = []
    monkeypatch.setattr(cowork_tools, "_ws", lambda *a, **k: None)
    monkeypatch.setattr(cowork_tools.shell_exec, "availability", lambda is_admin, *a, **kw: {"available": True})

    def fake_run(db, **kwargs):
        calls.append(kwargs)
        output = '42\n[session] {"cell": 2, "fresh_session": false, "figures": ["figures/cell2_1.png"], "names": ["x"]}'
        return {"exit_code": 0, "output": output, "duration_s": 0.1, "files_changed": []}

    monkeypatch.setattr(cowork_tools.shell_exec, "run", fake_run)
    result = cowork_tools.python_session(_ctx(), {"code": "x + 1"})
    assert result["output"] == "42" and result["session"]["cell"] == 2
    assert "repl.py run .copilot/session_cell.py" in calls[0]["command"] and calls[0]["backend"] == "sandbox"
    assert "1 figure" in result["summary"]
    cowork_tools.phonos_cli(_ctx(), {"args": "models"})
    assert calls[-1]["backend"] == "shell"
    with pytest.raises(ToolError):
        cowork_tools.python_session(_ctx({"exec_backend": "shell"}), {"code": "1"})


def test_new_figures_become_image_artifacts(monkeypatch):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    created = []
    monkeypatch.setattr(cowork_tools.workspace, "read_bytes",
                        lambda owner, path: (png if path.endswith(".png") else b"a,b\n1,2\n", path))
    from phonos_app.agent import artifact_tools

    def fake_new(ctx, *, kind, title, content, note="", language="", project_id=None):
        created.append((kind, title, content[:22]))
        return {"uid": f"art_{len(created)}"}, {"type": "artifact", "uid": f"art_{len(created)}"}

    monkeypatch.setattr(artifact_tools, "new_artifact", fake_new)
    briefs, events = cowork_tools._figure_artifacts(_ctx(), ["figures/plot.png", "out.csv", ".copilot/x.png",
                                                             "notes.txt"])
    assert [b["kind"] for b in briefs] == ["image", "csv"] and len(events) == 2
    assert created[0][2] == "data:image/png;base64,"


def test_image_artifacts_accept_only_real_images():
    from phonos_app.agent import artifacts

    url = artifacts.image_data_url(b"\x89PNG\r\n\x1a\n1234")
    assert artifacts.image_bytes(url)[1] == "image/png"
    with pytest.raises(artifacts.ArtifactError):
        artifacts.image_data_url(b"<svg onload=alert(1)>")
    with pytest.raises(artifacts.ArtifactError):
        artifacts._check_kind_content("image", "javascript:alert(1)")


def test_repl_keeps_state_between_cells(tmp_path):
    env = {**os.environ, "PHONOS_REPL_DIR": str(tmp_path)}
    repl = str(SANDBOX_DIR / "repl.py")
    (tmp_path / "a.py").write_text("x = 20\n")
    (tmp_path / "b.py").write_text("x * 2 + 2\n")

    def run(*args):
        return subprocess.run([sys.executable, repl, *args], cwd=tmp_path, env=env, capture_output=True,
                              text=True, timeout=30)

    try:
        first = run("run", "a.py")
        second = run("run", "b.py")
        assert first.returncode == 0 and '"fresh_session": true' in first.stdout
        assert second.returncode == 0 and second.stdout.startswith("42") and '"cell": 2' in second.stdout
    finally:
        run("reset")


def test_output_retains_real_tail_across_split_docker_frames():
    from phonos_app.agent import store
    import json

    output = shell_exec._OutputWindow(65536)
    pending = bytearray()
    for data in [b"START"] + [b"x" * 8000] * 100 + [b"FINAL DIAGNOSTIC"]:
        frame = b"\x01\x00\x00\x00" + len(data).to_bytes(4, "big") + data
        for part in (frame[:5], frame[5:]):
            pending.extend(part)
            pending = shell_exec._demux(pending, output)
    assert not pending and output.truncated and len(output.head) + len(output.tail) == 65536
    text = json.loads(store.trim_result({"ok": False, "exit_code": 1, "output": output.text()}))["output"]
    assert text.startswith("START") and text.endswith("FINAL DIAGNOSTIC")


@pytest.mark.parametrize("code, flags, kind", [
    (0, {"stopped": True}, "interrupted"), (None, {}, "interrupted"),
    (137, {"timed_out": True}, "timeout"), (1, {}, "dependency"),
])
def test_command_outcome_is_actionable(monkeypatch, code, flags, kind):
    monkeypatch.setattr(cowork_tools.shell_exec, "availability", lambda *a, **k: {"available": True})
    monkeypatch.setattr(cowork_tools.shell_exec, "run", lambda *a, **k: {
        "exit_code": code, "output": "ModuleNotFoundError: No module named example", **flags})
    result = cowork_tools.run_command(_ctx(), {"command": "example"})
    assert not result["ok"] and result["error_kind"] == kind and result["error"]


def test_busy_project_never_reuses_another_network_policy(docker):
    docker.images.add(sbx.image_ref())
    owner = sbx.owner_of(10, 32)
    sbx.ensure(10, project_id=32, network=True)
    with sbx.running(owner):
        with pytest.raises(sbx.SandboxPreparing):
            sbx.ensure(11, project_id=32, network=False)
    sbx.ensure(11, project_id=32, network=False)
    assert docker.containers[sbx.container_name(owner)]["body"]["HostConfig"]["NetworkMode"] == "none"


def test_sandbox_runs_without_server_url_but_shell_still_requires_it(monkeypatch):
    from phonos_app.helpers import shell_container
    monkeypatch.setattr(shell_container, "own_url", lambda: None)
    monkeypatch.setattr(shell_exec, "availability", lambda *a, **k: {"available": True})
    monkeypatch.setattr(shell_exec, "run", lambda db, **kw: {"exit_code": 0, "output": "42"})
    ctx = _ctx({"phonos_url": ""})
    assert cowork_tools.run_command(ctx, {"command": "echo 42"})["ok"]
    with pytest.raises(ToolError, match="server address"):
        cowork_tools._shell_context(ctx, "shell")
