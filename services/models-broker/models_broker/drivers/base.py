from __future__ import annotations

from typing import Dict, List

# VM states the scheduler understands
STARTING, RUNNING, STOPPED, ERROR, GONE = "starting", "running", "stopped", "error", "gone"


class CapacityError(RuntimeError):
    """No capacity / quota for this offer: the scheduler tries the next-cheapest one."""


class Driver:
    name = "base"

    def launch(self, job: Dict, offer: Dict, agent_env: Dict[str, str]) -> str:
        """Start a VM for ``job`` on ``offer``; return the VM id."""
        raise NotImplementedError

    def state(self, vm_id: str) -> str:
        raise NotImplementedError

    def delete(self, vm_id: str) -> None:
        raise NotImplementedError

    def list_vms(self) -> List[str]:
        """Ids of every VM this relay owns (used to delete orphans)."""
        raise NotImplementedError
