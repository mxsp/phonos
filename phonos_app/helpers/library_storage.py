"""Free space where Docker keeps its data, and the rule every Model Library download follows.

A full disk is worse than a refused download: on WSL the whole Linux side turns read-only when the
Windows drive runs out, and Phonos then cannot even save a chat. So an install is refused when it
would leave less than :func:`reserve_bytes`, and long downloads get a byte budget they must not pass.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

from . import disk_space

GB = 10 ** 9


class NotEnoughSpace(ValueError):
    """The download would leave too little free space; the message has the numbers."""


def reserve_bytes() -> int:
    """Space that stays free whatever is installed (``PHONOS_LIBRARY_RESERVE_GB``, default 4)."""
    try:
        return int(max(0.5, float(os.environ.get("PHONOS_LIBRARY_RESERVE_GB", "4"))) * GB)
    except ValueError:
        return 4 * GB


def _docker_root() -> Optional[str]:
    """Docker's data folder when it is on this machine (None for a remote daemon)."""
    from . import container_manager as cm

    try:
        if cm.client().kind != "unix":
            return None
        root = str((cm.client().json("GET", "/info", timeout=5) or {}).get("DockerRootDir") or "")
    except (cm.DockerError, cm.DockerUnavailable):
        return None
    while root and root != "/" and not os.path.isdir(root):
        root = os.path.dirname(root)
    return root or "/"


def usage(folder: str = "") -> Dict[str, Any]:
    """``{free_bytes, total_bytes, limited_by, usable_bytes, reserve_bytes}``; sizes are None when unknown.

    ``folder``: the host folder that holds the data when it is not a Docker volume.
    """
    path = folder if folder and os.path.isdir(folder) else _docker_root()
    reserve = reserve_bytes()
    if not path:
        return {"free_bytes": None, "total_bytes": None, "limited_by": None, "usable_bytes": None,
                "reserve_bytes": reserve}
    try:
        du = disk_space.disk_usage(path)
    except OSError:
        return {"free_bytes": None, "total_bytes": None, "limited_by": None, "usable_bytes": None,
                "reserve_bytes": reserve}
    return {"free_bytes": du.free, "total_bytes": du.total, "limited_by": du.limited_by,
            "usable_bytes": max(0, du.free - reserve), "reserve_bytes": reserve}


def gb(n: float) -> str:
    """Decimal gigabytes, like download pages show them."""
    value = float(n) / 1e9
    return f"{value:.1f} GB" if value >= 1 else f"{max(1, round(value * 1000))} MB"


def require(need_bytes: int, what: str, folder: str = "") -> Optional[int]:
    """Refuse when ``need_bytes`` do not fit above the reserve. Returns the byte budget (None: unknown)."""
    state = usage(folder)
    usable = state["usable_bytes"]
    if usable is None:
        return None
    if need_bytes > usable:
        where = f" on {state['limited_by']}" if state["limited_by"] else ""
        raise NotEnoughSpace(
            f"Not enough disk space for {what}: it needs about {gb(need_bytes)}, but only {gb(state['free_bytes'])} "
            f"are free{where} and Phonos keeps {gb(state['reserve_bytes'])} free. Free some space and try again.")
    return usable
