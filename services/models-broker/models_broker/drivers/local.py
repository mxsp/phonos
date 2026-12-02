"""Fake driver for development and tests: the "VM" is a thread running the agent.

The agent talks to ``BROKER_LOCAL_MODEL_URL`` (default http://127.0.0.1:8000), e.g. a
model container deployed from Phonos' Model Library, or a stub in tests. Nothing is
rented and nothing costs money.
"""
from __future__ import annotations

import os
import threading
import uuid
from typing import Dict, List

from ..agent import Agent
from .base import ERROR, GONE, RUNNING, STOPPED, Driver


class LocalDriver(Driver):
    name = "local"

    def __init__(self, model_url: str = ""):
        self.model_url = model_url or os.environ.get("BROKER_LOCAL_MODEL_URL", "http://127.0.0.1:8000")
        self._vms: Dict[str, Dict] = {}
        self._lock = threading.Lock()

    def launch(self, job: Dict, offer: Dict, agent_env: Dict[str, str]) -> str:
        vm_id = "local-" + uuid.uuid4().hex[:8]
        agent = Agent(agent_env["BROKER_URL"], agent_env["JOB_ID"], agent_env["AGENT_TOKEN"],
                      model_url=self.model_url, ready_timeout_s=float(os.environ.get("BROKER_LOCAL_READY_S", "120")),
                      poll_s=0.5)
        vm = {"agent": agent, "state": RUNNING}

        def _run():
            try:
                agent.run()
                vm["state"] = STOPPED
            except Exception:  # noqa: BLE001 - agent already reported the failure
                vm["state"] = ERROR

        with self._lock:
            self._vms[vm_id] = vm
        threading.Thread(target=_run, daemon=True, name=vm_id).start()
        return vm_id

    def state(self, vm_id: str) -> str:
        vm = self._vms.get(vm_id)
        return vm["state"] if vm else GONE

    def delete(self, vm_id: str) -> None:
        with self._lock:
            vm = self._vms.pop(vm_id, None)
        if vm:
            vm["agent"]._stop.set()

    def list_vms(self) -> List[str]:
        return list(self._vms)
