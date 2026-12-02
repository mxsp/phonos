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
