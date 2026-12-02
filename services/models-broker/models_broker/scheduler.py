"""Dispatch queued jobs to the cheapest EU GPU and keep the cloud bill bounded.

Cost guards (all enforced here, from outside the VM):
  * BROKER_MAX_VMS            global cap on VMs alive at once (default 2)
  * BROKER_BOOT_TIMEOUT_MIN   VM must report "running" within this (default 45)
  * BROKER_HEARTBEAT_TIMEOUT_S  a VM silent this long is deleted (default 180)
  * BROKER_MAX_JOB_MIN        hard wall-clock limit per VM (default 180)
  * BROKER_MAX_PRICE_PER_HOUR never rent above this (default 3.0 USD)
  * orphan sweep              any labelled VM without an active job is deleted
Preempted / lost VMs are retried up to BROKER_MAX_ATTEMPTS (default 3).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Dict, Optional

from . import offers as offers_mod
from .catalog import MODELS
from .drivers import CapacityError, Driver
from .drivers.base import ERROR, GONE, STOPPED
from .store import Store

logger = logging.getLogger(__name__)


def _env_f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


class Scheduler:
    def __init__(self, store: Store, driver: Driver, public_url: str):
        self.store = store
        self.driver = driver
        self.public_url = public_url.rstrip("/")
        self.max_vms = int(_env_f("BROKER_MAX_VMS", 2))
        self.boot_timeout = _env_f("BROKER_BOOT_TIMEOUT_MIN", 45) * 60
        self.hb_timeout = _env_f("BROKER_HEARTBEAT_TIMEOUT_S", 180)
        self.max_job = _env_f("BROKER_MAX_JOB_MIN", 180) * 60
        self.max_price = _env_f("BROKER_MAX_PRICE_PER_HOUR", 3.0)
        self.max_attempts = int(_env_f("BROKER_MAX_ATTEMPTS", 3))
        self.retention = _env_f("BROKER_RESULT_RETENTION_H", 24) * 3600
        self._stop = threading.Event()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ public
    def start(self, interval: float = 5.0) -> threading.Thread:
        def _loop():
            while not self._stop.wait(interval):
                try:
                    self.tick()
                except Exception:  # noqa: BLE001
                    logger.exception("scheduler tick failed")

        t = threading.Thread(target=_loop, daemon=True, name="broker-scheduler")
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()

    def tick(self) -> None:
        with self._lock:
            self._reap()
            self._dispatch()
            self._sweep_orphans()
            self.store.purge_finished(self.retention)

    def offers_for(self, model: str):
        ranked = offers_mod.rank_offers(MODELS[model]["min_vram_gb"])
        ranked = [o for o in ranked if o["price_per_hour"] <= self.max_price]
        supports = getattr(self.driver, "supports_region", None)
        return [o for o in ranked if supports(o["region"])] if supports else ranked

    # ------------------------------------------------------------------ internals
    def _dispatch(self) -> None:
        for job in self.store.jobs_with_status("queued"):
            if self.store.vm_count() >= self.max_vms:
                return
            self._launch(job)

    def _launch(self, job: Dict) -> None:
        if job["attempts"] >= self.max_attempts:
            self._finish(job, "failed", f"Gave up after {job['attempts']} attempts.")
            return
        candidates = self.offers_for(job["model"])
        if not candidates:
            return  # stays queued; nothing affordable right now
        token = self.store.issue_agent_token(job["id"])
        env = {"BROKER_URL": self.public_url, "JOB_ID": job["id"], "AGENT_TOKEN": token}
        for offer in candidates:
            try:
                vm_id = self.driver.launch(job, offer, env)
            except CapacityError as exc:
                logger.info("job %s: no capacity on %s/%s (%s)", job["id"], offer["region"], offer["platform"], exc)
                continue
            except Exception as exc:  # noqa: BLE001
                logger.exception("job %s: launch failed", job["id"])
                self.store.update(job["id"], attempts=job["attempts"] + 1, error=str(exc)[:300])
                return
            self.store.update(job["id"], status="booting", vm_id=vm_id, vm_region=offer["region"],
                              vm_platform=offer["platform"], price_per_hour=offer["price_per_hour"],
                              vm_started_at=time.time(), last_heartbeat=None, attempts=job["attempts"] + 1)
            logger.info("job %s → %s %s/%s at $%.2f/h", job["id"], vm_id, offer["region"], offer["platform"],
                        offer["price_per_hour"])
            return

    def _bill(self, job: Dict) -> None:
        if job.get("vm_started_at") and job.get("price_per_hour"):
            cost = (time.time() - job["vm_started_at"]) / 3600 * job["price_per_hour"]
            self.store.update(job["id"], cost_usd=(job.get("cost_usd") or 0) + cost)
            self.store.add_spend(job["key_id"], cost)

    def _release_vm(self, job: Dict) -> None:
        if not job.get("vm_id"):
            return
        try:
            self.driver.delete(job["vm_id"])
        except Exception:  # noqa: BLE001 - orphan sweep retries
            logger.exception("delete %s failed", job["vm_id"])
        self._bill(job)
        self.store.update(job["id"], vm_id=None, vm_started_at=None)

    def _finish(self, job: Dict, status: str, error: Optional[str] = None) -> None:
        self._release_vm(job)
        fields = {"status": status, "input_json": None}
        if error:
            fields["error"] = error[:500]
        self.store.update(job["id"], **fields)

    def requeue(self, job: Dict, reason: str) -> None:
        self._release_vm(job)
        if job["attempts"] >= self.max_attempts:
            self.store.update(job["id"], status="failed", input_json=None, error=f"{reason}; gave up after retries.")
        else:
            self.store.update(job["id"], status="queued", error=reason)

    def _reap(self) -> None:
        now = time.time()
        for job in self.store.jobs_with_status("done", "failed"):
            if job.get("vm_id"):
                self._release_vm(job)
        for job in self.store.jobs_with_status("booting", "running"):
            if not job.get("vm_id"):
                continue
            started = job.get("vm_started_at") or now
            if now - started > self.max_job:
                self._finish(job, "failed", "Hard time limit reached.")
                continue
            state = self.driver.state(job["vm_id"])
            if state in (STOPPED, GONE, ERROR) and job["status"] != "done":
                fresh = self.store.get(job["id"]) or job
                if fresh["status"] in ("done", "failed"):
                    self._release_vm(fresh)
                else:
                    self.requeue(fresh, "VM preempted or lost")
                continue
            hb = job.get("last_heartbeat")
            if hb is None and now - started > self.boot_timeout:
                self.requeue(job, "VM did not boot in time")
            elif hb is not None and now - hb > self.hb_timeout:
                self.requeue(job, "VM stopped responding")

    def _sweep_orphans(self) -> None:
        try:
            live = set(self.driver.list_vms())
        except Exception:  # noqa: BLE001
            return
        owned = {j["vm_id"] for j in self.store.jobs_with_status("booting", "running") if j.get("vm_id")}
        for vm_id in live - owned:
            logger.warning("deleting orphan VM %s", vm_id)
            try:
                self.driver.delete(vm_id)
            except Exception:  # noqa: BLE001
                logger.exception("orphan delete %s failed", vm_id)
