"""Free-space numbers that stay honest under WSL.

On WSL 2 the Linux root filesystem lives in a sparse virtual disk (ext4.vhdx) that reports
its *maximum* size (usually 1 TB) to statvfs, no matter how full the Windows drive holding it
is. A host with 1.5 GB left on C: then shows "953 GB free". The space really available is
the smaller of what the virtual disk allows and what the Windows drive has left.

`disk_usage(path)` returns shutil-style numbers plus `limited_by` ("C:" etc.) when the
Windows drive is the real limit. Set PHONOS_WSL_VHD_DRIVE=D if the WSL distro is stored on
another drive (default: C, where %LOCALAPPDATA% lives).
"""
from __future__ import annotations

import os
import shutil
from functools import lru_cache
from typing import NamedTuple, Optional

# Filesystems that already report the Windows drive's own numbers (or are not on the VHD).
_HOST_FS = {"9p", "drvfs", "v9fs", "virtiofs", "cifs", "nfs", "nfs4", "tmpfs"}


class DiskUsage(NamedTuple):
    total: int
    used: int
    free: int
    limited_by: Optional[str] = None  # e.g. "C:" when the Windows drive is the real limit


@lru_cache(maxsize=1)
def is_wsl() -> bool:
    for f in ("/proc/sys/kernel/osrelease", "/proc/version"):
        try:
            with open(f, encoding="utf-8", errors="ignore") as fh:
                if "microsoft" in fh.read().lower():
                    return True
        except OSError:
            continue
    return False


def _fstype(path: str) -> Optional[str]:
    """Filesystem type of the mount that holds `path` (longest matching mount point)."""
    try:
        real = os.path.realpath(path)
        best, best_type = "", None
        with open("/proc/mounts", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mnt = parts[1].replace("\\040", " ")
                if (real == mnt or real.startswith(mnt.rstrip("/") + "/") or mnt == "/") and len(mnt) >= len(best):
                    best, best_type = mnt, parts[2]
        return best_type
    except OSError:
        return None


def _host_drive() -> tuple[str, str]:
    letter = (os.environ.get("PHONOS_WSL_VHD_DRIVE") or "c").strip().rstrip(":\\/").lower()[:1] or "c"
    return f"/mnt/{letter}", f"{letter.upper()}:"


def disk_usage(path) -> DiskUsage:
    du = shutil.disk_usage(str(path))
    if not is_wsl():
        return DiskUsage(du.total, du.used, du.free)
    fstype = _fstype(str(path))
    if fstype is None or fstype in _HOST_FS:
        return DiskUsage(du.total, du.used, du.free)
    mount, label = _host_drive()
    try:
        host = shutil.disk_usage(mount)
    except OSError:
        return DiskUsage(du.total, du.used, du.free)
    if host.free < du.free:
        # The Windows drive runs out first: report it, since that is the space actually left.
        return DiskUsage(host.total, host.total - host.free, host.free, label)
    return DiskUsage(du.total, du.used, du.free)
