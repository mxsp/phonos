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
import os
import re
import secrets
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
BOOT_STOPPED_GRACE_S = 180  # a just-rented VM reports STOPPED until Nebius schedules it: not a preemption
DEMAND_BUSY_S = 120       # a model asked for within 2 minutes keeps its GPU (someone is waiting for it)
VRAM_HEADROOM = 0.9       # share of a GPU's VRAM the pool plans with
BASE_DISK_GB = 80         # OS + Docker + build cache on top of the models' own disk needs

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "max_price_per_hour": 3.0,
    # owner 2026-12-12 "also take H and B class cards": per-GPU caps over the general one (B200/B300 never price
    # under $3); a platform not listed uses max_price_per_hour
    "max_price_by_platform": {"gpu-b200-sxm": 5.0, "gpu-b300-sxm": 6.0},
    # owner 2026-12-12 "maximum time to execution to avoid spikes": one request may use the GPU this long, then it
    # is cut off (504 execution_time_exceeded); a key can have a lower limit
    "max_request_minutes": 60,
    # task 57 round 3 (smooth use for testers)
    "warm_schedule": {"enabled": False, "days": [0, 1, 2, 3, 4], "start": "09:00", "end": "18:00",
                      "tz": "Europe/Berlin"},   # in this window the warm models are kept on a GPU
    "warm_models": [],                          # e.g. ["boltz2", "proteinmpnn"]
    "warm_account": "default",                  # whose GPUs the warm hours keep (GPUs are never shared)
    "model_groups": [],                         # [["boltz2", "proteinmpnn", "esm2"], …]: one rent loads the group
    # Self-hosted containers serialize inference via phonos_server.one_at_a_time; default 1 prevents queuing inside
    # the container lock (which would double-bill waiting requests and burn max_request_minutes).
    "max_parallel_per_model": 1,                # requests a model runs at once; more wait in a fair queue
    "max_keep_minutes": 120,                    # cap for a client's keep time per model ("deployed" models)
    "idle_minutes": 5.0,                        # 5 min idle -> shutdown (hibernate via Nebius stop, or delete)
    "idle_action": "stop",                      # "stop" (Nebius hibernate: $0/h GPU, fast wake) or "delete"
    "parked_ttl_hours": 168.0,                  # auto-delete stopped/parked VMs untouched for 7 days
    "max_parked_vms": 2,                        # max stopped VMs kept parked (bounds idle disk cost)
    "smart_parking": True,                      # weekend/off-peak auto-delete + usage ROI + $10/mo storage cap
    "monthly_storage_budget_usd": 10.0,         # hard cap on monthly parked-disk continuous spend (0 = unlimited)
    "park_active_days": [0, 1, 2, 3, 4],        # 0=Mon..4=Fri active workdays; Sat/Sun drain after weekend_park_hours
    "park_tz": "Europe/Berlin",                 # timezone for workday/weekend smart parking decisions
    "weekend_park_hours": 2.0,                  # off-peak / weekend grace before auto-deleting parked VMs (0 = immediate)
    "low_use_park_hours": 6.0,                  # one-off / low-frequency models auto-delete after 6 h parked
    "min_weekly_runs_to_keep": 2,               # models with >=2 runs/wakes in 7 days earn full workday parking
    "wake_timeout_min": 10,                     # waking a stopped VM -> worker ready
    "disk_type": "NETWORK_SSD_NON_REPLICATED",  # $0.053/GiB/mo (vs $0.071 NETWORK_SSD)
    "image_registry": "",                       # e.g. cr.eu-north1.nebius.cloud/<id> for prebuilt cu128 pulls
    "image_tag": "cu128",
    "allow_build_fallback": True,               # fall back to docker build if image isn't in registry yet
    "weights_s3_uri": "",                       # optional regional Nebius Object Storage weights cache
    "weights_s3_endpoint": "",
    "preemption_cooldown_s": 300,               # avoid re-renting a just-preempted (region, platform)
    "daily_cap_usd": 50.0,
    "monthly_cap_usd": 500.0,       # task 57: all pool VMs together per calendar month (UTC), 0 = none
    "max_vms": 2,
    "excluded_region_prefixes": ["us-"],
    "allowed_platforms": [],        # task 57: GPU types the pool may rent (empty = all known); console → Market
    "allowed_regions": [],          # regions the pool may rent in (empty = every configured, non-excluded one)
    "max_model_disk_gb": 300,       # models needing more (AlphaFold3 with its databases) stay local-only
    "boot_timeout_min": 40,         # rent → worker ready
    "max_vm_hours": 12,
    "keep_failed_minutes": 0,       # >0 keeps a VM whose setup failed that long (for inspection), then deletes it
    "min_compute_capability": 9.0,  # owner 2026-12-09: only Hopper (9.0) or Blackwell / RTX PRO (10+), no L40S (8.9)
    # Gate CPU/GPU router: lightweight models in cpu_models run on-demand on cpu_target_id ("FyreFly Cloud CPU")
    # instead of renting a Nebius spot GPU. Move to a dedicated CPU VPS later by changing cpu_target_id.
    "cpu_target_id": "",
    "cpu_models": [],
    "cpu_idle_minutes": 10,
    "cpu_start_timeout_min": 45,                # CPU containers may load/download weights slowly
    # Optional allowlist of catalog model ids offered/run by this relay (empty = all eligible models).
    "allowed_models": [],
    # Only list (and run) models that passed a real check on a cloud GPU with their current recipe: ffc_verified.py.
    "require_verified": True,
}
DEADMAN_NO_CONTACT_S = 900          # a pool VM powers itself off after 15 minutes without the relay
MAX_SETUP_FAILURES = 2              # per model within FAILURE_WINDOW: then the pool stops renting for it
FAILURE_WINDOW = 1800
FAILURES_KEY = "cloud_pool_failures"
EXCLUDED_MODELS = {"alphafold3"}  # database downloads far beyond a throw-away VM

_LOCK = threading.RLock()
_DRIVER: Dict[str, Any] = {"d": None}
_COOLDOWNS: Dict[tuple, float] = {}   # (region, platform) -> unix expiry after preemption/capacity miss
_NUDGE_LOCK = threading.Lock()
_NUDGE_ACTIVE = False
_NUDGE_PENDING = False


def _cooldown_s(st: Dict[str, Any]) -> float:
    val = st.get("preemption_cooldown_s")
    return 300.0 if val is None else max(0.0, float(val))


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


def _supports_hibernate(drv: Any) -> bool:
    return callable(getattr(drv, "stop", None)) and callable(getattr(drv, "start", None))


def _eff_registry(st: Dict[str, Any]) -> str:
    return str(st.get("image_registry") or os.environ.get("NEBIUS_IMAGE_REGISTRY")
               or os.environ.get("PHONOS_MODEL_REGISTRY") or "").strip().rstrip("/")


def _eff_weights_s3(st: Dict[str, Any]) -> tuple:
    uri = str(st.get("weights_s3_uri") or os.environ.get("NEBIUS_WEIGHTS_S3_URI") or "").strip()
    ep = str(st.get("weights_s3_endpoint") or os.environ.get("NEBIUS_WEIGHTS_S3_ENDPOINT") or "").strip()
    return uri, ep


def nudge(app=None) -> None:
    """Trigger a debounced immediate pool tick on demand arrival (skips up-to-10 s APScheduler wait)."""
    global _NUDGE_ACTIVE, _NUDGE_PENDING
    if app is None:
        try:
            from flask import current_app

            app = current_app._get_current_object()  # noqa: SLF001
        except Exception:  # noqa: BLE001
            return
    try:
        if app.config.get("TESTING"):
            return
    except Exception:  # noqa: BLE001
        return
    with _NUDGE_LOCK:
        if _NUDGE_ACTIVE:
            _NUDGE_PENDING = True
            return
        _NUDGE_ACTIVE = True
        _NUDGE_PENDING = False

    def _run() -> None:
        global _NUDGE_ACTIVE, _NUDGE_PENDING
        try:
            while True:
                tick(app)
                with _NUDGE_LOCK:
                    if not _NUDGE_PENDING:
                        _NUDGE_ACTIVE = False
                        return
                    _NUDGE_PENDING = False
        except BaseException:
            with _NUDGE_LOCK:
                _NUDGE_ACTIVE = False
            raise

    threading.Thread(target=_run, daemon=True, name="cloud-pool-nudge").start()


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
        if k in ("enabled", "allow_build_fallback", "smart_parking", "require_verified"):
            if not isinstance(v, bool):
                raise ValueError(f"{k} must be true or false.")
            cur[k] = v
        elif k == "park_active_days":
            items = v if isinstance(v, list) else [int(x) for x in str(v or "").split(",") if str(x).strip().isdigit()]
            if not isinstance(items, list) or any(not isinstance(d, int) or not 0 <= d <= 6 for d in items):
                raise ValueError("park_active_days must be a list of weekdays 0 (Mon) to 6 (Sun).")
            cur[k] = sorted(set(items))
        elif k == "park_tz":
            from zoneinfo import ZoneInfo

            tz = str(v or "Europe/Berlin").strip()
            try:
                ZoneInfo(tz)
            except Exception:  # noqa: BLE001
                raise ValueError("Unknown time zone for park_tz.") from None
            cur[k] = tz
        elif k == "idle_action":
            val = str(v or "").strip().lower()
            if val not in ("stop", "delete"):
                raise ValueError("idle_action must be 'stop' or 'delete'.")
            cur[k] = val
        elif k == "disk_type":
            val = str(v or "").strip().upper()
            if val not in nc.DISK_PRICE_PER_GIB_MONTH:
                raise ValueError(f"Unknown disk_type: {val}")
            cur[k] = val
        elif k in ("image_registry", "image_tag", "weights_s3_uri", "weights_s3_endpoint"):
            cur[k] = str(v or "").strip().rstrip("/")[:300]
        elif k == "excluded_region_prefixes":
            items = v if isinstance(v, list) else str(v or "").split(",")
            cur[k] = sorted({str(x).strip().lower() for x in items if str(x).strip()})[:20]
        elif k == "warm_schedule":
            cur[k] = _clean_schedule(v)
        elif k == "warm_models":
            items = v if isinstance(v, list) else str(v or "").split(",")
            cur[k] = sorted({str(x).strip() for x in items if _catalog(str(x).strip())})[:20]
        elif k in ("cpu_models", "allowed_models"):
            items = v if isinstance(v, list) else str(v or "").split(",")
            cur[k] = sorted({str(x).strip() for x in items if _catalog(str(x).strip())})[:100]
        elif k == "cpu_target_id":
            cur[k] = str(v or "").strip()[:80]
        elif k == "model_groups":
            if not isinstance(v, list):
                raise ValueError("model_groups must be a list of model lists.")
            groups, seen = [], set()
            for g in v[:20]:
                items = g if isinstance(g, list) else str(g or "").split(",")
                members = [m for m in dict.fromkeys(str(x).strip() for x in items) if _catalog(m) and m not in seen]
                if len(members) >= 2:
                    groups.append(members)
                    seen.update(members)
            cur[k] = groups
        elif k == "max_price_by_platform":
            if not isinstance(v, dict):
                raise ValueError("max_price_by_platform must map GPU platforms to $ per hour.")
            caps = {}
            for plat, price in v.items():
                if plat not in nc.PLATFORMS:
                    raise ValueError(f"Unknown GPU platform: {plat}")
                if price in (None, ""):
                    continue
                try:
                    price = round(float(price), 2)
                except (TypeError, ValueError):
                    raise ValueError(f"The cap for {plat} must be a number.") from None
                if not 0.1 <= price <= 50:
                    raise ValueError(f"The cap for {plat} must be between 0.1 and 50 $ per hour.")
                caps[plat] = price
            cur[k] = caps
        elif k == "warm_account":
            val = str(v or "").strip()[:80] or DEFAULT_ACCOUNT
            cur[k] = val
        elif k in ("allowed_platforms", "allowed_regions"):
            import re as _re

            items = v if isinstance(v, list) else str(v or "").split(",")
            vals = sorted({str(x).strip().lower() for x in items if str(x).strip()})[:40]
            if k == "allowed_platforms":
                bad = [x for x in vals if x not in nc.PLATFORMS]
                if bad:
                    raise ValueError("Unknown GPU platform: " + ", ".join(bad))
            elif any(not _re.match(r"^[a-z]{2,}-[a-z]+\d+$", x) for x in vals):
                raise ValueError("Regions look like eu-north1.")
            cur[k] = vals
        else:
            try:
                num = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} must be a number.") from None
            limits = {"max_price_per_hour": (0.1, 50), "idle_minutes": (1, 240), "daily_cap_usd": (0, 10000),
                      "monthly_cap_usd": (0, 100000), "max_request_minutes": (1, 240), "max_parallel_per_model": (1, 16),
                      "max_keep_minutes": (1, 1440), "max_vms": (0, 20), "max_model_disk_gb": (10, 5000),
                      "boot_timeout_min": (5, 180), "wake_timeout_min": (1, 60), "max_vm_hours": (1, 168),
                      "keep_failed_minutes": (0, 120), "min_compute_capability": (0, 20),
                      "parked_ttl_hours": (0.5, 720), "max_parked_vms": (0, 20), "preemption_cooldown_s": (0, 3600),
                      "monthly_storage_budget_usd": (0, 1000), "weekend_park_hours": (0, 168),
                      "low_use_park_hours": (0.5, 168), "min_weekly_runs_to_keep": (1, 50),
                      "cpu_idle_minutes": (1, 1440), "cpu_start_timeout_min": (1, 180)}
            lo, hi = limits[k]
            if not lo <= num <= hi:
                raise ValueError(f"{k} must be between {lo} and {hi}.")
            cur[k] = int(num) if k in ("max_vms", "max_model_disk_gb", "max_request_minutes",
                                       "max_parallel_per_model", "max_keep_minutes", "max_parked_vms",
                                       "wake_timeout_min", "preemption_cooldown_s",
                                       "min_weekly_runs_to_keep", "cpu_idle_minutes",
                                       "cpu_start_timeout_min") else num
    _set(db, SETTINGS_KEY, cur)
    return cur


def _clean_schedule(v: Any) -> Dict[str, Any]:
    import re as _re
    from zoneinfo import ZoneInfo

    if not isinstance(v, dict):
        raise ValueError("warm_schedule must be an object.")
    out = dict(DEFAULTS["warm_schedule"])
    out["enabled"] = bool(v.get("enabled", out["enabled"]))
    days = v.get("days", out["days"])
    if not isinstance(days, list) or any(not isinstance(d, int) or not 0 <= d <= 6 for d in days):
        raise ValueError("Days are 0 (Monday) to 6 (Sunday).")
    out["days"] = sorted(set(days))
    for k in ("start", "end"):
        t = str(v.get(k, out[k]))
        if not _re.match(r"^([01]\d|2[0-3]):[0-5]\d$", t):
            raise ValueError("Times look like 09:00.")
        out[k] = t
    if out["start"] >= out["end"]:
        raise ValueError("The warm window must start before it ends (same day).")
    tz = str(v.get("tz", out["tz"]))
    try:
        ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        raise ValueError("Unknown time zone.") from None
    out["tz"] = tz
    return out


def warm_now(st: Dict[str, Any], now: float) -> List[str]:
    """Models to keep on a GPU right now (the warm window is open), else []."""
    sched = st.get("warm_schedule") or {}
    models = list(st.get("warm_models") or [])
    if not sched.get("enabled") or not models:
        return []
    from zoneinfo import ZoneInfo

    t = _dt.datetime.fromtimestamp(now, ZoneInfo(sched.get("tz") or "Europe/Berlin"))
    hm = t.strftime("%H:%M")
    return models if t.weekday() in (sched.get("days") or []) and sched["start"] <= hm < sched["end"] else []


DEFAULT_ACCOUNT = "default"


def sk(account_id: Optional[str], model_id: str) -> str:
    """Slot key: demand, job leases and holds are per account AND model (owner 2026-12-12: no GPU is shared between
    organisations, so each account gets its own GPUs and its own bill)."""
    return f"{account_id or DEFAULT_ACCOUNT}|{model_id}"


def split_sk(key: str) -> tuple:
    a, _, m = key.partition("|")
    return (a, m) if m else (DEFAULT_ACCOUNT, a)  # keys from before accounts: the internal account


def vm_account(vm: Dict[str, Any]) -> str:
    return vm.get("account_id") or DEFAULT_ACCOUNT


HOLDS_KEY = "cloud_pool_holds"
HOLD_TTL = 24 * 3600   # a hold the client stops refreshing ends after a day


def set_hold(db, model_id: str, key_id: str, keep_minutes: Any, account_id: Optional[str] = None) -> Dict[str, Any]:
    """A client's "deployed" model: once its GPU runs, keep it ``keep_minutes`` after the last use (instead of the
    pool's idle minutes), capped by max_keep_minutes. Billing stays GPU time; the idle time is overhead shared
    among the keys that used or held that GPU."""
    try:
        minutes = float(keep_minutes)
    except (TypeError, ValueError):
        raise ValueError("keep_minutes must be a number.") from None
    cap = float(settings(db).get("max_keep_minutes") or 120)
    minutes = max(1.0, min(minutes, cap))
    with _LOCK:
        holds = _get(db, HOLDS_KEY, {})
        holds[sk(account_id, model_id)] = {"key_id": key_id, "idle_minutes": minutes, "refreshed": _now()}
        _set(db, HOLDS_KEY, holds)
    return holds[sk(account_id, model_id)]


def release_hold(db, model_id: str, key_id: Optional[str] = None, account_id: Optional[str] = None) -> bool:
    with _LOCK:
        holds = _get(db, HOLDS_KEY, {})
        k = sk(account_id, model_id) if sk(account_id, model_id) in holds else model_id
        h = holds.get(k)
        if not h or (key_id and h.get("key_id") != key_id):
            return False
        holds.pop(k, None)
        _set(db, HOLDS_KEY, holds)
    return True


def holds(db, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    now = now if now is not None else _now()
    return {sk(*split_sk(k)): h for k, h in _get(db, HOLDS_KEY, {}).items()
            if isinstance(h, dict) and now - float(h.get("refreshed") or 0) < HOLD_TTL}


def idle_minutes_for(db, st: Dict[str, Any], vm: Dict[str, Any], now: float) -> float:
    base = float(st["idle_minutes"])
    hs = holds(db, now)
    cap = float(st.get("max_keep_minutes") or 120)
    a = vm_account(vm)
    return max([base] + [min(cap, float(hs[sk(a, m)]["idle_minutes"])) for m in _models_on(vm) if sk(a, m) in hs])


def group_of(st: Dict[str, Any], model_id: str) -> List[str]:
    for g in st.get("model_groups") or []:
        if model_id in g:
            return list(g)
    return [model_id]


# =========================================================================== models
def _catalog(model_id: str) -> Optional[Dict[str, Any]]:
    from .model_catalog import CATALOG_BY_ID

    return CATALOG_BY_ID.get(model_id)


GPU_OPTIONAL_VRAM_GB = 4.0  # GPU-optional models list no VRAM; on a cloud GPU they still use some (co-host planning)


def vram_need(model: Dict[str, Any]) -> float:
    need = float(model.get("min_vram_gb") or 0)
    return max(need, 8.0) if model.get("gpu") in ("required", "recommended") else max(need, GPU_OPTIONAL_VRAM_GB)


def blackwell_ready(model_id: str) -> bool:
    """Can the model's container run on a Blackwell GPU (compute capability 10+)? True for CPU-only recipes,
    JAX CUDA 12 recipes, or recipes that accept ``TORCH_CUDA`` / use a CUDA 12.8+ base image."""
    import re

    from .model_catalog import recipe_dockerfile

    try:
        text = open(recipe_dockerfile(model_id), encoding="utf-8").read()
    except OSError:
        return False
    if "TORCH_CUDA" in text or bool(re.search(r"cuda[-:]?(12\.(8|9)|1[3-9])", text)):
        return True
    if "jax[cuda12]" in text or "jax-cuda12" in text:
        return True
    model = _catalog(model_id) or {}
    low = text.lower()
    if model.get("gpu") == "optional" and not any(tok in low for tok in ("cuda", "torch", "nvidia/", "jax", "cupy", "triton")):
        return True
    return False


def is_cpu_model(db, model_id: str, st: Optional[Dict[str, Any]] = None) -> bool:
    """True when ``model_id`` is routed to the configured on-demand CPU worker instead of Nebius spot GPUs."""
    cfg = st if st is not None else settings(db)
    return bool(cfg.get("cpu_target_id")) and str(model_id or "") in set(cfg.get("cpu_models") or [])


def eligible(db, model_id: str) -> Dict[str, Any]:
    """{'ok': bool, 'reason': str}: can the relay run this model (on CPU worker or GPU pool)?"""
    import os

    from .model_catalog import recipe_dockerfile

    st = settings(db)
    allow_models = set(st.get("allowed_models") or [])
    if allow_models and model_id not in allow_models:
        return {"ok": False, "reason": "This model is not enabled on this FyreFly Cloud relay."}
    model = _catalog(model_id)
    if not model or not model.get("deployable"):
        return {"ok": False, "reason": "This model cannot be deployed automatically."}
    if model_id in EXCLUDED_MODELS or float(model.get("disk_gb") or 0) > st["max_model_disk_gb"]:
        return {"ok": False, "reason": "Too large for an on-demand cloud GPU (needs big database downloads); "
                                       "run it on your own server."}
    if not os.path.isfile(recipe_dockerfile(model_id)):
        return {"ok": False, "reason": "Container recipe missing for this model."}
    if model.get("hf_gated"):
        from . import hf_access

        if not hf_access.token(db):
            return {"ok": False, "reason": "This model's weights are gated on Hugging Face and the relay has no "
                                           "Hugging Face token configured yet."}
    if is_cpu_model(db, model_id, st):
        return {"ok": True, "reason": ""}
    min_cc = float(st.get("min_compute_capability") or 0)
    allowed = set(st.get("allowed_platforms") or [])
    fits = [p for k, p in nc.PLATFORMS.items() if p["cc"] >= min_cc and (p["cc"] < 10 or blackwell_ready(model_id))
            and (not allowed or k in allowed)]
    if max((p["vram_gb"] for p in fits), default=0) < vram_need(model):
        return {"ok": False, "reason": "No allowed cloud GPU has enough memory for this model (or its container "
                                       "cannot use the allowed GPU generation yet)."}
    return {"ok": True, "reason": ""}


def eligible_models(db) -> List[str]:
    """Models the relay could run technically (recipe, GPU fit, token). Not what customers see: see listed_models."""
    from .model_catalog import CATALOG_BY_ID

    return sorted(mid for mid in CATALOG_BY_ID if eligible(db, mid)["ok"])


def listed_models(db) -> List[str]:
    """What the relay OFFERS (``GET /api/cloud/v1/models``): eligible AND verified (``ffc_verified``)."""
    from . import ffc_verified

    return [mid for mid in eligible_models(db) if ffc_verified.is_verified(db, mid)]


# =========================================================================== records
def vms(db) -> Dict[str, Dict[str, Any]]:
    return {k: v for k, v in _get(db, VMS_KEY, {}).items() if isinstance(v, dict)}


def _save_vms(db, data: Dict[str, Dict[str, Any]]) -> None:
    _set(db, VMS_KEY, data)


def spend_today(db) -> float:
    return round(float(_get(db, SPEND_KEY, {}).get(_today()) or 0), 4)


def cap_problem(db, st: Optional[Dict[str, Any]] = None) -> str:
    """Why no new GPU may be rented right now ("" if none): the daily or the monthly cap is reached."""
    st = st or settings(db)
    if spend_today(db) >= float(st["daily_cap_usd"]):
        return "Today's spending cap for cloud GPUs is reached."
    cap = float(st.get("monthly_cap_usd") or 0)
    if cap > 0:
        try:
            from . import ffc_ledger as led

            if led.month_cost(db) >= cap:
                return "This month's spending cap for cloud GPUs is reached."
        except Exception as exc:  # noqa: BLE001 - the daily cap still guards
            logger.warning("Cloud GPU pool: monthly cap check failed: %s", exc)
    return ""


def _ledger(fn: str, *args, **kw) -> None:
    """Book into the ledger (task 57); a ledger problem must never stop the pool."""
    try:
        from . import ffc_ledger as led

        getattr(led, fn)(*args, **kw)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Cloud GPU pool: ledger %s failed: %s", fn, exc)
        try:
            args[0].rollback()
        except Exception:  # noqa: BLE001
            pass


def _phase(vm: Dict[str, Any], activity: Dict[str, Any], now: float) -> str:
    state = vm.get("state")
    if state == "stopped":
        return "stopped"
    if state == "waking":
        return "waking"
    if state in ("creating", "booting"):
        return "booting"
    if state in ("setting_up", "failed"):
        return "setting_up"
    if state == "ready":
        if any((vm.get("deploy_jobs") or {}).get(m) for m in _models_on(vm)):
            return "deploying"
        if any(active_jobs(_act(activity, vm, m), now) > 0 for m in _models_on(vm)):
            return "serving"
    return "idle"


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


def vm_url(db, vm: Dict[str, Any], model_id: str) -> Optional[str]:
    """The model's endpoint on this pool GPU: kept on the VM record (each account has its own GPUs, so one model
    can run on several VMs); falls back to a Model Library record on the same target (VMs from before)."""
    url = (vm.get("urls") or {}).get(model_id)
    if url:
        return url
    d = _deployment(db, model_id) or {}
    if d.get("target") and d.get("target") == vm.get("target_id") and d.get("status") == "running" and d.get("url"):
        return d["url"]
    return None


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


def peek_model(db, model_id: str, account_id: Optional[str] = None) -> Dict[str, Any]:
    """Where a model stands for an account, without asking for it (never rents): ready (with url/vm), starting, cold."""
    parked = None
    for vm in vms(db).values():
        if vm_account(vm) != (account_id or DEFAULT_ACCOUNT):
            continue
        if model_id in _models_on(vm):
            url = vm_url(db, vm, model_id)
            if vm.get("state") == "ready" and url:
                return {"state": "ready", "url": url, "vm": _public_vm(vm)}
            if vm.get("state") not in ("deleting", "failed", "gone", "stopped", "stopping"):
                return {"state": "starting", "stage": vm.get("state") or "starting"}
        if vm.get("state") == "stopped" and model_id in (vm.get("cached_models") or []):
            parked = vm
    if parked is not None:
        return {"state": "cold", "parked": True, "vm": _public_vm(parked)}
    return {"state": "cold"}


def request_model(db, model_id: str, account_id: Optional[str] = None) -> Dict[str, Any]:
    """Record that ``model_id`` is wanted by ``account_id`` and say where it stands. Never blocks, never rents.
    Only GPUs of that account count: GPUs are never shared between accounts."""
    account_id = account_id or DEFAULT_ACCOUNT
    st = settings(db)
    if not st["enabled"]:
        return {"state": "error", "error": "The FyreFly Cloud GPU pool is switched off."}
    ok = eligible(db, model_id)
    if not ok["ok"]:
        return {"state": "error", "error": ok["reason"]}
    stop = blocked(db, model_id)
    if stop:
        return {"state": "error", "error": stop}
    _INACTIVE = ("stopped", "stopping", "deleting", "gone", "failed")
    mine = [vm for vm in vms(db).values() if vm_account(vm) == account_id]
    active_mine = [vm for vm in mine if vm.get("state") not in _INACTIVE]
    for vm in active_mine:
        if model_id in _models_on(vm):
            url = vm_url(db, vm, model_id)
            if vm.get("state") == "ready" and url:
                return {"state": "ready", "url": url, "vm": _public_vm(vm)}
            if vm.get("errors", {}).get(model_id):
                return {"state": "error", "error": vm["errors"][model_id]}
            break
    # Surface recent deploy errors even after _deploy_models removes model_id from vm["models"].
    if not any(model_id in _models_on(vm) for vm in active_mine):
        for vm in active_mine:
            err_msg = (vm.get("errors") or {}).get(model_id)
            if err_msg:
                with _LOCK:
                    demand = _get(db, DEMAND_KEY, {})
                    if demand.pop(sk(account_id, model_id), None) is not None:
                        _set(db, DEMAND_KEY, demand)
                return {"state": "error", "error": err_msg}
    stage, host = "queued", None
    for vm in active_mine:
        if model_id in _models_on(vm):
            host = vm
            stage = {"creating": "renting a GPU", "booting": "starting the GPU", "waking": "waking hibernated GPU",
                     "setting_up": "setting up the GPU", "ready": "loading the model"}.get(
                vm.get("state"), vm.get("state") or "queued")
    if stage == "queued":
        cap = cap_problem(db, st)
        if cap:
            return {"state": "error", "error": cap}
        if any(vm.get("state") == "stopped" and model_id in (vm.get("cached_models") or []) for vm in mine):
            stage = "waking hibernated GPU"
    with _LOCK:
        demand = _get(db, DEMAND_KEY, {})
        key = sk(account_id, model_id)
        entry = demand.get(key) or {"since": _now()}
        entry["last"] = _now()
        demand[key] = entry
        _set(db, DEMAND_KEY, demand)
    nudge()
    return {"state": "starting", "stage": stage, "progress": start_progress(db, model_id, host)}


_STAGE_PCT = {"queued": (0, 5), "creating": (5, 15), "booting": (5, 25), "waking": (15, 65),
              "setting_up": (25, 45), "ready": (45, 97)}


def start_progress(db, model_id: str, vm: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """For the user's loading bar: stage, percent and seconds left of a cold start, from this model's measured cold
    starts (ledger) when there are any, else from the stage alone."""
    state = (vm or {}).get("state") or "queued"
    lo, hi = _STAGE_PCT.get(state, (0, 97))
    is_wake = bool(vm and (state == "waking" or vm.get("wake_started")))
    est = None
    if is_wake:
        est = 45.0
    else:
        try:
            from . import ffc_ledger as led

            est = led.cold_start_estimate(db, model_id)
        except Exception:  # noqa: BLE001
            pass
    est = float(est or 600)  # 10 min when nothing is measured yet
    since = float((vm or {}).get("wake_started") or (vm or {}).get("created") or _now())
    elapsed = max(0.0, _now() - since)
    pct = min(hi, max(lo, int(100 * elapsed / est))) if vm else lo
    label = {"queued": "Waiting for a GPU", "creating": "Renting a GPU", "booting": "Starting the GPU",
             "waking": "Waking hibernated GPU", "setting_up": "Setting up the GPU",
             "ready": "Loading the model"}.get(state, "Starting")
    return {"stage": state, "label": label, "pct": pct, "eta_s": int(max(10.0, est - elapsed)) if vm else int(est)}


MAX_JOB_S = 3600 + 600   # default lease: a job lease ends at the gateway's call timeout plus a margin
LEASE_MARGIN_S = 600


def _lease_over(j: Dict[str, Any], now: float) -> bool:
    return now - float(j.get("started") or 0) > float(j.get("max_s") or (MAX_JOB_S - LEASE_MARGIN_S)) + LEASE_MARGIN_S


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists, owned by someone else


def active_jobs(a: Dict[str, Any], now: Optional[float] = None) -> int:
    """Jobs that can still be running: lease not expired and their relay process alive. A crash or restart in the
    middle of a job therefore never keeps a GPU busy forever (the old counter could stay at 1)."""
    now = now if now is not None else _now()
    n = 0
    for j in (a.get("jobs") or {}).values():
        if not isinstance(j, dict) or _lease_over(j, now):
            continue
        pid = int(j.get("pid") or 0)
        if pid and pid != os.getpid() and not _pid_alive(pid):
            continue
        n += 1
    return n


def _touch_activity(db, model_id: str, account_id: Optional[str] = None) -> None:
    with _LOCK:
        act = _get(db, ACTIVITY_KEY, {})
        key = sk(account_id, model_id)
        a = act.get(key) or {}
        a["last"] = _now()
        act[key] = a
        _set(db, ACTIVITY_KEY, act)


def job_started(db, model_id: str, max_s: Optional[float] = None, account_id: Optional[str] = None) -> str:
    jid = secrets.token_hex(6)
    key = sk(account_id, model_id)
    with _LOCK:
        act = _get(db, ACTIVITY_KEY, {})
        a = act.get(key) or {}
        jobs = {k: v for k, v in (a.get("jobs") or {}).items() if isinstance(v, dict) and not _lease_over(v, _now())}
        jobs[jid] = {"started": _now(), "pid": os.getpid(), **({"max_s": float(max_s)} if max_s else {})}
        a.pop("active", None)
        a.update(jobs=jobs, last=_now())
        act[key] = a
        _set(db, ACTIVITY_KEY, act)
    return jid


def job_finished(db, model_id: str, jid: Optional[str] = None, account_id: Optional[str] = None) -> None:
    key = sk(account_id, model_id)
    with _LOCK:
        act = _get(db, ACTIVITY_KEY, {})
        a = act.get(key) or {}
        jobs = {k: v for k, v in (a.get("jobs") or {}).items() if isinstance(v, dict)}
        if jid and jid in jobs:
            jobs.pop(jid)
        elif not jid and jobs:  # callers without an id: end the oldest
            jobs.pop(min(jobs, key=lambda k: float(jobs[k].get("started") or 0)))
        a.pop("active", None)
        a.update(jobs=jobs, last=_now())
        act[key] = a
        _set(db, ACTIVITY_KEY, act)


def _act(activity: Dict[str, Any], vm: Dict[str, Any], model_id: str) -> Dict[str, Any]:
    """The job leases of this VM's account for a model (old records keyed by model alone count for "default")."""
    a = vm_account(vm)
    return activity.get(sk(a, model_id)) or (activity.get(model_id) if a == DEFAULT_ACCOUNT else None) or {}


# =========================================================================== status for the admin UI
def _public_vm(vm: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("id", "state", "region", "platform", "gpu", "vram_gb", "price_per_hour", "created", "host", "models",
            "cached_models", "target_id", "error", "spent_usd", "storage_cost_usd", "idle_since", "parked_at",
            "wake_count", "disk_gb", "disk_type", "account_id")
    return {k: vm.get(k) for k in keys}


def status(db) -> Dict[str, Any]:
    st = settings(db)
    raw_vms = vms(db)
    now = _now()
    all_vms = [_public_vm(v) for v in sorted(raw_vms.values(), key=lambda v: v.get("created") or 0)]
    return {"settings": st, "holds": holds(db), "vms": all_vms,
            "running_count": sum(1 for v in all_vms if v.get("state") not in ("stopped", "deleting", "failed", "gone")),
            "parked_count": sum(1 for v in all_vms if v.get("state") == "stopped"),
            "smart_parking": smart_parking_summary(db, raw_vms, st, now),
            "spend_today_usd": spend_today(db), "demand": sorted(_get(db, DEMAND_KEY, {})),
            "nebius_problem": nc.config_problem(), "regions": nc.configured_regions()}


def hibernate_vm(db, vm_id: str) -> bool:
    """Admin action: immediately hibernate (Nebius API stop) a ready pool VM to $0/hr GPU while keeping its disk."""
    with _LOCK:
        data = vms(db)
        vm = data.get(vm_id)
        if not vm or vm.get("state") != "ready" or not _supports_hibernate(driver()):
            return False
        vm["state"] = "stopping"
        vm["stop_requested"] = False
        vm["stop_started"] = _now()
        vm["error"] = "Hibernated by admin."
        _save_vms(db, data)
    nudge()
    return True


def wake_vm(db, vm_id: str) -> bool:
    """Admin action: queue demand for a stopped/parked VM's cached model so the pool wakes it right away."""
    with _LOCK:
        if not settings(db).get("enabled"):
            return False
        data = vms(db)
        vm = data.get(vm_id)
        if not vm or vm.get("state") != "stopped":
            return False
        cached = list(vm.get("cached_models") or [])
        if not cached:
            return False
        demand = _get(db, DEMAND_KEY, {})
        key = sk(vm_account(vm), cached[0])
        demand[key] = {"since": _now(), "last": _now()}
        _set(db, DEMAND_KEY, demand)
    nudge()
    return True


def _regions(st: Dict[str, Any], base: Optional[List[str]]) -> Optional[List[str]]:
    allowed = list(st.get("allowed_regions") or [])
    if not allowed:
        return base
    return [r for r in (base if base is not None else nc.configured_regions()) if r in allowed]


def offers_preview(db, model_id: str) -> List[Dict[str, Any]]:
    st = settings(db)
    model = _catalog(model_id) or {}
    return nc.rank_offers(vram_need(model), max_price=st["max_price_per_hour"],
                          platforms=list(st.get("allowed_platforms") or []) or None,
                          price_caps=dict(st.get("max_price_by_platform") or {}),
                          regions=_regions(st, getattr(driver(), "regions", None) if _DRIVER["d"] else None),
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
    # expire old preemption / capacity cooldowns
    for k in [k for k, exp in _COOLDOWNS.items() if exp <= now]:
        _COOLDOWNS.pop(k, None)
    if now - float(_LAST_TICK.get("sweep") or 0) > 600:  # also when the pool has no records at all
        _LAST_TICK["sweep"] = now
        _sweep_orphans(data)
    if not data and not _get(db, DEMAND_KEY, {}) and not (st["enabled"] and warm_now(st, now)):
        _LAST_TICK["t"] = now
        return
    # spend since the last tick: GPU compute ONLY while active; stopped/parked VMs pay $0 GPU + disk storage only.
    raw_dt = max(0.0, now - (_LAST_TICK["t"] or now))
    dt = min(raw_dt, 120.0)
    _LAST_TICK["t"] = now
    cost = 0.0
    activity = _get(db, ACTIVITY_KEY, {})
    for vm in data.values():
        vstate = vm.get("state")
        if vstate in ("failed", "gone") or not vm.get("vm_id"):
            continue
        is_stopped = vstate in ("stopped", "deleting")
        tick_dt = raw_dt if is_stopped else dt
        share = 0.0 if is_stopped else (float(vm.get("price_per_hour") or 0) * tick_dt / 3600)
        storage = nc.disk_hourly_cost(int(vm.get("disk_gb") or 0),
                                      str(vm.get("disk_type") or st.get("disk_type") or nc.DEFAULT_DISK_TYPE)) * tick_dt / 3600
        if share > 0:
            vm["spent_usd"] = round(float(vm.get("spent_usd") or 0) + share, 6)
            cost += share
        if storage > 0:
            vm["storage_cost_usd"] = round(float(vm.get("storage_cost_usd") or 0) + storage, 6)
        _ledger("vm_accrue", db, vm, share, tick_dt, _phase(vm, activity, now), now, storage_usd=storage)
    _add_spend(db, cost)
    if cost > 0:
        _ledger("check_cap_alerts", db, spend_today(db), float(st["daily_cap_usd"]),
                float(st.get("monthly_cap_usd") or 0))

    demand = _get(db, DEMAND_KEY, {})
    demand = {sk(*split_sk(k)): d for k, d in demand.items() if now - float(d.get("last") or 0) < DEMAND_TTL}
    for m in warm_now(st, now):  # warm hours: wanted all the time while the window is open
        demand.setdefault(sk(st.get("warm_account"), m), {"since": now})["last"] = now

    for vid in list(data):
        vm = data[vid]
        try:
            if vm.get("urls") and vm.get("state") == "ready":
                try:
                    _heal_forwards(db, vm)
                except Exception as exc:  # noqa: BLE001 - a broken forwarder must not stop the pool step
                    logger.info("Cloud GPU pool: forwarder heal for %s failed: %s", vid, exc)
            _step(app, db, vm, st, activity, now, data=data, demand=demand)
        except Exception as exc:  # noqa: BLE001 - one VM must not stop the others
            logger.exception("Cloud GPU pool: VM %s step failed", vid)
            vm["error"] = str(exc)[:300]
        if vm.get("state") == "gone":
            data.pop(vid, None)

    _enforce_parked_cap(db, data, st, now)
    with _LOCK:
        fresh_vms = vms(db)
        for vid, fvm in fresh_vms.items():
            if vid in data and fvm.get("state") in ("deleting", "stopping") and data[vid].get("state") == "ready":
                data[vid]["state"] = fvm["state"]
                data[vid]["error"] = fvm.get("error") or data[vid].get("error")
                if fvm.get("state") == "stopping":
                    data[vid]["stop_requested"] = bool(fvm.get("stop_requested"))
                    data[vid]["stop_started"] = fvm.get("stop_started") or now
        _save_vms(db, data)  # persist deletions/transitions before synchronous Nebius launch() in _place_demand
        st = settings(db)  # re-read enabled/caps in case stop_all() ran during _step()

    if st["enabled"]:
        _place_demand(db, data, demand, st, now)
    served = {sk(vm_account(vm), m) for vm in data.values() if vm.get("state") == "ready" for m in _models_on(vm)
              if vm_url(db, vm, m)}
    with _LOCK:
        # Merge concurrent request_model()/wake_vm() entries added while _tick() was inside Nebius API calls.
        fresh_demand = {sk(*split_sk(k)): d for k, d in (_get(db, DEMAND_KEY, {}) or {}).items()}
        merged_demand: Dict[str, Any] = {}
        for k, d in demand.items():
            if k not in served and now - float(d.get("last") or 0) < DEMAND_TTL:
                merged_demand[k] = d
        for k, d in fresh_demand.items():
            if k in served:
                continue
            prev = merged_demand.get(k)
            if prev is None or float(d.get("last") or 0) > float(prev.get("last") or 0):
                if now - float(d.get("last") or 0) < DEMAND_TTL:
                    merged_demand[k] = d
        if not settings(db).get("enabled"):
            merged_demand = {}
        _set(db, DEMAND_KEY, merged_demand)
        fresh_vms2 = vms(db)
        for vid, fvm in fresh_vms2.items():
            if vid in data and fvm.get("state") in ("deleting", "stopping") and data[vid].get("state") not in ("gone", "deleting", "stopping"):
                data[vid]["state"] = fvm["state"]
                data[vid]["error"] = fvm.get("error") or data[vid].get("error")
        _save_vms(db, data)


def _is_off_peak(st: Dict[str, Any], now: float) -> bool:
    """True on off-peak/weekend days, or late evening (>=21:00) heading into an off-peak day (e.g. Friday night)."""
    from zoneinfo import ZoneInfo

    active = set(st.get("park_active_days") if st.get("park_active_days") is not None else [0, 1, 2, 3, 4])
    try:
        tz = ZoneInfo(str(st.get("park_tz") or "Europe/Berlin"))
    except Exception:  # noqa: BLE001
        tz = _dt.timezone.utc
    dt = _dt.datetime.fromtimestamp(now, tz)
    if dt.weekday() not in active:
        return True
    if ((dt.weekday() + 1) % 7) not in active and dt.hour >= 21:
        return True
    return False


def _park_duty_cycle(st: Dict[str, Any]) -> float:
    """Expected fraction of the month parked disks stay alive under the configured workday schedule."""
    if not st.get("smart_parking", True):
        return 1.0
    active = set(st.get("park_active_days") if st.get("park_active_days") is not None else [0, 1, 2, 3, 4])
    if len(active) >= 7:
        return 1.0
    if not active:
        return 0.15
    return len(active) / 7.0


def _month_remaining_fraction(now: float) -> float:
    """Fraction of the current UTC calendar month still remaining."""
    dt = _dt.datetime.fromtimestamp(now, _dt.timezone.utc)
    start = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    total = max(1.0, (nxt - start).total_seconds())
    rem = max(0.0, (nxt - dt).total_seconds())
    return min(1.0, rem / total)


def _vm_monthly_disk_usd(vm: Dict[str, Any], duty_cycle: float = 1.0) -> float:
    disk_gb = int(vm.get("disk_gb") or BASE_DISK_GB)
    disk_type = str(vm.get("disk_type") or nc.DEFAULT_DISK_TYPE)
    return nc.disk_hourly_cost(disk_gb, disk_type) * 730.0 * max(0.0, duty_cycle)


def _recent_model_counts(db, now: float) -> Dict[str, int]:
    try:
        from . import ffc_ledger as led

        return led.recent_model_activity(db, days=7, now=now)
    except Exception:  # noqa: BLE001
        return {}


def _month_storage_spent(db, now: float) -> float:
    try:
        from . import ffc_ledger as led

        return float(led.month_storage_cost(db, led.month_of(now)) or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def smart_parking_summary(db, data: Optional[Dict[str, Dict[str, Any]]] = None,
                          st: Optional[Dict[str, Any]] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Snapshot of the Smart Parking Engine for the admin console and budget guards."""
    st = st or settings(db)
    data = data if data is not None else vms(db)
    now = now if now is not None else _now()
    enabled = bool(st.get("smart_parking", True))
    off_peak = _is_off_peak(st, now) if enabled else False
    duty = _park_duty_cycle(st)
    rem_frac = _month_remaining_fraction(now)
    budget = float(st.get("monthly_storage_budget_usd") or 0.0)
    mtd = _month_storage_spent(db, now)
    parked = [v for v in data.values() if v.get("state") == "stopped"]
    steady = sum(_vm_monthly_disk_usd(v, duty) for v in parked)
    projected = mtd + steady * rem_frac
    return {
        "enabled": enabled,
        "off_peak": off_peak,
        "window_label": "Off-peak / weekend drain" if off_peak else "Active workday",
        "budget_usd": round(budget, 2),
        "mtd_usd": round(mtd, 4),
        "steady_monthly_usd": round(steady, 2),
        "projected_month_usd": round(projected, 2),
        "budget_exceeded": bool(enabled and budget > 0 and mtd >= budget),
        "duty_cycle": round(duty, 3),
        "park_active_days": list(st.get("park_active_days") if st.get("park_active_days") is not None else [0, 1, 2, 3, 4]),
        "park_tz": str(st.get("park_tz") or "Europe/Berlin"),
        "weekend_park_hours": float(st.get("weekend_park_hours") if st.get("weekend_park_hours") is not None else 2.0),
        "low_use_park_hours": float(st.get("low_use_park_hours") or 6.0),
        "min_weekly_runs_to_keep": int(st.get("min_weekly_runs_to_keep") or 2),
    }


def _vm_park_ttl_s(vm: Dict[str, Any], st: Dict[str, Any], now: float, model_counts: Dict[str, int]) -> tuple:
    """Effective parked TTL (seconds) and human reason for a stopped VM under Smart Parking."""
    base_s = float(st.get("parked_ttl_hours") or 168.0) * 3600.0
    if not st.get("smart_parking", True):
        return base_s, "Parked VM TTL expired."
    if _is_off_peak(st, now):
        wk_h = float(st.get("weekend_park_hours") if st.get("weekend_park_hours") is not None else 2.0)
        wk_s = max(0.0, wk_h) * 3600.0
        if wk_s < base_s:
            return wk_s, "Weekend / off-peak smart delete (saves continuous disk cost)."
    cached = vm.get("cached_models") or []
    uses = max(max((model_counts.get(m, 0) for m in cached), default=0), int(vm.get("wake_count") or 0))
    min_runs = int(st.get("min_weekly_runs_to_keep") or 2)
    if uses < min_runs:
        low_s = float(st.get("low_use_park_hours") or 6.0) * 3600.0
        if low_s < base_s:
            return low_s, "Low-use model smart delete (saves parked disk budget)."
    return base_s, "Parked VM TTL expired."


def _vm_park_score(vm: Dict[str, Any], model_counts: Dict[str, int]) -> tuple:
    """Value score for keeping a parked VM (higher = keep, lower = evict first)."""
    cached = vm.get("cached_models") or []
    wakes = int(vm.get("wake_count") or 0)
    uses = max(max((model_counts.get(m, 0) for m in cached), default=0), wakes)
    disk_gb = int(vm.get("disk_gb") or BASE_DISK_GB)
    parked_at = float(vm.get("parked_at") or vm.get("created") or 0.0)
    return (uses, wakes, -disk_gb, parked_at)


def _should_park_on_idle(db, vm: Dict[str, Any], data: Dict[str, Dict[str, Any]],
                         st: Dict[str, Any], now: float) -> tuple:
    """Decide whether an idle GPU should hibernate (stop) or delete immediately."""
    if not (st.get("idle_action", "stop") == "stop" and int(st.get("max_parked_vms") or 0) > 0
            and _supports_hibernate(driver())):
        return False, ""
    if not st.get("smart_parking", True):
        return True, ""
    wk_h = float(st.get("weekend_park_hours") if st.get("weekend_park_hours") is not None else 2.0)
    if _is_off_peak(st, now) and wk_h <= 0:
        return False, "Weekend / off-peak smart policy: deleted immediately."
    budget = float(st.get("monthly_storage_budget_usd") or 0.0)
    if budget > 0:
        mtd = _month_storage_spent(db, now)
        if mtd >= budget:
            return False, f"Monthly storage budget (${budget:.2f}) reached; deleted instead of parking."
        duty = _park_duty_cycle(st)
        rem_frac = _month_remaining_fraction(now)
        vm_rate = _vm_monthly_disk_usd(vm, duty)
        if vm_rate > budget and (mtd + vm_rate * rem_frac) > budget:
            return False, f"Disk exceeds ${budget:.2f}/mo storage budget; deleted instead of parking."
    return True, ""


def _enforce_parked_cap(db, data: Dict[str, Dict[str, Any]], st: Dict[str, Any], now: float) -> None:
    """Enforce monthly storage budget + ``max_parked_vms`` cap, evicting lowest-value parked VMs first."""
    cap = max(0, int(st.get("max_parked_vms") or 0))
    smart = bool(st.get("smart_parking", True))
    model_counts = _recent_model_counts(db, now) if smart else {}
    parked = sorted(
        [vm for vm in data.values() if vm.get("state") == "stopped"],
        key=(lambda v: _vm_park_score(v, model_counts)) if smart else (lambda v: float(v.get("parked_at") or v.get("created") or 0.0)),
    )
    if not parked:
        return

    def _evict(vm_obj: Dict[str, Any], reason: str) -> None:
        vm_obj["error"] = reason
        vm_obj["state"] = "deleting"
        _delete_vm(db, vm_obj)
        if vm_obj.get("state") == "gone":
            data.pop(vm_obj["id"], None)

    if smart:
        budget = float(st.get("monthly_storage_budget_usd") or 0.0)
        if budget > 0:
            mtd = _month_storage_spent(db, now)
            if mtd >= budget:
                while parked:
                    _evict(parked.pop(0), f"Monthly storage budget (${budget:.2f}) reached.")
                return
            duty = _park_duty_cycle(st)
            rem_frac = _month_remaining_fraction(now)
            while parked:
                steady = sum(_vm_monthly_disk_usd(v, duty) for v in parked)
                proj = mtd + steady * rem_frac
                if proj > budget or (len(parked) > 1 and steady > budget):
                    _evict(parked.pop(0), f"Evicted (monthly ${budget:.2f} storage budget).")
                else:
                    break

    while len(parked) > cap:
        _evict(parked.pop(0), "Evicted (max_parked_vms cap).")


def _try_wake_parked(db, own: List[Dict[str, Any]], model_id: str, need: float, bw_ok: bool,
                     st: Dict[str, Any], now: float) -> bool:
    """Wake a hibernated (stopped) VM of THIS account instead of booting a fresh VM from scratch.

    Prefers a parked VM that already has ``model_id`` cached on disk, verifies its live spot price is
    still within cap, and falls back seamlessly to a fresh VM if Nebius has no spot capacity.
    """
    drv = driver()
    if not _supports_hibernate(drv):
        return False
    parked = [vm for vm in own if vm.get("state") == "stopped"]
    if not parked:
        return False
    spot_prices = nc.fetch_spot_prices()
    regions = _regions(st, getattr(drv, "regions", None))
    allowed_regs = set(regions) if regions is not None else None
    allowed_plats = set(st.get("allowed_platforms") or [])
    price_caps = dict(st.get("max_price_by_platform") or {})
    min_cc = float(st.get("min_compute_capability") or 0)
    skip_pairs = set(_COOLDOWNS)
    fresh = nc.rank_offers(need, max_price=float(st["max_price_per_hour"]),
                           excluded_prefixes=list(st["excluded_region_prefixes"]),
                           regions=regions, spot_prices=spot_prices, platforms=list(allowed_plats) or None,
                           price_caps=price_caps, blackwell_ok=bw_ok, min_cc=min_cc, skip_pairs=skip_pairs)
    cheapest_fresh = fresh[0]["price_per_hour"] if fresh else float(st["max_price_per_hour"])

    candidates = []
    for vm in parked:
        reg, plat = vm.get("region") or "", vm.get("platform") or ""
        if (reg, plat) in skip_pairs:
            continue
        if allowed_regs is not None and reg not in allowed_regs:
            continue
        if not nc.region_allowed(reg, list(st.get("excluded_region_prefixes") or [])):
            continue
        if allowed_plats and plat not in allowed_plats:
            continue
        cc = float(vm.get("cc") or 0)
        if cc < min_cc or (not bw_ok and cc >= 10):
            continue
        if float(vm.get("vram_gb") or 0) < need:
            continue
        live_price = nc.current_price(reg, plat, spot_prices)
        cap = float(price_caps.get(plat) or st["max_price_per_hour"])
        if live_price > cap:
            continue
        has_model = model_id in (vm.get("cached_models") or [])
        if not has_model and live_price > cheapest_fresh * 1.15:
            continue
        candidates.append((0 if has_model else 1, live_price, vm))

    candidates.sort(key=lambda item: (item[0], item[1]))
    for _, live_price, vm in candidates:
        try:
            drv.start(vm["vm_id"])
        except nc.InstanceNotFound as exc:
            logger.info("Cloud GPU pool: parked VM %s gone at Nebius (%s); scheduling deletion without cooldown",
                        vm["vm_id"], exc)
            vm["state"] = "deleting"
            vm["error"] = "Parked VM disappeared at Nebius."
            continue
        except nc.CapacityError as exc:
            logger.info("Cloud GPU pool: wake %s (%s %s) failed (%s), falling back to fresh offer",
                        vm["vm_id"], vm.get("region"), vm.get("platform"), exc)
            cd = _cooldown_s(st)
            if cd > 0 and vm.get("region") and vm.get("platform"):
                _COOLDOWNS[(vm["region"], vm["platform"])] = now + cd
            continue
        except Exception as exc:  # noqa: BLE001
            logger.warning("Cloud GPU pool: waking %s failed: %s", vm["vm_id"], exc)
            continue
        vm.update(
            state="waking",
            price_per_hour=round(live_price, 4),
            models=[model_id],
            urls={},
            errors={},
            error="",
            parked_at=None,
            idle_since=None,
            wake_started=now,
            wake_resumed=False,
            wake_count=int(vm.get("wake_count") or 0) + 1,
        )
        logger.info("Cloud GPU pool: waking hibernated %s (%s %s, %.2f $/h, wake #%d) for %s",
                    vm["vm_id"], vm.get("gpu"), vm.get("region"), live_price, vm["wake_count"], model_id)
        return True
    return False


def _place_demand(db, data: Dict[str, Dict[str, Any]], demand: Dict[str, Any], st: Dict[str, Any], now: float) -> None:
    """Put each (account, model) demand on a GPU of THAT account (co-host -> wake parked -> rent fresh)."""
    for key in sorted(demand, key=lambda k: demand[k].get("since") or 0):
        account_id, model_id = split_sk(key)
        own = [vm for vm in data.values() if vm_account(vm) == account_id]
        if any(model_id in _models_on(vm) for vm in own
               if vm.get("state") not in ("deleting", "failed", "stopped", "stopping", "gone")):
            continue
        if blocked(db, model_id):
            demand.pop(key, None)
            continue
        model = _catalog(model_id)
        if not model or not eligible(db, model_id)["ok"]:
            continue
        need = vram_need(model)
        bw_ok = blackwell_ready(model_id)
        host = next((vm for vm in own if vm.get("state") in ("creating", "booting", "waking", "setting_up", "ready")
                     and _vram_used(vm) + need <= float(vm.get("vram_gb") or 0) * VRAM_HEADROOM
                     and (bw_ok or float(vm.get("cc") or 0) < 10)), None)
        if host:
            host.setdefault("models", []).append(model_id)
            host["idle_since"] = None
            continue
        alive = [vm for vm in data.values() if vm.get("state") not in ("deleting", "failed", "gone", "stopped")]
        if len(alive) >= int(st["max_vms"]):
            continue  # waits for a VM to free up
        if cap_problem(db, st):
            continue
        if _try_wake_parked(db, own, model_id, need, bw_ok, st, now):
            continue
        # model groups: rent one GPU big enough for the whole group, and load the group on it
        group = [m for m in group_of(st, model_id) if m == model_id or (
            eligible(db, m)["ok"] and not blocked(db, m)
            and not any(m in _models_on(v) for v in own
                        if v.get("state") not in ("deleting", "failed", "stopped", "stopping", "gone")))]
        vm = _rent(db, model_id, model, st, now, group=group)
        if vm:
            vm["account_id"] = account_id
            data[vm["id"]] = vm
            _ledger("vm_opened", db, vm)


def _rent(db, model_id: str, model: Dict[str, Any], st: Dict[str, Any], now: float,
          group: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    from . import cloud_workers as cw

    drv = driver()
    problem = nc.config_problem() if drv.name == "nebius" else ""
    if problem:
        logger.warning("Cloud GPU pool cannot rent: %s", problem)
        return None
    group = group or [model_id]
    need = vram_need(model) if len(group) == 1 else sum(vram_need(_catalog(m) or {}) for m in group) / VRAM_HEADROOM
    bw_ok = all(blackwell_ready(m) for m in group)
    offers = nc.rank_offers(need, max_price=float(st["max_price_per_hour"]),
                            excluded_prefixes=list(st["excluded_region_prefixes"]),
                            regions=_regions(st, getattr(drv, "regions", None)),
                            platforms=list(st.get("allowed_platforms") or []) or None,
                            price_caps=dict(st.get("max_price_by_platform") or {}), blackwell_ok=bw_ok,
                            min_cc=float(st.get("min_compute_capability") or 0),
                            skip_pairs=set(_COOLDOWNS) or None)
    if not offers and len(group) > 1:
        logger.info("Cloud GPU pool: no single GPU for the group %s, renting for %s alone", group, model_id)
        return _rent(db, model_id, model, st, now)
    if not offers:
        logger.warning("Cloud GPU pool: no offer for %s within %.2f $/h", model_id, st["max_price_per_hour"])
        return None
    disk_type = str(st.get("disk_type") or nc.DEFAULT_DISK_TYPE)
    step = nc.DISK_SIZE_STEP_GIB.get(disk_type.upper(), 1)
    max_disk = (2000 // step) * step if step > 1 else 2000
    has_registry = bool(_eff_registry(st))
    if has_registry:
        disk = int(60 + sum(float((_catalog(m) or {}).get("disk_gb") or 0) for m in group) * 1.3)
        disk = max(step if step > 1 else 100, min(disk, max_disk))
    else:
        disk = int(BASE_DISK_GB + sum(float((_catalog(m) or {}).get("disk_gb") or 0) for m in group) * 2)
        disk = max(step * 2 if step > 1 else 200, min(disk, max_disk))
    disk = nc.align_disk_gb(disk, disk_type)
    for offer in offers:
        name = f"phonos-pool-{int(now)}-{model_id[:16]}-{secrets.token_hex(3)}".replace("_", "-").lower().rstrip("-")
        shared_fs = drv.shared_fs_for(offer["region"]) if hasattr(drv, "shared_fs_for") else None
        user_data = cw.cloud_init(cw.DEFAULT_USER, shared_fs_mount_tag=(shared_fs or {}).get("mount_tag", ""))
        try:
            if drv.name == "nebius":
                vm_id = drv.launch(offer, name, disk, user_data, disk_type=disk_type)
            else:
                vm_id = drv.launch(offer, name, disk, user_data)
        except nc.CapacityError as exc:
            cd = _cooldown_s(st)
            if cd > 0:
                _COOLDOWNS[(offer["region"], offer["platform"])] = now + cd
            logger.info("Cloud GPU pool: %s %s has no capacity (%s), cooling down %.0fs and trying next offer",
                        offer["region"], offer["platform"], exc, cd)
            continue
        except Exception as exc:  # noqa: BLE001
            low_exc = str(exc).lower()
            is_invalid = (
                "invalid_argument" in low_exc
                or "bad request" in low_exc
                or "badrequest" in low_exc
                or "code=3" in low_exc
            )
            if not is_invalid:
                cd = _cooldown_s(st)
                if cd > 0:
                    _COOLDOWNS[(offer["region"], offer["platform"])] = now + min(cd, 180.0)
            logger.warning("Cloud GPU pool: renting %s %s failed: %s", offer["region"], offer["platform"], exc)
            continue
        logger.info("Cloud GPU pool: rented %s (%s %s, %.2f $/h, %d GB %s) for %s", vm_id, offer["gpu"], offer["region"],
                    offer["price_per_hour"], disk, disk_type, model_id)
        return {"id": vm_id, "vm_id": vm_id, "state": "booting", "region": offer["region"],
                "platform": offer["platform"], "gpu": offer["gpu"], "vram_gb": offer["vram_gb"], "cc": offer.get("cc"),
                "price_per_hour": offer["price_per_hour"], "created": now, "models": list(group), "cached_models": [],
                "host": "", "cloud_id": None, "target_id": None, "deploy_jobs": {}, "errors": {}, "error": "",
                "spent_usd": 0.0, "storage_cost_usd": 0.0, "idle_since": None, "parked_at": None,
                "wake_count": 0, "wake_started": None, "disk_gb": disk, "disk_type": disk_type,
                "shared_fs": bool(shared_fs)}
    return None


def _mark_parked(db, vm: Dict[str, Any], now: float) -> None:
    """Transition a stopped VM into the parked state ($0/hr GPU, boot disk warm for fast wake)."""
    from . import cloud_workers as cw

    cached = sorted(set(vm.get("cached_models") or []) | set(vm.get("urls") or {}))
    cached_ports = dict(vm.get("cached_ports") or {})
    for mid, spec in (vm.get("forward_ports") or {}).items():
        if isinstance(spec, dict) and spec.get("host"):
            cached_ports[mid] = int(spec["host"])
    if vm.get("cloud_id"):
        try:
            cw.pause_link(db, vm["cloud_id"])
        except Exception:  # noqa: BLE001
            pass
    vm.update(
        state="stopped",
        host="",
        urls={},
        forward_ports={},
        deploy_jobs={},
        models=[],
        cached_models=cached,
        cached_ports=cached_ports,
        parked_at=now,
        idle_since=None,
        wake_started=None,
        wake_resumed=False,
        stop_requested=False,
        last_parked_check=now,
    )


def _hibernate_vm(db, vm: Dict[str, Any], now: float) -> None:
    """Gracefully stop containers, pause SSH link, and call Nebius API stop() to halt GPU billing."""
    from . import cloud_workers as cw
    from . import model_deploy as dep

    if not vm.get("stop_requested"):
        if vm.get("target_id"):
            try:
                dep.stop_containers_on_target(db, vm["target_id"], timeout=15)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Cloud GPU pool: container stop on %s skipped: %s", vm.get("vm_id"), exc)
        if vm.get("cloud_id"):
            try:
                cw.pause_link(db, vm["cloud_id"])
            except Exception:  # noqa: BLE001
                pass
        try:
            driver().stop(vm["vm_id"])
            vm["stop_requested"] = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Cloud GPU pool: stop(%s) failed (%s); deleting instead", vm.get("vm_id"), exc)
            vm["error"] = f"Stopping the VM failed, deleting: {exc}"[:300]
            vm["state"] = "deleting"
            _delete_vm(db, vm)
            return
    vstate = driver().state(vm["vm_id"])
    if vstate == nc.STOPPED:
        _mark_parked(db, vm, now)
        logger.info("Cloud GPU pool: hibernated %s ($0/h GPU; cached=%s)", vm.get("vm_id"), vm.get("cached_models"))
    elif vstate in (nc.GONE, nc.ERROR):
        vm["error"] = "The VM disappeared while stopping."
        vm["state"] = "deleting"
        _delete_vm(db, vm)
    elif now - float(vm.get("stop_started") or vm.get("created") or now) > 600.0:
        logger.warning("Cloud GPU pool: %s stuck in stopping (%s) >10 min; deleting instead", vm.get("vm_id"), vstate)
        vm["error"] = "Stopping the VM timed out; deleted."
        vm["state"] = "deleting"
        _delete_vm(db, vm)


def _step(app, db, vm: Dict[str, Any], st: Dict[str, Any], activity: Dict[str, Any], now: float,
          data: Optional[Dict[str, Dict[str, Any]]] = None,
          demand: Optional[Dict[str, Any]] = None) -> None:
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

    # Stopped / parked VM: $0/hr GPU; enforce smart parked TTL (weekend/low-use/cap) and existence check.
    if state == "stopped":
        parked_at = float(vm.get("parked_at") or vm.get("created") or now)
        model_counts = _recent_model_counts(db, now) if st.get("smart_parking", True) else {}
        ttl_s, ttl_reason = _vm_park_ttl_s(vm, st, now, model_counts)
        if now - parked_at >= ttl_s:
            vm["error"] = ttl_reason
            vm["state"] = "deleting"
            _delete_vm(db, vm)
            return
        if now - float(vm.get("last_parked_check") or 0.0) >= 60.0:
            vm["last_parked_check"] = now
            vstate = driver().state(vm["vm_id"])
            if vstate in (nc.GONE, nc.ERROR):
                vm["error"] = "Parked VM disappeared at Nebius."
                vm["state"] = "deleting"
                _delete_vm(db, vm)
            elif vstate in (nc.RUNNING, nc.STARTING):
                logger.warning("Cloud GPU pool: parked VM %s was started externally (%s); stopping to protect bill",
                               vm.get("vm_id"), vstate)
                vm["state"] = "stopping"
                vm["stop_requested"] = False
                vm["stop_started"] = now
                vm["error"] = "Externally started while parked; stopping."
        return

    if state == "stopping":
        _hibernate_vm(db, vm, now)
        return

    active_since = float(vm.get("wake_started") or vm.get("created") or now)
    if now - active_since > float(st["max_vm_hours"]) * 3600:
        vm["error"] = "Reached the maximum VM lifetime."
        vm["state"] = "deleting"
        _delete_vm(db, vm)
        return
    if state in ("booting", "setting_up") and now - float(vm.get("created") or now) > float(st["boot_timeout_min"]) * 60:
        vm["error"] = "The GPU did not become ready in time."
        vm["state"] = "deleting"
        _delete_vm(db, vm)
        return
    if state == "waking" and now - active_since > float(st.get("wake_timeout_min") or 10) * 60:
        vm["error"] = "Waking the hibernated GPU timed out."
        vm["state"] = "deleting"
        _delete_vm(db, vm)
        return

    vstate = driver().state(vm["vm_id"])
    if state == "waking" and vstate in (nc.STOPPED, nc.STOPPING) and now - float(vm.get("wake_started") or 0) < 45.0:
        # Nebius start() is eventually consistent; allow brief STOPPED/STOPPING lag right after wake.
        return
    if (state == "booting" and vstate in (nc.STOPPED, nc.STOPPING)
            and now - float(vm.get("created") or now) < BOOT_STOPPED_GRACE_S):
        # A freshly created instance reports STOPPED before it starts. Deleting it here as "preempted" killed 19 of
        # 31 rented GPUs within seconds on 2026-12-18 (Chai-1/DiffDock never got a machine). Wait for it to run.
        return
    if vstate in (nc.STOPPED, nc.STOPPING, nc.ERROR, nc.GONE):
        raw = (getattr(driver(), "last_raw", {}) or {}).get(vm["vm_id"], "")
        if vstate in (nc.STOPPED, nc.STOPPING):
            cd = _cooldown_s(st)
            if cd > 0 and vm.get("region") and vm.get("platform"):
                _COOLDOWNS[(vm["region"], vm["platform"])] = now + cd
            # Re-queue active jobs, booting, and mid-deploy models so a replacement launches immediately.
            if demand is not None:
                acc = vm_account(vm)
                for m in _models_on(vm):
                    if (state in ("booting", "waking", "setting_up")
                            or bool((vm.get("deploy_jobs") or {}).get(m))
                            or active_jobs(_act(activity, vm, m), now) > 0):
                        demand.setdefault(sk(acc, m), {"since": now})["last"] = now
            # Preserve preempted VM's disk if hibernation is on and models are cached (including via urls).
            has_cached = bool(vm.get("cached_models") or vm.get("urls"))
            if (st.get("idle_action") == "stop" and _supports_hibernate(driver())
                    and int(st.get("max_parked_vms") or 0) > 0 and has_cached):
                if vstate == nc.STOPPING:
                    # Nebius transitions RUNNING -> STOPPING -> STOPPED on preemption; wait to park instead of deleting!
                    vm["error"] = "Preempted by Nebius (spot); waiting to park cached disk."
                    vm["state"] = "stopping"
                    vm["stop_requested"] = True
                    vm["stop_started"] = now
                    return
                vm["error"] = "Preempted by Nebius (spot); disk preserved parked."
                _mark_parked(db, vm, now)
                return
        vm["error"] = {"stopped": "Preempted by Nebius (spot).", "stopping": "Preempted by Nebius (spot).",
                       "gone": "The VM disappeared at Nebius."}.get(
            vstate, "The VM failed at Nebius.") + (f" (Nebius state: {raw})" if raw else "")
        vm["state"] = "deleting"
        _delete_vm(db, vm)
        return

    if state == "waking":
        if vstate != nc.RUNNING:
            return
        ip = driver().public_ip(vm["vm_id"])
        if not ip:
            return
        cid = vm.get("cloud_id") or ""
        if not vm.get("wake_resumed"):
            resumed = cw.resume_on_new_ip(db, cid, ip) if cid else None
            if not resumed:
                vm.update(error="The worker record for the hibernated VM is missing.", state="deleting")
                _delete_vm(db, vm)
                return
            vm.update(host=ip, wake_resumed=True, target_id=resumed.get("target_id") or vm.get("target_id"))
        tid = vm.get("target_id")
        if tid and driver().name == "nebius":
            ws = _rw().worker_status(db).get(tid) or {}
            raw_w = (_rw()._get(db, _rw().WORKERS_KEY, {}) or {}).get(tid) or {}  # noqa: SLF001
            wake_t0 = float(vm.get("wake_started") or 0.0)
            if (ws.get("link_state") != "up" or not ws.get("online")
                    or float(raw_w.get("last_seen") or 0.0) < wake_t0 - 2.0):
                return  # wait for SSH tunnel + fresh heartbeat from phonos-worker.service
        vm.update(state="ready", wake_resumed=False, error="")
        _deploy_models(app, db, vm, data=data, st=st)
        return

    if state == "booting":
        if vstate != nc.RUNNING:
            return
        ip = driver().public_ip(vm["vm_id"])
        if not ip:
            return
        try:
            rec = cw.create_record(db, {"host": ip, "user": cw.DEFAULT_USER,
                                        "name": f"FyreFly Cloud {vm['gpu']} {vm['region']}"})
            cw._update(db, rec["id"], pool_vm=vm["vm_id"],  # noqa: SLF001
                       deadman={"no_contact_s": DEADMAN_NO_CONTACT_S,
                                "max_uptime_s": int(float(st["max_vm_hours"]) * 3600 + 1800)})
            vm.update(host=ip, cloud_id=rec["id"], state="setting_up")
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
            try:
                tail = [e.get("line", "") for e in cw.read_log(db, vm.get("cloud_id") or "")[-12:] if isinstance(e, dict)]
                if tail:
                    logger.warning("Cloud GPU pool: setup log tail for %s (%s): %s",
                                   vm.get("vm_id"), vm.get("cloud_id"), " | ".join(tail)[-1500:])
            except Exception:  # noqa: BLE001
                pass
            if "exit code 255" in err.lower():
                cd = _cooldown_s(st)
                if cd > 0 and vm.get("region") and vm.get("platform"):
                    _COOLDOWNS[(vm["region"], vm["platform"])] = now + cd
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
        waiting = _get(db, DEMAND_KEY, {})
        warm = set(warm_now(st, now))
        acc = vm_account(vm)
        busy = any(active_jobs(_act(activity, vm, m), now) > 0 for m in _models_on(vm)) or any(
            now - float((waiting.get(sk(acc, m)) or waiting.get(m) or {}).get("last") or 0) < DEMAND_BUSY_S
            for m in _models_on(vm)) or bool(warm & set(_models_on(vm)) and acc == (st.get("warm_account") or DEFAULT_ACCOUNT))
        cap = "" if busy else cap_problem(db, st)
        if cap:
            vm["error"] = cap
            vm["state"] = "deleting"
            _delete_vm(db, vm)
            return
        _deploy_models(app, db, vm, data=data, st=st)
        deploying = any(vm.get("deploy_jobs", {}).get(m) for m in _models_on(vm))
        if busy or deploying:
            vm["idle_since"] = None
            return
        activity = _get(db, ACTIVITY_KEY, {})  # re-read: a deploy that just finished touched it
        last = max([float(_act(activity, vm, m).get("last") or 0) for m in _models_on(vm)] + [0.0])
        # idle since the last job ended (or since the models became ready, if no job ever ran)
        vm["idle_since"] = vm.get("idle_since") or (last or now)
        if now - max(float(vm["idle_since"]), last) >= idle_minutes_for(db, st, vm, now) * 60:
            park_ok, park_reason = _should_park_on_idle(db, vm, data or {}, st, now)
            if park_ok:
                vm["state"] = "stopping"
                vm["stop_requested"] = False
                vm["stop_started"] = now
                vm["error"] = ""
                _hibernate_vm(db, vm, now)
            else:
                vm["state"] = "deleting"
                vm["error"] = park_reason
                _delete_vm(db, vm)


def _heal_forwards(db, vm: Dict[str, Any]) -> bool:
    """Re-open a pool GPU's local model forwarders after a relay restart. Returns True if ``vm`` changed.

    The forwarder port is stored in ``vm['urls']`` but the listener only lives in this process. A restart
    therefore leaves every URL pointing at a dead port and every model answers "Connection refused" — for
    all models on the GPU, not just one. Re-reserve the same port (a no-op when the listener is alive); if the
    container port is unknown, drop the URL so the deploy step opens a fresh forwarder instead.
    """
    urls = vm.get("urls") or {}
    if not urls:
        return False
    from urllib.parse import urlsplit

    from . import remote_links

    try:
        remote_links.ensure(db)
    except Exception as exc:  # noqa: BLE001 - the next tick tries again
        logger.info("Cloud GPU pool: cannot rebuild forwarders yet: %s", exc)
        return False
    specs = vm.setdefault("forward_ports", {})
    changed = False
    for mid in list(urls):
        url = str(urls.get(mid) or "")
        try:
            port = int(urlsplit(url).port or 0)
        except ValueError:
            port = 0
        if port and remote_links.port_kind(port):
            continue  # listener alive
        spec = specs.get(mid) or {}
        host_port = int(spec.get("host") or 0)
        if not host_port:
            model = _catalog(mid) or {}
            host_port = int(model.get("default_port") or 0)
        if not host_port:
            urls.pop(mid, None)  # nothing to forward to: deploy again
            specs.pop(mid, None)
            changed = True
            continue
        try:
            new_port = remote_links.reserve_forward(vm["target_id"], mid, host_port, port)
        except Exception as exc:  # noqa: BLE001 - try again next tick; a URL that worked before is not dropped
            logger.info("Cloud GPU pool: forwarder for %s on %s not re-opened yet: %s", mid, vm.get("id"), exc)
            continue
        new_spec = {"host": host_port, "forward": int(new_port or port)}
        if specs.get(mid) != new_spec:
            specs[mid] = new_spec
            changed = True
        if new_port and new_port != port:
            urls[mid] = f"http://127.0.0.1:{int(new_port)}{_api_path(mid)}"
            changed = True
        logger.info("Cloud GPU pool: re-opened the forwarder for %s on %s (port %s)", mid, vm.get("id"), new_port)
    return changed


def _api_path(model_id: str) -> str:
    model = _catalog(model_id) or {}
    return str(model.get("api_path") or "")


def _deploy_models(app, db, vm: Dict[str, Any], data: Optional[Dict[str, Dict[str, Any]]] = None,
                   st: Optional[Dict[str, Any]] = None) -> None:
    from . import model_deploy as dep

    st = st or settings(db)
    reg = _eff_registry(st)
    tag = str(st.get("image_tag") or "cu128")
    allow_fallback = bool(st.get("allow_build_fallback", True))
    s3_uri, s3_ep = _eff_weights_s3(st)
    shared_fs = bool(vm.get("shared_fs"))
    jobs = vm.setdefault("deploy_jobs", {})
    errors = vm.setdefault("errors", {})
    cached = set(vm.get("cached_models") or [])
    for model_id in _models_on(vm):
        jid = jobs.get(model_id)
        if jid:
            job = dep.get_job(jid) or {}
            if not job:
                # The relay restarted during this deploy (jobs live in memory): start it again instead of calling it
                # failed. Docker's layer cache on the pool VM makes the second run cheaper (2026-12-12 incident).
                logger.info("Cloud GPU pool: deploy job %s for %s is unknown after a restart, deploying again", jid, model_id)
                jobs.pop(model_id, None)
                jid = None
        if jid:
            if job.get("state") == "done":
                jobs.pop(model_id, None)
                # the endpoint belongs to this GPU (per account); persist VMS_KEY BEFORE clearing the relay-wide
                # deployment record (and before starting any next model's deploy) so remote_links.ensure(db)
                # never sees a gap and tears down a live model's forwarder.
                d = dep.list_deployments(db).get(model_id) or {}
                url = job.get("url") or (d.get("url") if d.get("target") == vm["target_id"] else None)
                if url:
                    vm.setdefault("urls", {})[model_id] = url
                    cached.add(model_id)
                    vm["cached_models"] = sorted(cached)
                    try:
                        from urllib.parse import urlsplit

                        host_port = int(
                            job.get("port")
                            or d.get("host_port")
                            or d.get("port")
                            or (_catalog(model_id) or {}).get("default_port")
                            or 0
                        )
                        fwd_port = int(d.get("forward_port") or urlsplit(url).port or 0)
                        vm.setdefault("forward_ports", {})[model_id] = {
                            "host": host_port,
                            "forward": fwd_port,
                        }
                    except Exception:  # noqa: BLE001 - the URL alone is enough to serve; the port is for healing
                        pass
                    if data is not None:
                        _save_vms(db, data)
                    else:
                        cur_vms = vms(db)
                        cur_vms[vm["id"]] = vm
                        _save_vms(db, cur_vms)
                if d.get("target") == vm["target_id"] and url:
                    dep._save_deployment(db, model_id, None)  # noqa: SLF001
                if model_id in _failures(db):
                    clear_failures(db, model_id)  # a working deploy clears earlier transient failures
                if model_id in (vm.get("no_reuse") or []):
                    vm["no_reuse"] = [m for m in vm["no_reuse"] if m != model_id]  # rebuilt: reusing it is fine again
                _touch_activity(db, model_id, vm_account(vm))  # a freshly loaded model gets the full idle window
                _ledger("vm_ready", db, vm["id"], _now())  # first model ready = end of the cold start
            elif job.get("state") in ("failed", "cancelled"):
                jobs.pop(model_id, None)
                log_lines = job.get("log") or []
                last_line = next((ln for ln in reversed(log_lines) if ln.strip()), "")
                if not last_line or re.match(r"^Failed:\s+docker\s+(?:build|run)\s+failed\s*\(exit\s+\d+\)\.?$", last_line.strip()):
                    detail = dep.summarize_deploy_error(log_lines) if hasattr(dep, "summarize_deploy_error") else ""
                    if detail:
                        last_line = f"{last_line.rstrip('.')} ({detail})" if last_line else detail
                errors[model_id] = "Deploying on the cloud GPU failed: " + (last_line or "see the deploy log")[:300]
                if job.get("state") == "failed":
                    _note_failure(db, [model_id], errors[model_id])
                    # A container that was REUSED on a woken VM and then failed to initialize is probably stale (built
                    # from a recipe that has since been fixed: Chai-1 libcufile, 2026-12-18). Rebuild it next time
                    # instead of restarting the same broken container until the pool pauses the model for 30 minutes.
                    if "Model initialization failed" in errors[model_id] and model_id not in (vm.get("no_reuse") or []):
                        vm["no_reuse"] = sorted({*(vm.get("no_reuse") or []), model_id})
                vm["models"] = [m for m in _models_on(vm) if m != model_id]
            continue
        if vm_url(db, vm, model_id):
            continue
        try:
            cached_port = (vm.get("cached_ports") or {}).get(model_id) if model_id in cached else None
            jobs[model_id] = dep.start_deploy(
                app, db, model_id, vm["target_id"], expose_lan=False, use_gpu=True,
                port=cached_port, actor_id=None,
                reuse_existing=((model_id in cached or bool(vm.get("wake_count")))
                                and model_id not in (vm.get("no_reuse") or [])),
                image_registry=reg, image_tag=tag, allow_build_fallback=allow_fallback,
                shared_fs_cache=shared_fs, weights_s3_uri=s3_uri, weights_s3_endpoint=s3_ep,
            )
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
    _ledger("vm_closed", db, vm, vm.get("error") or "idle", _now())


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
