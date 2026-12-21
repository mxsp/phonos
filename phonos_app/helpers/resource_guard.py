"""Keep heavy containers (self-hosted models, Pandora sandboxes) from taking the whole machine down.

A model such as CellGemma can load 16–32 GB of weights.  Without limits that is enough to freeze a desktop
PC, and with Docker's ``unless-stopped`` restart policy the container starts again at every boot and
freezes it again.  This module is the defence, in four layers:

1. **Planning** (``plan_memory``): every model container gets a hard memory limit that fits the Docker
   host, leaving a reserve for the operating system (``PHONOS_RESERVED_MEMORY_GB``, default 25 % of RAM,
   at least 2 GB and at most 8 GB).  A model that needs more than the host can give is refused before
   anything is downloaded, with a message that says why.  The limits of model containers that are
   already running count against the same budget.
2. **Run flags** (``docker_run_args`` / ``host_config``): the limit with no extra swap
   (``--memory-swap`` = ``--memory``: swapping 20 GB is what makes a PC unresponsive), a raised OOM
   score so the kernel kills the model before anything else, a process limit, one CPU core left free,
   and restart policy ``no``: Docker never starts it by itself; Phonos starts it when Phonos starts only
   if the admin put it in autostart (``helpers/autostart.py``).
3. **Startup hardening** (``harden_existing``): when Phonos starts it fixes containers made by older
   versions: a memory limit within the budget, no extra swap (``autostart`` turns their Docker restart
   policies off).
4. **Watchdog** (``watchdog_tick``, every 15 s): when the host runs low on memory, the model or sandbox
   container using the most memory is stopped and the event is recorded; a model container that keeps
   crashing is stopped and taken off automatic restart.

Set ``PHONOS_MEMORY_GUARD=0`` to switch layers 3 and 4 off.
"""

from __future__ import annotations

import logging
import math
import os
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

GIB = 1024 ** 3
MIB = 1024 ** 2
OOM_SCORE_ADJ = 500
MODEL_PIDS_LIMIT = 4096
WATCHDOG_INTERVAL_S = 15
LOW_MEMORY_FRACTION = 0.06          # stop something when less than 6 % ...
LOW_MEMORY_MIN = 768 * MIB          # ... or less than 768 MB is available
CRASH_LOOP_RESTARTS = 3
GUARDED_LABELS = ("phonos.model", "phonos.sandbox")
EVENTS: "deque[Dict[str, Any]]" = deque(maxlen=50)


class ResourceError(ValueError):
    """The request would put the host at risk; the message says why and what to do."""


def enabled() -> bool:
    return os.environ.get("PHONOS_MEMORY_GUARD", "1").strip().lower() not in ("0", "false", "no", "off")


def _gb(value: float) -> str:
    return f"{value / GIB:.1f}".rstrip("0").rstrip(".")


def reserve_bytes(total: int) -> int:
    override = os.environ.get("PHONOS_RESERVED_MEMORY_GB", "").strip()
    if override:
        try:
            return max(0, int(float(override) * GIB))
        except ValueError:
            logger.warning("Ignoring PHONOS_RESERVED_MEMORY_GB=%r", override)
    return int(min(8 * GIB, max(2 * GIB, total * 0.25)))


def safe_cap(total: int) -> int:
    """The most memory all guarded containers together may be limited to on a host with ``total`` bytes."""
    if not total:
        return 0
    return max(512 * MIB, int(total) - reserve_bytes(int(total)))


def env_memory_override_gb(model_id: str) -> Optional[float]:
    """Optional local env override: ``PHONOS_MODEL_MEMORY_GB_<ID>`` then ``PHONOS_MODEL_MEMORY_GB``."""
    mid = "".join(ch if ch.isalnum() else "_" for ch in str(model_id or "").upper()).strip("_")
    keys = [f"PHONOS_MODEL_MEMORY_GB_{mid}", "PHONOS_MODEL_MEMORY_GB"] if mid else ["PHONOS_MODEL_MEMORY_GB"]
    for key in keys:
        raw = os.environ.get(key, "").strip()
        if not raw:
            continue
        try:
            val = float(raw)
        except ValueError:
            logger.warning("Ignoring %s=%r", key, raw)
            continue
        if 1.0 <= val <= 2048.0:
            return val
        logger.warning("Ignoring out-of-range %s=%r", key, raw)
    return None


def recommended_memory_bytes(model: Dict[str, Any], *, gpu: bool) -> int:
    """Recommended container RAM for large inputs (e.g. 64 GB for 1,000–2,000-residue Chai-1/Boltz-2)."""
    key = "recommended_gpu_ram_gb" if gpu else "recommended_cpu_ram_gb"
    val = model.get(key)
    return int(float(val) * GIB) if val else 0


def model_need_bytes(model: Dict[str, Any], gpu: bool) -> int:
    """Host RAM a model needs: ``cpu_ram_gb`` (or ``min_ram_gb``) on CPU, about half of that with a GPU."""
    base = float(model.get("min_ram_gb") or 4)
    if gpu:
        gb = float(model.get("gpu_host_ram_gb") or max(4.0, math.ceil(base / 2)))
    else:
        gb = float(model.get("cpu_ram_gb") or base)
    return int(gb * GIB)


def plan_memory(model: Dict[str, Any], total: int, *, gpu: bool, requested_gb: Optional[float] = None,
                committed: int = 0, ncpu: int = 0, cloud_gpu: bool = False) -> Dict[str, Any]:
    """The memory limit (and CPU count) for a model container, or ``ResourceError``.

    ``total`` is the Docker host's memory, ``committed`` the limits of guarded containers already running
    there (without the one being replaced). When ``cloud_gpu`` is True and no explicit limit was given,
    models that declare ``cloud_gpu_ram_gb`` automatically receive that headroom (capped by the host's
    available budget). On local hosts, ``requested_gb`` or ``PHONOS_MODEL_MEMORY_GB[_<ID>]`` lets the
    limit vary while ``plan["recommendation"]`` surfaces the recommended RAM for large complexes.
    """
    name = model.get("name") or model.get("id") or "This model"
    mid = str(model.get("id") or "")
    need = model_need_bytes(model, gpu)
    rec = recommended_memory_bytes(model, gpu=gpu)
    cloud_gb = float(model.get("cloud_gpu_ram_gb") or 0) if (cloud_gpu and gpu) else 0.0
    eff_requested_gb = requested_gb
    if eff_requested_gb is None and not cloud_gpu:
        eff_requested_gb = env_memory_override_gb(mid)
    plan: Dict[str, Any] = {
        "need": need,
        "total": int(total or 0),
        "warning": "",
        "recommendation": "",
        "recommended_gb": int(round(rec / GIB)) if rec else 0,
    }
    if not total:  # unknown host size: still never unlimited
        if eff_requested_gb:
            limit = int(float(eff_requested_gb) * GIB)
        elif cloud_gb:
            limit = max(int(need * 1.25), int(cloud_gb * GIB))
        else:
            limit = int(need * 1.25)
        plan.update(limit=limit, cap=0, cpus=_cpus(ncpu))
        plan["warning"] = "The host's memory size is unknown; the limit was set from the model's needs."
        if rec and limit < rec and not cloud_gpu:
            plan["recommendation"] = (
                f"{_gb(rec)} GB RAM is recommended for large complexes (1,000–2,000 residues); "
                f"current limit is {_gb(limit)} GB. Set Memory limit (GB) or PHONOS_MODEL_MEMORY_GB to raise it."
            )
        return plan
    cap = safe_cap(total)
    plan["cap"] = cap
    device = "with a GPU" if gpu else "on CPU"
    if eff_requested_gb:
        limit = int(float(eff_requested_gb) * GIB)
        if limit > cap:
            raise ResourceError(
                f"A {_gb(limit)} GB limit is more than this Docker host can give safely: it has {_gb(total)} GB "
                f"and Phonos keeps {_gb(total - cap)} GB for the system, so at most {_gb(cap)} GB.")
        if limit < need:
            plan["warning"] = (f"{name} usually needs about {_gb(need)} GB {device}; with {_gb(limit)} GB it may be "
                               "stopped for lack of memory (the rest of the machine stays safe).")
    else:
        if need > cap:
            raise ResourceError(
                f"{name} needs about {_gb(need)} GB of RAM {device}, but this Docker host has {_gb(total)} GB and "
                f"Phonos keeps {_gb(total - cap)} GB free for the system (at most {_gb(cap)} GB for models). "
                "Starting it would freeze the machine. Use a GPU or a larger machine, or set a memory limit "
                "yourself to try anyway.")
        default_limit = min(cap, int(need * 1.25))
        if cloud_gb:
            cloud_target = min(cap, int(cloud_gb * GIB))
            avail = max(0, cap - committed)
            limit = max(default_limit, min(cloud_target, avail))
        else:
            limit = default_limit
    if committed + limit > cap:
        raise ResourceError(
            f"Running model containers already reserve {_gb(committed)} GB of the {_gb(cap)} GB Phonos allows "
            f"on this host; {name} needs {_gb(limit)} GB more. Stop another model first.")
    if rec and limit < rec and not cloud_gpu:
        max_avail = max(limit, cap - committed)
        env_var = f"PHONOS_MODEL_MEMORY_GB_{mid.upper()}" if mid else "PHONOS_MODEL_MEMORY_GB"
        plan["recommendation"] = (
            f"{_gb(rec)} GB RAM is recommended for large complexes (1,000–2,000 residues); "
            f"current local limit is {_gb(limit)} GB (host allows up to {_gb(max_avail)} GB). "
            f"Set Memory limit (GB) or {env_var} to adjust."
        )
    plan.update(limit=limit, cpus=_cpus(ncpu))
    return plan


def _cpus(ncpu: int) -> float:
    """Leave one core free so the desktop stays responsive."""
    try:
        n = int(ncpu or 0)
    except (TypeError, ValueError):
        n = 0
    return float(n - 1) if n > 2 else (float(n) if n > 0 else 0.0)


_EXIT_REASONS = {
    132: "illegal CPU instruction (SIGILL): a library in the container uses an instruction this CPU does not have "
         "(for example AVX-512 on an AVX-only Xeon). Redeploy with the current Phonos, which checks the CPU at "
         "startup, or deploy the model on a newer machine or an NVIDIA GPU",
    134: "the program aborted (SIGABRT), usually a failed assertion in a native library",
    135: "bus error (SIGBUS): damaged weights cache or a full disk",
    137: "killed (SIGKILL), usually out of memory at the container's limit",
    139: "segmentation fault (SIGSEGV) in a native library, often a CUDA driver or library mismatch",
    143: "stopped (SIGTERM)",
}


def explain_exit_code(code: int) -> str:
    """Plain-language reason for a container exit code (empty for 0 and for codes without a known meaning)."""
    return _EXIT_REASONS.get(int(code or 0), "")


def docker_run_args(plan: Dict[str, Any], *, autostart: bool = False) -> List[str]:
    """``docker run`` flags for a guarded model container (Docker never restarts it; see ``autostart``)."""
    mb = max(256, int(plan["limit"] // MIB))
    args = ["--memory", f"{mb}m", "--memory-swap", f"{mb}m", "--oom-score-adj", str(OOM_SCORE_ADJ),
            "--pids-limit", str(MODEL_PIDS_LIMIT), "--restart", "no",
            "--label", "phonos.memory_guard=1", "--label", f"phonos.autostart={'true' if autostart else 'false'}"]
    if plan.get("cpus"):
        args += ["--cpus", f"{plan['cpus']:g}"]
    return args


def host_config(memory: int, *, model: bool) -> Dict[str, Any]:
    """Docker API ``HostConfig`` fields with the same protection (restart policy ``no`` for every container)."""
    cfg: Dict[str, Any] = {"Memory": int(memory), "MemorySwap": int(memory), "RestartPolicy": {"Name": "no"}}
    if model:
        cfg.update({"OomScoreAdj": OOM_SCORE_ADJ, "PidsLimit": MODEL_PIDS_LIMIT})
    return cfg


def record(kind: str, container: str, detail: str) -> Dict[str, Any]:
    event = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind,
             "container": container, "detail": detail}
    EVENTS.appendleft(event)
    logger.warning("Resource guard: %s %s: %s", kind, container, detail)
    return event


# ---------------------------------------------------------------------------
# local Docker (API socket via container_manager)
# ---------------------------------------------------------------------------
def _api():
    from . import container_manager as cm

    return cm.client()


def host_memory() -> Dict[str, int]:
    """``{"total": bytes, "ncpu": n}`` of the local Docker host (0 when unknown)."""
    try:
        info = _api().json("GET", "/info", timeout=10) or {}
    except Exception:  # noqa: BLE001 - Docker down: callers treat 0 as unknown
        return {"total": 0, "ncpu": 0}
    return {"total": int(info.get("MemTotal") or 0), "ncpu": int(info.get("NCPU") or 0)}


def _is_guarded(labels: Dict[str, str]) -> bool:
    if any(labels.get(key) for key in GUARDED_LABELS):
        return True
    return labels.get("phonos.managed") == "true" and labels.get("phonos.kind") == "model"


def _is_model(labels: Dict[str, str]) -> bool:
    return bool(labels.get("phonos.model")) or (labels.get("phonos.managed") == "true"
                                                and labels.get("phonos.kind") == "model")


def guarded_containers(running_only: bool = True) -> List[Dict[str, Any]]:
    try:
        rows = _api().json("GET", "/containers/json", params={"all": "0" if running_only else "1"}) or []
    except Exception:  # noqa: BLE001
        return []
    return [c for c in rows if _is_guarded(c.get("Labels") or {})]


def committed_bytes(exclude: Iterable[str] = ()) -> int:
    """Sum of the memory limits of running guarded containers (an unlimited one counts as 0 here;
    ``harden_existing`` gives it a limit)."""
    skip = {str(x).lstrip("/") for x in exclude}
    total = 0
    for c in guarded_containers():
        names = {str(n).lstrip("/") for n in c.get("Names") or []}
        if names & skip or str(c.get("Id", ""))[:12] in skip:
            continue
        try:
            info = _api().json("GET", f"/containers/{c['Id']}/json", timeout=10) or {}
        except Exception:  # noqa: BLE001
            continue
        total += int((info.get("HostConfig") or {}).get("Memory") or 0)
    return total


def check_local(memory: int, *, name: str = "", model: bool = True) -> None:
    """Refuse a local container limit that does not fit the host (and, for models, the shared budget)."""
    host = host_memory()
    cap = safe_cap(host["total"])
    if not cap:
        return
    if memory > cap:
        raise ResourceError(
            f"A {_gb(memory)} GB limit is more than this Docker host can give safely: it has {_gb(host['total'])} GB "
            f"and Phonos keeps {_gb(host['total'] - cap)} GB for the system, so at most {_gb(cap)} GB.")
    if model:
        used = committed_bytes(exclude=[name] if name else [])
        if used + memory > cap:
            raise ResourceError(
                f"Running model containers already reserve {_gb(used)} GB of the {_gb(cap)} GB Phonos allows on "
                f"this host; this one needs {_gb(memory)} GB more. Stop another model first.")


def harden_existing() -> List[Dict[str, Any]]:
    """Fix guarded containers created without protection (older Phonos versions). Returns what changed."""
    host = host_memory()
    cap = safe_cap(host["total"])
    changed = []
    for c in guarded_containers(running_only=False):
        name = ((c.get("Names") or ["?"])[0]).lstrip("/")
        try:
            info = _api().json("GET", f"/containers/{c['Id']}/json", timeout=10) or {}
        except Exception:  # noqa: BLE001
            continue
        hc = info.get("HostConfig") or {}
        update: Dict[str, Any] = {}
        notes = []
        memory = int(hc.get("Memory") or 0)
        if cap and (memory == 0 or memory > cap):
            memory = cap
            update.update(Memory=memory, MemorySwap=memory)
            notes.append(f"memory limit {_gb(memory)} GB")
        elif memory and int(hc.get("MemorySwap") or 0) != memory:
            update.update(Memory=memory, MemorySwap=memory)
            notes.append("no extra swap")
        if not update:
            continue
        try:
            _api().json("POST", f"/containers/{c['Id']}/update", body=update, timeout=20)
        except Exception as exc:  # noqa: BLE001 - e.g. usage already above the new limit
            if "Memory" in update and (info.get("State") or {}).get("Running"):
                stop(c["Id"], name, f"could not apply a safe memory limit ({exc}); stopped instead")
                try:
                    _api().json("POST", f"/containers/{c['Id']}/update", body=update, timeout=20)
                except Exception:  # noqa: BLE001
                    pass
            continue
        changed.append(record("hardened", name, ", ".join(notes)))
    return changed


def stop(cid: str, name: str, reason: str) -> None:
    try:
        _api().json("POST", f"/containers/{cid}/update", body={"RestartPolicy": {"Name": "no"}}, timeout=20)
    except Exception:  # noqa: BLE001
        pass
    try:
        _api().json("POST", f"/containers/{cid}/stop", params={"t": "10"}, timeout=40)
    except Exception as exc:  # noqa: BLE001
        reason += f" (stop failed: {exc})"
    record("stopped", name, reason)


def read_meminfo(path: str = "/proc/meminfo") -> Dict[str, int]:
    """``{"total": bytes, "available": bytes}`` of the machine Phonos runs on, or ``{}``."""
    out: Dict[str, int] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    out["total" if key == "MemTotal" else "available"] = int(rest.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        return {}
    return out if "total" in out and "available" in out else {}


def _usage(cid: str) -> int:
    try:
        stats = _api().json("GET", f"/containers/{cid}/stats", params={"stream": "false"}, timeout=15) or {}
    except Exception:  # noqa: BLE001
        return 0
    mem = stats.get("memory_stats") or {}
    cache = int((mem.get("stats") or {}).get("inactive_file") or 0)
    return max(0, int(mem.get("usage") or 0) - cache)


def watchdog_tick(meminfo: Optional[Callable[[], Dict[str, int]]] = None) -> List[Dict[str, Any]]:
    """One watchdog pass: stop crash-looping models, and under memory pressure the biggest guarded container."""
    events = []
    running = guarded_containers()
    for c in running:
        labels = c.get("Labels") or {}
        if not _is_model(labels):
            continue
        try:
            info = _api().json("GET", f"/containers/{c['Id']}/json", timeout=10) or {}
        except Exception:  # noqa: BLE001
            continue
        restarts = int(info.get("RestartCount") or 0)
        policy = ((info.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name") or "no"
        if restarts >= CRASH_LOOP_RESTARTS and policy != "no":
            name = ((c.get("Names") or ["?"])[0]).lstrip("/")
            stop(c["Id"], name, f"restarted {restarts} times (crash loop); stopped and set to not restart")
            events.append(EVENTS[0])
    mem = (meminfo or read_meminfo)()
    if not mem:
        return events
    floor = max(LOW_MEMORY_MIN, int(mem["total"] * LOW_MEMORY_FRACTION))
    if mem["available"] >= floor:
        return events
    candidates = [(c, _usage(c["Id"])) for c in guarded_containers()]
    candidates = [item for item in candidates if item[1] > 0]
    if not candidates:
        return events
    victim, used = max(candidates, key=lambda item: item[1])
    name = ((victim.get("Names") or ["?"])[0]).lstrip("/")
    stop(victim["Id"], name, f"the machine was low on memory ({_gb(mem['available'])} GB free of "
                              f"{_gb(mem['total'])} GB); this container used {_gb(used)} GB")
    events.append(EVENTS[0])
    return events


def watch_forever() -> None:
    """The watchdog loop (``autostart.start_in_background`` runs it after the startup pass)."""
    while True:
        time.sleep(WATCHDOG_INTERVAL_S)
        try:
            watchdog_tick()
        except Exception:  # noqa: BLE001
            logger.exception("Resource guard: watchdog pass failed")


def status() -> Dict[str, Any]:
    host = host_memory()
    cap = safe_cap(host["total"])
    return {"enabled": enabled(), "host_memory": host["total"], "ncpu": host["ncpu"], "cap": cap,
            "reserve": (host["total"] - cap) if cap else 0, "committed": committed_bytes() if cap else 0,
            "machine": read_meminfo(), "events": list(EVENTS)}
