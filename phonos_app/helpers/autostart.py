"""Explicit start: nothing Phonos owns runs unless someone started it or put it in autostart.

Rules
-----
* Docker never starts a Phonos container by itself: every container Phonos creates has restart policy
  ``no`` (databases, model servers, the Copilot sandbox and browser, Phonos Shell).  After a reboot nothing
  of Phonos runs until Phonos is started.
* **Autostart** is an explicit, per-container choice stored here (``<data dir>/autostart.json``) and,
  for Model Library deployments, in the deployment record.  When Phonos starts it starts those
  containers, and only those (memory guard permitting).  Phonos' own Redis is part of Phonos and is
  started by ``redis_bootstrap`` when Phonos starts.
* Nothing is deployed, built or downloaded automatically: the launcher never re-deploys a missing model,
  and the Copilot sandbox and browser images are built only when an admin presses *Prepare*.
* The Copilot sandbox and browser containers serve a running Phonos only: they are stopped when Phonos
  exits (and leftovers when it starts) and started again on demand.
* Containers made by older versions are migrated on the first start: Docker's ``always`` /
  ``unless-stopped`` becomes ``no``.  Databases that had it stay in autostart (now started by Phonos);
  model servers, sandboxes, the browser and shells do not.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

_LOCK = threading.RLock()
OWN_LABELS = ("phonos.managed", "phonos.model", "phonos.sandbox", "phonos.browser", "phonos.voice", "phonos.shell")
# Kinds that keep their old Docker autostart as a Phonos autostart when migrated.
KEEP_ON_MIGRATION = ("database", "notebook")


def _path() -> str:
    base = os.environ.get("PHONOS_DATA_DIR")
    if not base:
        try:
            from production.config import PROJECT_ROOT

            base = os.path.join(PROJECT_ROOT, ".data")
        except Exception:  # noqa: BLE001
            base = os.path.join(os.getcwd(), ".data")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "autostart.json")


def _load() -> Dict[str, Any]:
    try:
        with open(_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: Dict[str, Any]) -> None:
    path = _path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def enabled(name: str) -> bool:
    return bool(((_load().get("containers") or {}).get(str(name).lstrip("/")) or {}).get("on"))


def names() -> List[str]:
    return sorted(k for k, v in (_load().get("containers") or {}).items() if (v or {}).get("on"))


def set_enabled(name: str, on: bool, actor: str = "") -> Dict[str, Any]:
    name = str(name).lstrip("/")
    with _LOCK:
        data = _load()
        rows = data.setdefault("containers", {})
        if on:
            rows[name] = {"on": True, "by": str(actor or "")[:80],
                          "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        else:
            rows.pop(name, None)
        _save(data)
    return {"name": name, "autostart": bool(on)}


def forget(name: str) -> None:
    set_enabled(name, False)


def is_own(labels: Dict[str, str]) -> bool:
    return any(labels.get(key) for key in OWN_LABELS)


def _api():
    from . import container_manager as cm

    return cm.client()


def _record(kind: str, container: str, detail: str) -> None:
    from . import resource_guard

    resource_guard.record(kind, container, detail)


def migrate_restart_policies() -> List[str]:
    """Turn Docker's own restart policies off on every Phonos container (older versions set them)."""
    changed = []
    try:
        rows = _api().json("GET", "/containers/json", params={"all": "1"}) or []
    except Exception:  # noqa: BLE001 - no Docker: nothing to migrate
        return changed
    for c in rows:
        labels = c.get("Labels") or {}
        if not is_own(labels):
            continue
        name = ((c.get("Names") or ["?"])[0]).lstrip("/")
        try:
            info = _api().json("GET", f"/containers/{c['Id']}/json", timeout=10) or {}
        except Exception:  # noqa: BLE001
            continue
        policy = ((info.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name") or "no"
        if policy == "no" or not policy:
            continue
        try:
            _api().json("POST", f"/containers/{c['Id']}/update", body={"RestartPolicy": {"Name": "no"}}, timeout=20)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not turn off Docker's restart policy on %s: %s", name, exc)
            continue
        keep = (labels.get("phonos.kind") in KEEP_ON_MIGRATION or labels.get("phonos.autostart") == "true") \
            and labels.get("phonos.core") != "true" and policy in ("always", "unless-stopped")
        if keep and not enabled(name):
            set_enabled(name, True, actor="migration")
        changed.append(name)
        _record("migrated", name, "Docker no longer starts it by itself"
                + ("; Phonos starts it when Phonos starts (autostart)" if keep else "; start it when you need it"))
    return changed


def start_local() -> List[str]:
    """Start the local containers in autostart that are not running (memory guard permitting)."""
    from . import resource_guard

    started = []
    for name in names():
        try:
            info = _api().json("GET", f"/containers/{name}/json", timeout=10) or {}
        except Exception:  # noqa: BLE001 - removed meanwhile
            continue
        if (info.get("State") or {}).get("Running"):
            continue
        labels = (info.get("Config") or {}).get("Labels") or {}
        memory = int((info.get("HostConfig") or {}).get("Memory") or 0)
        try:
            if resource_guard._is_guarded(labels) and memory:
                resource_guard.check_local(memory, name=name)
            _api().json("POST", f"/containers/{info['Id']}/start", timeout=40)
        except Exception as exc:  # noqa: BLE001
            _record("autostart_failed", name, str(exc)[:300])
            continue
        started.append(name)
        _record("autostarted", name, "started with Phonos (autostart)")
    return started


def start_models(app) -> List[str]:
    """Start Model Library deployments marked autostart (local or remote targets); never re-deploys."""
    started = []
    try:
        from . import model_deploy as dep
        from .database import get_db

        with app.app_context():
            db = get_db()
            for model_id, d in dep.reconcile_deployments(db).items():
                if not d.get("autostart") or str(d.get("status") or "").lower() != "stopped":
                    continue
                try:
                    dep.container_action(db, model_id, "start")
                    started.append(model_id)
                    _record("autostarted", f"phonos-model-{model_id}", "model server started with Phonos (autostart)")
                except Exception as exc:  # noqa: BLE001
                    _record("autostart_failed", f"phonos-model-{model_id}", str(exc)[:300])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Autostart of model servers skipped: %s", exc)
    return started


HELPER_LABELS = ("phonos.sandbox", "phonos.browser", "phonos.voice")


def stop_helpers(reason: str) -> List[str]:
    """Stop the Copilot sandbox, browser and voice containers: they only serve a running Phonos."""
    stopped = []
    try:
        rows = _api().json("GET", "/containers/json", params={"all": "0"}, timeout=5) or []
    except Exception:  # noqa: BLE001
        return stopped
    for c in rows:
        labels = c.get("Labels") or {}
        if not any(labels.get(key) for key in HELPER_LABELS):
            continue
        name = ((c.get("Names") or ["?"])[0]).lstrip("/")
        try:
            _api().json("POST", f"/containers/{c['Id']}/stop", params={"t": "3"}, timeout=10)
            stopped.append(name)
        except Exception:  # noqa: BLE001
            continue
    if stopped:
        logger.info("Stopped %s (%s)", ", ".join(stopped), reason)
    return stopped


def on_phonos_start(app=None) -> Dict[str, Any]:
    """What Phonos does with containers when it starts: migrate, harden, start the autostart list."""
    from . import resource_guard

    out: Dict[str, Any] = {"migrated": migrate_restart_policies(),
                           "helpers_stopped": stop_helpers("left over from an earlier Phonos run")}
    if resource_guard.enabled():
        try:
            out["hardened"] = [e["container"] for e in resource_guard.harden_existing()]
        except Exception:  # noqa: BLE001
            logger.exception("Resource guard: hardening failed")
    out["started"] = start_local()
    if app is not None:
        out["started_models"] = start_models(app)
    return out


_started: Dict[str, Any] = {"thread": None}


def start_in_background(app=None) -> bool:
    """Run ``on_phonos_start`` once per process, then the memory watchdog (if enabled)."""
    thread = _started.get("thread")
    if thread is not None and thread.is_alive():
        return False

    def run() -> None:
        from . import resource_guard

        try:
            on_phonos_start(app)
        except Exception:  # noqa: BLE001
            logger.exception("Container startup pass failed")
        if resource_guard.enabled():
            resource_guard.watch_forever()

    thread = threading.Thread(target=run, daemon=True, name="PhonosContainersStart")
    _started["thread"] = thread
    thread.start()
    import atexit

    atexit.register(lambda: stop_helpers("Phonos is shutting down"))
    return True


def status() -> Dict[str, Any]:
    data = _load()
    return {"containers": {k: v for k, v in (data.get("containers") or {}).items() if (v or {}).get("on")}}
