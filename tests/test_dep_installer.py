"""In-app dependency installer (Server Settings → Dependencies, setup wizard).

    .venv/bin/python -m pytest tests/test_dep_installer.py -q
"""
import os
import sys
import time
from unittest.mock import patch

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from phonos_app.helpers import dep_installer as inst  # noqa: E402
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401


def _priv(**kw):
    base = {"root": False, "sudo": True, "sudo_nopass": False, "needs_password": True, "can_install": True,
            "package_manager": "apt-get", "platform": "linux", "frozen": False, "init": "systemd"}
    base.update(kw)
    return base


def _wait(job_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = inst.get_job(job_id)
        if j and j["state"] in ("done", "failed"):
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


# --------------------------------------------------------------------------- privilege
def test_prefix_root_needs_no_sudo():
    assert inst._Privileged(_priv(root=True), None, print).prefix() == []


def test_prefix_passwordless_sudo():
    assert inst._Privileged(_priv(sudo_nopass=True), None, print).prefix() == ["sudo", "-n"]


def test_prefix_password_and_missing_password():
    assert inst._Privileged(_priv(), "pw", print).prefix() == ["sudo", "-S", "-p", ""]
    with pytest.raises(inst.NeedsPassword):
        inst._Privileged(_priv(), None, print).prefix()


def test_no_sudo_and_not_root_is_an_error():
    with pytest.raises(RuntimeError):
        inst._Privileged(_priv(sudo=False), None, print).prefix()


def test_password_is_forgotten():
    r = inst._Privileged(_priv(), "pw", print)
    r.forget()
    with pytest.raises(inst.NeedsPassword):
        r.prefix()


# --------------------------------------------------------------------------- package install commands
@pytest.mark.parametrize("pm, expected", [
    ("apk", ["apk", "add", "--no-cache", "docker"]),
    ("dnf", ["dnf", "install", "-y", "moby-engine"]),
    ("pacman", ["pacman", "-S", "--noconfirm", "--needed", "docker"]),
])
def test_install_uses_the_package_manager(pm, expected):
    r = inst._Privileged(_priv(root=True, package_manager=pm), None, lambda *a, **k: None)
    with patch.object(r, "run") as run:
        assert r.install("docker")
    assert run.call_args_list[-1].args[0] == expected


def test_apt_updates_once_and_falls_back_to_alternatives():
    r = inst._Privileged(_priv(root=True), None, lambda *a, **k: None)
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if "docker-compose-v2" in cmd:
            raise RuntimeError("not found")

    with patch.object(r, "run", side_effect=fake_run):
        assert r.install("docker-compose") == "docker-compose-plugin"
        r.install("redis")
    assert sum("update" in c for c in calls) == 1


def test_password_is_never_logged():
    lines = []
    r = inst._Privileged(_priv(sudo_nopass=False), "s3cret-pw", lambda line="", **kw: lines.append(line))
    with patch("subprocess.Popen") as popen:
        proc = popen.return_value
        proc.stdout = iter(["[sudo] password for me:\n", "ok\n"])
        proc.wait.return_value = 0
        r.run(["true"])
    assert not any("s3cret-pw" in line for line in lines)
    assert all("password for" not in line for line in lines)


# --------------------------------------------------------------------------- jobs
def test_job_runs_items_and_reports_results(tmp_path):
    with patch.object(inst, "privilege", return_value=_priv(root=True)), \
            patch.object(inst, "fix_packages", return_value="ok"), \
            patch.object(inst, "fix_redis", return_value="docker"):
        jid = inst.start_fix(tmp_path, ["packages", "redis"])
        job = _wait(jid)
    assert job["state"] == "done"
    assert job["results"] == {"packages": "ok", "redis": "docker"}
    assert job["log_start"] == job["log_total"] - len(job["log"])


def test_job_stops_and_asks_for_password(tmp_path):
    with patch.object(inst, "privilege", return_value=_priv()), \
            patch.object(inst, "fix_docker", side_effect=inst.NeedsPassword()), \
            patch.object(inst, "fix_redis", return_value="docker") as redis:
        job = _wait(inst.start_fix(tmp_path, ["docker", "redis"]))
    assert job["state"] == "failed" and job["results"]["docker"] == "needs password"
    redis.assert_not_called()


def test_unknown_items_are_rejected(tmp_path):
    with pytest.raises(ValueError):
        inst.start_fix(tmp_path, ["rm -rf"])


def test_auto_on_launch_setting(tmp_path, monkeypatch):
    monkeypatch.delenv("PHONOS_AUTO_INSTALL", raising=False)
    monkeypatch.delenv("PHONOS_IN_DOCKER", raising=False)
    # Enabled by default out of the box so Docker/Redis start automatically on launch.
    assert inst.auto_on_launch_enabled(tmp_path)
    inst.save_settings(tmp_path, {"auto_on_launch": False})
    assert not inst.auto_on_launch_enabled(tmp_path)
    inst.save_settings(tmp_path, {"auto_on_launch": True})
    assert inst.auto_on_launch_enabled(tmp_path)
    monkeypatch.setenv("PHONOS_AUTO_INSTALL", "0")
    assert not inst.auto_on_launch_enabled(tmp_path)
    monkeypatch.delenv("PHONOS_AUTO_INSTALL", raising=False)
    monkeypatch.setenv("PHONOS_IN_DOCKER", "1")
    assert not inst.auto_on_launch_enabled(tmp_path)


def test_start_docker_daemon_no_init_skips_service_wait(monkeypatch):
    r = inst._Privileged(_priv(root=True, init="none"), None, lambda *a, **k: None)
    waits = []

    def fake_wait(check, seconds):
        waits.append(seconds)
        return True

    monkeypatch.setattr(inst.shutil, "which", lambda name: "/usr/bin/dockerd" if name == "dockerd" else None)
    monkeypatch.setattr(inst, "_wait_for", fake_wait)
    with patch.object(r, "run") as run:
        inst._start_docker_daemon(r, lambda *a, **k: None)
    assert waits == [40]
    assert any("dockerd" in " ".join(c.args[0]) for c in run.call_args_list)


def test_autofix_on_launch_skips_when_already_done(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONOS_AUTOFIX_DONE", "1")
    with patch.object(inst, "plan", side_effect=AssertionError("should not run")):
        inst.autofix_on_launch(tmp_path, "playground")


def test_plan_marks_fixable_items(tmp_path):
    rep = {"ok": False, "items": [
        {"name": "Python", "ok": True, "required": True, "detail": "", "fix": ""},
        {"name": "Redis", "ok": False, "required": True, "detail": "", "fix": ""},
        {"name": "Docker", "ok": False, "required": False, "detail": "", "fix": ""},
    ]}
    with patch("phonos_app.helpers.dependencies.report", return_value=rep), \
            patch.object(inst, "privilege", return_value=_priv(root=True, package_manager="apk")):
        p = inst.plan(tmp_path)
    assert p["fixable"] == ["docker", "redis"]
    assert {i["name"]: i["auto_fix"] for i in p["items"]} == {"Python": False, "Redis": True, "Docker": True}


# --------------------------------------------------------------------------- routes
def test_routes_are_admin_only_once_accounts_exist(flask_app):  # noqa: F811
    for c in (_client(flask_app, None), _client(flask_app, 2)):
        assert c.get("/api/admin/dependencies", environ_base={"REMOTE_ADDR": "10.0.0.5"}).status_code in (302, 401, 403)
    assert _client(flask_app, None).post("/api/admin/dependencies/fix", json={"items": ["redis"]},
                                         environ_base={"REMOTE_ADDR": "10.0.0.5"}).status_code in (302, 401, 403)


def test_admin_gets_the_plan_and_password_needs_local_or_https(flask_app, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "production"))
    fake = {"ok": True, "items": [], "privilege": _priv(), "fixable": [], "auto_on_launch": False, "active_job": None}
    with patch.object(inst, "plan", return_value=fake):
        r = _client(flask_app, 1).get("/api/admin/dependencies", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        assert r.status_code == 200 and r.get_json()["password_allowed"] is True
        r = _client(flask_app, 1).post("/api/admin/dependencies/fix", json={"items": ["redis"], "password": "x"},
                                       environ_base={"REMOTE_ADDR": "10.0.0.5"})
        assert r.status_code == 403


def test_first_run_allows_local_setup_wizard(flask_app, tmp_path, monkeypatch):  # noqa: F811
    from phonos_app.routes import api_dependencies as routes

    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "production"))
    fake = {"ok": True, "items": [], "privilege": _priv(), "fixable": [], "auto_on_launch": False, "active_job": None}
    with patch.object(routes, "_first_run_local", return_value=True), patch.object(inst, "plan", return_value=fake):
        assert _client(flask_app, None).get("/api/admin/dependencies").status_code == 200
