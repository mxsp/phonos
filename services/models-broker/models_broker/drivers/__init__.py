"""VM drivers. ``BROKER_DRIVER=local`` (default, no cloud, no cost) or ``nebius``."""
from __future__ import annotations

import os

from .base import CapacityError, Driver  # noqa: F401


def make_driver() -> Driver:
    name = os.environ.get("BROKER_DRIVER", "local").strip().lower()
    if name == "nebius":
        from .nebius import NebiusDriver

        return NebiusDriver.from_env()
    from .local import LocalDriver

    return LocalDriver()
