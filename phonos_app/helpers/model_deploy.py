"""Download, build, deploy and auto-detect self-hosted models (Server Settings → Model Library).

* Deploy targets: "This server" (local Docker) or any Docker host on the LAN
  (``ssh://user@192.168.1.20`` — uses the SSH keys of the account running Phonos —
  or ``tcp://192.168.1.20:2375``), or a paired Local Remote Worker (``phonos_local_worker.py``,
  target ``kind: "worker"``) reached over mutual TLS — see ``remote_workers``.
* Deploying = ``docker build`` of the Phonos recipe in ``deploy/models/<id>`` (the build
  context is streamed to the target, so remote hosts need nothing pre-installed except
  Docker) + ``docker run`` with a persistent weights cache volume. Weights download on
  the container's first start.
* Each deployment has an "expose to LAN" flag: off binds the container to 127.0.0.1 on
  its host (only usable for the local target), on binds 0.0.0.0.
* When healthy, the built-in Phonos model is pointed at the container
  (``phonos_model_endpoint_overrides``) — applies to the next job or direct run; only separate GPU worker
  processes (which read it once at start) need a restart.
* Auto-detection probes every known host for running model servers (Phonos containers or
  NVIDIA NIM containers expose the same ``/v1/health/ready``).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .model_catalog import (
    CATALOG,
    CATALOG_BY_ID,
    CONTAINER_PORT,
    HEALTH_PATH,
    RUN_SPECS,
    docker_info,
    recipe_dockerfile,
    recipes_root,
)

logger = logging.getLogger(__name__)

# tcp://host:port also takes a bracketed IPv6 literal (tcp://[fd00::5]:2375): its colons used to fail the match.
_DOCKER_HOST_RE = re.compile(
    r"^(ssh://[A-Za-z0-9._-]+@[A-Za-z0-9.\-:\[\]]+|tcp://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.\-]+):\d{2,5})$")
_ADDR_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]{1,253}$")
LOCAL_TARGET = {"id": "local", "name": "This server", "docker_host": "", "address": "127.0.0.1"}

_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
# Deployment records live in one JSON setting. Every read-modify-write of it takes this lock, so two
# deploys finishing together (or the Model Library page reconciling while one finishes) cannot
# overwrite each other's record.
_STORE_LOCK = threading.RLock()
# The docker build/run process a deploy job is waiting on, so removing the model can stop it.
_PROCS: Dict[str, subprocess.Popen] = {}


class DeployCancelled(Exception):
    """The model was removed while its deploy job was still running."""


def _cancelled(job_id: str) -> bool:
    with _JOBS_LOCK:
        return bool((_JOBS.get(job_id) or {}).get("cancelled"))


def _check_cancelled(job_id: str) -> None:
    if _cancelled(job_id):
        raise DeployCancelled()


def cancel_deploy(model_id: str) -> Optional[str]:
    """Stop the running deploy job of ``model_id`` (when the model is removed): it must not go on to
    create the container or write a deployment record afterwards. Returns the job id, or None."""
    with _JOBS_LOCK:
        job = next((j for j in _JOBS.values()
                    if j.get("model_id") == model_id and j.get("state") in ("queued", "running")), None)
        if not job:
            return None
        job["cancelled"] = True
        proc = _PROCS.get(job["id"])
    if proc is not None:
        try:
            proc.kill()
        except OSError:
            pass
    return job["id"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- settings storage
def _get_json(db, key: str, default):
    from .lab_accounts import get_lab_setting

    try:
        raw = get_lab_setting(db, key, "")
        return json.loads(raw) if raw else default
    except (ValueError, TypeError):
        return default


def _set_json(db, key: str, value) -> None:
    from .lab_accounts import set_lab_setting

    set_lab_setting(db, key, json.dumps(value))
    db.commit()


def list_targets(db) -> List[Dict[str, Any]]:
    extra = [t for t in _get_json(db, "model_targets", []) if isinstance(t, dict) and t.get("id") != "local"]
    return [dict(LOCAL_TARGET)] + extra


def get_target(db, target_id: str) -> Optional[Dict[str, Any]]:
    return next((t for t in list_targets(db) if t["id"] == target_id), None)


def _address_of(docker_host: str) -> str:
    """Machine address inside ``ssh://user@host[:port]`` or ``tcp://host:port`` (IPv6 literals are bracketed)."""
    hostport = docker_host.split("://", 1)[1]
    if "@" in hostport:
        hostport = hostport.split("@", 1)[1]
    if hostport.startswith("["):
        return hostport[1:].split("]", 1)[0]
    return hostport.split(":")[0]


def _url_host(address: str) -> str:
    """``address`` as it has to be written in a URL: IPv6 literals need brackets."""
    return f"[{address}]" if ":" in address and not address.startswith("[") else address


def save_target(db, name: str, docker_host: str, address: str = "") -> Dict[str, Any]:
    docker_host = (docker_host or "").strip()
    if not _DOCKER_HOST_RE.match(docker_host):
        raise ValueError("Docker host must look like ssh://user@192.168.1.20 or tcp://192.168.1.20:2375.")
    address = (address or "").strip() or _address_of(docker_host)
    address = address.strip("[]")
    if not _ADDR_RE.match(address):
        raise ValueError("Invalid machine address.")
    with _STORE_LOCK:
        targets = [t for t in _get_json(db, "model_targets", []) if isinstance(t, dict)]
        tid = "t-" + uuid.uuid4().hex[:8]
        t = {"id": tid, "name": (name or address).strip()[:80], "docker_host": docker_host, "address": address}
        targets.append(t)
        _set_json(db, "model_targets", targets)
    return t


def delete_target(db, target_id: str) -> None:
    if target_id == "local":
        raise ValueError("The local server cannot be removed.")
    deps = list_deployments(db)
    if any(d.get("target") == target_id for d in deps.values()):
        raise ValueError("Remove the models deployed on this machine first.")
    target = get_target(db, target_id)
    with _STORE_LOCK:
        _set_json(db, "model_targets", [t for t in _get_json(db, "model_targets", []) if t.get("id") != target_id])
    if target and target.get("kind") == "worker":
        from . import remote_workers

        remote_workers.forget_worker(db, target_id)  # revokes it: its next heartbeat is refused and it stops
        from . import remote_links

        remote_links.ensure(db)  # close its link listener


def list_deployments(db) -> Dict[str, Dict[str, Any]]:
    d = _get_json(db, "model_deployments", {})
    return d if isinstance(d, dict) else {}


def deployment_for_builtin(db, model_id: str) -> Optional[Dict[str, Any]]:
    """Deployment record that serves a built-in model id.

    The Model Library stores a record under the catalog id (``cellgemma``, ``esmfold``),
    while the built-in card may use another id (``type-0``, ``esmfold-re``).  Try the
    direct key first, then any catalog entry that lists ``model_id`` in ``builtin_ids``.
    """
    if not model_id:
        return None
    deps = list_deployments(db)
    direct = deps.get(model_id)
    if isinstance(direct, dict):
        return direct
    try:
        for entry in CATALOG:
            if model_id not in (entry.get("builtin_ids") or []):
                continue
            record = deps.get(str(entry.get("id")))
            if isinstance(record, dict):
                return record
    except Exception:  # noqa: BLE001 - a status probe must never break the caller
        pass
    return None


def deployment_running(deployment: Optional[Dict[str, Any]]) -> bool:
    """True only when a deployment record says its container/model is actually up."""
    if not isinstance(deployment, dict):
        return False
    if str(deployment.get("status") or "").strip().lower() != "running":
        return False
    # reconcile_deployments keeps the last known status but flags an unreachable target.
    return not bool(deployment.get("target_unreachable"))


def _save_deployment(db, model_id: str, data: Optional[Dict[str, Any]]) -> None:
    with _STORE_LOCK:
        deps = list_deployments(db)
        if data is None:
            deps.pop(model_id, None)
        else:
            deps[model_id] = dict(deps.get(model_id, {}), **{k: v for k, v in data.items() if k != "updated_at"},
                                  updated_at=_now())
        _set_json(db, "model_deployments", deps)


def _write_reconciled(db, snapshot: Dict[str, Dict[str, Any]], merged: Dict[str, Dict[str, Any]]) -> None:
    """Persist reconciled records without clobbering what changed while Docker was being queried.

    ``reconcile_deployments`` reads the records, then waits on slow ``docker`` calls. A record saved
    or removed in the meantime (a deploy finishing, "remove") must win, so only records that are
    still exactly as they were in ``snapshot`` are replaced.
    """
    with _STORE_LOCK:
        current = list_deployments(db)
        out = dict(current)
        for mid, rec in merged.items():
            cur = current.get(mid)
            if cur is None or cur.get("updated_at") != (snapshot.get(mid) or {}).get("updated_at"):
                continue
            out[mid] = rec
        _set_json(db, "model_deployments", out)


def get_scan_hosts(db) -> List[str]:
    hosts = _get_json(db, "model_scan_hosts", [])
    return [h for h in hosts if isinstance(h, str) and _ADDR_RE.match(h)]


def set_scan_hosts(db, hosts: List[str]) -> List[str]:
    clean = []
    for h in hosts or []:
        h = str(h).strip()
        if h and _ADDR_RE.match(h) and h not in clean:
            clean.append(h)
    _set_json(db, "model_scan_hosts", clean[:50])
    return clean


# --------------------------------------------------------------------------- endpoint overrides
def _set_override(db, model: Dict[str, Any], url: Optional[str], actor_id: Optional[int]) -> None:
    from .model_providers import ensure_provider_schema

    ensure_provider_schema(db)
    for mid in model["builtin_ids"]:
        db.execute("DELETE FROM phonos_model_endpoint_overrides WHERE model_id = %s", (mid,))
        if url:
            db.execute(
                "INSERT INTO phonos_model_endpoint_overrides (model_id, endpoint_url, provider_id, updated_by) VALUES (%s, %s, %s, %s)",
                (mid, url, "self-hosted", actor_id),
            )
    db.commit()
    try:
        from .nim_endpoints import reset_cache

        reset_cache()
    except Exception:  # noqa: BLE001
        pass


def has_live_builtin(model: Dict[str, Any]) -> bool:
    """True when a built-in card already runs this model, so a custom card would be a duplicate.

    A built-in counts as live when it is active, not retired and not hidden from the UI. The
    built-in cards run through the in-process runner even with no worker, so for these models the
    extra "(self-hosted)" custom card the Model Library used to create is redundant. Models whose
    built-ins are all retired (ESMFold, AlphaFold2) or that have none (AlphaFold3) keep their card.
    """
    from production.config import Config

    for mid in model.get("builtin_ids") or []:
        definition = Config.get_model_definition(mid)
        if not definition:
            continue
        if (definition.get("is_active", True)
                and not definition.get("retired", False)
                and mid not in Config.UI_HIDDEN_MODEL_IDS):
            return True
    return False


def _register_custom_model(db, model: Dict[str, Any], url: str, actor_id: Optional[int],
                           label: str = "self-hosted") -> Optional[int]:
    """Create or refresh the shared custom model that runs this endpoint. Never fails the caller."""
    spec = RUN_SPECS.get(model["id"])
    if not spec or not actor_id:
        return None
    if has_live_builtin(model):
        # The built-in card already runs this endpoint (helpers/inprocess_runner.py); a second
        # "(self-hosted)" card would be the duplicate users saw. Make sure no stale one lingers.
        _deactivate_custom_model(db, model["id"])
        return None
    from .user_models import create_user_model, update_user_model
    try:
        from .library_cards import CARD_MODELS

        card_desc = CARD_MODELS.get(model["id"])
    except Exception:  # noqa: BLE001
        card_desc = None
    desc = f"{card_desc}." if card_desc and not card_desc.endswith(".") else (
        card_desc or f"{model['task']}. Managed by Server Settings -> Model Library."
    )

    fields = {
        "model_name": f"{model['name']} ({label})",
        "model_description": desc,
        "worker_endpoint_url": url,
        "input_schema": spec["schema"],
        "output_format": spec["output"],
        "response_output_path": spec["result_path"],
        "estimated_runtime_seconds": spec["runtime_s"],
        "endpoint_mode": "direct_http",
        "auth_type": "none",
        "is_public": True,
    }
    try:
        registry = _get_json(db, "model_custom_ids", {})
        known = registry.get(model["id"])
        if known and update_user_model(int(known["id"]), int(known["owner"]), is_active=True, **fields):
            db.commit()
            return int(known["id"])
        created = create_user_model(
            user_id=int(actor_id),
            **fields,
        )
        registry[model["id"]] = {"id": created["id"], "owner": int(actor_id)}
        _set_json(db, "model_custom_ids", registry)
        return int(created["id"])
    except Exception as exc:  # noqa: BLE001 - the endpoint override still works without it
        logger.warning("Could not register %s as a custom model: %s", model["id"], exc, exc_info=True)
        return None


def _deactivate_custom_model(db, model_id: str) -> None:
    known = _get_json(db, "model_custom_ids", {}).get(model_id)
    if not known:
        return
    try:
        from .user_models import update_user_model

        update_user_model(int(known["id"]), int(known["owner"]), is_active=False, is_public=False)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not deactivate the custom model for %s: %s", model_id, exc)


def use_endpoint(db, model_id: str, base_url: str, actor_id: Optional[int]) -> str:
    """Point the built-in model at an already running server (e.g. found by the scan)."""
    from .model_providers import validate_endpoint_url

    model = CATALOG_BY_ID[model_id]
    url = validate_endpoint_url(base_url.rstrip("/") + model["api_path"])
    _set_override(db, model, url, actor_id)
    _register_custom_model(db, model, url, actor_id)
    return url


def stop_using(db, model_id: str) -> None:
    _set_override(db, CATALOG_BY_ID[model_id], None, None)
    _deactivate_custom_model(db, model_id)


def active_custom_urls(db) -> Dict[str, str]:
    """Return ``{model_id: endpoint_url}`` for active custom models managed by Model Library."""
    registry = _get_json(db, "model_custom_ids", {})
    if not isinstance(registry, dict) or not registry:
        return {}
    out: Dict[str, str] = {}
    for mid, info in registry.items():
        if not isinstance(info, dict) or not info.get("id"):
            continue
        try:
            row = db.execute(
                "SELECT worker_endpoint_url, is_active FROM user_models WHERE id = %s",
                (int(info["id"]),),
            ).fetchone()
            if row:
                d = dict(row) if hasattr(row, "keys") else {"worker_endpoint_url": row[0], "is_active": row[1]}
                url = str(d.get("worker_endpoint_url") or "").strip()
                if url and bool(d.get("is_active")):
                    out[str(mid)] = url
        except Exception:  # noqa: BLE001
            continue
    return out


# Catalog names that were changed: a card registered under the old name is renamed on the next sync.
_RENAMED_CARDS = {"AlphaFold2 (ColabFold)": "ColabFold (AlphaFold2)"}


def sync_managed_custom_model_schemas(db) -> None:
    """Refresh ``input_schema`` on Model-Library-managed custom models when catalog schemas expand."""
    registry = _get_json(db, "model_custom_ids", {})
    if not isinstance(registry, dict) or not registry:
        return
    updated = False
    for mid, info in registry.items():
        spec = RUN_SPECS.get(mid)
        if not spec or not isinstance(info, dict) or not info.get("id"):
            continue
        model = CATALOG_BY_ID.get(mid)
        if model and has_live_builtin(model):
            # A built-in card now runs this model; retire the duplicate custom card (keep the row).
            try:
                from .user_models import update_user_model

                update_user_model(int(info["id"]), int(info["owner"]), is_active=False, is_public=False)
                updated = True
            except Exception:  # noqa: BLE001
                pass
            continue
        try:
            row = db.execute(
                "SELECT input_schema, model_name, worker_endpoint_url FROM user_models WHERE id = %s",
                (int(info["id"]),),
            ).fetchone()
            if not row:
                continue
            raw_cur = row["input_schema"] if hasattr(row, "keys") else row[0]
            cur_name = str((row["model_name"] if hasattr(row, "keys") else row[1]) or "")
            cur_url = str((row["worker_endpoint_url"] if hasattr(row, "keys") else row[2]) or "")
            expected = json.dumps(spec["schema"])
            expected_name = cur_name
            if model and cur_url:
                from .model_location import resolve_custom_run_location
                from . import fyrefly_cloud_client as fcc

                loc = resolve_custom_run_location(cur_url, "direct_http")
                loc_label = loc.get("label") if isinstance(loc, dict) else ""
                dep_rec = fcc.dep_record(db, mid) or {}
                is_fyrefly = (
                    loc_label in ("FyreFly Cloud GPU", "FyreFly Cloud CPU")
                    or dep_rec.get("target") == fcc.TARGET_ID
                )
                if is_fyrefly:
                    ff_label = loc_label if loc_label in ("FyreFly Cloud GPU", "FyreFly Cloud CPU") else fcc.model_label(db, mid)
                    expected_name = f"{model['name']} ({ff_label})"
                elif cur_name.endswith(" (FyreFly Cloud GPU)") or cur_name.endswith(" (FyreFly Cloud CPU)"):
                    expected_name = f"{model['name']} (self-hosted)"
            for old_name, new_name in _RENAMED_CARDS.items():  # cards registered before a catalog rename keep their old name
                if expected_name.startswith(old_name):
                    expected_name = new_name + expected_name[len(old_name):]
            if raw_cur != expected or (expected_name and expected_name != cur_name):
                db.execute(
                    "UPDATE user_models SET model_name = %s, input_schema = %s, output_format = %s, "
                    "response_output_path = %s, estimated_runtime_seconds = %s WHERE id = %s",
                    (expected_name or cur_name, expected, spec["output"], spec["result_path"], spec["runtime_s"], int(info["id"])),
                )
                updated = True
        except Exception:  # noqa: BLE001
            continue
    if updated:
        try:
            db.commit()
        except Exception:
            pass


# --------------------------------------------------------------------------- health / detection
def _offload_io(fn, *args, **kwargs):
    try:
        from ..app import app
        if app.config.get("TESTING"):
            return fn(*args, **kwargs)
    except Exception:  # noqa: BLE001
        pass
    from ..agent.concurrency import offload

    return offload(fn, *args, **kwargs)


def _probe_status_sync(url_base: str, timeout: float = 1.5) -> tuple[Optional[int], Dict[str, Any]]:
    """Probe ``/v1/health/ready`` returning ``(http_status, json_body)`` (including 503 JSON)."""
    url = url_base.rstrip("/") + HEALTH_PATH
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "phonos-model-scan/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - admin-configured LAN hosts
            try:
                body = json.loads(resp.read(4096).decode("utf-8", "replace"))
            except ValueError:
                body = {}
            return resp.status, (body if isinstance(body, dict) else {})
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read(4096).decode("utf-8", "replace"))
        except Exception:
            body = {}
        return exc.code, (body if isinstance(body, dict) else {})
    except Exception:  # noqa: BLE001
        return None, {}


def probe_status(url_base: str, timeout: float = 1.5) -> tuple[Optional[int], Dict[str, Any]]:
    """Probe ``/v1/health/ready`` off the eventlet hub."""
    return _offload_io(_probe_status_sync, url_base, timeout=timeout)


def probe_info(url_base: str, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
    """Health payload of a ready model server (``{}`` if it has no JSON body), else ``None``."""
    status, body = probe_status(url_base, timeout=timeout)
    if status is not None and 200 <= status < 300:
        return body
    return None


def probe(url_base: str, timeout: float = 1.5) -> bool:
    return probe_info(url_base, timeout) is not None


def identify(info: Dict[str, Any]) -> Optional[str]:
    """Catalog id for a Phonos container, which names its model in the health payload."""
    name = str(info.get("model") or "").strip().lower()
    if not name:
        return None
    compact = name.replace(" ", "").replace("-", "")
    for m in CATALOG:
        mlow = m["name"].lower()
        if name in (m["id"], mlow) or mlow.startswith(name) or compact == m["id"].replace("-", ""):
            return m["id"]
    return None


def scan(db) -> List[Dict[str, Any]]:
    """Find running model servers on all known hosts.

    Returns ``[{model_id, base_url, source, running, state, error?}]``. ``model_id`` is
    ``None`` for a server on the shared port 8000 that does not name its model (e.g. NVIDIA NIM).
    """
    # Remote workers are not port-probed: their models listen on the worker's localhost (reached through the
    # encrypted link) and a tunnel worker's address is on the internet.
    hosts = (["127.0.0.1"] + [t["address"] for t in list_targets(db) if t["id"] != "local" and t.get("kind") != "worker"]
             + get_scan_hosts(db))
    hosts = list(dict.fromkeys(hosts))
    default_ports = {m["default_port"]: m["id"] for m in CATALOG}
    candidates = []
    for h in hosts:
        host = f"[{h}]" if ":" in h and not h.startswith("[") else h
        candidates.extend((f"http://{host}:{port}", port) for port in [*default_ports, CONTAINER_PORT])
    def _scan_batch():
        with ThreadPoolExecutor(max_workers=32) as pool:
            return list(pool.map(lambda c: (c, probe_status(c[0])), candidates))

    results = _offload_io(_scan_batch)

    found: List[Dict[str, Any]] = []
    for (base, port), (status, info) in results:
        if status is None:
            continue
        ready = 200 <= status < 300
        load_err = str(info.get("error") or "").strip() if not ready else ""
        is_loading = (not ready and status == 503 and (info.get("status") == "loading" or load_err))
        if not ready and not is_loading:
            continue
        state = "ready" if ready else ("error" if load_err else "loading")
        model_id = identify(info)
        entry = {
            "model_id": model_id,
            "base_url": base,
            "running": True,
            "state": state,
        }
        if load_err:
            entry["error"] = load_err[:300]
        if model_id:
            entry["source"] = "reported by the server"
            found.append(entry)
        elif port in default_ports:
            entry["model_id"] = default_ports[port]
            entry["source"] = "assumed from the port number"
            found.append(entry)
        else:
            entry["source"] = "unidentified model server"
            found.append(entry)

    for t in list_targets(db):
        if t.get("kind") == "worker":
            continue  # their containers are listed in Containers → Remote workers
        for c in docker_ps(t):
            mid = c.get("model_id")
            if mid in CATALOG_BY_ID and c.get("host_port"):
                base = f"http://{_url_host(t['address'])}:{c['host_port']}"
                if not any(f["model_id"] == mid and f["base_url"] == base for f in found):
                    running = c.get("state") == "running"
                    found.append({"model_id": mid, "base_url": base, "source": f"docker on {t['name']}",
                                  "running": running, "state": "running" if running else (c.get("state") or "stopped")})
    return found


# --------------------------------------------------------------------------- docker helpers
def _tls_args(target: Optional[Dict[str, Any]]) -> List[str]:
    """Mutual-TLS flags for a paired Local Remote Worker target ([] for local / ssh / plain tcp)."""
    from . import remote_workers

    return remote_workers.docker_tls_args(target)


def _docker(target: Dict[str, Any], *args: str) -> List[str]:
    exe = shutil.which("docker") or "docker"
    return [exe] + _tls_args(target) + (["-H", target["docker_host"]] if target.get("docker_host") else []) + list(args)


def target_docker_info(target: Dict[str, Any]) -> Dict[str, Any]:
    """``docker info`` of a deploy target, over mutual TLS for Local Remote Workers."""
    info = _offload_io(docker_info, target.get("docker_host", ""), _tls_args(target))
    if target.get("kind") == "worker" and not info.get("available"):
        info = dict(info, detail=f"Local Remote Worker '{target.get('name')}' is not reachable. Make sure "
                                 f"phonos_local_worker.py is running on {target.get('address')}. ({info.get('detail')})")
    return info


def _cc_value(raw: Any) -> Optional[float]:
    try:
        major, _, minor = str(raw).strip().partition(".")
        return int(major) + int(minor or 0) / 10
    except (TypeError, ValueError):
        return None


def target_compute_capability(app, target: Dict[str, Any]) -> Optional[float]:
    """Best NVIDIA compute capability on a deploy target, when Phonos knows it (local GPUs, workers that
    report their GPUs, cloud GPUs from their setup scan); None otherwise."""
    ccs: List[float] = []
    try:
        if target.get("id") == "local":
            from .model_catalog import detect_gpus

            ccs = [c for c in (_cc_value(g.get("compute_capability")) for g in detect_gpus()) if c]
        elif target.get("kind") == "worker":
            from . import cloud_workers, remote_workers

            with app.app_context():
                from .database import get_db

                db = get_db()
                w = remote_workers._get(db, remote_workers.WORKERS_KEY, {}).get(target["id"]) or {}  # noqa: SLF001
                gpus = list((w.get("docker") or {}).get("gpus") or [])
                rec = cloud_workers.record_for_target(db, target["id"])
                gpus += list(((rec or {}).get("scan") or {}).get("gpus") or [])
            ccs = [c for c in (_cc_value(g.get("cc")) for g in gpus) if c]
    except Exception:  # noqa: BLE001 - unknown is fine: the default build is used
        return None
    return max(ccs) if ccs else None


def torch_cuda_for(cc: Optional[float]) -> str:
    """PyTorch wheel index for a GPU: Blackwell (compute capability 10+) needs CUDA 12.8 builds (sm_100/sm_120);
    everything older keeps cu124, which also runs on older drivers."""
    return "cu128" if cc is not None and cc >= 10 else "cu124"


def docker_ps(target: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not shutil.which("docker"):
        return []
    try:
        out = _offload_io(
            subprocess.run,
            _docker(target, "ps", "-a", "--filter", "label=phonos.model", "--format", "{{json .}}"),
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0:
        return []
    rows = []
    for line in out.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        labels = dict(kv.split("=", 1) for kv in (d.get("Labels") or "").split(",") if "=" in kv)
        ports = d.get("Ports") or ""
        m = re.search(r":(\d+)->%d/tcp" % CONTAINER_PORT, ports)
        rows.append({"name": d.get("Names"), "model_id": labels.get("phonos.model"), "state": d.get("State"),
                     "status": d.get("Status"), "host_port": int(m.group(1)) if m else None,
                     # published on all interfaces (0.0.0.0 / [::]) rather than only 127.0.0.1
                     "lan": "0.0.0.0:" in ports or "[::]:" in ports})
    return rows


def _docker_inspect(target: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    if not shutil.which("docker"):
        return None
    try:
        out = subprocess.run(
            _docker(target, "inspect", "--format", "{{.State.Status}}|{{.RestartCount}}|{{.State.ExitCode}}|{{.State.OOMKilled}}", name),
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    parts = (out.stdout or "").strip().split("|")
    if len(parts) < 4:
        return None
    try:
        restarts = int(parts[1] or 0)
    except ValueError:
        restarts = 0
    try:
        exit_code = int(parts[2] or 0)
    except ValueError:
        exit_code = 0
    return {
        "state": parts[0].strip().lower(),
        "restarts": restarts,
        "exit_code": exit_code,
        "oom_killed": parts[3].strip().lower() == "true",
    }


def _container_host_port(target: Dict[str, Any], name: str) -> Optional[int]:
    if not shutil.which("docker"):
        return None
    try:
        out = subprocess.run(
            _docker(
                target, "inspect", "--format",
                f'{{{{with index .HostConfig.PortBindings "{CONTAINER_PORT}/tcp"}}}}{{{{(index . 0).HostPort}}}}{{{{end}}}}',
                name,
            ),
            capture_output=True, text=True, timeout=10, check=False,
        )
        raw = (out.stdout or "").strip()
        if out.returncode == 0 and raw.isdigit():
            return int(raw)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def _adopt_containers(db, deps: Dict[str, Dict[str, Any]]) -> bool:
    """Record Model Library containers found on this server that have no deployment record
    (deployed by another Phonos copy, or the record was lost). Returns True when one was added."""
    if not docker_info("").get("available"):
        return False
    added = False
    for c in docker_ps(LOCAL_TARGET):
        mid = c.get("model_id")
        if mid in CATALOG_BY_ID and mid not in deps and c.get("host_port"):
            model = CATALOG_BY_ID[mid]
            deps[mid] = {"target": "local", "port": c["host_port"], "expose_lan": bool(c.get("lan")), "device": "",
                         "status": "running" if c.get("state") == "running" else "stopped",
                         "live_state": c.get("state") or "", "container": c.get("name") or f"phonos-model-{mid}",
                         "url": f"http://127.0.0.1:{c['host_port']}{model['api_path']}", "error": "",
                         "adopted": True, "updated_at": _now()}
            added = True
    if added:
        _set_json(db, "model_deployments", deps)
    return added


class TargetUnreachableError(RuntimeError):
    """Raised when a model's Docker host or remote server is shut down or unreachable."""


_UNREACHABLE_MARKERS = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "connection refused",
    "connection reset",
    "connection timed out",
    "timed out",
    "no route to host",
    "host is down",
    "network is unreachable",
    "broken pipe",
    "could not resolve hostname",
    "name or service not known",
    "worker is offline",
    "tunnel is not up",
    "ssh link is down",
    "not reachable",
    "error during connect",
)


def _is_unreachable_error(err_msg: str) -> bool:
    low = (err_msg or "").lower()
    return any(m in low for m in _UNREACHABLE_MARKERS)


def _friendly_docker_error(err_msg: str, target: Dict[str, Any], action: str) -> str:
    tname = (target or {}).get("name") or (target or {}).get("id") or "local server"
    low = (err_msg or "").lower()
    if "cannot connect to the docker daemon" in low or "is the docker daemon running" in low:
        return f"Docker on {tname} is not running or was shut down. Start Docker and try again."
    if "timed out" in low:
        return f"Timed out waiting for {tname} while running '{action}'. The server may have been shut down or become unresponsive."
    if _is_unreachable_error(err_msg):
        return f"Cannot reach {tname} — the server may have been shut down or disconnected. ({err_msg[:180]})"
    return err_msg


def reconcile_deployments(db) -> Dict[str, Dict[str, Any]]:
    """Merge live Docker container states into saved deployment records."""
    deps = list_deployments(db)
    if not shutil.which("docker"):
        return deps
    _adopt_containers(db, deps)
    if not deps:
        return deps
    targets = {t["id"]: t for t in list_targets(db)}
    by_target: Dict[str, Dict[str, Dict[str, Any]]] = {}
    reachable_targets: set[str] = set()
    unreachable_targets: Dict[str, str] = {}
    for tid in {d.get("target") for d in deps.values() if d.get("target")}:
        if tid == "fyrefly-cloud":
            continue
        t = targets.get(tid)
        if not t:
            unreachable_targets[tid] = "Deploy target no longer exists."
            continue
        info = docker_info("") if tid == "local" else target_docker_info(t)
        if not info.get("available"):
            detail = (info.get("detail") or "").strip()
            unreachable_targets[tid] = (
                _friendly_docker_error(detail, t, "status")
                if detail else f"{t.get('name') or tid} is shut down or unreachable."
            )
            continue
        reachable_targets.add(tid)
        ps_rows = docker_ps(t)
        by_target[tid] = {
            row["name"]: row for row in ps_rows if row.get("name")
        }

    if not reachable_targets and not unreachable_targets:
        return deps

    updated = False
    merged: Dict[str, Dict[str, Any]] = {}
    for mid, raw_dep in deps.items():
        d = dict(raw_dep)
        tid = d.get("target")
        if tid in unreachable_targets:
            d["target_unreachable"] = True
            d["target_error"] = unreachable_targets[tid]
        elif tid in reachable_targets:
            d.pop("target_unreachable", None)
            d.pop("target_error", None)
            cname = d.get("container") or f"phonos-model-{mid}"
            live = by_target.get(tid, {}).get(cname)
            if d.get("status") == "failed":
                if live and (live.get("state") or "").lower() == "running":
                    d["status"] = "running"
                    d["live_state"] = "running"
                    d["live_status"] = live.get("status") or ""
                    d["error"] = ""
                    if live.get("host_port"):
                        d["port"] = live["host_port"]
                        model = CATALOG_BY_ID.get(mid)
                        if model and tid == "local":
                            d["url"] = f"http://127.0.0.1:{live['host_port']}{model['api_path']}"
                    updated = True
            elif not live:
                if d.get("status") != "missing":
                    d["status"] = "missing"
                    d["live_state"] = "missing"
                    d["error"] = "Container not found on target Docker host."
                    updated = True
            else:
                state = (live.get("state") or "").lower()
                new_status = "running" if state == "running" else "stopped"
                if d.get("status") != new_status or d.get("live_state") != state:
                    d["status"] = new_status
                    d["live_state"] = state
                    d["live_status"] = live.get("status") or ""
                    if new_status == "running":
                        d["error"] = ""
                    updated = True
        merged[mid] = d
    if updated:
        _write_reconciled(db, deps, merged)
    return merged


def _port_listening_local(port: int) -> bool:
    import socket

    for family, addr in ((socket.AF_INET, ("127.0.0.1", port)), (socket.AF_INET6, ("::1", port))):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(0.3)
                if s.connect_ex(addr) == 0:
                    return True
        except OSError:
            continue
    return False


def cache_volume(model_id: str) -> str:
    """Docker volume that holds a model's downloaded weights (created by the deploy step)."""
    return f"phonos-model-{model_id}-cache"


def _delete_cache_volume(target: Dict[str, Any], model_id: str) -> str:
    """Delete the weights volume after the container is gone. Never fails the removal: says what happened."""
    vol = cache_volume(model_id)
    try:
        out = subprocess.run(_docker(target, "volume", "rm", vol), capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"The weights cache {vol} could not be deleted ({str(exc)[:120]})."
    err = (out.stderr or out.stdout or "").strip()
    if out.returncode == 0:
        return "Downloaded weights deleted; a redeploy downloads them again."
    if "no such volume" in err.lower():
        return "No weights cache was left."
    return f"The weights cache {vol} could not be deleted: {err[:160]}"


def set_autostart(db, model_id: str, on: bool) -> Dict[str, Any]:
    """Put a deployed model server in (or out of) autostart: Phonos starts it when Phonos starts."""
    if not isinstance(on, bool):
        raise ValueError("autostart must be true or false.")
    dep = list_deployments(db).get(model_id)
    if not dep:
        raise ValueError("This model is not deployed.")
    target = get_target(db, dep["target"])
    name = dep.get("container") or f"phonos-model-{model_id}"
    if target and shutil.which("docker"):
        # Docker itself must never restart it (older deployments used --restart unless-stopped).
        subprocess.run(_docker(target, "update", "--restart", "no", name), capture_output=True, timeout=30,
                       check=False)
    _save_deployment(db, model_id, {"autostart": on})
    return {"model_id": model_id, "autostart": on}


def _check_start_budget(target: Dict[str, Any], name: str, model_id: str) -> None:
    """Starting a stopped model must fit the memory budget next to the models already running."""
    from . import resource_guard

    if not shutil.which("docker"):
        return
    try:
        res = subprocess.run(_docker(target, "inspect", "--format", "{{.HostConfig.Memory}}", name),
                             capture_output=True, text=True, timeout=10, check=False)
        limit = int((res.stdout or "0").strip() or 0)
    except (OSError, subprocess.SubprocessError, ValueError):
        return
    info = target_docker_info(target)
    total = int(info.get("mem_total") or 0)
    cap = resource_guard.safe_cap(total)
    if not cap:
        return
    model = CATALOG_BY_ID.get(model_id) or {"name": model_id}
    if limit == 0:
        raise resource_guard.ResourceError(
            f"{model.get('name', model_id)} was deployed by an older Phonos version without a memory limit. "
            "Redeploy it so it gets a safe limit.")
    used = committed_memory(target, exclude=name)
    if used + limit > cap:
        raise resource_guard.ResourceError(
            f"Running model containers already reserve {used / resource_guard.GIB:.1f} GB of the "
            f"{cap / resource_guard.GIB:.1f} GB Phonos allows on {target['name']}; this one needs "
            f"{limit / resource_guard.GIB:.1f} GB more. Stop another model first.")


def container_action(db, model_id: str, action: str, keep_cache: bool = False, force: bool = False) -> str:
    dep = list_deployments(db).get(model_id)
    if dep and dep.get("target") == "fyrefly-cloud":
        from . import fyrefly_cloud_client as fcc

        if action == "remove":
            fcc.remove_model(db, model_id)
            return "Removed from FyreFly Cloud. The built-in model uses its default endpoint again."
        if action == "logs":
            return "This model runs on FyreFly Cloud GPUs; their logs stay with the relay."
        raise ValueError("FyreFly Cloud starts and stops its GPUs by itself.")
    cancelled = None
    if action == "remove":
        # First stop a deploy that is still running, or it creates the container (and its record) again
        # after the removal. A first deploy has no record yet: the job knows the target.
        cancelled = cancel_deploy(model_id)
        if not dep and cancelled:
            dep = {"target": (get_job(cancelled) or {}).get("target") or "local"}
    if not dep:
        raise ValueError("This model is not deployed.")
    target = get_target(db, dep["target"])
    if not target:
        if action == "remove" and force:
            with _STORE_LOCK:
                stop_using(db, model_id)
                _save_deployment(db, model_id, None)
            return "Removed from Phonos. The deploy target no longer existed."
        raise TargetUnreachableError("Deploy target no longer exists or was removed.")
    name = dep.get("container") or f"phonos-model-{model_id}"
    if action == "logs":
        try:
            out = subprocess.run(_docker(target, "logs", "--tail", "200", name), capture_output=True, text=True, timeout=30, check=False)
        except subprocess.TimeoutExpired as exc:
            raise TargetUnreachableError(_friendly_docker_error("timed out", target, action)) from exc
        except OSError as exc:
            raise TargetUnreachableError(_friendly_docker_error(str(exc), target, action)) from exc
        if out.returncode != 0:
            err_msg = (out.stderr or out.stdout or "").strip()
            if "no such container" in err_msg.lower():
                _save_deployment(db, model_id, {"status": "missing", "error": "Container not found on Docker host."})
                raise RuntimeError("Container no longer exists. Remove or redeploy it.")
            if _is_unreachable_error(err_msg):
                raise TargetUnreachableError(_friendly_docker_error(err_msg, target, action))
        return (out.stdout + out.stderr)[-20000:]
    if action not in ("start", "stop", "restart", "remove"):
        raise ValueError("Unknown action.")
    if action == "start":
        _check_start_budget(target, name, model_id)
    cmd = _docker(target, "rm", "-f", name) if action == "remove" else _docker(target, action, name)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    except subprocess.TimeoutExpired as exc:
        if action == "remove" and force:
            with _STORE_LOCK:
                stop_using(db, model_id)
                _save_deployment(db, model_id, None)
            return "Removed from Phonos (the server timed out; remove the container manually if it comes back online)."
        raise TargetUnreachableError(_friendly_docker_error("timed out", target, action)) from exc
    except OSError as exc:
        if action == "remove" and force:
            with _STORE_LOCK:
                stop_using(db, model_id)
                _save_deployment(db, model_id, None)
            return "Removed from Phonos (the server was unreachable; remove the container manually if it comes back online)."
        raise TargetUnreachableError(_friendly_docker_error(str(exc), target, action)) from exc
    if action == "remove" and out.returncode != 0:
        err_msg = (out.stderr or out.stdout or "docker rm failed").strip()[:400]
        # Already gone is fine; anything else would leave a container that shows up again as "found running".
        if "no such container" not in err_msg.lower():
            if _is_unreachable_error(err_msg):
                if force:
                    with _STORE_LOCK:
                        stop_using(db, model_id)
                        _save_deployment(db, model_id, None)
                    return "Removed from Phonos (the server was shut down or unreachable; remove the container manually if it comes back online)."
                raise TargetUnreachableError(f"Could not remove the container: {_friendly_docker_error(err_msg, target, action)}")
            raise RuntimeError(f"Could not remove the container: {err_msg}")
    if out.returncode != 0 and action != "remove":
        err_msg = (out.stderr or out.stdout or "docker failed").strip()[:400]
        if "no such container" in err_msg.lower():
            _save_deployment(db, model_id, {"status": "missing", "error": "Container not found on Docker host."})
            raise RuntimeError("Container no longer exists on the server. Remove or redeploy it.")
        if _is_unreachable_error(err_msg):
            raise TargetUnreachableError(_friendly_docker_error(err_msg, target, action))
        raise RuntimeError(err_msg)
    if action == "remove":
        with _STORE_LOCK:  # pairs with the final write of a deploy job (see _run_deploy)
            stop_using(db, model_id)
            _save_deployment(db, model_id, None)
        note = "" if keep_cache else " " + _delete_cache_volume(target, model_id)
        return (("The running deployment was cancelled. " if cancelled else "")
                + "Removed. The built-in model uses its default endpoint again; separate GPU worker processes "
                "pick that up when they restart." + note)
    _save_deployment(db, model_id, {"status": "running" if action in ("start", "restart") else "stopped", "error": ""})
    return "Done."


# Approximate weight sizes in bytes for models that download weights into /cache on first start,
# used to compute a live progress bar even when the model binary doesn't report structured progress.
EXPECTED_WEIGHT_BYTES: Dict[str, int] = {
    "omegafold": 3_180_000_000,
    "esmfold": 2_700_000_000,
    "boltz2": 6_000_000_000,
    "bioemu2": 2_050_000_000,
    "chai1": 5_000_000_000,
    "diffdock": 1_000_000_000,
    "evo2": 15_000_000_000,
    "rfdiffusion": 3_000_000_000,
    "openfold3": 5_000_000_000,
    "alphafold2": 5_000_000_000,
    "esm2": 2_500_000_000,
    "amplify": 480_000_000,
    "prott5": 5_000_000_000,
    "chemberta": 350_000_000,
    "reinvent4": 24_000_000,
    "dnabert2": 470_000_000,
    "nucleotide-transformer": 400_000_000,
    "segmentnt": 2_200_000_000,
    "alphagenome": 2_500_000_000,
    "alphafold3": 1_100_000_000,
}

_DEPLOY_STEP_PCT = (
    ("queued", 3),
    ("checking docker", 8),
    ("building container", 35),
    ("starting container", 68),
    ("downloading weights", 75),
    ("ready", 100),
)


def _estimate_deploy_percent(step: str, log_lines: List[str]) -> int:
    s = (step or "").lower()
    base = 10
    for prefix, pct in _DEPLOY_STEP_PCT:
        if prefix in s:
            base = pct
            break
    if "building container" in s and log_lines:
        # Docker classic / BuildKit step hints like "Step 4/9" or "[4/9]"
        for ln in reversed(log_lines[-30:]):
            m = re.search(r"(?:Step\s+|\[)(\d+)/(\d+)", ln)
            if m:
                cur, tot = int(m.group(1)), int(m.group(2))
                if tot > 0:
                    return min(65, 12 + int(53 * min(cur, tot) / tot))
    return base


def cache_download_progress(target: Dict[str, Any], model_id: str) -> Optional[Dict[str, Any]]:
    """Inspect a running model's Docker cache volume for live weight download progress.

    Fast (~10-50 ms) on the local Docker host via the volume mountpoint, with no impact on the
    running container. Returns None if the volume cannot be inspected.
    """
    vol_name = f"phonos-model-{model_id}-cache"
    total_expected = EXPECTED_WEIGHT_BYTES.get(model_id, 0)
    used_bytes = 0
    has_partial = False
    try:
        if (target or {}).get("id", "local") == "local":
            out = subprocess.run(
                _docker(target, "volume", "inspect", "--format", "{{.Mountpoint}}", vol_name),
                capture_output=True, text=True, timeout=3, check=False,
            )
            mount = (out.stdout or "").strip()
            if out.returncode == 0 and mount and os.path.isdir(mount):
                for root, _dirs, files in os.walk(mount):
                    for fn in files:
                        if fn.endswith((".partial", ".tmp", ".incomplete", ".part")):
                            has_partial = True
                        try:
                            used_bytes += os.path.getsize(os.path.join(root, fn))
                        except OSError:
                            pass
            else:
                return None
        else:
            return None
    except (OSError, subprocess.SubprocessError):
        return None

    if used_bytes <= 0 and not total_expected:
        return None

    pct = None
    if total_expected > 0:
        pct = min(99.0 if has_partial else 98.0, round(used_bytes * 100.0 / total_expected, 1))
        if used_bytes > total_expected:
            total_expected = used_bytes
    phase = "Downloading weights" if (has_partial or (total_expected and used_bytes < total_expected * 0.95)) else "Warming up model…"
    return {
        "phase": phase,
        "downloaded_bytes": used_bytes,
        "total_bytes": total_expected,
        "percent": pct,
        "downloading": has_partial or (total_expected > 0 and used_bytes < total_expected),
    }


def list_active_jobs() -> List[Dict[str, Any]]:
    """Summaries of all currently queued/running model deploy jobs (for the top progress bar)."""
    out: List[Dict[str, Any]] = []
    with _JOBS_LOCK:
        for jid, j in _JOBS.items():
            if j.get("state") not in ("queued", "running"):
                continue
            logs = j.get("log") or []
            last_line = next((ln for ln in reversed(logs) if ln.strip()), "")
            out.append({
                "id": jid,
                "model_id": j.get("model_id"),
                "target": j.get("target"),
                "port": j.get("port"),
                "state": j.get("state"),
                "step": j.get("step") or "Working…",
                "percent": _estimate_deploy_percent(j.get("step") or "", logs),
                "last_line": last_line[:220],
                "started_at": j.get("started_at"),
            })
    return out


# --------------------------------------------------------------------------- deploy jobs
def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    with _JOBS_LOCK:
        j = _JOBS.get(job_id)
        if not j:
            return None
        log = list(j["log"][-400:])
        # log_total counts every line ever logged, so a follower (the shell CLI) can tell which
        # lines are new even after the in-memory log has been trimmed.
        total = j.get("log_total", len(j["log"]))
        return dict(j, log=log, log_total=total, log_start=total - len(log))


def active_job_for(model_id: str, target_id: Optional[str] = None) -> Optional[str]:
    """A running deploy of ``model_id`` (on ``target_id`` only, when given)."""
    with _JOBS_LOCK:
        for jid, j in _JOBS.items():
            if j["model_id"] == model_id and j["state"] in ("queued", "running") and (
                    target_id is None or j.get("target") == target_id):
                return jid
    return None


def _pool_target(db, target_id: str) -> bool:
    """A FyreFly Cloud pool GPU (relay): each account has its own, so one model may build on several at once."""
    try:
        from . import cloud_pool

        return any(v.get("target_id") == target_id for v in cloud_pool.vms(db).values())
    except Exception:  # noqa: BLE001
        return False


def _parse_memory_gb(value: Any) -> Optional[float]:
    if value in (None, "", 0, "0", "auto"):
        return None
    try:
        gb = float(value)
    except (TypeError, ValueError):
        raise ValueError("Memory limit must be a number of GB.") from None
    if not 1 <= gb <= 2048:
        raise ValueError("Memory limit must be between 1 and 2048 GB.")
    return gb


def committed_memory(target: Dict[str, Any], exclude: str = "") -> int:
    """Memory limits (bytes) of running guarded containers on a target, without ``exclude``."""
    if not shutil.which("docker"):
        return 0
    total = 0
    for label in ("phonos.model", "phonos.sandbox"):
        try:
            out = subprocess.run(_docker(target, "ps", "--filter", f"label={label}", "--format", "{{.Names}}"),
                                 capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        for name in (out.stdout or "").split():
            if name == exclude:
                continue
            try:
                res = subprocess.run(_docker(target, "inspect", "--format", "{{.HostConfig.Memory}}", name),
                                     capture_output=True, text=True, timeout=10, check=False)
                total += int((res.stdout or "0").strip() or 0)
            except (OSError, subprocess.SubprocessError, ValueError):
                continue
    return total


def stop_containers_on_target(db, target_id: Optional[str], timeout: int = 15) -> int:
    """Gracefully stop all running Phonos model containers on ``target_id`` (e.g. before Nebius VM stop)."""
    if not target_id or not shutil.which("docker"):
        return 0
    target = get_target(db, target_id)
    if not target:
        return 0
    stopped = 0
    for c in docker_ps(target):
        if (c.get("state") or "").lower() != "running" or not c.get("name"):
            continue
        try:
            res = subprocess.run(_docker(target, "stop", "-t", str(int(timeout)), c["name"]),
                                 capture_output=True, text=True, timeout=timeout + 20, check=False)
            if res.returncode == 0:
                stopped += 1
        except (OSError, subprocess.SubprocessError):
            continue
    return stopped


def start_deploy(app, db, model_id: str, target_id: str, *, expose_lan: bool, use_gpu: Optional[bool],
                 port: Optional[int], actor_id: Optional[int], options: Optional[Dict[str, Any]] = None,
                 autostart: bool = False, memory_gb: Any = None, start: Optional[str] = None,
                 reuse_existing: bool = False, image_registry: str = "", image_tag: str = "cu128",
                 allow_build_fallback: bool = True, shared_fs_cache: bool = False,
                 weights_s3_uri: str = "", weights_s3_endpoint: str = "") -> str:
    model = CATALOG_BY_ID.get(model_id)
    if not model or not model.get("deployable"):
        raise ValueError("This model cannot be deployed automatically yet.")
    from . import fyrefly_cloud_client as fcc

    if target_id == fcc.TARGET_ID:  # runs on the FyreFly Cloud relay's GPUs: nothing is built here
        # start: "job" = boot a GPU only on a submitted job; "manual"/"phonos" = boot now; None = saved setting
        return fcc.deploy_model(app, db, model, actor_id, on_job=None if start is None else start == "job")
    memory_gb = _parse_memory_gb(memory_gb)
    from .model_catalog import validate_options

    env_options = validate_options(model_id, options)
    hf_token = ""
    if (model.get("hf_gated") or {}).get("repo"):
        from . import hf_access

        hf_token = hf_access.token(db)
        if not hf_token:
            raise ValueError("This model's weights are gated on Hugging Face. Add a Hugging Face token in Server Settings → API Keys first.")
        access = hf_access.repo_access(model["hf_gated"]["repo"], hf_token, fresh=True)
        if access.get("state") != "granted":
            raise ValueError(f"Hugging Face access to {model['hf_gated']['repo']} is not granted yet: "
                             f"{access.get('detail') or access.get('state')}")
    if model_id == "alphafold3":
        src = env_options.get("PHONOS_AF3_WEIGHTS_SOURCE", "gcs_official")
        if src == "custom_url" and not env_options.get("PHONOS_AF3_WEIGHTS_URL"):
            raise ValueError("Custom weights URL is required when Weights source is set to 'custom_url'.")
        if src == "huggingface":
            if not env_options.get("PHONOS_AF3_HF_REPO"):
                raise ValueError("Hugging Face repository (org/repo) is required when Weights source is set to 'huggingface'.")
            from . import hf_access

            hf_token = hf_access.token(db) or ""
    if not os.path.isfile(recipe_dockerfile(model_id)):
        raise ValueError("Container recipe missing for this model.")
    target = get_target(db, target_id)
    if not target:
        raise ValueError("Unknown deploy target.")
    is_worker = target.get("kind") == "worker"
    if is_worker:
        # Local Remote Worker: the model listens on the worker's 127.0.0.1 only and Phonos reaches it through
        # the encrypted link (a local forwarder), never on a network port.
        expose_lan = False
    elif target["id"] != "local" and not expose_lan:
        raise ValueError("Models on another machine must be exposed to the LAN so Phonos can reach them.")
    if active_job_for(model_id, target_id if _pool_target(db, target_id) else None):
        raise ValueError("A deployment for this model is already running.")
    port = int(port or model["default_port"])
    if not 1024 <= port <= 65535:
        raise ValueError("Port must be between 1024 and 65535.")
    existing_deps = list_deployments(db)
    for other_id, other in existing_deps.items():
        if (
            other_id != model_id
            and other.get("target") == target_id
            and int(other.get("port") or 0) == port
            and other.get("status") not in ("failed", "missing")
        ):
            raise ValueError(f"Port {port} is already assigned to '{other_id}' on {target['name']}.")
    with _JOBS_LOCK:
        for j in _JOBS.values():
            if j["state"] in ("queued", "running") and j.get("target") == target_id and j.get("port") == port:
                raise ValueError(f"Port {port} is already reserved by an active deployment of '{j['model_id']}'.")
    same_model_dep = existing_deps.get(model_id) or {}
    reusing_same_port = (
        same_model_dep.get("target") == target_id
        and int(same_model_dep.get("port") or 0) == port
        and same_model_dep.get("status") == "running"
    )
    if target_id == "local" and not reusing_same_port and _port_listening_local(port):
        raise ValueError(f"Port {port} is already in use on this server.")
    forward_port = 0
    if is_worker:
        from . import remote_links

        remote_links.ensure(db)
        keep = int(same_model_dep.get("forward_port") or 0) if same_model_dep.get("target") == target_id else 0
        try:
            forward_port = remote_links.reserve_forward(target_id, model_id, port, keep)
        except (OSError, RuntimeError) as exc:
            raise ValueError(str(exc)) from exc
    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _JOBS[job_id] = {"id": job_id, "model_id": model_id, "target": target_id, "port": port, "state": "queued",
                         "step": "Queued", "log": [], "started_at": _now(), "url": None}
    th = threading.Thread(
        target=_run_deploy, name=f"deploy-{model_id}",
        args=(app, job_id, model, target, expose_lan, use_gpu, port, actor_id, env_options, hf_token, options or {}),
        kwargs={"autostart": bool(autostart), "memory_gb": memory_gb, "forward_port": forward_port,
                "reuse_existing": bool(reuse_existing), "image_registry": str(image_registry or "").strip().rstrip("/"),
                "image_tag": str(image_tag or "cu128").strip() or "cu128",
                "allow_build_fallback": bool(allow_build_fallback), "shared_fs_cache": bool(shared_fs_cache),
                "weights_s3_uri": str(weights_s3_uri or "").strip(),
                "weights_s3_endpoint": str(weights_s3_endpoint or "").strip()},
        daemon=True,
    )
    th.start()
    return job_id


def _log(job_id: str, line: str, *, step: Optional[str] = None, state: Optional[str] = None) -> None:
    with _JOBS_LOCK:
        j = _JOBS[job_id]
        if line:
            j["log"].append(line.rstrip()[:500])
            j["log_total"] = j.get("log_total", 0) + 1
            if len(j["log"]) > 2000:
                del j["log"][:500]
        if step:
            j["step"] = step
        if state:
            j["state"] = state


def _stream(job_id: str, cmd: List[str], timeout: float, env: Optional[Dict[str, str]] = None) -> int:
    _check_cancelled(job_id)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env=env)
    assert proc.stdout is not None
    with _JOBS_LOCK:
        _PROCS[job_id] = proc
        killed_already = bool((_JOBS.get(job_id) or {}).get("cancelled"))
    if killed_already:  # cancelled between the check above and registering the process
        try:
            proc.kill()
        except OSError:
            pass
    timed_out = threading.Event()

    def _expire() -> None:
        # A watchdog, not a check inside the read loop: a stuck ``docker build`` / ``docker pull`` prints
        # nothing, so a loop that only looks at the clock when a line arrives would wait forever.
        timed_out.set()
        try:
            proc.kill()
        except OSError:
            pass

    watchdog = threading.Timer(timeout, _expire)
    watchdog.daemon = True
    watchdog.start()
    try:
        for line in proc.stdout:
            _log(job_id, line)
        code = proc.wait()
    finally:
        watchdog.cancel()
        with _JOBS_LOCK:
            _PROCS.pop(job_id, None)
    _check_cancelled(job_id)
    if timed_out.is_set():
        _log(job_id, f"Timed out after {int(timeout)} s.")
        return 124
    return code


_BUILDKIT_PREFIX_RE = re.compile(r"^#\d+\s+(?:\d+(?:\.\d+)?\s+)?")
_ERROR_LINE_RE = re.compile(
    r"(?:^|\b)(?:ERROR:|error:|fatal:|Failed to build|No matching distribution|ResolutionImpossible|"
    r"requires a different Python|No such file or directory|No space left on device|Permission denied|"
    r"Unable to locate package|Could not find a version|cannot open shared object|SyntaxError|ModuleNotFoundError|"
    r"ImportError|OSError|RuntimeError)",
)
_NOISE_LINE_RE = re.compile(
    r"^(?:[-=]{4,}|\[notice\]|\[end of output\]|note:\s+This error originates|Dockerfile:\d+|"
    r"\d+\s*\||>\s*\[|WARNING:\s+Running pip as the 'root' user|To update, run:|"
    r"Failed:\s+docker\s+(?:build|run)\s+failed\s*\(exit\s+\d+\)\.?$)",
    re.IGNORECASE,
)
_GENERIC_SOLVE_RE = re.compile(
    r"^(?:ERROR:\s*)?(?:failed to solve:\s*)?process\s+\".*\"\s+did not complete successfully:\s*exit code:\s*\d+",
    re.IGNORECASE,
)


def summarize_deploy_error(lines: List[str], *, limit: int = 240) -> str:
    """Extract the most informative error line from a ``docker build`` / ``docker run`` log."""
    tail = [ln.strip() for ln in (lines or [])[-160:] if ln and ln.strip()]
    cleaned: List[str] = []
    for raw in tail:
        s = _BUILDKIT_PREFIX_RE.sub("", raw).strip()
        if not s or _NOISE_LINE_RE.match(s):
            continue
        cleaned.append(s)
    # Prefer a concrete compiler/pip/apt/Python error over BuildKit's generic "process ... did not complete" wrapper.
    specific = [s for s in cleaned if _ERROR_LINE_RE.search(s) and not _GENERIC_SOLVE_RE.match(s)]
    if specific:
        # Include an earlier root cause (e.g. missing gcc) alongside a trailing pip summary when both fit.
        last = specific[-1]
        for prev in reversed(specific[:-1]):
            if prev != last and ("No such file or directory" in prev or "error:" in prev.lower()) and prev.lower() not in last.lower():
                combined = f"{prev} | {last}"
                return combined[:limit]
        return last[:limit]
    generic = [s for s in cleaned if _GENERIC_SOLVE_RE.match(s)]
    if generic:
        return generic[-1][:limit]
    return cleaned[-1][:limit] if cleaned else ""


def _job_log_snapshot(job_id: str) -> List[str]:
    with _JOBS_LOCK:
        return list((_JOBS.get(job_id) or {}).get("log") or [])


def _log_hardware(job_id: str, health: Dict[str, Any]) -> None:
    """Write what the model server found on its machine (device, CPU tier, self-test result, GPUs) to the job log."""
    hw = (health or {}).get("hardware") or {}
    cpu, gpus = hw.get("cpu") or {}, hw.get("gpu") or []
    if gpus:
        _log(job_id, "GPU: " + "; ".join(f"{g.get('name')} (compute capability {g.get('compute_capability') or '?'}, "
                                         f"{g.get('vram_gb')} GB)" for g in gpus))
    elif cpu:
        line = f"CPU: {cpu.get('isa', '?')} instruction set; startup self-test {cpu.get('canary', '?')}"
        if cpu.get("mode"):
            line += f" - compatibility mode ({cpu['mode']}): slower, but the container stays up"
        elif cpu.get("mkl_cap"):
            line += f"; math library capped at {cpu['mkl_cap']} (this CPU has no AVX2)"
        _log(job_id, line)


def _tail_container_logs(target: Dict[str, Any], name: str, tail: int = 30) -> str:
    try:
        out = subprocess.run(
            _docker(target, "logs", "--tail", str(tail), name),
            capture_output=True, text=True, timeout=15, check=False,
        )
        return (out.stdout + out.stderr).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _try_cloud_registry_login(app, target: Dict[str, Any], registry: str) -> None:
    """For Nebius cloud workers, refresh Docker IAM login to Nebius Container Registry via VM metadata."""
    if not registry or target.get("kind") != "worker" or "nebius.cloud" not in registry.lower():
        return
    try:
        from . import cloud_workers
        from .database import get_db
        import shlex

        with app.app_context():
            rec = cloud_workers.record_for_target(get_db(), target["id"])
        if rec and rec.get("host"):
            cloud_workers.capture_remote(
                rec,
                f"[ -x /usr/local/bin/phonos-registry-login ] && /usr/local/bin/phonos-registry-login {shlex.quote(registry)} || true\n",
                timeout=30,
            )
    except Exception as exc:  # noqa: BLE001 - best effort; public registries need no login
        logger.debug("Cloud registry login helper skipped: %s", exc)


def _try_cloud_weights_sync(app, target: Dict[str, Any], model_id: str, s3_uri: str, s3_endpoint: str) -> str:
    """Hydrate regional model weights from Nebius Object Storage (s5cmd/aws) onto the cloud worker if configured."""
    if not s3_uri or target.get("kind") != "worker":
        return ""
    try:
        from . import cloud_workers
        from .database import get_db
        import shlex

        with app.app_context():
            rec = cloud_workers.record_for_target(get_db(), target["id"])
        if not (rec and rec.get("host")):
            return ""
        src = f"{s3_uri.rstrip('/')}/{model_id}/"
        ep = f"--endpoint-url {shlex.quote(s3_endpoint)}" if s3_endpoint else ""
        vol = cache_volume(model_id)
        script = (
            "set -e\n"
            f"docker volume create {shlex.quote(vol)} >/dev/null\n"
            f"MNT=$(docker volume inspect --format '{{{{.Mountpoint}}}}' {shlex.quote(vol)})\n"
            "S='sudo -n'; SE='sudo -n -E'; [ \"$(id -u)\" = 0 ] && S='' && SE=''\n"
            "if $S test -f \"$MNT/.phonos_cached\"; then echo synced=local; exit 0; fi\n"
            f"if command -v s5cmd >/dev/null 2>&1; then\n"
            f"  ($SE s5cmd {ep} --no-sign-request cp {shlex.quote(src + '*')} \"$MNT/\" 2>/dev/null || "
            f"$SE s5cmd {ep} cp {shlex.quote(src + '*')} \"$MNT/\") && $S touch \"$MNT/.phonos_cached\" && echo synced=s3\n"
            f"elif command -v aws >/dev/null 2>&1; then\n"
            f"  ($SE aws s3 sync {ep} {shlex.quote(src)} \"$MNT/\" --only-show-errors 2>/dev/null || "
            f"$S aws s3 sync {ep} --no-sign-request {shlex.quote(src)} \"$MNT/\" --only-show-errors) && "
            f"[ -n \"$($S ls -A \"$MNT\" 2>/dev/null)\" ] && $S touch \"$MNT/.phonos_cached\" && echo synced=s3\n"
            "fi\n"
        )
        rc, out = cloud_workers.capture_remote(rec, script, timeout=600)
        if rc == 0:
            for ln in out:
                if ln.startswith("synced="):
                    return ln.split("=", 1)[1].strip()
    except Exception as exc:  # noqa: BLE001 - container falls back to normal origin weight download
        logger.debug("Cloud weights sync for %s skipped: %s", model_id, exc)
    return ""


def _is_cloud_gpu_target(app, target: Dict[str, Any]) -> bool:
    """True when ``target`` is a managed cloud GPU worker (pool VM or single cloud worker)."""
    if not target or target.get("kind") != "worker":
        return False
    tid = str(target.get("id") or "")
    if not tid:
        return False
    try:
        from . import cloud_workers
        from .database import get_db

        with app.app_context():
            db = get_db()
            return _pool_target(db, tid) or (cloud_workers.record_for_target(db, tid) is not None)
    except Exception:  # noqa: BLE001
        return False


def _container_memory_limit(target: Dict[str, Any], name: str) -> int:
    try:
        out = subprocess.run(
            _docker(target, "inspect", "--format", "{{.HostConfig.Memory}}", name),
            capture_output=True, text=True, timeout=10, check=False,
        )
        return int((out.stdout or "").strip() or 0) if out.returncode == 0 else 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def _run_deploy(app, job_id, model, target, expose_lan, use_gpu, port, actor_id,
                env_options=None, hf_token="", options=None, *, autostart=False,
                memory_gb=None, forward_port=0, reuse_existing=False, image_registry="",
                image_tag="cu128", allow_build_fallback=True, shared_fs_cache=False,
                weights_s3_uri="", weights_s3_endpoint="") -> None:  # pragma: no cover - needs Docker
    from . import resource_guard
    from .database import get_db
    from .model_catalog import detect_gpus

    mid = model["id"]
    name = f"phonos-model-{mid}"
    image = f"phonos/model-{mid}:latest"
    registry = (image_registry or os.environ.get("PHONOS_MODEL_REGISTRY", "")).strip().rstrip("/")
    tag = (image_tag or os.environ.get("PHONOS_MODEL_REGISTRY_TAG", "cu128")).strip() or "cu128"
    try:
        _log(job_id, f"Target: {target['name']} {target.get('docker_host') or '(local Docker)'}", step="Checking Docker", state="running")
        info = target_docker_info(target)
        if not info.get("available"):
            raise RuntimeError(info.get("detail") or "Docker not available.")
        gpu = info.get("gpu_runtime") if use_gpu is None else bool(use_gpu)
        if gpu and not info.get("gpu_runtime"):
            raise RuntimeError("GPU requested but the NVIDIA container runtime is not installed on the target.")
        if model["gpu"] == "required" and not gpu:
            if target.get("id") == "local" and detect_gpus():
                raise RuntimeError(
                    f"{model['name']} needs GPU passthrough, and this host has an NVIDIA GPU, "
                    "but Docker does not have the NVIDIA Container Toolkit runtime enabled."
                )
            raise RuntimeError(f"{model['name']} needs an NVIDIA GPU, but none is available on {target['name']}.")
        if gpu and target.get("id") == "local":
            from .model_catalog import gpu_compute_problem

            problem = gpu_compute_problem(model, detect_gpus())
            if problem:  # remote targets are checked inside the container (PHONOS_MIN_COMPUTE_CAPABILITY)
                raise RuntimeError(problem)
        device = "cuda" if gpu else "cpu"
        _log(job_id, f"Docker {info.get('server_version')} · {info.get('cpus')} CPUs · {info.get('ram_gb')} GB RAM · device={device}")
        # Memory plan before anything is downloaded: a model that does not fit is refused here.
        cloud_gpu = bool(gpu and _is_cloud_gpu_target(app, target))
        plan = resource_guard.plan_memory(model, int(info.get("mem_total") or 0), gpu=bool(gpu),
                                          requested_gb=memory_gb, committed=committed_memory(target, exclude=name),
                                          ncpu=int(info.get("cpus") or 0), cloud_gpu=cloud_gpu)
        _log(job_id, f"Memory limit {plan['limit'] / resource_guard.GIB:.1f} GB (no extra swap)"
                     + (" [cloud GPU]" if cloud_gpu else "")
                     + (f", {plan['cpus']:g} CPUs" if plan.get("cpus") else "")
                     + ("; Phonos starts it when Phonos starts (autostart)" if autostart
                        else "; it only runs when started (not in autostart)"))
        if plan.get("warning"):
            _log(job_id, f"Warning: {plan['warning']}")
        if plan.get("recommendation"):
            _log(job_id, f"Recommendation: {plan['recommendation']}")

        # Tier 1 (Warm Wake): reuse the stopped container already baked on a hibernated VM's boot disk.
        reused = False
        if reuse_existing:
            existing = _docker_inspect(target, name)
            bound_port = _container_host_port(target, name) if existing else None
            if (existing and existing.get("state") in ("running", "exited", "created", "paused")
                    and bound_port is not None and bound_port == port):
                cur_mem = _container_memory_limit(target, name)
                if cur_mem and cur_mem < plan["limit"]:
                    mb = max(256, int(plan["limit"] // resource_guard.MIB))
                    upd = subprocess.run(
                        _docker(target, "update", "--memory", f"{mb}m", "--memory-swap", f"{mb}m", name),
                        capture_output=True, text=True, timeout=30, check=False,
                    )
                    if upd.returncode == 0:
                        _log(job_id, f"Upgraded cached container {name} memory limit from "
                                     f"{cur_mem / resource_guard.GIB:.1f} GB to {plan['limit'] / resource_guard.GIB:.1f} GB.")
                _log(job_id, f"Warm wake: reusing cached container {name} (skipping build & weight download)",
                     step="Starting container")
                estate = existing["state"]
                if estate == "paused":
                    rc = _stream(job_id, _docker(target, "unpause", name), 120)
                    reused = (rc == 0)
                elif estate == "running":
                    # Restart in case reuse_existing was triggered after health-check failure on a wedged container.
                    rc = _stream(job_id, _docker(target, "restart", name), 180)
                    reused = (rc == 0)
                else:
                    rc = _stream(job_id, _docker(target, "start", name), 180)
                    reused = (rc == 0)

        if not reused:
            # Tier 2 (Prebuilt Registry Pull): pull prebuilt cu128 image instead of building from scratch on the GPU.
            pulled = False
            if registry and gpu:
                reg_image = f"{registry}/phonos-model-{mid}:{tag}"
                _log(job_id, f"Pulling prebuilt image {reg_image} (skips docker build)", step="Pulling prebuilt image")
                _try_cloud_registry_login(app, target, registry)
                rc_pull = _stream(job_id, _docker(target, "pull", reg_image), 1200)
                if rc_pull == 0:
                    image = reg_image
                    pulled = True
                elif not allow_build_fallback:
                    raise RuntimeError(f"Prebuilt image {reg_image} could not be pulled (exit {rc_pull}) and build fallback is off.")
                else:
                    _log(job_id, f"Prebuilt image {reg_image} not available; falling back to docker build.")

            # Tier 3 (Build Fallback): build from local Dockerfile recipe.
            if not pulled:
                torch_cuda = torch_cuda_for(target_compute_capability(app, target)) if gpu else "cu124"
                if gpu and torch_cuda != "cu124":
                    _log(job_id, f"Blackwell-class GPU: building with PyTorch for CUDA {torch_cuda[2:4]}.{torch_cuda[4:]}")
                _log(job_id, "", step="Building container (downloads code and libraries)")
                rc = _stream(job_id, _docker(target, "build", "--pull", "-t", image, "--build-arg", f"DEVICE={device}",
                                             "--build-arg", f"TORCH_CUDA={torch_cuda}",
                                             "-f", recipe_dockerfile(mid), recipes_root()), 3 * 3600)
                if rc != 0:
                    detail = summarize_deploy_error(_job_log_snapshot(job_id))
                    raise RuntimeError(f"docker build failed (exit {rc}): {detail}" if detail else f"docker build failed (exit {rc}).")

            _check_cancelled(job_id)
            weights_cached = False
            if weights_s3_uri and not shared_fs_cache:
                synced = _try_cloud_weights_sync(app, target, mid, weights_s3_uri, weights_s3_endpoint)
                if synced:
                    weights_cached = True
                    _log(job_id, f"Hydrated model weights from regional cache ({synced}).")

            _log(job_id, "", step="Starting container")
            subprocess.run(_docker(target, "rm", "-f", name), capture_output=True, timeout=60, check=False)
            bind = "0.0.0.0" if expose_lan else "127.0.0.1"
            cache_mount = f"/mnt/phonos-cache/{mid}:/cache:ro" if shared_fs_cache else f"phonos-model-{mid}-cache:/cache"
            if shared_fs_cache:
                weights_cached = True
            run = ["run", "-d", "--name", name, *resource_guard.docker_run_args(plan, autostart=autostart),
                   "-p", f"{bind}:{port}:{CONTAINER_PORT}",
                   "-v", cache_mount, "--label", f"phonos.model={mid}", "-e", f"PHONOS_DEVICE={device}",
                   "-e", "PHONOS_SKIP_WARMUP_IF_CACHED=1",
                   "--add-host", "host.docker.internal:host-gateway"]
            if gpu and model.get("min_compute_capability"):
                run += ["-e", f"PHONOS_MIN_COMPUTE_CAPABILITY={model['min_compute_capability']}"]
            for k, v in sorted((env_options or {}).items()):
                run += ["-e", f"{k}={v}"]
            run_env = None
            if hf_token:
                # "-e HF_TOKEN" (no value) copies it from this process, so it stays out of the command line.
                run += ["-e", "HF_TOKEN"]
                run_env = dict(os.environ, HF_TOKEN=hf_token)
            if gpu:
                run += ["--gpus", "all"]
            rc = _stream(job_id, _docker(target, *run, image), 600, env=run_env)
            if rc != 0:
                detail = summarize_deploy_error(_job_log_snapshot(job_id))
                raise RuntimeError(f"docker run failed (exit {rc}): {detail}" if detail else f"docker run failed (exit {rc}).")

        # Remote worker: the model listens on the worker's localhost; Phonos talks to it through its local
        # forwarder (mutual TLS to the worker, then CONNECT to the model port).
        base = f"http://127.0.0.1:{forward_port}" if forward_port else f"http://{_url_host(target['address'])}:{port}"
        _log(job_id, f"Waiting for {base}{HEALTH_PATH}" + (" (warm wake)" if reused else " (first start downloads the model weights — can take a while)"),
             step="Warming up" if reused else "Downloading weights / warming up")
        deadline = time.monotonic() + 3 * 3600
        seen_log_lines: set[str] = set()
        last_log_poll = 0.0
        while time.monotonic() < deadline:
            _check_cancelled(job_id)
            http_code, health_body = probe_status(base, timeout=3)
            if http_code is not None and 200 <= http_code < 300:
                _log_hardware(job_id, health_body)
                break
            if http_code == 503 and health_body.get("error"):
                tail = _tail_container_logs(target, name, tail=40)
                if tail:
                    for ln in tail.splitlines():
                        _log(job_id, ln)
                raise RuntimeError(f"Model initialization failed: {health_body['error']}")

            inspected = _docker_inspect(target, name)
            if inspected:
                if inspected["oom_killed"]:
                    tail = _tail_container_logs(target, name, tail=30)
                    for ln in tail.splitlines():
                        _log(job_id, ln)
                    raise RuntimeError(
                        f"Container was stopped out of memory (OOM) at its {plan['limit'] / resource_guard.GIB:.1f} GB "
                        "limit during model loading; the rest of the machine was protected. Use a GPU, a larger "
                        "machine or a higher memory limit.")
                if inspected["state"] in ("exited", "dead"):
                    tail = _tail_container_logs(target, name, tail=40)
                    for ln in tail.splitlines():
                        _log(job_id, ln)
                    why = resource_guard.explain_exit_code(inspected["exit_code"])
                    raise RuntimeError(f"Container {inspected['state']} during startup (exit code {inspected['exit_code']}"
                                       + (f": {why}" if why else "") + ").")
                if inspected["restarts"] >= 2:
                    tail = _tail_container_logs(target, name, tail=40)
                    for ln in tail.splitlines():
                        _log(job_id, ln)
                    raise RuntimeError(f"Container is crash-looping ({inspected['restarts']} restarts).")

            if time.monotonic() - last_log_poll >= 20.0:
                last_log_poll = time.monotonic()
                tail = _tail_container_logs(target, name, tail=15)
                for ln in tail.splitlines():
                    stripped = ln.strip()
                    if stripped and stripped not in seen_log_lines:
                        seen_log_lines.add(stripped)
                        _log(job_id, stripped)
            for _ in range(2):  # fast 2s poll (still notices a removal within a second)
                _check_cancelled(job_id)
                time.sleep(1)
        else:
            tail = _tail_container_logs(target, name, tail=40)
            for ln in tail.splitlines():
                _log(job_id, ln)
            raise RuntimeError("Container did not become healthy in time. Check the logs.")

        url = base + model["api_path"]
        with app.app_context(), _STORE_LOCK:
            # Under the store lock: a removal either cancels before this point or clears what is written here.
            _check_cancelled(job_id)
            db = get_db()
            _set_override(db, model, url, actor_id)
            runnable = _register_custom_model(db, model, url, actor_id)
            _save_deployment(db, mid, {"target": target["id"], "port": port, "expose_lan": expose_lan, "device": device, "options": options or {},
                                       "autostart": bool(autostart), "status": "running", "live_state": "running", "container": name, "image": image,
                                       "url": url, "error": "", **({"forward_port": forward_port} if forward_port else {})})
        if forward_port:
            from . import remote_links

            remote_links.release_forward(target["id"], mid)  # the deployment record now keeps the forwarder
        with _JOBS_LOCK:
            _JOBS[job_id]["url"] = url
        if runnable:
            _log(job_id, f"Registered '{model['name']} (self-hosted)' under Custom Models - you can run it right away.")
        if model.get("builtin_ids"):
            # Jobs reload the endpoint for every run and the direct-run routes look it up per request. Only a
            # standalone GPU worker process reads it once at start, so restarting is needed for those alone.
            _log(job_id, f"Ready: {url}. New {model['name']} jobs and the built-in card use it right away; "
                         "separate GPU worker processes pick it up when they restart.", step="Ready", state="done")
        else:
            _log(job_id, f"Ready: {url}.", step="Ready", state="done")
    except Exception as exc:  # noqa: BLE001
        if forward_port:
            from . import remote_links

            remote_links.release_forward(target["id"], mid)
        if isinstance(exc, DeployCancelled) or _cancelled(job_id):
            # The model was removed meanwhile: take away a container this job may have created, write no record.
            try:
                subprocess.run(_docker(target, "rm", "-f", name), capture_output=True, timeout=60, check=False)
            except (OSError, subprocess.SubprocessError):
                pass
            logger.info("Deploy of %s cancelled: the model was removed.", mid)
            _log(job_id, "Cancelled: the model was removed while it was being deployed.", step="Cancelled",
                 state="failed")
            return
        logger.warning("Deploy of %s failed: %s", mid, exc)
        try:
            with app.app_context():
                _save_deployment(get_db(), mid, {"target": target["id"], "port": port, "expose_lan": expose_lan,
                                                 "status": "failed", "error": str(exc)[:400], "container": name})
        except Exception:  # noqa: BLE001
            pass
        _log(job_id, f"Failed: {exc}", step="Failed", state="failed")
