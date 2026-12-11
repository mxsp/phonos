"""Release-based updates: fail-closed verification, safe git updates, scheduling."""
import datetime as dt
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import auto_update, updater  # noqa: E402


@pytest.mark.parametrize("url", ["", "https://evil.example/SHA256SUMS.txt"])
def test_missing_or_foreign_checksum_file_blocks_install(tmp_path, url):
    asset = tmp_path / "phonos-linux-x64.tar.gz"
    asset.write_bytes(b"x")
    with pytest.raises(RuntimeError):
        updater._verify_sha256(asset, asset.name, url)


@pytest.mark.parametrize("listing", ["", "0" * 64 + "  other-file.tar.gz", "0" * 64 + "  phonos-linux-x64.tar.gz"])
def test_unlisted_or_wrong_digest_blocks_install(tmp_path, monkeypatch, listing):
    asset = tmp_path / "phonos-linux-x64.tar.gz"
    asset.write_bytes(b"payload")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return listing.encode()

    monkeypatch.setattr(updater.urllib.request, "urlopen", lambda *a, **k: Response())
    with pytest.raises(RuntimeError):
        updater._verify_sha256(asset, asset.name, "https://github.com/x/y/releases/download/v9/SHA256SUMS.txt")


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repos(tmp_path):
    """An 'origin' with release v1.1.0 and a server checkout still on the previous commit."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    (origin / "app.txt").write_text("one")
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "one")
    server = tmp_path / "server"
    subprocess.run(["git", "clone", "-q", str(origin), str(server)], check=True)
    (origin / "app.txt").write_text("two")
    git(origin, "commit", "-qam", "two")
    git(origin, "tag", "v1.1.0")
    (origin / "app.txt").write_text("unreleased")
    git(origin, "commit", "-qam", "unreleased")
    return origin, server


def test_git_update_installs_the_release_not_the_branch_head(repos, monkeypatch):
    _, server = repos
    installed = []
    monkeypatch.setattr(updater, "_install_dependencies", installed.append)
    updater.update_git_checkout(server, "v1.1.0")
    assert (server / "app.txt").read_text() == "two"
    assert installed == [server]


def test_git_update_rolls_back_when_dependencies_fail(repos, monkeypatch):
    _, server = repos
    before = git(server, "rev-parse", "HEAD")

    def boom(_root):
        raise RuntimeError("pip failed")

    monkeypatch.setattr(updater, "_install_dependencies", boom)
    with pytest.raises(RuntimeError, match="pip failed"):
        updater.update_git_checkout(server, "v1.1.0")
    assert git(server, "rev-parse", "HEAD") == before
    assert (server / "app.txt").read_text() == "one"


def test_git_update_refuses_local_changes(repos, monkeypatch):
    _, server = repos
    (server / "app.txt").write_text("hand edit")
    monkeypatch.setattr(updater, "_install_dependencies", lambda r: None)
    with pytest.raises(RuntimeError, match="local changes"):
        updater.update_git_checkout(server, "v1.1.0")
    assert (server / "app.txt").read_text() == "hand edit"


@pytest.mark.parametrize("tag", ["--force", "main", "", "v1.1.0; rm -rf /"])
def test_git_update_only_accepts_release_tags(repos, tag):
    _, server = repos
    with pytest.raises(RuntimeError, match="not a release tag"):
        updater.update_git_checkout(server, tag)


def test_no_downgrade(monkeypatch):
    status = updater.UpdateStatus(repo="x/y", current_version=updater.APP_VERSION, latest_version="9.9.9",
                                  latest_tag="v9.9.9", update_available=True, install_kind="git", checked_at=0)
    monkeypatch.setattr(updater, "detect_install_kind", lambda: "git")
    monkeypatch.setattr(updater, "check_for_update", lambda **k: status)
    monkeypatch.setattr(updater, "update_git_checkout", lambda *a: pytest.fail("must not run"))
    assert updater.apply_update(target_tag="v0.0.1").ok is False


@pytest.mark.parametrize("mode,hour,now,last,due", [
    ("auto", 3, "2027-01-02T03:10", {}, True),
    ("notify", 3, "2027-01-02T03:10", {"at": "2027-01-01T03:00"}, True),
    ("auto", 3, "2027-01-02T04:10", {}, False),
    ("auto", 3, "2027-01-02T03:50", {"at": "2027-01-02T03:00"}, False),
    ("off", 3, "2027-01-02T03:10", {}, False),
])
def test_schedule_runs_once_a_day_at_the_chosen_hour(mode, hour, now, last, due):
    assert auto_update.is_due(mode, hour, dt.datetime.fromisoformat(now), last) is due


def test_bad_schedule_values_are_rejected():
    with pytest.raises(ValueError):
        auto_update.save_settings(None, {"update_mode": "always"})


def test_prerelease_setting_roundtrip(monkeypatch):
    stored = {"update_mode": "off", "update_hour": "3"}
    monkeypatch.setattr(auto_update, "get_lab_setting",
                        lambda db, key, default="": stored.get(key, default))
    monkeypatch.setattr(auto_update, "set_lab_setting",
                        lambda db, key, value: stored.__setitem__(key, value))
    assert auto_update.get_settings(None)["prerelease"] is False
    auto_update.save_settings(None, {"update_prerelease": True})
    assert stored["update_prerelease"] == "1"
    assert auto_update.get_settings(None)["prerelease"] is True
    auto_update.save_settings(None, {"update_prerelease": False})
    assert auto_update.get_settings(None)["prerelease"] is False


# --- standalone binary updates -------------------------------------------------

def _release_archive(tmp_path, payload=b"new-binary"):
    import tarfile

    src = tmp_path / "src"
    src.mkdir()
    (src / "phonos").write_bytes(payload)
    (src / "start-production.sh").write_text("#!/bin/sh\n")
    archive = tmp_path / "phonos-linux-x64.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(src / "phonos", arcname="phonos")
        tf.add(src / "start-production.sh", arcname="start-production.sh")
    return archive


def test_binary_swap_installs_new_executable_and_keeps_the_old_one(tmp_path):
    exe = tmp_path / "install" / "phonos"
    exe.parent.mkdir()
    exe.write_bytes(b"old-binary")
    backup = updater.install_binary(exe, _release_archive(tmp_path), tmp_path / "out")
    assert exe.read_bytes() == b"new-binary"
    assert backup.read_bytes() == b"old-binary"
    assert exe.stat().st_mode & 0o111  # executable
    assert not exe.with_name("phonos.new").exists()


def test_binary_swap_restores_the_old_executable_if_the_final_rename_fails(tmp_path, monkeypatch):
    exe = tmp_path / "install" / "phonos"
    exe.parent.mkdir()
    exe.write_bytes(b"old-binary")
    real_replace = updater.os.replace

    def flaky(src, dst):
        if str(dst) == str(exe) and str(src).endswith(".new"):
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(updater.os, "replace", flaky)
    with pytest.raises(OSError):
        updater.install_binary(exe, _release_archive(tmp_path), tmp_path / "out")
    assert exe.read_bytes() == b"old-binary"
    assert not exe.with_name("phonos.new").exists()


def test_binary_swap_rejects_archives_without_the_executable(tmp_path):
    exe = tmp_path / "install" / "phonos"
    exe.parent.mkdir()
    exe.write_bytes(b"old-binary")
    exe_other = exe.with_name("something-else")
    exe_other.write_bytes(b"x")
    with pytest.raises(RuntimeError):
        updater.install_binary(exe_other, _release_archive(tmp_path), tmp_path / "out")
    assert exe.read_bytes() == b"old-binary"


def test_download_streams_to_disk_and_hash_is_chunked(tmp_path, monkeypatch):
    import hashlib
    import io

    payload = b"abc" * (1024 * 1024)  # 3 MB: spans several chunks

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(updater.urllib.request, "urlopen", lambda *a, **k: Response(payload))
    dest = tmp_path / "asset.bin"
    updater._download("https://github.com/x/y/releases/download/v9/asset.bin", dest)
    assert dest.read_bytes() == payload
    assert updater._sha256_file(dest) == hashlib.sha256(payload).hexdigest()


def test_semver_prerelease_ordering():
    assert updater.is_newer_version("1.2.0-beta.1", "v1.2.0-beta.2") is True
    assert updater.is_newer_version("1.2.0-beta.2", "v1.2.0-rc.1") is True
    assert updater.is_newer_version("1.2.0-rc.1", "v1.2.0") is True
    assert updater.is_newer_version("1.2.0", "v1.2.0-rc.1") is False


def test_prerelease_channel_selects_highest_release(monkeypatch):
    listing = [
        {"tag_name": "v9.0.0", "draft": False, "prerelease": False, "assets": [], "body": ""},
        {"tag_name": "v9.1.0-beta.2", "draft": False, "prerelease": True, "assets": [], "body": ""},
        {"tag_name": "v9.1.0-rc.1", "draft": False, "prerelease": True, "assets": [], "body": ""},
        {"tag_name": "v10.0.0-beta.1", "draft": True, "prerelease": True, "assets": [], "body": ""},
    ]
    urls = []

    def fake_get(url, timeout=12.0):
        urls.append(url)
        return listing

    monkeypatch.setattr(updater, "_http_get_json", fake_get)
    monkeypatch.setattr(updater, "detect_install_kind", lambda: "package")
    updater.clear_cache()
    try:
        status = updater.check_for_update(force=True, include_prerelease=True)
    finally:
        updater.clear_cache()
    assert "/releases?per_page=" in urls[0]
    assert status.latest_tag == "v9.1.0-rc.1"
    assert status.channel == "prerelease"
    assert status.prerelease is True
    assert status.update_available is True


def test_stable_channel_asks_github_for_latest(monkeypatch):
    urls = []

    def fake_get(url, timeout=12.0):
        urls.append(url)
        return {"tag_name": "v9.0.0", "prerelease": False, "assets": [], "body": ""}

    monkeypatch.setattr(updater, "_http_get_json", fake_get)
    monkeypatch.setattr(updater, "detect_install_kind", lambda: "package")
    updater.clear_cache()
    try:
        status = updater.check_for_update(force=True, include_prerelease=False)
    finally:
        updater.clear_cache()
    assert urls[0].endswith("/releases/latest")
    assert status.channel == "stable"
    assert status.prerelease is False


def test_verify_against_checksums_returns_digest(tmp_path, monkeypatch):
    import hashlib

    asset = tmp_path / "phonos-linux-x64.tar.gz"
    payload = b"verified-archive-bytes"
    asset.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    listing = f"{digest}  {asset.name}\n"

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return listing.encode()

    monkeypatch.setattr(updater.urllib.request, "urlopen", lambda *a, **k: Response())
    res = updater.verify_against_checksums(asset, asset.name, "https://github.com/x/y/releases/download/v9/SHA256SUMS.txt")
    assert res["verified"] is True
    assert res["sha256"] == digest


def test_git_rollback_with_allow_downgrade(repos, monkeypatch):
    origin, server = repos
    git(origin, "tag", "v1.0.0", "HEAD~2")
    monkeypatch.setattr(updater, "_install_dependencies", lambda r: None)
    updater.update_git_checkout(server, "v1.1.0")
    assert (server / "app.txt").read_text() == "two"
    updater.update_git_checkout(server, "v1.0.0", allow_downgrade=True)
    assert (server / "app.txt").read_text() == "one"


def test_progress_updates_during_apply_up_to_date(monkeypatch):
    status = updater.UpdateStatus(
        repo="x/y",
        current_version=updater.APP_VERSION,
        latest_version=updater.APP_VERSION,
        latest_tag=f"v{updater.APP_VERSION}",
        update_available=False,
        install_kind="git",
        checked_at=0,
    )
    monkeypatch.setattr(updater, "detect_install_kind", lambda: "git")
    monkeypatch.setattr(updater, "check_for_update", lambda **k: status)
    res = updater.apply_update(auto_restart=False)
    assert res.ok is False
    assert res.phase == "up_to_date"
    prog = updater.get_update_progress()
    assert prog["active"] is False
    assert prog["phase"] == "done"


# --- Windows folder bundles (PyInstaller --onedir) ---------------------------------

def _bundle_zip(tmp_path, version="new", with_lib=True):
    import zipfile

    archive = tmp_path / "phonos-windows-x64.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("phonos/Phonos.exe", f"exe-{version}")
        if with_lib:
            zf.writestr("phonos/_internal/python312.dll", f"dll-{version}")
            zf.writestr("phonos/_internal/base_library.zip", f"lib-{version}")
        zf.writestr("phonos/Start-Phonos-Production.bat", "@echo off\n")
    return archive


def _installed_bundle(tmp_path):
    install = tmp_path / "Phonos"
    (install / "_internal").mkdir(parents=True)
    (install / "Phonos.exe").write_text("exe-old")
    (install / "_internal" / "python312.dll").write_text("dll-old")
    (install / "_internal" / "only-in-old.pyd").write_text("stale")
    (install / "unins000.exe").write_text("uninstaller")  # written by the installer, not in the zip
    return install


def test_windows_asset_is_the_zip_not_the_installer(monkeypatch):
    assets = [updater.ReleaseAsset(n, f"https://github.com/x/y/releases/download/v9/{n}") for n in (
        "phonos-linux-x64.tar.gz", "Phonos-Setup-x64.exe", "phonos-windows-x64.zip", "SHA256SUMS.txt")]
    monkeypatch.setattr(updater.platform, "system", lambda: "Windows")
    assert updater._match_platform_asset(assets).name == "phonos-windows-x64.zip"
    monkeypatch.setattr(updater.platform, "system", lambda: "Linux")
    assert updater._match_platform_asset(assets).name == "phonos-linux-x64.tar.gz"


def test_folder_bundle_detection(tmp_path):
    install = _installed_bundle(tmp_path)
    assert updater.is_folder_bundle(install / "Phonos.exe")
    (tmp_path / "single").mkdir()
    assert not updater.is_folder_bundle(tmp_path / "single" / "phonos")


def test_stage_bundle_extracts_exe_and_libraries(tmp_path):
    install = _installed_bundle(tmp_path)
    leftover = install / updater.UPDATE_DIR_NAME / "staged" / "junk.txt"
    leftover.parent.mkdir(parents=True)
    leftover.write_text("from an earlier attempt")
    staged = updater.stage_bundle(install / "Phonos.exe", _bundle_zip(tmp_path))
    assert staged == install / updater.UPDATE_DIR_NAME / "staged"
    assert (staged / "Phonos.exe").read_text() == "exe-new"
    assert (staged / "_internal" / "python312.dll").read_text() == "dll-new"
    assert not (staged / "junk.txt").exists()
    assert not (install / updater.UPDATE_DIR_NAME / "incoming").exists()
    assert (install / "Phonos.exe").read_text() == "exe-old"  # nothing installed yet


def test_stage_bundle_rejects_archives_without_the_library_folder(tmp_path):
    install = _installed_bundle(tmp_path)
    with pytest.raises(RuntimeError, match="_internal"):
        updater.stage_bundle(install / "Phonos.exe", _bundle_zip(tmp_path, with_lib=False))
    assert (install / "Phonos.exe").read_text() == "exe-old"


def test_swap_bundle_replaces_exe_and_libraries_and_keeps_the_rest(tmp_path):
    install = _installed_bundle(tmp_path)
    staged = updater.stage_bundle(install / "Phonos.exe", _bundle_zip(tmp_path))
    backup = install / updater.UPDATE_DIR_NAME / "previous"
    updater.swap_bundle(install, staged, backup)
    assert (install / "Phonos.exe").read_text() == "exe-new"
    assert (install / "_internal" / "python312.dll").read_text() == "dll-new"
    assert not (install / "_internal" / "only-in-old.pyd").exists()  # the whole library folder is replaced
    assert (install / "unins000.exe").read_text() == "uninstaller"
    assert (backup / "Phonos.exe").read_text() == "exe-old"
    assert (backup / "_internal" / "only-in-old.pyd").exists()
    assert not staged.exists()


def test_swap_bundle_restores_the_previous_version_on_failure(tmp_path, monkeypatch):
    install = _installed_bundle(tmp_path)
    staged = updater.stage_bundle(install / "Phonos.exe", _bundle_zip(tmp_path))
    real_replace = updater.os.replace

    def flaky(src, dst):
        if Path(src).name == "_internal" and Path(src).parent == staged:
            raise OSError("in use")
        return real_replace(src, dst)

    monkeypatch.setattr(updater.os, "replace", flaky)
    with pytest.raises(OSError):
        updater.swap_bundle(install, staged, install / updater.UPDATE_DIR_NAME / "previous")
    assert (install / "Phonos.exe").read_text() == "exe-old"
    assert (install / "_internal" / "python312.dll").read_text() == "dll-old"
    assert (install / "unins000.exe").exists()


def test_relaunch_restarts_the_supervisor_without_credentials(monkeypatch):
    from phonos_app.helpers import restart

    supervisor = ["C:\\Phonos\\Phonos.exe", "both", "--admin-user", "admin", "--admin-password=secret123"]
    monkeypatch.setattr(restart, "_SPEC", {
        "argv": ["C:\\Phonos\\Phonos.exe", "--mode", "production", "--port", "5041"],
        "env": {"PATH": "x", "PHONOS_AUTOFIX_DONE": "1", "PHONOS_SUPERVISOR_ARGV": updater.json.dumps(supervisor)},
    })
    argv, env = updater.relaunch_command()
    assert argv == ["C:\\Phonos\\Phonos.exe", "both"]
    assert "PHONOS_SUPERVISOR_ARGV" not in env and "PHONOS_AUTOFIX_DONE" not in env

    monkeypatch.setattr(restart, "_SPEC", {"argv": ["C:\\Phonos\\Phonos.exe", "--mode", "production"],
                                            "env": {"PATH": "x"}})
    argv, env = updater.relaunch_command()
    assert argv == ["C:\\Phonos\\Phonos.exe", "--mode", "production"]
    assert env == {"PATH": "x"}


@pytest.mark.parametrize("restart_after", [True, False])
def test_windows_swap_helper_is_started_detached(tmp_path, monkeypatch, restart_after):
    from phonos_app.helpers import restart

    install = _installed_bundle(tmp_path)
    staged = updater.stage_bundle(install / "Phonos.exe", _bundle_zip(tmp_path))
    data_dir = "C:\\Users\\Jane Doe\\AppData\\Local\\Phonos\\data"
    monkeypatch.setattr(restart, "_SPEC", {"argv": [str(install / "Phonos.exe"), "--mode", "production",
                                                    "--data-dir", data_dir], "env": {"PATH": "x"}})
    started, threads = [], []
    monkeypatch.setattr(updater.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))
    monkeypatch.setattr(updater.threading, "Thread", lambda **kw: threads.append(kw) or type(
        "T", (), {"start": lambda self: None})())
    result = updater.schedule_windows_swap(install / "Phonos.exe", staged, restart=restart_after)

    assert result is restart_after
    (cmd, kw), = started
    script = Path(cmd[cmd.index("-File") + 1])
    assert script.read_bytes().startswith(b"\xef\xbb\xbf")  # BOM for Windows PowerShell 5.1
    assert "Move-WithRetry" in script.read_text(encoding="utf-8-sig")
    assert cmd[cmd.index("-InstallDir") + 1] == str(install)
    assert cmd[cmd.index("-StagedDir") + 1] == str(staged)
    assert kw["env"] == {"PATH": "x"}
    relaunch = install / updater.UPDATE_DIR_NAME / "relaunch.json"
    if restart_after:
        assert "-StopLeftovers" in cmd and cmd[cmd.index("-RelaunchFile") + 1] == str(relaunch)
        spec = updater.json.loads(relaunch.read_text())
        assert spec["exe"] == str(install / "Phonos.exe")
        assert f'"{data_dir}"' in spec["args"]  # paths with spaces stay one argument
        assert len(threads) == 1  # exits so the helper can replace the files
    else:
        assert "-StopLeftovers" not in cmd and "-RelaunchFile" not in cmd
        assert not relaunch.exists()
        assert threads == []


@pytest.mark.skipif(sys.platform != "win32", reason="runs the real PowerShell swap helper")
def test_windows_swap_script_end_to_end(tmp_path):
    import time

    install = _installed_bundle(tmp_path)
    staged = updater.stage_bundle(install / "Phonos.exe", _bundle_zip(tmp_path))
    files = updater.write_windows_swap_files(install / "Phonos.exe", staged)
    marker = tmp_path / "relaunched.txt"
    files["relaunch"].write_text(updater.json.dumps({
        "exe": "cmd.exe", "args": f'/c echo started> "{marker}"', "cwd": str(tmp_path)}))
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    proc = subprocess.run([
        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(files["script"]), "-ParentPid", str(gone.pid), "-InstallDir", str(install),
        "-StagedDir", str(staged), "-BackupDir", str(files["backup"]), "-ExeName", "Phonos.exe",
        "-RelaunchFile", str(files["relaunch"]), "-LogFile", str(files["log"]), "-StopLeftovers",
    ], capture_output=True, text=True, timeout=180)
    log = files["log"].read_text(encoding="utf-8-sig") if files["log"].exists() else ""
    assert proc.returncode == 0, (proc.stdout, proc.stderr, log)
    assert (install / "Phonos.exe").read_text() == "exe-new"
    assert (install / "_internal" / "python312.dll").read_text() == "dll-new"
    assert not (install / "_internal" / "only-in-old.pyd").exists()
    assert (install / "unins000.exe").read_text() == "uninstaller"
    assert (files["backup"] / "Phonos.exe").read_text() == "exe-old"
    assert not staged.exists() and not files["relaunch"].exists()
    for _ in range(50):
        if marker.exists():
            break
        time.sleep(0.2)
    assert marker.exists(), log
