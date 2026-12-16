"""Automatic health for FyreFly Cloud: find and fix the failures that break every model silently.

2026-12-13: three different faults each made **all** pool models answer "Connection refused" while every
status page still said "ready" — the model forwarders vanished with a relay restart (the pool keeps the URL
but the listener lived in the process), a stale VM record counted a deleted Nebius machine as running, and a
dead worker link was only visible in the relay's warning log. Users saw the error first.

This module is the check that runs on a timer (``app.py``) and on demand (``/api/cloud/v1/healthz``):

* probe what the relay actually forwards to — every model URL of every pool GPU gets a short
  ``/v1/health/ready`` request;
* repair what can be repaired without touching the GPU: re-open a lost forwarder, rebuild the worker links,
  drop a VM record Nebius no longer has, and after ``BROKEN_AFTER`` consecutive failures drop the model's URL
  so the normal deploy path recreates container and forwarder;
* report the rest (worker link down, VM not answering, model broken) with a reason, so a broken chain is
  visible in seconds instead of at the next user error.

Every probe is short (3 s) and the expensive Nebius listing runs at most every ``VM_CHECK_S`` seconds: a
health tick must never become the slow job it watches.
"""

from __future__ import annotations

import logging
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from . import remote_links
from .model_catalog import HEALTH_PATH

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_S = 3.0
BROKEN_AFTER = 3           # consecutive failed probes before a model URL is rebuilt through the deploy path
VM_CHECK_S = 300.0         # how often the slow Nebius listing runs
TICK_S = 60.0              # how often the timer calls heal()
_LAST = {"tick": 0.0, "vm": 0.0}


def _now() -> float:
    return time.time()


def _base(url: str) -> str:
    parts = str(url or "").split("/", 3)
    return f"{parts[0]}//{parts[2]}" if len(parts) >= 3 else ""


def probe(url: str, timeout: float = PROBE_TIMEOUT_S) -> Dict[str, Any]:
    """``{ok, error}`` for one model URL (its ``/v1/health/ready``), never raising."""
    base = _base(url)
    if not base:
        return {"ok": False, "error": "no url"}
    try:
        with urllib.request.urlopen(base + HEALTH_PATH, timeout=timeout) as response:  # noqa: S310 - local forwarder
            return {"ok": 200 <= int(response.status) < 300, "error": "" if response.status < 300 else f"HTTP {response.status}"}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001 - connection refused, timeout, reset: all "not healthy"
        return {"ok": False, "error": str(exc)[:160]}


def _pool():
    from . import cloud_pool

    return cloud_pool


_FAILED_REGIONS: set = set()


def _vm_ids() -> Optional[set]:
    """Ids Nebius still has (``None`` when the listing fails — then nothing is called stale; empty ``set()``
    means Nebius cleanly reported zero VMs).

    Records any region whose listing returned an ``error`` in ``_FAILED_REGIONS`` so partial regional failures
    never cause live VMs in that region to be dropped from ``VMS_KEY``.
    """
    from . import cloud_pool

    _FAILED_REGIONS.clear()
    try:
        rows = cloud_pool.driver().describe_vms() or []
    except Exception as exc:  # noqa: BLE001
        logger.info("FyreFly health: Nebius listing failed: %s", exc)
        return None
    ids = set()
    for v in rows:
        if not isinstance(v, dict):
            continue
        if v.get("error"):
            reg = str(v.get("region") or "").strip().lower()
            _FAILED_REGIONS.add(reg or "*")
            continue
        if v.get("id"):
            ids.add(str(v["id"]))
    return ids


def check(db) -> Dict[str, Any]:
    """Read-only snapshot: what is up, what answers, what does not."""
    cp = _pool()
    report: Dict[str, Any] = {"ok": True, "checked_at": _now(), "vms": [], "problems": []}
    for vm in cp.vms(db).values():
        entry = {"id": vm.get("id"), "state": vm.get("state"), "models": list(cp._models_on(vm)),  # noqa: SLF001
                 "cached_models": list(vm.get("cached_models") or []), "urls": {}}
        if vm.get("state") in ("stopped", "stopping", "waking"):
            report["vms"].append(entry)
            continue
        for mid, url in (vm.get("urls") or {}).items():
            result = probe(url)
            entry["urls"][mid] = result
            if not result["ok"]:
                report["ok"] = False
                report["problems"].append(f"{mid} on {str(vm.get('id'))[-10:]} does not answer: {result['error']}")
        report["vms"].append(entry)
    links = remote_links.status()
    report["links"] = {tid: {"link_up": bool(info.get("link_up")), "link": info.get("link")}
                       for tid, info in (links.get("workers") or {}).items()}
    from . import cloud_workers as cw

    for vm in cp.vms(db).values():
        tid = vm.get("target_id")
        if tid and vm.get("state") == "ready" and tid in report["links"]:
            kind = report["links"][tid].get("link")
            if kind == "ssh":
                cid = vm.get("cloud_id")
                if not cid:
                    try:
                        rec = cw.record_for_target(db, tid)
                        cid = rec.get("id") if rec else None
                    except Exception:  # noqa: BLE001
                        cid = None
                ssh_up = cw.link_state(cid).get("state") in ("up", "elsewhere") if cid else bool(report["links"][tid]["link_up"])
                report["links"][tid]["link_up"] = ssh_up
                if not ssh_up:
                    report["ok"] = False
                    report["problems"].append(f"worker link {tid} is down")
            elif kind == "tunnel" and not report["links"][tid]["link_up"]:
                report["ok"] = False
                report["problems"].append(f"worker link {tid} is down")
    paused = [mid for mid in (cp._failures(db) or {}) if cp.blocked(db, mid)]  # noqa: SLF001
    for mid in paused:
        report["problems"].append(f"{mid} is paused after repeated deploy failures (see the pool log)")
        report["ok"] = False
    return report


def heal(app, db) -> Dict[str, Any]:
    """Run the repairs that are safe while a GPU may be serving; returns what was done."""
    cp = _pool()
    actions: List[str] = []
    now = _now()
    with cp._TickLock() as mine:  # noqa: SLF001 - serialize VMS_KEY reads/writes with cloud_pool.tick()
        if not mine:
            return {"at": now, "actions": [], "skipped": "pool_busy"}
        try:  # links and pool forwarders (fast, idempotent)
            remote_links.ensure(db)
        except Exception as exc:  # noqa: BLE001
            actions.append(f"links: {exc}"[:200])
        stale = None
        failed_regions: set = set()
        if now - _LAST["vm"] >= VM_CHECK_S:
            _LAST["vm"] = now
            _FAILED_REGIONS.clear()
            stale = _vm_ids()
            failed_regions = set(_FAILED_REGIONS)
        raw = cp._get(db, cp.VMS_KEY, {}) or {}  # noqa: SLF001 - the objects the pool tick saves
        activity = cp._get(db, cp.ACTIVITY_KEY, {}) or {}  # noqa: SLF001
        changed = False
        for vm in list(raw.values()):
            vid = str(vm.get("id") or "")
            vm_region = str(vm.get("region") or "").strip().lower()
            region_errored = (
                "*" in failed_regions
                or (bool(vm_region) and vm_region in failed_regions)
                or (not vm_region and bool(failed_regions))
            )
            if (
                stale is not None
                and not region_errored
                and vid
                and vid not in stale
                and vm.get("state") not in ("creating", "booting", "waking", "setting_up")
            ):
                # Nebius no longer has this machine. Clean up worker/deployment/ledger records too.
                actions.append(f"dropped the record of {vid[-10:]} (gone at Nebius)")
                try:
                    cp._drop_deployments(db, vm.get("target_id"))  # noqa: SLF001
                except Exception:  # noqa: BLE001
                    pass
                if vm.get("cloud_id"):
                    try:
                        from . import cloud_workers as cw

                        cw.remove(db, vm["cloud_id"], uninstall=False)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    cp._ledger("vm_closed", db, vm, "The VM disappeared at Nebius.", now)  # noqa: SLF001
                except Exception:  # noqa: BLE001
                    pass
                raw.pop(vid, None)
                changed = True
                continue
            if vm.get("state") in ("stopped", "stopping", "waking"):
                continue
            if vm.get("urls"):
                try:
                    if cp._heal_forwards(db, vm):  # noqa: SLF001
                        changed = True
                except Exception as exc:  # noqa: BLE001
                    actions.append(f"forwarder heal {vid[-10:]}: {exc}"[:200])
            health = vm.setdefault("health", {})
            busy_deploy = bool(vm.get("deploy_jobs"))
            for mid, url in list((vm.get("urls") or {}).items()):
                # Never drop/redeploy a container while a job or co-hosted deploy is actively running on this VM.
                if busy_deploy or cp.active_jobs(cp._act(activity, vm, mid), now) > 0:  # noqa: SLF001
                    continue
                state = health.get(mid) or {"fails": 0}
                result = probe(url)
                if result["ok"]:
                    if state.get("fails"):
                        health[mid] = {"fails": 0}
                        changed = True
                    continue
                state = {"fails": int(state.get("fails") or 0) + 1, "at": now, "error": result["error"]}
                health[mid] = state
                changed = True
                actions.append(f"probe {mid}: {result['error']} ({state['fails']}/{BROKEN_AFTER})")
                if state["fails"] >= BROKEN_AFTER:
                    # Preserve cached model & host port so recovery after an unexpected VM reboot uses
                    # fast ``docker start`` (reuse_existing=True) instead of a 10-minute rebuild.
                    cached = set(vm.get("cached_models") or [])
                    cached.add(mid)
                    vm["cached_models"] = sorted(cached)
                    fwd_spec = (vm.get("forward_ports") or {}).get(mid)
                    if isinstance(fwd_spec, dict) and fwd_spec.get("host"):
                        vm.setdefault("cached_ports", {})[mid] = int(fwd_spec["host"])
                    (vm.get("urls") or {}).pop(mid, None)
                    (vm.get("forward_ports") or {}).pop(mid, None)
                    health[mid] = {"fails": 0, "rebuilt": now}
                    changed = True
                    actions.append(f"{mid}: URL dropped, the pool restarts/redeploys it on {vid[-10:]}")
        if changed:
            cp._set(db, cp.VMS_KEY, raw)  # noqa: SLF001
    for action in actions:
        logger.info("FyreFly health: %s", action)
    return {"at": now, "actions": actions}


def tick(app) -> None:
    """Timer entry point: at most one heal per ``TICK_S`` (the scheduler may call it more often)."""
    now = _now()
    if now - _LAST["tick"] < TICK_S:
        return
    _LAST["tick"] = now
    try:
        with app.app_context():
            from .database import get_db

            heal(app, get_db())
    except Exception as exc:  # noqa: BLE001 - a health check must never take the relay down
        logger.warning("FyreFly health tick failed: %s", exc)
