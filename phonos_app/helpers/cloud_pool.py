"""FyreFly Cloud GPU pool: rent the cheapest fitting Nebius spot GPU when a model is needed, delete it when idle.

Used by the relay Phonos on kali2 (roadmap task 56). Flow for a model M:

1. ``request_model(db, M)`` records demand and answers at once: ``ready`` (with the model URL),
   ``starting`` (with the stage) or ``error``. It never creates anything itself.
2. ``tick(app)`` (every few seconds, one process at a time through a file lock) does the work:
   * a VM that already hosts M, or is being prepared for it, serves it;
   * else a pool VM with enough free VRAM takes M as well;
   * else it rents the cheapest offer (enough VRAM, at most the max price per hour, region not
     excluded, daily cap not reached), trying the next offer when Nebius has no capacity.
   A new VM boots with Phonos's SSH key (cloud-init), is set up as a Remote Worker over SSH
   (``cloud_workers``, same as task 55), and M is deployed with the normal ``model_deploy`` recipe,
   the same download and deploy logic as on a local server.
3. A VM with no running job and no deploy for ``idle_minutes`` (default 3) is deleted: deployment
   records and the worker go first, then the VM at Nebius. Preempted or failed VMs are cleaned up the
   same way; the next request for their models rents a new one.

Guards: max VMs, max price per hour, daily spend cap, boot timeout, max VM lifetime, orphan sweep
(pool-labelled VMs Phonos has no record of are deleted), and "enabled" as the off switch (off deletes
every pool VM on the next tick).
"""
from __future__ import annotations

import datetime as _dt
import logging
import threading
import time
from typing import Any, Dict, List, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore

from . import nebius_cloud as nc

logger = logging.getLogger(__name__)

SETTINGS_KEY = "cloud_pool_settings"
VMS_KEY = "cloud_pool_vms"
DEMAND_KEY = "cloud_pool_demand"
ACTIVITY_KEY = "cloud_pool_activity"
SPEND_KEY = "cloud_pool_spend"
DEMAND_TTL = 600          # a request not repeated for 10 minutes is dropped
VRAM_HEADROOM = 0.9       # share of a GPU's VRAM the pool plans with
BASE_DISK_GB = 80         # OS + Docker + build cache on top of the models' own disk needs

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "max_price_per_hour": 3.0,
    "idle_minutes": 3.0,
    "daily_cap_usd": 50.0,
    "max_vms": 2,
    "excluded_region_prefixes": ["us-"],
    "max_model_disk_gb": 300,       # models needing more (AlphaFold3 with its databases) stay local-only
    "boot_timeout_min": 40,         # rent → worker ready
    "max_vm_hours": 12,
    "keep_failed_minutes": 0,       # >0 keeps a VM whose setup failed that long (for inspection), then deletes it
    "min_compute_capability": 9.0,  # owner 2026-12-09: only Hopper (9.0) or Blackwell / RTX PRO (10+), no L40S (8.9)
}
MAX_SETUP_FAILURES = 2              # per model within FAILURE_WINDOW: then the pool stops renting for it
FAILURE_WINDOW = 1800
FAILURES_KEY = "cloud_pool_failures"
EXCLUDED_MODELS = {"alphafold3"}  # database downloads far beyond a throw-away VM

_LOCK = threading.RLock()
_DRIVER: Dict[str, Any] = {"d": None}


# =========================================================================== storage helpers
def _rw():
    from . import remote_workers as rw

    return rw


def _get(db, key, default):
    return _rw()._get(db, key, default)  # noqa: SLF001


def _set(db, key, value) -> None:
    _rw()._set(db, key, value)  # noqa: SLF001


def _now() -> float:
    return time.time()


def _today() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")


def driver():
    if _DRIVER["d"] is None:
        _DRIVER["d"] = nc.NebiusDriver()
    return _DRIVER["d"]


def set_driver(d) -> None:
    """Tests and the local stand-in use their own driver."""
    _DRIVER["d"] = d


# =========================================================================== settings
def settings(db) -> Dict[str, Any]:
    raw = _get(db, SETTINGS_KEY, {})
    out = dict(DEFAULTS)
    out.update({k: v for k, v in raw.items() if k in DEFAULTS})
    return out


def save_settings(db, patch: Dict[str, Any]) -> Dict[str, Any]:
    cur = settings(db)
    for k, v in (patch or {}).items():
        if k not in DEFAULTS:
            continue
        if k == "enabled":
            if not isinstance(v, bool):
                raise ValueError("enabled must be true or false.")
            cur[k] = v
        elif k == "excluded_region_prefixes":
            items = v if isinstance(v, list) else str(v or "").split(",")
            cur[k] = sorted({str(x).strip().lower() for x in items if str(x).strip()})[:20]
        else:
            try:
                num = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} must be a number.") from None
            limits = {"max_price_per_hour": (0.1, 50), "idle_minutes": (1, 240), "daily_cap_usd": (0, 10000),
                      "max_vms": (0, 20), "max_model_disk_gb": (10, 5000), "boot_timeout_min": (5, 180),
                      "max_vm_hours": (1, 168), "keep_failed_minutes": (0, 120), "min_compute_capability": (0, 20)}
            lo, hi = limits[k]
            if not lo <= num <= hi:
                raise ValueError(f"{k} must be between {lo} and {hi}.")
            cur[k] = int(num) if k in ("max_vms", "max_model_disk_gb") else num
    _set(db, SETTINGS_KEY, cur)
    return cur


# =========================================================================== models
def _catalog(model_id: str) -> Optional[Dict[str, Any]]:
    from .model_catalog import CATALOG_BY_ID

    return CATALOG_BY_ID.get(model_id)


def vram_need(model: Dict[str, Any]) -> float:
    need = float(model.get("min_vram_gb") or 0)
    return max(need, 8.0) if model.get("gpu") in ("required", "recommended") else need


def blackwell_ready(model_id: str) -> bool:
    """Can the model's container use a Blackwell GPU (compute capability 10+)? True when its recipe takes the
    TORCH_CUDA build argument or starts from a CUDA 12.8+ base image."""
    import re

    from .model_catalog import recipe_dockerfile

    try:
        text = open(recipe_dockerfile(model_id), encoding="utf-8").read()
    except OSError:
        return False
    return "TORCH_CUDA" in text or bool(re.search(r"cuda[-:]?(12\.(8|9)|1[3-9])", text))


def eligible(db, model_id: str) -> Dict[str, Any]:
    """{'ok': bool, 'reason': str}: can the pool run this model?"""
    import os

    from .model_catalog import recipe_dockerfile

    model = _catalog(model_id)
    if not model or not model.get("deployable"):
        return {"ok": False, "reason": "This model cannot be deployed automatically."}
    if model_id in EXCLUDED_MODELS or float(model.get("disk_gb") or 0) > settings(db)["max_model_disk_gb"]:
        return {"ok": False, "reason": "Too large for an on-demand cloud GPU (needs big database downloads); "
                                       "run it on your own server."}
    if not os.path.isfile(recipe_dockerfile(model_id)):
        return {"ok": False, "reason": "Container recipe missing for this model."}
    min_cc = float(settings(db).get("min_compute_capability") or 0)
    fits = [p for p in nc.PLATFORMS.values() if p["cc"] >= min_cc and (p["cc"] < 10 or blackwell_ready(model_id))]
    if max((p["vram_gb"] for p in fits), default=0) < vram_need(model):
        return {"ok": False, "reason": "No allowed cloud GPU has enough memory for this model (or its container "
                                       "cannot use the allowed GPU generation yet)."}
    return {"ok": True, "reason": ""}


def eligible_models(db) -> List[str]:
    from .model_catalog import CATALOG_BY_ID

    return sorted(mid for mid in CATALOG_BY_ID if eligible(db, mid)["ok"])


# =========================================================================== records
def vms(db) -> Dict[str, Dict[str, Any]]:
    return {k: v for k, v in _get(db, VMS_KEY, {}).items() if isinstance(v, dict)}


def _save_vms(db, data: Dict[str, Dict[str, Any]]) -> None:
    _set(db, VMS_KEY, data)


def spend_today(db) -> float:
    return round(float(_get(db, SPEND_KEY, {}).get(_today()) or 0), 4)


def _add_spend(db, usd: float) -> None:
    if usd <= 0:
        return
    data = _get(db, SPEND_KEY, {})
    day = _today()
    data[day] = round(float(data.get(day) or 0) + usd, 6)
    for old in sorted(data)[:-60]:  # keep two months
        data.pop(old, None)
    _set(db, SPEND_KEY, data)


def _models_on(vm: Dict[str, Any]) -> List[str]:
    return sorted(set(vm.get("models") or []))


def _vram_used(vm: Dict[str, Any]) -> float:
    return sum(vram_need(_catalog(m) or {}) for m in _models_on(vm))


def _deployment(db, model_id: str) -> Optional[Dict[str, Any]]:
    from . import model_deploy as dep

    return dep.list_deployments(db).get(model_id)


# =========================================================================== demand (request threads)
def _failures(db) -> Dict[str, Any]:
    now = _now()
    data = _get(db, FAILURES_KEY, {})
    return {m: f for m, f in data.items() if isinstance(f, dict) and now - float(f.get("last") or 0) < FAILURE_WINDOW}


def _note_failure(db, model_ids: List[str], error: str) -> None:
    data = _failures(db)
    for m in model_ids:
        f = data.get(m) or {"count": 0}
        f.update(count=int(f.get("count") or 0) + 1, last=_now(), error=error[:300])
        data[m] = f
    _set(db, FAILURES_KEY, data)


def blocked(db, model_id: str) -> Optional[str]:
    f = _failures(db).get(model_id)
    if f and int(f.get("count") or 0) >= MAX_SETUP_FAILURES:
        return (f"Setting up a cloud GPU for this model failed {f['count']} times in a row ({f.get('error')}). "
                "The pool pauses it for 30 minutes; the relay admin can see the log.")
    return None


def clear_failures(db, model_id: Optional[str] = None) -> None:
    data = _failures(db)
    if model_id:
        data.pop(model_id, None)
    else:
        data = {}
    _set(db, FAILURES_KEY, data)


def request_model(db, model_id: str) -> Dict[str, Any]:
    """Record that ``model_id`` is wanted and say where it stands. Never blocks, never rents."""
    st = settings(db)
    if not st["enabled"]:
        return {"state": "error", "error": "The FyreFly Cloud GPU pool is switched off."}
    ok = eligible(db, model_id)
    if not ok["ok"]:
        return {"state": "error", "error": ok["reason"]}
    stop = blocked(db, model_id)
    if stop:
        return {"state": "error", "error": stop}
    for vm in vms(db).values():
        if model_id in _models_on(vm):
            d = _deployment(db, model_id) or {}
            if vm.get("state") == "ready" and d.get("target") == vm.get("target_id") and d.get("status") == "running" \
                    and d.get("url"):
                return {"state": "ready", "url": d["url"], "vm": _public_vm(vm)}
            if vm.get("errors", {}).get(model_id):
                return {"state": "error", "error": vm["errors"][model_id]}
            break
    with _LOCK:
        demand = _get(db, DEMAND_KEY, {})
        entry = demand.get(model_id) or {"since": _now()}
        entry["last"] = _now()
        demand[model_id] = entry
        _set(db, DEMAND_KEY, demand)
    stage = "queued"
    for vm in vms(db).values():
        if model_id in _models_on(vm):
            stage = {"creating": "renting a GPU", "booting": "starting the GPU", "setting_up": "setting up the GPU",
                     "ready": "loading the model"}.get(vm.get("state"), vm.get("state") or "queued")
    if stage == "queued" and spend_today(db) >= st["daily_cap_usd"]:
        return {"state": "error", "error": "Today's spending cap for cloud GPUs is reached."}
    return {"state": "starting", "stage": stage}


def job_started(db, model_id: str) -> None:
    with _LOCK:
        act = _get(db, ACTIVITY_KEY, {})
        a = act.get(model_id) or {}
        a.update(active=int(a.get("active") or 0) + 1, last=_now())
        act[model_id] = a
        _set(db, ACTIVITY_KEY, act)


def job_finished(db, model_id: str) -> None:
    with _LOCK:
        act = _get(db, ACTIVITY_KEY, {})
        a = act.get(model_id) or {}
        a.update(active=max(0, int(a.get("active") or 0) - 1), last=_now())
        act[model_id] = a
        _set(db, ACTIVITY_KEY, act)


# =========================================================================== status for the admin UI
def _public_vm(vm: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("id", "state", "region", "platform", "gpu", "vram_gb", "price_per_hour", "created", "host", "models",
            "target_id", "error", "spent_usd", "idle_since")
    return {k: vm.get(k) for k in keys}


def status(db) -> Dict[str, Any]:
    st = settings(db)
    return {"settings": st, "vms": [_public_vm(v) for v in sorted(vms(db).values(), key=lambda v: v.get("created") or 0)],
            "spend_today_usd": spend_today(db), "demand": sorted(_get(db, DEMAND_KEY, {})),
            "nebius_problem": nc.config_problem(), "regions": nc.configured_regions()}


def offers_preview(db, model_id: str) -> List[Dict[str, Any]]:
    st = settings(db)
    model = _catalog(model_id) or {}
    return nc.rank_offers(vram_need(model), max_price=st["max_price_per_hour"],
                          excluded_prefixes=st["excluded_region_prefixes"], blackwell_ok=blackwell_ready(model_id),
                          min_cc=float(st.get("min_compute_capability") or 0))[:10]


# =========================================================================== the tick (one process at a time)
class _TickLock:
    def __init__(self):
        self.fh = None

    def __enter__(self):
        if fcntl is None:
            return True
        from .cloud_workers import cloud_dir

        path = cloud_dir() / "pool.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(path, "a+")
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.fh.close()
            self.fh = None
            return False

    def __exit__(self, *exc):
        if self.fh is not None:
            self.fh.close()


_LAST_TICK: Dict[str, float] = {"t": 0.0}


def tick(app) -> None:
    """Advance every pool VM one step. Safe to call often; only one server process works at a time."""
    with _TickLock() as mine:
        if not mine:
            return
        try:
            with app.app_context():
                from .database import get_db

                _tick(app, get_db())
        except Exception as exc:  # noqa: BLE001 - a background job must never die
            logger.exception("Cloud GPU pool tick failed: %s", exc)


def _tick(app, db) -> None:
    now = _now()
    st = settings(db)
    data = vms(db)
    if not data and not _get(db, DEMAND_KEY, {}):
        _LAST_TICK["t"] = now
        return
    # spend since the last tick
    dt = min(max(0.0, now - (_LAST_TICK["t"] or now)), 120.0)
    _LAST_TICK["t"] = now
    cost = 0.0
    for vm in data.values():
        if vm.get("state") not in ("failed",) and vm.get("vm_id"):
            share = float(vm.get("price_per_hour") or 0) * dt / 3600
            vm["spent_usd"] = round(float(vm.get("spent_usd") or 0) + share, 6)
            cost += share
    _add_spend(db, cost)

    demand = _get(db, DEMAND_KEY, {})
    demand = {m: d for m, d in demand.items() if now - float(d.get("last") or 0) < DEMAND_TTL}
    activity = _get(db, ACTIVITY_KEY, {})

    for vid in list(data):
        vm = data[vid]
        try:
            _step(app, db, vm, st, activity, now)
        except Exception as exc:  # noqa: BLE001 - one VM must not stop the others
            logger.exception("Cloud GPU pool: VM %s step failed", vid)
            vm["error"] = str(exc)[:300]
        if vm.get("state") == "gone":
            data.pop(vid, None)

    if st["enabled"]:
        _place_demand(db, data, demand, st, now)
    served = {m for vm in data.values() if vm.get("state") == "ready" for m in _models_on(vm)
              if (_deployment(db, m) or {}).get("status") == "running"}
    for m in list(demand):
        if m in served:
            demand.pop(m, None)
    _set(db, DEMAND_KEY, demand)
    _save_vms(db, data)
    if now - float(_LAST_TICK.get("sweep") or 0) > 600:
        _LAST_TICK["sweep"] = now
        _sweep_orphans(data)


def _place_demand(db, data: Dict[str, Dict[str, Any]], demand: Dict[str, Any], st: Dict[str, Any], now: float) -> None:
    for model_id in sorted(demand, key=lambda m: demand[m].get("since") or 0):
        if any(model_id in _models_on(vm) for vm in data.values() if vm.get("state") not in ("deleting", "failed")):
            continue
        if blocked(db, model_id):
            demand.pop(model_id, None)
            continue
        model = _catalog(model_id)
        if not model or not eligible(db, model_id)["ok"]:
            continue
        need = vram_need(model)
        bw_ok = blackwell_ready(model_id)
        host = next((vm for vm in data.values() if vm.get("state") in ("creating", "booting", "setting_up", "ready")
                     and _vram_used(vm) + need <= float(vm.get("vram_gb") or 0) * VRAM_HEADROOM
                     and (bw_ok or float(vm.get("cc") or 0) < 10)), None)
        if host:
            host.setdefault("models", []).append(model_id)
            host["idle_since"] = None
            continue
        alive = [vm for vm in data.values() if vm.get("state") not in ("deleting", "failed", "gone")]
        if len(alive) >= int(st["max_vms"]):
            continue  # waits for a VM to free up
        if spend_today(db) >= float(st["daily_cap_usd"]):
            continue
        vm = _rent(db, model_id, model, st, now)
        if vm:
            data[vm["id"]] = vm


def _rent(db, model_id: str, model: Dict[str, Any], st: Dict[str, Any], now: float) -> Optional[Dict[str, Any]]:
    from . import cloud_workers as cw

    problem = nc.config_problem() if driver().name == "nebius" else ""
    if problem:
        logger.warning("Cloud GPU pool cannot rent: %s", problem)
        return None
    offers = nc.rank_offers(vram_need(model), max_price=float(st["max_price_per_hour"]),
                            excluded_prefixes=list(st["excluded_region_prefixes"]),
                            regions=getattr(driver(), "regions", None), blackwell_ok=blackwell_ready(model_id),
                            min_cc=float(st.get("min_compute_capability") or 0))
    if not offers:
        logger.warning("Cloud GPU pool: no offer for %s within %.2f $/h", model_id, st["max_price_per_hour"])
        return None
    disk = int(BASE_DISK_GB + max(float((_catalog(m) or {}).get("disk_gb") or 0) for m in [model_id]) * 2)
    disk = max(200, min(disk, 2000))
    name = f"phonos-pool-{int(now)}-{model_id[:20]}".replace("_", "-").lower()
    user_data = cw.cloud_init(cw.DEFAULT_USER)
    for offer in offers:
        try:
            vm_id = driver().launch(offer, name, disk, user_data)
        except nc.CapacityError as exc:
            logger.info("Cloud GPU pool: %s %s has no capacity (%s), trying the next offer",
                        offer["region"], offer["platform"], exc)
            continue
        except Exception as exc:  # noqa: BLE001
            logger.warning("Cloud GPU pool: renting %s %s failed: %s", offer["region"], offer["platform"], exc)
            continue
        logger.info("Cloud GPU pool: rented %s (%s %s, %.2f $/h) for %s", vm_id, offer["gpu"], offer["region"],
                    offer["price_per_hour"], model_id)
        return {"id": vm_id, "vm_id": vm_id, "state": "booting", "region": offer["region"],
                "platform": offer["platform"], "gpu": offer["gpu"], "vram_gb": offer["vram_gb"], "cc": offer.get("cc"),
                "price_per_hour": offer["price_per_hour"], "created": now, "models": [model_id], "host": "",
                "cloud_id": None, "target_id": None, "deploy_jobs": {}, "errors": {}, "error": "",
                "spent_usd": 0.0, "idle_since": None, "disk_gb": disk}
    return None


def _step(app, db, vm: Dict[str, Any], st: Dict[str, Any], activity: Dict[str, Any], now: float) -> None:
    from . import cloud_workers as cw

    state = vm.get("state")
    if state == "deleting":
        _delete_vm(db, vm)
        return
    if state == "failed":  # kept for inspection (keep_failed_minutes), then deleted
        if now - float(vm.get("failed_at") or 0) >= float(st["keep_failed_minutes"]) * 60 or not st["enabled"]:
            vm["state"] = "deleting"
            _delete_vm(db, vm)
        return
    if not st["enabled"]:
        vm["error"] = vm.get("error") or "Pool switched off."
        vm["state"] = "deleting"
        _delete_vm(db, vm)
        return
    if now - float(vm.get("created") or now) > float(st["max_vm_hours"]) * 3600:
        vm["error"] = "Reached the maximum VM lifetime."
        vm["state"] = "deleting"
        _delete_vm(db, vm)
        return
    if state in ("booting", "setting_up") and now - float(vm.get("created") or now) > float(st["boot_timeout_min"]) * 60:
        vm["error"] = "The GPU did not become ready in time."
        vm["state"] = "deleting"
        _delete_vm(db, vm)
        return

    vstate = driver().state(vm["vm_id"])
    if vstate in (nc.STOPPED, nc.ERROR, nc.GONE):
        raw = (getattr(driver(), "last_raw", {}) or {}).get(vm["vm_id"], "")
        vm["error"] = {"stopped": "Preempted by Nebius (spot).", "gone": "The VM disappeared at Nebius."}.get(
            vstate, "The VM failed at Nebius.") + (f" (Nebius state: {raw})" if raw else "")
        vm["state"] = "deleting"
        _delete_vm(db, vm)
        return

    if state == "booting":
        if vstate != nc.RUNNING:
            return
        ip = driver().public_ip(vm["vm_id"])
        if not ip:
            return
        rec = cw.create_record(db, {"host": ip, "user": cw.DEFAULT_USER,
                                    "name": f"FyreFly Cloud {vm['gpu']} {vm['region']}"})
        cw._update(db, rec["id"], pool_vm=vm["vm_id"])  # noqa: SLF001
        vm.update(host=ip, cloud_id=rec["id"], state="setting_up")
        try:
            cw.start_setup(app, db, rec["id"])
        except cw.CloudError as exc:
            vm.update(error=str(exc), state="deleting")
            _delete_vm(db, vm)
        return

    if state == "setting_up":
        rec = cw.get_record(db, vm.get("cloud_id") or "")
        if not rec:
            vm.update(error="The worker record was removed.", state="deleting")
            _delete_vm(db, vm)
            return
        if rec.get("state") == "ready" and rec.get("target_id"):
            vm.update(state="ready", target_id=rec["target_id"])
        elif rec.get("state") == "error" and float(rec.get("busy_until") or 0) <= now:
            err = rec.get("error") or "see the cloud GPU log"
            _note_failure(db, _models_on(vm), err)
            vm.update(error="Setup failed: " + err, failed_at=now)
            if float(st["keep_failed_minutes"]) > 0:
                vm["state"] = "failed"
                _drop_deployments(db, vm.get("target_id"))
            else:
                vm["state"] = "deleting"
                _delete_vm(db, vm)
        return

    if state == "ready":
        _deploy_models(app, db, vm)
        busy = any(int((activity.get(m) or {}).get("active") or 0) > 0 for m in _models_on(vm))
        deploying = any(vm.get("deploy_jobs", {}).get(m) for m in _models_on(vm))
        if busy or deploying:
            vm["idle_since"] = None
            return
        last = max([float((activity.get(m) or {}).get("last") or 0) for m in _models_on(vm)] + [0.0])
        # idle since the last job ended (or since the models became ready, if no job ever ran)
        vm["idle_since"] = vm.get("idle_since") or (last or now)
        if now - max(float(vm["idle_since"]), last) >= float(st["idle_minutes"]) * 60:
            vm["state"] = "deleting"
            vm["error"] = ""
            _delete_vm(db, vm)


def _deploy_models(app, db, vm: Dict[str, Any]) -> None:
    from . import model_deploy as dep

    jobs = vm.setdefault("deploy_jobs", {})
    errors = vm.setdefault("errors", {})
    for model_id in _models_on(vm):
        jid = jobs.get(model_id)
        if jid:
            job = dep.get_job(jid) or {}
            if job.get("state") == "done":
                jobs.pop(model_id, None)
            elif job.get("state") in ("failed", "cancelled") or not job:
                jobs.pop(model_id, None)
                errors[model_id] = "Deploying on the cloud GPU failed: " + next(
                    (ln for ln in reversed(job.get("log") or []) if ln.strip()), "see the deploy log")[:300]
                vm["models"] = [m for m in _models_on(vm) if m != model_id]
            continue
        d = dep.list_deployments(db).get(model_id) or {}
        if d.get("target") == vm["target_id"] and d.get("status") == "running":
            continue
        if d and d.get("target") != vm["target_id"]:
            # deployed elsewhere (another target of this relay): the pool does not take it over
            errors[model_id] = "This model is already deployed on another machine of the relay."
            vm["models"] = [m for m in _models_on(vm) if m != model_id]
            continue
        try:
            jobs[model_id] = dep.start_deploy(app, db, model_id, vm["target_id"], expose_lan=False, use_gpu=True,
                                              port=None, actor_id=None)
            errors.pop(model_id, None)
        except Exception as exc:  # noqa: BLE001
            errors[model_id] = f"Could not start the deploy: {exc}"[:300]
            vm["models"] = [m for m in _models_on(vm) if m != model_id]


def _drop_deployments(db, target_id: Optional[str]) -> None:
    """Forget the deployments on a pool VM that is going away (no Docker calls: the VM is deleted anyway)."""
    if not target_id:
        return
    from . import model_deploy as dep

    with dep._STORE_LOCK:  # noqa: SLF001
        for model_id, d in list(dep.list_deployments(db).items()):
            if d.get("target") == target_id:
                dep.cancel_deploy(model_id)
                dep.stop_using(db, model_id)
                dep._save_deployment(db, model_id, None)  # noqa: SLF001


def _delete_vm(db, vm: Dict[str, Any]) -> None:
    from . import cloud_workers as cw

    _drop_deployments(db, vm.get("target_id"))
    if vm.get("cloud_id"):
        try:
            cw.remove(db, vm["cloud_id"], uninstall=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Cloud GPU pool: removing worker %s failed: %s", vm.get("cloud_id"), exc)
    try:
        driver().delete(vm["vm_id"])
    except Exception as exc:  # noqa: BLE001 - try again on the next tick
        vm["error"] = f"Deleting the VM at Nebius failed, retrying: {exc}"[:300]
        return
    logger.info("Cloud GPU pool: deleted %s (%s, %.4f $)", vm.get("vm_id"), vm.get("error") or "idle",
                float(vm.get("spent_usd") or 0))
    vm["state"] = "gone"


def _sweep_orphans(data: Dict[str, Dict[str, Any]]) -> None:
    try:
        known = {vm.get("vm_id") for vm in data.values()}
        for vm_id in driver().list_vms():
            if vm_id not in known:
                logger.warning("Cloud GPU pool: deleting orphan VM %s", vm_id)
                driver().delete(vm_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Cloud GPU pool: orphan sweep failed: %s", exc)


def stop_all(db) -> None:
    """The off switch: no new VMs; every pool VM is deleted on the next tick."""
    save_settings(db, {"enabled": False})
    with _LOCK:
        _set(db, DEMAND_KEY, {})
