"""In-place server restart for launcher-managed instances.

The launcher registers the command line and the environment it was started with.
Restarting re-executes the process (same PID, so ``phonos both`` and systemd keep
tracking it). The *original* environment is restored on purpose: variables exported
from the key vault at runtime must not look like externally set ones afterwards.
"""
from __future__ import annotations

import logging
import os
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

_SPEC: Optional[Dict] = None


def register_restart(argv: List[str], env: Dict[str, str]) -> None:
    global _SPEC
    _SPEC = {"argv": list(argv), "env": dict(env)}


def restart_spec() -> Optional[Dict]:
    """A copy of the registered command line and environment, or None."""
    if _SPEC is None:
        return None
    return {"argv": list(_SPEC["argv"]), "env": dict(_SPEC["env"])}


def can_restart() -> bool:
    return _SPEC is not None


def restart_now() -> None:  # pragma: no cover - replaces the process
    if _SPEC is None:
        raise RuntimeError("This instance was not started by the Phonos launcher.")
    logger.info("Restarting Phonos: %s", " ".join(a for a in _SPEC["argv"] if "password" not in a.lower()))
    from ..agent import bgruns
    try:
        bgruns.drain()
        os.execve(_SPEC["argv"][0], _SPEC["argv"], _SPEC["env"])
    finally:
        bgruns.allow_starts()
