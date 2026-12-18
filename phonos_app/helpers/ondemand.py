"""On-demand model containers (owner 2026-12-12): "all, even non-online models get listed, and a container gets started
when a job gets submitted; build a setting for which model this applies, where the container gets started, timeout etc."

Per model the admin sets (Server Settings → Model Library → On-demand models):
* ``target``           where the container runs: ``local`` (this server), a paired Remote Worker / cloud GPU target id,
                       or ``fyrefly-cloud`` (FyreFly Cloud GPU, "dynamic" mode of backend_router);
* ``idle_minutes``     stop the container this long after its last job (FyreFly: the relay's idle time applies);
* ``start_timeout_min`` how long a job waits for the container to start (or build) before it fails;
* ``deploy_if_missing`` build/pull the model on the target when it was never deployed there (can take long).

An on-demand model is always listed as available. When a job for it runs on this server (helpers/inprocess_runner), the
runner first calls :func:`ensure_started`, which starts the stopped container (or deploys it) and waits until it
answers. :func:`tick` (every minute) stops on-demand containers that have been idle for their idle time. Containers
that are not on-demand are never started or stopped here.
"""
from __future__ import annotations

import logging
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

SETTINGS_KEY = "model_ondemand"
ACTIVITY_KEY = "model_ondemand_activity"
LEASE_TTL_S = 6 * 3600
DEFAULTS = {"idle_minutes": 15, "start_timeout_min": 20, "deploy_if_missing": False}
_LOCK = threading.RLock()
_STARTING: Dict[str, threading.Lock] = {}


def _rw():
    from . import remote_workers as rw

    return rw


def _now() -> float:
    return time.time()


# --------------------------------------------------------------------------- settings
def settings(db) -> Dict[str, Any]:
    raw = _rw()._get(db, SETTINGS_KEY, {})  # noqa: SLF001
    models = {}
    for mid, v in (raw.get("models") or {}).items():
        if isinstance(v, dict) and v.get("target"):
            entry = {"target": str(v["target"]),
                     "idle_minutes": int(v.get("idle_minutes") or raw.get("default_idle_minutes") or DEFAULTS["idle_minutes"]),
                     "start_timeout_min": int(v.get("start_timeout_min") or DEFAULTS["start_timeout_min"]),
                     "deploy_if_missing": bool(v.get("deploy_if_missing", DEFAULTS["deploy_if_missing"]))}
            if "use_gpu" in v and v["use_gpu"] is not None:
                entry["use_gpu"] = bool(v["use_gpu"])
            models[mid] = entry
    return {"models": models, "default_idle_minutes": int(raw.get("default_idle_minutes") or DEFAULTS["idle_minutes"])}


def _targets(db) -> Dict[str, Dict[str, Any]]:
    from . import model_deploy as dep

    out = {"local": {"id": "local", "name": "This server"}}
    for t in dep._get_json(db, "model_targets", []) or []:  # noqa: SLF001
        if isinstance(t, dict) and t.get("id"):
            out[t["id"]] = t
    try:
        from . import fyrefly_cloud_client as fcc

        if fcc.connected(db):
            out[fcc.TARGET_ID] = {"id": fcc.TARGET_ID, "name": "FyreFly Cloud GPU"}
    except Exception:  # noqa: BLE001
        pass
    return out


def save_settings(db, patch: Dict[str, Any]) -> Dict[str, Any]:
    """patch: {"default_idle_minutes": N, "models": {mid: {...} | None}} — only the models named change."""
    from .model_catalog import CATALOG_BY_ID

    raw = _rw()._get(db, SETTINGS_KEY, {})  # noqa: SLF001
    raw.setdefault("models", {})
    if "default_idle_minutes" in patch:
        n = _int(patch["default_idle_minutes"], 1, 1440, "The idle time")
        raw["default_idle_minutes"] = n
    targets = _targets(db)
    touched = set((patch.get("models") or {}).keys())
    for mid, v in (patch.get("models") or {}).items():
        m = CATALOG_BY_ID.get(mid)
        if not m:
            raise ValueError(f"Unknown model: {mid}")
        if not v or not v.get("target"):
            raw["models"].pop(mid, None)
            continue
        if v["target"] not in targets:
            raise ValueError(f"Unknown target for {mid}: {v['target']}")
        if not m.get("deployable") and v["target"] != "fyrefly-cloud":
            raise ValueError(f"{m.get('name') or mid} cannot run in a container here.")
        rec = {"target": v["target"],
               "idle_minutes": _int(v.get("idle_minutes") or raw.get("default_idle_minutes") or 15, 1, 1440, "The idle time"),
               "start_timeout_min": _int(v.get("start_timeout_min") or 20, 1, 180, "The start timeout"),
               "deploy_if_missing": bool(v.get("deploy_if_missing"))}
        if "use_gpu" in v and v["use_gpu"] is not None:
            rec["use_gpu"] = bool(v["use_gpu"])
        raw["models"][mid] = rec
    _rw()._set(db, SETTINGS_KEY, raw)  # noqa: SLF001
    _sync_fyrefly(db, touched=touched)
    return settings(db)


def _int(v: Any, lo: int, hi: int, label: str) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a number of minutes.") from None
    if not lo <= n <= hi:
        raise ValueError(f"{label} must be between {lo} and {hi} minutes.")
    return n


def _sync_fyrefly(db, touched: Optional[set] = None) -> None:
    """FyreFly Cloud as the on-demand target = backend_router's "dynamic" mode (GPU boots on a submitted job).

    When ``touched`` is given (the models explicitly modified in ``save_settings``), only those models may be
    switched off in ``backend_router`` so untouched auto-dynamic models from ``backend_router.boot_on_job()``
    are never clobbered.
    """
    try:
        from . import backend_router as br
        from . import fyrefly_cloud_client as fcc

        st = settings(db)["models"]
        br_st = br.settings(db)["fyrefly"]
        patch = {}
        ended_holds = []
        for mid, v in st.items():
            # The admin's "start when a job is submitted" wins over an older "deployed" mode, which boots a GPU
            # at once and keeps it (owner 2026-12-13: Nebius booted although "on submitted job" was selected).
            old = (br_st.get(mid) or {}).get("mode")
            if v["target"] == fcc.TARGET_ID and old != "dynamic":
                patch[mid] = {"mode": "dynamic"}
                if old == "deployed":
                    ended_holds.append(mid)
        for mid, v in br_st.items():
            if touched is not None and mid not in touched:
                continue
            if v.get("mode") == "dynamic" and (st.get(mid) or {}).get("target") != fcc.TARGET_ID:
                patch[mid] = {"mode": "off"}
        if patch:
            br.save_settings(db, {"fyrefly": patch})
            br.apply(db)
        for mid in ended_holds:
            try:
                fcc.relay_json(db, f"/api/cloud/v1/models/{mid}/hold", "DELETE")
            except RuntimeError:
                pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("On-demand: FyreFly routing not updated: %s", exc)


def config_for(db, model_type: Optional[str]) -> Optional[Dict[str, Any]]:
    """The on-demand setting for a job's model (``type-9`` or ``boltz2``), with its catalog id, or None."""
    from .inprocess_runner import catalog_id

    mid = catalog_id(model_type)
    if not mid:
        return None
    cfg = settings(db)["models"].get(mid)
    return dict(cfg, model_id=mid) if cfg else None


def on_demand_ids(db) -> Dict[str, Dict[str, Any]]:
    """{catalog id or built-in id: config} for every on-demand model (for the model lists)."""
    from .model_catalog import CATALOG_BY_ID

    out = {}
    for mid, cfg in settings(db)["models"].items():
        for i in [mid] + list((CATALOG_BY_ID.get(mid) or {}).get("builtin_ids") or []):
            out[i] = dict(cfg, model_id=mid)
    return out


# --------------------------------------------------------------------------- state, start, stop
def state(db, mid: str, deps: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    """running / stopped / deploying / missing / cloud."""
    from . import model_deploy as dep

    cfg = settings(db)["models"].get(mid) or {}
    if cfg.get("target") == "fyrefly-cloud":
        return "cloud"
    if dep.active_job_for(mid):
        return "deploying"
    records = deps if deps is not None else dep.list_deployments(db)
    d = (records or {}).get(mid) or {}
    if not d or d.get("status") in ("failed", "missing") or (cfg.get("target") and d.get("target") != cfg.get("target")):
        return "missing"
    if d.get("status") == "running" and d.get("live_state") not in ("exited", "stopped", "dead"):
        return "running"
    return "stopped"


def _touch(db, mid: str) -> None:
    """Refresh the idle clock: a container that is starting/loading must never look idle to tick()."""
    try:
        note(db, mid, "ready")
    except Exception as exc:  # noqa: BLE001 - an activity write must not abort the start
        logger.warning("On-demand: could not update activity for %s: %s", mid, exc)


def _iso_ts(value: Any) -> float:
    try:
        from datetime import datetime

        text = str(value or "").strip()
        if not text:
            return 0.0
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _answers(url: str, timeout: float = 3.0) -> bool:
    """The model server accepts connections (and its ready probe, if it has one, says ready)."""
    p = urlparse(url or "")
    if not p.hostname:
        return False
    try:
        with socket.create_connection((p.hostname, p.port or (443 if p.scheme == "https" else 80)), timeout=timeout):
            pass
    except OSError:
        return False
    base = f"{p.scheme}://{p.netloc}"
    try:
        with urllib.request.urlopen(base + "/v1/health/ready", timeout=timeout) as r:
            return r.status < 400
    except urllib.error.HTTPError as exc:
        return exc.code == 404  # no ready probe: an open port is all we can check
    except Exception:  # noqa: BLE001
        return False


def _evict_one_idle(db, target_id: str, exclude_mid: str) -> Optional[str]:
    """Stop the least-recently-used idle on-demand container on ``target_id`` to free memory budget."""
    from . import model_deploy as dep

    now = _now()
    st = settings(db)["models"]
    deps = dep.list_deployments(db)
    act = _rw()._get(db, ACTIVITY_KEY, {}) or {}  # noqa: SLF001
    candidates = []
    for omid, ocfg in st.items():
        if omid == exclude_mid or ocfg.get("target") != target_id:
            continue
        lock = _STARTING.get(omid)
        if lock is not None and lock.locked():
            continue  # another container is still starting: never evict it before it is up
        od = deps.get(omid) or {}
        if od.get("target") != target_id or od.get("status") != "running":
            continue
        if od.get("live_state") in ("exited", "stopped", "dead"):
            continue
        a = act.get(omid) or {}
        if _live_running(a, now) > 0:
            continue
        candidates.append((float(a.get("last") or 0.0), omid))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    victim = candidates[0][1]
    try:
        dep.container_action(db, victim, "stop")
        logger.info("On-demand: evicted idle container %s on %s to free memory for %s", victim, target_id, exclude_mid)
        return victim
    except Exception as exc:  # noqa: BLE001
        logger.warning("On-demand: failed to evict idle container %s: %s", victim, exc)
        return None


def _is_memory_budget_error(exc: Exception) -> bool:
    try:
        from . import resource_guard

        if isinstance(exc, resource_guard.ResourceError):
            return True
    except Exception:  # noqa: BLE001
        pass
    msg = str(exc).lower()
    return "already reserve" in msg or "stop another model first" in msg


def ensure_started(app, db, mid: str, progress: Optional[Callable[[str], None]] = None) -> str:
    """Start (or deploy) the on-demand container of ``mid`` and wait until it answers. Returns its URL ("" for
    FyreFly Cloud, whose forwarder waits for the GPU by itself). Raises RuntimeError with a message for the job."""
    from . import model_deploy as dep

    cfg = settings(db)["models"].get(mid)
    if not cfg:
        raise RuntimeError("This model is not set to start on demand.")
    say = progress or (lambda _m: None)
    if cfg["target"] == "fyrefly-cloud":
        try:
            from . import fyrefly_cloud_client as fcc

            fcc.prewarm(db, mid)
        except Exception:  # noqa: BLE001
            pass
        return ""
    lock = _STARTING.setdefault(mid, threading.Lock())
    with lock:  # one start per model; parallel jobs wait for the same container
        deadline = _now() + cfg["start_timeout_min"] * 60
        # The deployment record can be stale (e.g. a stop timed out although Docker stopped the
        # container). Reconcile before deciding whether to start it, and refresh the idle clock so
        # tick() cannot stop the container while we are bringing it up.
        _touch(db, mid)
        deps = None
        try:
            deps = dep.reconcile_deployments(db)
        except Exception as exc:  # noqa: BLE001
            logger.warning("On-demand: refreshing %s before start failed: %s", mid, exc)
        st = state(db, mid, deps=deps if isinstance(deps, dict) else None)
        if st == "missing":
            if not cfg["deploy_if_missing"]:
                raise RuntimeError("The model's container is not deployed on its on-demand target. Deploy it in the "
                                   "Model Library or allow \"build if missing\" in its on-demand setting.")
            say("Building the model container on demand (first time; this can take a while)…")
            try:
                dep.start_deploy(app, db, mid, cfg["target"], expose_lan=cfg["target"] != "local" and
                                 (_targets(db).get(cfg["target"]) or {}).get("kind") not in ("worker",),
                                 use_gpu=cfg.get("use_gpu"), port=None, actor_id=None, reuse_existing=True)
            except ValueError as exc:
                raise RuntimeError(f"Could not build the model container: {exc}") from None
        elif st == "stopped":
            say("Starting the model container (on demand)…")
            for _evict_try in range(9):
                try:
                    dep.container_action(db, mid, "start")
                    break
                except Exception as exc:  # noqa: BLE001
                    if _is_memory_budget_error(exc) and _evict_one_idle(db, cfg["target"], mid):
                        continue
                    raise RuntimeError(f"Could not start the model container: {exc}") from None
        if cfg["target"] != "local":
            try:
                from . import remote_links

                remote_links.ensure(db)
            except Exception:  # noqa: BLE001
                pass
        last_note = 0.0
        last_touch = _now()
        restarts = 0
        while _now() < deadline:
            try:
                recs = dep.reconcile_deployments(db)
            except Exception as exc:  # noqa: BLE001
                logger.warning("On-demand: refreshing %s failed: %s", mid, exc)
                recs = None
            d = ((recs or {}).get(mid) if isinstance(recs, dict) else None) or dep.list_deployments(db).get(mid) or {}
            if dep.active_job_for(mid):
                pass  # a deploy job is still building/starting it
            elif d.get("status") == "running" and d.get("url") and _answers(d["url"]):
                note(db, mid, "ready")
                return d["url"]
            elif d.get("status") in ("failed", "missing"):
                raise RuntimeError("The model container did not come up: " + (d.get("error") or "see the Model Library."))
            elif d.get("status") == "stopped":
                if restarts >= 1:
                    raise RuntimeError("The model container stopped before it was ready. Check its logs in the Model Library.")
                restarts += 1
                try:
                    for _evict_try in range(9):
                        try:
                            dep.container_action(db, mid, "start")
                            break
                        except Exception as exc:  # noqa: BLE001
                            if _is_memory_budget_error(exc) and _evict_one_idle(db, cfg["target"], mid):
                                continue
                            raise RuntimeError(f"Could not start the model container: {exc}") from None
                except RuntimeError:
                    raise
                _touch(db, mid)
                last_touch = _now()
            if _now() - last_touch > 20:
                _touch(db, mid)
                last_touch = _now()
            if _now() - last_note > 60:
                say("Waiting for the model container to be ready…")
                last_note = _now()
            time.sleep(3)
        raise RuntimeError(f"The model container was not ready within {cfg['start_timeout_min']} minutes.")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _lease_alive(entry: Any, now: float) -> bool:
    if not isinstance(entry, dict):
        return False
    started = float(entry.get("started") or 0)
    if started and now - started >= LEASE_TTL_S:
        return False
    owner = entry.get("owner")
    if owner:
        try:
            from . import process_claims

            return process_claims.owner_alive(str(owner))
        except Exception:  # noqa: BLE001
            pass
    pid = int(entry.get("pid") or 0)
    if pid:
        return _pid_alive(pid)
    return True


def _prune_leases(a: Dict[str, Any], now: float) -> Dict[str, Dict[str, Any]]:
    raw = a.get("leases")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if _lease_alive(v, now)}


def _live_running(a: Dict[str, Any], now: float) -> int:
    if not isinstance(a, dict):
        return 0
    if isinstance(a.get("leases"), dict):
        return len(_prune_leases(a, now))
    last = float(a.get("last") or 0)
    if last and now - last >= LEASE_TTL_S:
        return 0
    return max(0, int(a.get("running") or 0))


def note(db, mid: str, what: str, lease_id: Optional[str] = None) -> Optional[str]:
    """Activity for the idle timer: 'start' / 'end' of a job, 'ready' after a start.

    Tracks per-job leases with PID/owner metadata while keeping the ``running`` integer in sync for UI/tests.
    Skips incrementing ``running`` for ``fyrefly-cloud`` targets (managed by ``cloud_pool``).
    """
    with _LOCK:
        target = (settings(db)["models"].get(mid) or {}).get("target")
        if target == "fyrefly-cloud" and what in ("start", "end"):
            return None
        now = _now()
        act = _rw()._get(db, ACTIVITY_KEY, {}) or {}  # noqa: SLF001
        a = dict(act.get(mid) or {"running": 0})
        has_leases = isinstance(a.get("leases"), dict)
        leases = _prune_leases(a, now) if has_leases else {}
        out_lease: Optional[str] = None
        if what == "start":
            try:
                from . import process_claims

                owner = process_claims.owner_token()
            except Exception:  # noqa: BLE001
                owner = ""
            out_lease = lease_id or secrets.token_hex(6)
            leases[out_lease] = {"started": now, "pid": os.getpid(), **({"owner": owner} if owner else {})}
            a["leases"] = leases
            a["running"] = len(leases)
        elif what == "end":
            if has_leases:
                if lease_id and lease_id in leases:
                    leases.pop(lease_id, None)
                elif leases:
                    oldest = min(leases, key=lambda k: float(leases[k].get("started") or 0))
                    leases.pop(oldest, None)
                a["leases"] = leases
                a["running"] = len(leases)
            else:
                a["running"] = max(0, int(a.get("running") or 0) - 1)
        elif has_leases:
            a["leases"] = leases
            a["running"] = len(leases)
        a["last"] = now
        act[mid] = a
        _rw()._set(db, ACTIVITY_KEY, act)  # noqa: SLF001
        return out_lease


def reconcile_on_startup(db) -> List[str]:
    """Clear orphaned ``running`` counts (dead PIDs, legacy counters, leaked fyrefly-cloud counts) at startup."""
    cleaned: List[str] = []
    with _LOCK:
        act = _rw()._get(db, ACTIVITY_KEY, {}) or {}  # noqa: SLF001
        if not isinstance(act, dict) or not act:
            return []
        st = settings(db)["models"]
        now = _now()
        changed = False
        for mid, raw in list(act.items()):
            if not isinstance(raw, dict):
                continue
            a = dict(raw)
            before_running = int(a.get("running") or 0)
            before_leases = a.get("leases") if isinstance(a.get("leases"), dict) else None
            if (st.get(mid) or {}).get("target") == "fyrefly-cloud":
                if before_running > 0 or before_leases:
                    a["running"] = 0
                    a["leases"] = {}
                    act[mid] = a
                    cleaned.append(mid)
                    changed = True
                continue
            if isinstance(before_leases, dict):
                live = _prune_leases(a, now)
                if len(live) != len(before_leases) or before_running != len(live):
                    a["leases"] = live
                    a["running"] = len(live)
                    act[mid] = a
                    cleaned.append(mid)
                    changed = True
            elif before_running > 0:
                # Legacy entry without lease/PID metadata: previous process died on restart.
                a["running"] = 0
                a["leases"] = {}
                act[mid] = a
                cleaned.append(mid)
                changed = True
        if changed:
            _rw()._set(db, ACTIVITY_KEY, act)  # noqa: SLF001
            logger.info("On-demand startup reconcile cleared orphaned activity for: %s", ", ".join(sorted(cleaned)))
    return sorted(cleaned)


def tick(app) -> list:
    """Stop on-demand containers idle longer than their idle time. Returns the models stopped."""
    from . import model_deploy as dep
    from .database import get_db

    stopped = []
    with app.app_context():
        db = get_db()
        st = settings(db)["models"]
        if not st:
            return []
        act = _rw()._get(db, ACTIVITY_KEY, {}) or {}  # noqa: SLF001
        now = _now()
        act_changed = False
        for mid, cfg in st.items():
            if cfg["target"] == "fyrefly-cloud":
                continue
            start_lock = _STARTING.get(mid)
            if start_lock is not None and start_lock.locked():
                continue  # ensure_started() is bringing this container up: never stop it mid-start
            if state(db, mid) != "running":
                continue
            d = dep.list_deployments(db).get(mid) or {}
            if d.get("target_unreachable"):
                continue  # do not queue stop requests against an unreachable host every minute
            a = act.get(mid) or {}
            if isinstance(a.get("leases"), dict):
                live = _prune_leases(a, now)
                if len(live) != len(a["leases"]) or int(a.get("running") or 0) != len(live):
                    a = dict(a, leases=live, running=len(live))
                    act[mid] = a
                    act_changed = True
            last = float(a.get("last") or 0)
            if _live_running(a, now) > 0:
                continue  # a live job is using it (dead PIDs and >6h leases self-heal above)
            started_at = _iso_ts(d.get("updated_at"))
            if not last or (started_at and started_at > last):
                # First sight of a newly started/running container (or the deployment record was just
                # updated): start its idle clock now, never stop it because of stale activity.
                note(db, mid, "ready")
                continue
            if now - last >= cfg["idle_minutes"] * 60:
                try:
                    dep.container_action(db, mid, "stop")
                    stopped.append(mid)
                    logger.info("On-demand: stopped %s after %s idle minutes", mid, cfg["idle_minutes"])
                except Exception as exc:  # noqa: BLE001
                    logger.warning("On-demand: stopping %s failed: %s", mid, exc)
                    # A timed-out stop may have stopped the container anyway; reconcile so the next
                    # tick sees the real Docker state instead of retrying the stop forever.
                    try:
                        dep.reconcile_deployments(db)
                    except Exception:  # noqa: BLE001
                        pass
        if act_changed:
            with _LOCK:
                _rw()._set(db, ACTIVITY_KEY, act)  # noqa: SLF001
    return stopped


def _target_label(targets: Dict[str, Dict[str, Any]], target_id: str) -> str:
    if target_id == "fyrefly-cloud":
        return "FyreFly Cloud GPU"
    t = targets.get(target_id) or {}
    return t.get("name") or target_id or ""


def waiting_overview(db) -> Dict[str, Any]:
    """Models that are waiting for their first job, for the Containers page matrix.

    Covers every on-demand model (its container starts when a job is submitted, on this server, a paired
    Remote Worker or a Cloud GPU VM) and every FyreFly Cloud model in "dynamic" mode, whose GPU/VM boots only
    on a job. ``state``: asleep (built, stopped), not_built (deploy_if_missing builds it on the first job),
    starting (a deploy is running now), awake (running, auto-stop after idle) or cloud (GPU/VM boots on a job)."""
    from . import model_deploy as dep
    from .model_catalog import CATALOG_BY_ID

    st = settings(db)
    targets = _targets(db)
    deps = dep.list_deployments(db)
    act = _rw()._get(db, ACTIVITY_KEY, {}) or {}  # noqa: SLF001
    now = _now()
    rows: List[Dict[str, Any]] = []
    seen = set()

    def add(mid: str, cfg: Optional[Dict[str, Any]], dynamic: bool = False) -> None:
        if mid in seen:
            return
        seen.add(mid)
        m = CATALOG_BY_ID.get(mid) or {}
        d = deps.get(mid) or {}
        a = act.get(mid) or {}
        s_cloud = bool(dynamic or (cfg or {}).get("target") == "fyrefly-cloud")
        if s_cloud:
            s = "cloud"
        else:
            raw = state(db, mid)
            s = {"stopped": "asleep", "missing": "not_built", "deploying": "starting", "running": "awake"}.get(raw, raw)
        idle = int((cfg or {}).get("idle_minutes") or st["default_idle_minutes"]) if cfg else None
        next_stop_min = None
        if s == "awake" and idle:
            last = float(a.get("last") or 0)
            if last:
                next_stop_min = max(0, int((last + idle * 60 - now + 59) // 60))
        target_id = (cfg or {}).get("target") or ("fyrefly-cloud" if s_cloud else (d.get("target") or "local"))
        t = targets.get(target_id) or {}
        kind = t.get("kind") or ("fyrefly_cloud" if target_id == "fyrefly-cloud" else ("local" if target_id == "local" else ""))
        rows.append({
            "id": mid, "name": m.get("name") or mid, "target": target_id,
            "target_name": _target_label(targets, target_id), "target_kind": kind,
            "state": s, "how": "gpu" if s == "cloud" else "container",
            "on_demand": bool(cfg), "idle_minutes": idle,
            "start_timeout_min": (cfg or {}).get("start_timeout_min"),
            "deploy_if_missing": bool((cfg or {}).get("deploy_if_missing")),
            "last_used": a.get("last"), "running_jobs": _live_running(a, now),
            "next_stop_min": next_stop_min,
            "built": bool(d) and d.get("status") not in ("failed", "missing"),
            "deployment": {k: d.get(k) for k in ("status", "live_state", "container", "port", "url", "error", "updated_at")},
            "disk_gb": m.get("disk_gb"), "gpu": m.get("gpu"),
        })

    for mid, cfg in st["models"].items():
        add(mid, cfg)
    try:
        from . import backend_router as br

        for mid, v in br.settings(db)["fyrefly"].items():
            if v.get("mode") == "dynamic":
                add(mid, st["models"].get(mid), dynamic=True)
    except Exception as exc:  # noqa: BLE001 - the matrix must load even without FyreFly routing
        logger.warning("On-demand: FyreFly routing not readable: %s", exc)
    rows.sort(key=lambda r: (r["state"] != "awake", r["state"] != "starting", r["name"].lower()))
    counts = {"total": len(rows), "waiting": sum(1 for r in rows if r["state"] in ("asleep", "not_built", "cloud")),
              "starting": sum(1 for r in rows if r["state"] == "starting"),
              "awake": sum(1 for r in rows if r["state"] == "awake")}
    return {"models": rows, "counts": counts}


def overview(db) -> Dict[str, Any]:
    """Every deployable model with its on-demand setting and container state (admin UI)."""
    from . import model_deploy as dep
    from .model_catalog import CATALOG_BY_ID

    st = settings(db)
    deps = dep.list_deployments(db)
    act = _rw()._get(db, ACTIVITY_KEY, {}) or {}  # noqa: SLF001
    now = _now()
    rows = []
    for mid, m in sorted(CATALOG_BY_ID.items(), key=lambda kv: (kv[1].get("name") or kv[0]).lower()):
        if not m.get("deployable"):
            continue
        d = deps.get(mid) or {}
        cfg = st["models"].get(mid)
        rows.append({"id": mid, "name": m.get("name") or mid, "on_demand": cfg,
                     "deployed_on": d.get("target") if d else None, "state": state(db, mid) if cfg else (
                         "running" if d.get("status") == "running" else (d.get("status") or "not deployed")),
                     "last_used": (act.get(mid) or {}).get("last"), "running_jobs": _live_running(act.get(mid) or {}, now),
                     "disk_gb": m.get("disk_gb"), "gpu": m.get("gpu")})
    return {"models": rows, "targets": [{"id": t["id"], "name": t.get("name") or t["id"]} for t in _targets(db).values()],
            "default_idle_minutes": st["default_idle_minutes"], "waiting": waiting_overview(db)}


def mark_available(db, models: list) -> list:
    """In model lists: on-demand models are available even while their container is stopped."""
    try:
        od = on_demand_ids(db)
    except Exception:  # noqa: BLE001
        return models
    if not od:
        return models
    names = {"local": "this server", "fyrefly-cloud": "FyreFly Cloud GPU"}
    for m in models:
        if isinstance(m, dict) and m.get("id") in od and not m.get("retired"):
            cfg = od[m["id"]]
            m["available"] = True
            m["is_active"] = True
            m["greyed_out"] = False
            m["on_demand"] = {"target": cfg["target"], "where": names.get(cfg["target"], "a remote worker"),
                              "idle_minutes": cfg["idle_minutes"]}
    return models
