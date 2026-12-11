"""GitHub Release updater connected to mxsp/phonos (Gimel-compatible design).

Checks ``https://api.github.com/repos/<repo>/releases/latest`` (default:
``mxsp/phonos``, override via ``PHONOS_UPDATE_REPO``), compares semantic versions
against ``APP_VERSION``, verifies ``SHA256SUMS.txt`` on release archives, and
applies updates cleanly across binary, git, and container installations.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from ..version import APP_VERSION, DEFAULT_UPDATE_REPO

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 5 * 60
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-.](.+))?$")

InstallKind = Literal["binary", "docker", "git", "package"]


@dataclass
class ReleaseAsset:
    name: str
    download_url: str
    size: int = 0


@dataclass
class UpdateStatus:
    repo: str
    current_version: str
    latest_version: str | None
    latest_tag: str | None
    update_available: bool
    install_kind: InstallKind
    checked_at: float
    release_name: str = ""
    release_notes: str = ""
    release_url: str = ""
    published_at: str = ""
    matched_asset: ReleaseAsset | None = None
    checksum_url: str = ""
    error: str = ""
    assets: list[ReleaseAsset] = field(default_factory=list)
    can_auto_apply: bool = False
    install_reason: str = ""
    command_hint: str = ""
    channel: str = "stable"
    prerelease: bool = False
    git_info: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class UpdateResult:
    ok: bool
    install_kind: InstallKind
    from_version: str
    to_version: str
    restart_required: bool = False
    restarting: bool = False
    detail: str = ""
    command_hint: str = ""
    verified: bool = False
    sha256: str = ""
    manual_install: bool = False
    phase: str = "done"

    def to_dict(self) -> dict:
        return asdict(self)


_cache: tuple[str, bool, UpdateStatus] | None = None
_releases_cache: tuple[str, float, list[dict]] | None = None
_progress_lock = threading.Lock()
_progress_state: dict = {
    "active": False,
    "phase": "idle",
    "percent": 0,
    "message": "",
    "target_tag": "",
    "verified": False,
    "sha256": "",
    "error": "",
    "updated_at": 0.0,
}


def _set_progress(
    *,
    active: bool | None = None,
    phase: str | None = None,
    percent: int | None = None,
    message: str | None = None,
    target_tag: str | None = None,
    verified: bool | None = None,
    sha256: str | None = None,
    error: str | None = None,
) -> dict:
    with _progress_lock:
        if active is not None:
            _progress_state["active"] = bool(active)
        if phase is not None:
            _progress_state["phase"] = phase
        if percent is not None:
            _progress_state["percent"] = max(0, min(100, int(percent)))
        if message is not None:
            _progress_state["message"] = message
        if target_tag is not None:
            _progress_state["target_tag"] = target_tag
        if verified is not None:
            _progress_state["verified"] = bool(verified)
        if sha256 is not None:
            _progress_state["sha256"] = sha256
        if error is not None:
            _progress_state["error"] = error
        _progress_state["updated_at"] = time.time()
        return dict(_progress_state)


def get_update_progress() -> dict:
    with _progress_lock:
        return dict(_progress_state)


def configured_repo() -> str:
    raw = os.environ.get("PHONOS_UPDATE_REPO", DEFAULT_UPDATE_REPO).strip()
    return raw.strip("/") or DEFAULT_UPDATE_REPO


def parse_semver(raw: str | None) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None:
    """Parse SemVer string into a comparable tuple respecting numeric vs string prerelease tags."""
    if not raw:
        return None
    cleaned = raw.strip().split("+", 1)[0]
    m = _SEMVER_RE.match(cleaned)
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_raw = m.group(4)
    stable = 0 if pre_raw else 1
    pre_parts: tuple[tuple[int, int | str], ...] = ()
    if pre_raw:
        tokens = []
        for part in re.split(r"[.\-]", pre_raw):
            if not part:
                continue
            if part.isdigit():
                tokens.append((0, int(part)))
            else:
                tokens.append((1, part.lower()))
        pre_parts = tuple(tokens)
    return (major, minor, patch, stable, pre_parts)


def compare_semver(a: str | None, b: str | None) -> int:
    """Return 1 if a > b, -1 if a < b, 0 if equal/unparseable."""
    pa = parse_semver(a)
    pb = parse_semver(b)
    if pa is None or pb is None:
        return 0
    if pa > pb:
        return 1
    if pa < pb:
        return -1
    return 0


def is_newer_version(current: str, candidate: str | None) -> bool:
    return compare_semver(candidate, current) > 0


def git_status_info(root: Path | None = None) -> dict:
    """Return lightweight metadata about the git checkout without failing."""
    repo_dir = root or _repo_root()
    if repo_dir is None:
        return {}
    info: dict[str, object] = {"root": str(repo_dir)}
    try:
        info["branch"] = _git(repo_dir, "branch", "--show-current", timeout=10) or "detached"
        info["commit"] = _git(repo_dir, "rev-parse", "--short", "HEAD", timeout=10)
        info["tag"] = _git(repo_dir, "describe", "--tags", "--exact-match", timeout=10)
    except Exception:
        info.setdefault("tag", "")
    try:
        info["dirty"] = bool(_git(repo_dir, "status", "--porcelain", "--untracked-files=no", timeout=10))
    except Exception:
        info["dirty"] = False
    return info


def _assess_install_capability(
    kind: InstallKind,
    matched_asset: ReleaseAsset | None,
    checksum_url: str,
) -> tuple[bool, str, str, dict]:
    """Determine if this installation can auto-apply updates (mxgpt-style)."""
    if kind == "docker":
        return (
            False,
            "Container installations are updated from the Docker host.",
            "docker compose pull && docker compose up -d --build",
            {},
        )
    if kind == "git":
        root = _repo_root()
        ginfo = git_status_info(root)
        if root is None or not os.access(root, os.W_OK):
            return (
                False,
                "Git checkout directory is not writable by this process.",
                f"git -C {root or '.'} fetch --tags && git pull --ff-only && pip install -e .",
                ginfo,
            )
        if ginfo.get("dirty"):
            return (
                False,
                "Local uncommitted changes detected; clean working tree before auto-updating.",
                f"git -C {root} status",
                ginfo,
            )
        return (True, "Git checkout is clean and writable.", "", ginfo)
    if kind == "binary":
        exe_parent = Path(sys.executable).resolve().parent
        if not os.access(exe_parent, os.W_OK):
            return (
                False,
                f"Install folder ({exe_parent}) requires administrator/root permissions.",
                matched_asset.download_url if matched_asset else "",
                {},
            )
        if not matched_asset or not checksum_url:
            return (
                False,
                "Release archive or SHA256SUMS.txt asset missing for this platform.",
                "",
                {},
            )
        return (True, "Standalone binary and SHA-256 verification are ready.", "", {})
    return (
        False,
        "Installed as a Python package; upgrade via pip.",
        "pip install --upgrade .",
        {},
    )


def _repo_root() -> Path | None:
    if getattr(sys, "frozen", False):
        return None
    root = Path(__file__).resolve().parents[2]
    if (root / ".git").exists():
        return root
    return None


def detect_install_kind() -> InstallKind:
    if getattr(sys, "frozen", False):
        return "binary"
    if Path("/.dockerenv").exists() or os.environ.get("PHONOS_IN_DOCKER") == "1":
        return "docker"
    if _repo_root() is not None:
        return "git"
    return "package"


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"phonos-updater/{APP_VERSION}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("PHONOS_GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_get_json(url: str, timeout: float = 12.0) -> dict | list:
    if not url.startswith("https://api.github.com/"):
        raise ValueError("Only https://api.github.com/ endpoints are permitted.")
    req = urllib.request.Request(url, headers=_github_headers())
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
        return json.loads(resp.read().decode("utf-8"))


def _match_platform_asset(assets: list[ReleaseAsset]) -> ReleaseAsset | None:
    sys_name = platform.system().lower()
    for a in assets:
        low = a.name.lower()
        if sys_name == "windows" and "windows" in low and low.endswith(".zip") and "setup" not in low:
            return a
        if sys_name == "linux" and "linux" in low and (low.endswith(".tar.gz") or low.endswith(".tgz") or low == "phonos"):
            return a
        if sys_name == "darwin" and ("darwin" in low or "macos" in low):
            return a
    return None


def clear_cache() -> None:
    global _cache, _releases_cache
    _cache = None
    _releases_cache = None


def list_releases(*, limit: int = 8, force: bool = False, repo: str | None = None) -> list[dict]:
    """Fetch recent published GitHub Releases for version history and rollback selection."""
    global _releases_cache
    target_repo = (repo or configured_repo()).strip("/")
    now = time.time()
    if not force and _releases_cache is not None:
        cached_repo, cached_at, items = _releases_cache
        if cached_repo == target_repo and (now - cached_at) < CACHE_TTL_SECONDS:
            return items[:limit]

    api_url = f"https://api.github.com/repos/{target_repo}/releases?per_page={max(1, min(int(limit), 20))}"
    try:
        payload = _http_get_json(api_url)
    except Exception:
        return []
    if not isinstance(payload, list):
        return []

    items: list[dict] = []
    for raw in payload:
        if not isinstance(raw, dict) or raw.get("draft"):
            continue
        tag = str(raw.get("tag_name") or "").strip()
        if not tag:
            continue
        ver = tag.lstrip("v")
        cmp_val = compare_semver(ver, APP_VERSION)
        items.append({
            "tag_name": tag,
            "version": ver,
            "name": str(raw.get("name") or tag),
            "published_at": str(raw.get("published_at") or ""),
            "prerelease": bool(raw.get("prerelease")),
            "html_url": str(raw.get("html_url") or ""),
            "notes": str(raw.get("body") or "")[:4000],
            "is_current": compare_semver(ver, APP_VERSION) == 0 and parse_semver(ver) is not None,
            "relation": "newer" if cmp_val > 0 else ("older" if cmp_val < 0 else "current"),
        })
    _releases_cache = (target_repo, now, items)
    return items[:limit]


def _pick_latest_release(releases: object) -> dict | None:
    """Return the highest SemVer release from a GitHub releases listing (pre-releases included)."""
    if not isinstance(releases, list):
        return None
    best: tuple[tuple | None, dict] | None = None
    for raw in releases:
        if not isinstance(raw, dict) or raw.get("draft"):
            continue
        tag = str(raw.get("tag_name") or "").strip()
        parsed = parse_semver(tag.lstrip("v")) if tag else None
        if parsed is None:
            continue
        if best is None or parsed > best[0]:  # type: ignore[operator]
            best = (parsed, raw)
    return best[1] if best else None


def check_for_update(*, force: bool = False, repo: str | None = None,
                     include_prerelease: bool = False) -> UpdateStatus:
    global _cache
    target_repo = (repo or configured_repo()).strip("/")
    now = time.time()
    if not force and _cache is not None:
        cached_repo, cached_pre, cached_status = _cache
        if (cached_repo == target_repo and cached_pre == bool(include_prerelease)
                and (now - cached_status.checked_at) < CACHE_TTL_SECONDS):
            return cached_status

    kind = detect_install_kind()
    api_url = f"https://api.github.com/repos/{target_repo}/releases/latest"
    releases_api = f"https://api.github.com/repos/{target_repo}/releases?per_page=20"
    releases_page = f"https://github.com/{target_repo}/releases"
    can_auto, install_reason, cmd_hint, git_info = _assess_install_capability(kind, None, "")

    try:
        if include_prerelease:
            payload = _pick_latest_release(_http_get_json(releases_api))
            if payload is None:
                raise urllib.error.HTTPError(releases_api, 404, "No GitHub Release published yet.", None, None)
        else:
            payload = _http_get_json(api_url)
    except urllib.error.HTTPError as exc:
        err_msg = "No GitHub Release published yet." if exc.code == 404 else f"GitHub API error (HTTP {exc.code})."
        status_obj = UpdateStatus(
            repo=target_repo,
            current_version=APP_VERSION,
            latest_version=None,
            latest_tag=None,
            update_available=False,
            install_kind=kind,
            checked_at=now,
            release_url=releases_page,
            error=err_msg,
            can_auto_apply=can_auto,
            install_reason=install_reason,
            command_hint=cmd_hint,
            channel="prerelease" if include_prerelease else "stable",
            git_info=git_info,
        )
        if exc.code == 404:
            _cache = (target_repo, bool(include_prerelease), status_obj)
        return status_obj
    except Exception as exc:
        return UpdateStatus(
            repo=target_repo,
            current_version=APP_VERSION,
            latest_version=None,
            latest_tag=None,
            update_available=False,
            install_kind=kind,
            checked_at=now,
            release_url=releases_page,
            error=f"Update check failed: {exc}",
            can_auto_apply=can_auto,
            install_reason=install_reason,
            command_hint=cmd_hint,
            channel="prerelease" if include_prerelease else "stable",
            git_info=git_info,
        )

    if not isinstance(payload, dict):
        return UpdateStatus(
            repo=target_repo,
            current_version=APP_VERSION,
            latest_version=None,
            latest_tag=None,
            update_available=False,
            install_kind=kind,
            checked_at=now,
            release_url=releases_page,
            error="Unexpected response from GitHub API.",
            can_auto_apply=can_auto,
            install_reason=install_reason,
            command_hint=cmd_hint,
            channel="prerelease" if include_prerelease else "stable",
            git_info=git_info,
        )

    tag_name = str(payload.get("tag_name") or "").strip()
    latest_ver = tag_name.lstrip("v") if tag_name else None
    assets: list[ReleaseAsset] = []
    checksum_url = ""
    for raw_asset in payload.get("assets") or []:
        if not isinstance(raw_asset, dict):
            continue
        aname = str(raw_asset.get("name") or "")
        aurl = str(raw_asset.get("browser_download_url") or "")
        asize = int(raw_asset.get("size") or 0)
        if aname and aurl:
            assets.append(ReleaseAsset(name=aname, download_url=aurl, size=asize))
            if aname.upper() == "SHA256SUMS.TXT":
                checksum_url = aurl

    matched = _match_platform_asset(assets)
    can_auto, install_reason, cmd_hint, git_info = _assess_install_capability(kind, matched, checksum_url)

    status_obj = UpdateStatus(
        repo=target_repo,
        current_version=APP_VERSION,
        latest_version=latest_ver,
        latest_tag=tag_name or None,
        update_available=is_newer_version(APP_VERSION, latest_ver),
        install_kind=kind,
        checked_at=now,
        release_name=str(payload.get("name") or tag_name or ""),
        release_notes=str(payload.get("body") or "")[:8000],
        release_url=str(payload.get("html_url") or releases_page),
        published_at=str(payload.get("published_at") or ""),
        matched_asset=matched,
        checksum_url=checksum_url,
        assets=assets,
        can_auto_apply=can_auto,
        install_reason=install_reason,
        command_hint=cmd_hint,
        channel="prerelease" if include_prerelease else "stable",
        prerelease=bool(payload.get("prerelease")),
        git_info=git_info,
    )
    _cache = (target_repo, bool(include_prerelease), status_obj)
    return status_obj


def schedule_restart(delay_seconds: float = 1.2) -> bool:
    """Restart shortly after the HTTP response is sent. False when we cannot restart ourselves."""
    from . import restart

    kind = detect_install_kind()
    if kind == "docker":
        return False
    under_gunicorn = "gunicorn" in sys.modules
    if not restart.can_restart() and not under_gunicorn:
        return False

    def _restart() -> None:
        time.sleep(delay_seconds)
        try:
            if restart.can_restart():
                restart.restart_now()
            else:
                # gunicorn replaces a worker that exits
                os.kill(os.getpid(), signal.SIGTERM)
        except Exception:  # noqa: BLE001
            logger.exception("Restart failed")

    threading.Thread(target=_restart, daemon=True, name="phonos-restart").start()
    return True


def _sha256_file(path: Path) -> str:
    """SHA-256 of a file, read in chunks (release bundles are hundreds of MB)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _download(url: str, dest: Path, timeout: float = 120.0) -> None:
    """Stream a release asset to disk instead of holding it in memory."""
    req = urllib.request.Request(url, headers=_github_headers())
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:  # nosec B310
        shutil.copyfileobj(resp, out, 1024 * 1024)


def verify_against_checksums(file_path: Path, asset_name: str, checksum_url: str) -> dict:
    """Verify ``file_path`` against SHA256SUMS.txt and return {verified, reason, sha256} (mxgpt-style)."""
    if not checksum_url or not checksum_url.startswith("https://github.com/"):
        raise RuntimeError("Release has no SHA256SUMS.txt; refusing to install an unverified download.")
    req = urllib.request.Request(checksum_url, headers=_github_headers())
    with urllib.request.urlopen(req, timeout=20) as resp:  # nosec B310
        lines = resp.read().decode("utf-8", errors="replace").splitlines()
    expected = None
    for line in lines:
        parts = line.strip().split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == asset_name:
            expected = parts[0].lower()
            break
    if not expected:
        raise RuntimeError(f"SHA256SUMS.txt does not list {asset_name}; refusing to install it.")
    digest = _sha256_file(file_path)
    if digest != expected:
        raise RuntimeError(f"SHA-256 mismatch for {asset_name}: expected {expected}, got {digest}")
    return {"verified": True, "reason": "Matched SHA256SUMS.txt", "sha256": digest}


def _verify_sha256(file_path: Path, asset_name: str, checksum_url: str) -> str:
    """Fail closed: an asset without a published, matching digest is never installed."""
    res = verify_against_checksums(file_path, asset_name, checksum_url)
    return str(res.get("sha256") or "")


def _git(root: Path, *args: str, timeout: int = 90) -> str:
    out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {(out.stderr or out.stdout).strip()[:300]}")
    return out.stdout.strip()


def _install_dependencies(root: Path) -> None:
    out = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-e", str(root)],
        capture_output=True, text=True, timeout=1800,
    )
    if out.returncode != 0:
        raise RuntimeError(f"Dependency install failed: {(out.stderr or out.stdout).strip()[-400:]}")


def update_git_checkout(root: Path, tag: str, *, allow_downgrade: bool = False) -> None:
    """Move a clean checkout to a release tag and install its dependencies, or leave it untouched."""
    if not _SEMVER_RE.match(tag or ""):
        raise RuntimeError(f"'{tag}' is not a release tag.")
    if _git(root, "status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError("The checkout has local changes; commit or discard them before updating.")
    previous = _git(root, "rev-parse", "HEAD")
    branch_name = _git(root, "branch", "--show-current")
    on_branch = bool(branch_name)
    _git(root, "fetch", "--quiet", "--tags", "origin", timeout=300)
    ref = f"refs/tags/{tag}"
    _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    checked_out_detached = False
    if on_branch:
        if allow_downgrade:
            is_ff = subprocess.run(
                ["git", "-C", str(root), "merge-base", "--is-ancestor", "HEAD", f"{ref}^{{commit}}"],
                capture_output=True, text=True, timeout=30,
            ).returncode == 0
            if is_ff:
                _git(root, "merge", "--quiet", "--ff-only", ref)
            else:
                _git(root, "checkout", "--quiet", "--detach", ref)
                checked_out_detached = True
        else:
            _git(root, "merge", "--quiet", "--ff-only", ref)
    else:
        _git(root, "checkout", "--quiet", ref)
    try:
        _install_dependencies(root)
    except Exception:
        if checked_out_detached:
            _git(root, "checkout", "--quiet", branch_name)
            _git(root, "reset", "--quiet", "--keep", previous)
        elif on_branch:
            _git(root, "reset", "--quiet", "--keep", previous)
        else:
            _git(root, "checkout", "--quiet", previous)
        raise


def install_binary(exe_path: Path, archive_path: Path, extract_dir: Path) -> Path:
    """Replace ``exe_path`` with the executable inside a verified release archive.

    The new file is staged next to the old one first, so the swap is two renames on one
    filesystem. If the second rename fails the previous executable is put back. The
    previous version stays as ``<name>.old`` for manual rollback.
    """
    extract_dir.mkdir(parents=True, exist_ok=True)
    name = archive_path.name.lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive_path) as zf:
            zf.extractall(extract_dir)
    elif name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive_path, "r:gz") as tf:
            tf.extractall(extract_dir, filter="data")
    else:
        raise RuntimeError(f"Unsupported release archive: {archive_path.name}")
    candidates = [c for c in extract_dir.rglob(exe_path.name) if c.is_file()]
    if not candidates:
        raise RuntimeError(f"Updated executable {exe_path.name} not found in archive.")

    staged = exe_path.with_name(exe_path.name + ".new")
    backup = exe_path.with_name(exe_path.name + ".old")
    try:
        shutil.copy2(candidates[0], staged)
        os.chmod(staged, 0o755)
    except Exception:
        staged.unlink(missing_ok=True)
        raise
    if backup.exists():
        backup.unlink()
    os.replace(exe_path, backup)
    try:
        os.replace(staged, exe_path)
    except Exception:
        os.replace(backup, exe_path)  # never leave the server without an executable
        staged.unlink(missing_ok=True)
        raise
    return backup


# --- folder bundles (Windows --onedir builds) ------------------------------------
# A Windows build is a folder: Phonos.exe next to an ``_internal`` directory holding Python and every
# library. Replacing only the .exe would pair it with the old libraries, and Windows will not move
# files of a running program, so the new folder is staged inside the install folder and a small
# PowerShell helper swaps it in once this process has exited, then starts Phonos again.

UPDATE_DIR_NAME = ".phonos-update"
_BUNDLE_LIB_DIR = "_internal"
_CREDENTIAL_FLAGS = ("--admin-user", "--admin-password", "--admin-name")

WINDOWS_SWAP_SCRIPT = r"""# Written by the Phonos updater. Swaps a staged release into the install folder after Phonos exits.
param(
    [Parameter(Mandatory = $true)][int]$ParentPid,
    [Parameter(Mandatory = $true)][string]$InstallDir,
    [Parameter(Mandatory = $true)][string]$StagedDir,
    [Parameter(Mandatory = $true)][string]$BackupDir,
    [Parameter(Mandatory = $true)][string]$ExeName,
    [string]$RelaunchFile = "",
    [string]$LogFile = "",
    [int]$WaitSeconds = 30,
    [switch]$StopLeftovers
)
$ErrorActionPreference = "Stop"

function Write-Log([string]$Message) {
    if (-not $LogFile) { return }
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    try { "$ts  $Message" | Out-File -FilePath $LogFile -Append -Encoding utf8 } catch {}
}

# Antivirus scanners and the indexer hold new files for a moment, so moves are retried.
function Move-WithRetry([string]$From, [string]$To) {
    for ($i = 1; $i -le 40; $i++) {
        try {
            Move-Item -LiteralPath $From -Destination $To -Force
            return
        } catch {
            if ($i -eq 40) { throw }
            Start-Sleep -Milliseconds 500
        }
    }
}

Write-Log "Waiting for Phonos (PID $ParentPid) to exit"
try { Wait-Process -Id $ParentPid -Timeout 120 -ErrorAction SilentlyContinue } catch {}

# Anything else still running from this folder (notebook kernels, the second server of
# "phonos both", a server the command line updated) keeps its files locked.
$exePath = Join-Path $InstallDir $ExeName
$deadline = (Get-Date).AddSeconds($WaitSeconds)
do {
    $left = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -and ($_.Path -ieq $exePath) })
    if ($left.Count -eq 0) { break }
    Start-Sleep -Milliseconds 500
} while ((Get-Date) -lt $deadline)
if ($left.Count -gt 0) {
    if (-not $StopLeftovers) {
        Write-Log "Phonos is still running; the staged update stays in $StagedDir until the next update attempt."
        exit 2
    }
    foreach ($proc in $left) {
        Write-Log "Stopping leftover process $($proc.Id)"
        try { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue } catch {}
    }
    Start-Sleep -Seconds 1
}

$moved = New-Object System.Collections.Generic.List[object]
$ok = $true
try {
    if (Test-Path -LiteralPath $BackupDir) { Remove-Item -LiteralPath $BackupDir -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
    foreach ($item in @(Get-ChildItem -LiteralPath $StagedDir -Force)) {
        $target = Join-Path $InstallDir $item.Name
        $backup = Join-Path $BackupDir $item.Name
        $hadOld = Test-Path -LiteralPath $target
        if ($hadOld) { Move-WithRetry $target $backup }
        $moved.Add(@{ Target = $target; Backup = $backup; HadOld = $hadOld; New = $false })
        Move-WithRetry $item.FullName $target
        $moved[$moved.Count - 1].New = $true
    }
    Write-Log "Installed the new release into $InstallDir (previous version kept in $BackupDir)"
} catch {
    $ok = $false
    Write-Log "Update failed, restoring the previous version: $($_.Exception.Message)"
    for ($i = $moved.Count - 1; $i -ge 0; $i--) {
        $entry = $moved[$i]
        try {
            if ($entry.New -and (Test-Path -LiteralPath $entry.Target)) {
                Remove-Item -LiteralPath $entry.Target -Recurse -Force
            }
            if ($entry.HadOld) { Move-WithRetry $entry.Backup $entry.Target }
        } catch {
            Write-Log "Could not restore $($entry.Target): $($_.Exception.Message)"
        }
    }
}
try { Remove-Item -LiteralPath $StagedDir -Recurse -Force -ErrorAction SilentlyContinue } catch {}

if ($RelaunchFile -and (Test-Path -LiteralPath $RelaunchFile)) {
    try {
        $spec = Get-Content -LiteralPath $RelaunchFile -Raw -Encoding UTF8 | ConvertFrom-Json
        Remove-Item -LiteralPath $RelaunchFile -Force -ErrorAction SilentlyContinue
        $startArgs = @{ FilePath = $spec.exe; WorkingDirectory = $spec.cwd }
        if ($spec.args) { $startArgs.ArgumentList = $spec.args }
        Start-Process @startArgs
        Write-Log "Started Phonos again: $($spec.exe)"
    } catch {
        Write-Log "Could not start Phonos again: $($_.Exception.Message)"
    }
}
if ($ok) { exit 0 } else { exit 1 }
"""


def is_folder_bundle(exe_path: Path) -> bool:
    """True for a PyInstaller --onedir build (the executable sits next to ``_internal``)."""
    return (exe_path.parent / _BUNDLE_LIB_DIR).is_dir()


def stage_bundle(exe_path: Path, archive_path: Path) -> Path:
    """Extract a release archive into ``<install>/.phonos-update/staged`` and return that folder.

    The staged folder holds the new executable and its ``_internal`` directory, ready to be moved
    over the install folder item by item. Files the release does not ship (the uninstaller, logs)
    are left alone.
    """
    install_dir = exe_path.parent
    update_dir = install_dir / UPDATE_DIR_NAME
    incoming = update_dir / "incoming"
    staged = update_dir / "staged"
    for stale in (incoming, staged, update_dir / "previous"):
        shutil.rmtree(stale, ignore_errors=True)
    incoming.mkdir(parents=True, exist_ok=True)
    name = archive_path.name.lower()
    try:
        if name.endswith(".zip"):
            with zipfile.ZipFile(archive_path) as zf:
                zf.extractall(incoming)
        elif name.endswith((".tar.gz", ".tgz")):
            with tarfile.open(archive_path, "r:gz") as tf:
                tf.extractall(incoming, filter="data")
        else:
            raise RuntimeError(f"Unsupported release archive: {archive_path.name}")
        roots = sorted(
            (c.parent for c in incoming.rglob(exe_path.name)
             if c.is_file() and (c.parent / _BUNDLE_LIB_DIR).is_dir()),
            key=lambda p: len(p.parts),
        )
        if not roots:
            raise RuntimeError(f"{exe_path.name} with its {_BUNDLE_LIB_DIR} folder was not found in the archive.")
        os.replace(roots[0], staged)
    finally:
        shutil.rmtree(incoming, ignore_errors=True)
    return staged


def swap_bundle(install_dir: Path, staged: Path, backup_dir: Path) -> None:
    """Move every item of ``staged`` into ``install_dir``, keeping the replaced ones in ``backup_dir``.

    Used where open files can be renamed (Linux, macOS); Windows does the same in WINDOWS_SWAP_SCRIPT
    after the process has exited. On failure the previous files are put back.
    """
    shutil.rmtree(backup_dir, ignore_errors=True)
    backup_dir.mkdir(parents=True, exist_ok=True)
    moved: list[dict] = []
    try:
        for item in sorted(staged.iterdir()):
            entry = {"target": install_dir / item.name, "backup": backup_dir / item.name,
                     "had_old": (install_dir / item.name).exists(), "new_in": False}
            if entry["had_old"]:
                os.replace(entry["target"], entry["backup"])
            moved.append(entry)
            os.replace(item, entry["target"])
            entry["new_in"] = True
    except Exception:
        for entry in reversed(moved):
            target = entry["target"]
            if entry["new_in"] and target.exists():
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    target.unlink(missing_ok=True)
            if entry["had_old"]:
                os.replace(entry["backup"], target)
        raise
    finally:
        shutil.rmtree(staged, ignore_errors=True)


def _strip_credentials(argv: list[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        flag = arg.split("=", 1)[0]
        if flag in _CREDENTIAL_FLAGS:
            skip = "=" not in arg
            continue
        out.append(arg)
    return out


def relaunch_command() -> tuple[list[str], dict[str, str]]:
    """The command line and environment Phonos should be started again with after an update.

    A server started by ``phonos both`` restarts the supervisor, so both servers come back.
    """
    from . import restart

    spec = restart.restart_spec()
    env = dict(spec["env"]) if spec else dict(os.environ)
    argv = list(spec["argv"]) if spec else [sys.executable, *sys.argv[1:]]
    supervisor = env.pop("PHONOS_SUPERVISOR_ARGV", "")
    if supervisor:
        try:
            parsed = json.loads(supervisor)
            if isinstance(parsed, list) and parsed and all(isinstance(a, str) for a in parsed):
                argv = parsed
                env.pop("PHONOS_AUTOFIX_DONE", None)
        except ValueError:
            pass
    return _strip_credentials(argv), env


def write_windows_swap_files(exe_path: Path, staged: Path) -> dict[str, Path]:
    """Write the swap helper and the relaunch description next to the staged release."""
    update_dir = staged.parent
    script = update_dir / "apply-update.ps1"
    # Windows PowerShell 5.1 reads BOM-less scripts as ANSI; keep the script ASCII and add a BOM anyway.
    script.write_text(WINDOWS_SWAP_SCRIPT, encoding="utf-8-sig", newline="\r\n")
    argv, _env = relaunch_command()
    relaunch = update_dir / "relaunch.json"
    relaunch.write_text(json.dumps({
        "exe": argv[0],
        "args": subprocess.list2cmdline(argv[1:]),
        "cwd": str(Path.cwd()),
    }), encoding="utf-8")
    return {
        "script": script,
        "relaunch": relaunch,
        "backup": update_dir / "previous",
        "log": update_dir / "update.log",
    }


def schedule_windows_swap(exe_path: Path, staged: Path, *, restart: bool = True,
                          delay_seconds: float = 1.5) -> bool:
    """Start the swap helper detached.

    With ``restart`` this process exits so the helper can replace its files, and the helper starts
    Phonos again. Without it (``phonos update --apply``) the helper waits until every Phonos process
    of this install has closed, then swaps the files and starts nothing.
    """
    files = write_windows_swap_files(exe_path, staged)
    _argv, env = relaunch_command()
    powershell = shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
    cmd = [
        powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-WindowStyle", "Hidden", "-File", str(files["script"]),
        "-ParentPid", str(os.getpid()),
        "-InstallDir", str(exe_path.parent),
        "-StagedDir", str(staged),
        "-BackupDir", str(files["backup"]),
        "-ExeName", exe_path.name,
        "-LogFile", str(files["log"]),
    ]
    if restart:
        cmd += ["-RelaunchFile", str(files["relaunch"]), "-WaitSeconds", "30", "-StopLeftovers"]
    else:
        files["relaunch"].unlink(missing_ok=True)
        cmd += ["-WaitSeconds", str(24 * 3600)]
    flags = 0
    for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW", "CREATE_BREAKAWAY_FROM_JOB"):
        flags |= getattr(subprocess, name, 0)
    try:
        subprocess.Popen(cmd, env=env, cwd=str(exe_path.parent.parent), creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        # Some job objects refuse breakaway; retry without it.
        flags &= ~getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
        subprocess.Popen(cmd, env=env, cwd=str(exe_path.parent.parent), creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not restart:
        return False

    def _exit() -> None:
        time.sleep(delay_seconds)
        logger.info("Exiting so the updater can install the new release")
        os._exit(0)

    threading.Thread(target=_exit, daemon=True, name="phonos-update-exit").start()
    return True


def apply_update(
    *,
    target_tag: str | None = None,
    auto_restart: bool = True,
    allow_downgrade: bool = False,
    include_prerelease: bool = False,
) -> UpdateResult:
    kind = detect_install_kind()
    _set_progress(active=True, phase="checking", percent=5, message="Checking release metadata...",
                  target_tag=target_tag or "", verified=False, sha256="", error="")
    try:
        status_obj = check_for_update(force=True, include_prerelease=include_prerelease)
        to_ver = (target_tag or status_obj.latest_tag or APP_VERSION).lstrip("v")
        tag = target_tag or status_obj.latest_tag or ""

        if kind in ("git", "binary") and not tag:
            detail = status_obj.error or "No release tag available."
            _set_progress(active=False, phase="error", percent=0, message=detail, error=detail)
            return UpdateResult(
                ok=False,
                install_kind=kind,
                from_version=APP_VERSION,
                to_version=to_ver,
                detail=detail,
                phase="error",
            )

        if kind in ("git", "binary") and not allow_downgrade and not is_newer_version(APP_VERSION, tag):
            detail = status_obj.error or f"No newer release than {APP_VERSION} is available."
            _set_progress(active=False, phase="done", percent=100, message=detail)
            return UpdateResult(
                ok=False,
                install_kind=kind,
                from_version=APP_VERSION,
                to_version=to_ver,
                detail=detail,
                phase="up_to_date",
            )

        if kind == "docker":
            detail = "Container installations are updated on the Docker host."
            _set_progress(active=False, phase="done", percent=0, message=detail)
            return UpdateResult(
                ok=False,
                install_kind="docker",
                from_version=APP_VERSION,
                to_version=to_ver,
                restart_required=True,
                restarting=False,
                manual_install=True,
                phase="manual",
                detail=detail,
                command_hint="docker compose pull && docker compose up -d --build",
            )

        if kind == "git":
            root = _repo_root()
            if root is None:
                raise RuntimeError("Git repository root not found.")
            _set_progress(phase="applying", percent=45, target_tag=tag,
                          message=f"Checking out {tag} and installing dependencies...")
            if allow_downgrade:
                update_git_checkout(root, tag, allow_downgrade=True)
            else:
                update_git_checkout(root, tag)
            clear_cache()
            _set_progress(phase="restarting" if auto_restart else "done", percent=95 if auto_restart else 100,
                          message=f"Updated to {tag}.")
            restarting = schedule_restart() if auto_restart else False
            _set_progress(active=False, phase="done", percent=100,
                          message=f"Updated to release {tag}.")
            return UpdateResult(
                ok=True,
                install_kind="git",
                from_version=APP_VERSION,
                to_version=to_ver,
                restart_required=True,
                restarting=restarting,
                verified=True,
                phase="restarting" if restarting else "done",
                detail=f"Updated to release {tag} and installed its dependencies.",
            )

        if kind == "binary" and status_obj.matched_asset:
            if tag != status_obj.latest_tag and not allow_downgrade:
                raise RuntimeError("Standalone binaries can only be updated to the latest release.")
            asset = status_obj.matched_asset
            if not asset.download_url.startswith("https://github.com/"):
                raise RuntimeError("Refusing non-GitHub release asset URL.")
            exe_path = Path(sys.executable).resolve()
            if not os.access(exe_path.parent, os.W_OK):
                detail = f"Permission denied writing to {exe_path.parent}. Run updater as root/admin."
                _set_progress(active=False, phase="error", percent=0, message=detail, error=detail)
                return UpdateResult(
                    ok=False,
                    install_kind="binary",
                    from_version=APP_VERSION,
                    to_version=to_ver,
                    manual_install=True,
                    phase="manual",
                    detail=detail,
                    command_hint=asset.download_url,
                )
            with tempfile.TemporaryDirectory(prefix="phonos-upd-") as tmp:
                archive_path = Path(tmp) / asset.name
                _set_progress(phase="downloading", percent=25, target_tag=tag,
                              message=f"Downloading {asset.name}...")
                _download(asset.download_url, archive_path)
                _set_progress(phase="verifying", percent=65, message=f"Verifying SHA-256 checksum...")
                digest = _verify_sha256(archive_path, asset.name, status_obj.checksum_url)
                _set_progress(phase="applying", percent=85, verified=True, sha256=digest,
                              message=f"Installing {exe_path.name}...")
                folder_bundle = is_folder_bundle(exe_path)
                if folder_bundle:
                    staged = stage_bundle(exe_path, archive_path)
                else:
                    install_binary(exe_path, archive_path, Path(tmp) / "extracted")
            clear_cache()
            if folder_bundle and os.name == "nt":
                # Windows cannot replace a running program's files: a helper swaps the staged
                # release in once Phonos has exited.
                previous = exe_path.parent / UPDATE_DIR_NAME / "previous"
                restarting = schedule_windows_swap(exe_path, staged, restart=auto_restart)
                if restarting:
                    detail = (f"Release {tag} verified via SHA-256 ({digest[:12]}). Phonos restarts to install it; "
                              f"the previous version is kept in {previous}.")
                else:
                    detail = (f"Release {tag} verified via SHA-256 ({digest[:12]}) and staged. It is installed as "
                              f"soon as every Phonos window is closed; start Phonos again afterwards.")
                _set_progress(active=False, phase="restarting" if restarting else "done",
                              percent=95 if restarting else 100, verified=True, sha256=digest, message=detail)
                return UpdateResult(
                    ok=True,
                    install_kind="binary",
                    from_version=APP_VERSION,
                    to_version=to_ver,
                    restart_required=True,
                    restarting=restarting,
                    verified=True,
                    sha256=digest,
                    phase="restarting" if restarting else "done",
                    detail=detail,
                )
            if folder_bundle:
                swap_bundle(exe_path.parent, staged, exe_path.parent / UPDATE_DIR_NAME / "previous")
            restarting = schedule_restart() if auto_restart else False
            _set_progress(active=False, phase="done", percent=100, verified=True, sha256=digest,
                          message=f"Installed {tag} (SHA-256 verified).")
            return UpdateResult(
                ok=True,
                install_kind="binary",
                from_version=APP_VERSION,
                to_version=to_ver,
                restart_required=True,
                restarting=restarting,
                verified=True,
                sha256=digest,
                phase="restarting" if restarting else "done",
                detail=f"Standalone binary replaced and verified via SHA-256 ({digest[:12]}).",
            )

        _set_progress(active=False, phase="done", percent=0,
                      message="Automatic in-place update is not available for this installation type.")
        return UpdateResult(
            ok=False,
            install_kind=kind,
            from_version=APP_VERSION,
            to_version=to_ver,
            restart_required=False,
            restarting=False,
            manual_install=True,
            phase="manual",
            detail="Automatic in-place update is not available for this installation type.",
            command_hint="pip install --upgrade .",
        )
    except Exception as exc:
        _set_progress(active=False, phase="error", percent=0, message=str(exc), error=str(exc))
        raise
