"""Download, build, deploy and auto-detect self-hosted models (Server Settings → Model Library).

* Deploy targets: "This server" (local Docker) or any Docker host on the LAN
  (``ssh://user@192.168.1.20`` — uses the SSH keys of the account running Phonos —
  or ``tcp://192.168.1.20:2375``).
* Deploying = ``docker build`` of the Phonos recipe in ``services/models/<id>`` (the build
  context is streamed to the target, so remote hosts need nothing pre-installed except
  Docker) + ``docker run`` with a persistent weights cache volume. Weights download on
  the container's first start.
* Each deployment has an "expose to LAN" flag: off binds the container to 127.0.0.1 on
  its host (only usable for the local target), on binds 0.0.0.0.
* When healthy, the built-in Phonos model is pointed at the container
  (``phonos_model_endpoint_overrides``) — applies after a Phonos restart.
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

_DOCKER_HOST_RE = re.compile(r"^(ssh://[A-Za-z0-9._-]+@[A-Za-z0-9.\-:\[\]]+|tcp://[A-Za-z0-9.\-\[\]]+:\d{2,5})$")
_ADDR_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]{1,253}$")
LOCAL_TARGET = {"id": "local", "name": "This server", "docker_host": "", "address": "127.0.0.1"}

_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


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


def save_target(db, name: str, docker_host: str, address: str = "") -> Dict[str, Any]:
    docker_host = (docker_host or "").strip()
    if not _DOCKER_HOST_RE.match(docker_host):
        raise ValueError("Docker host must look like ssh://user@192.168.1.20 or tcp://192.168.1.20:2375.")
    if not address:
        address = re.sub(r"^(ssh://[^@]+@|tcp://)", "", docker_host).rsplit(":", 1)[0] if docker_host.startswith("tcp://") \
            else re.sub(r"^ssh://[^@]+@", "", docker_host).split(":")[0]
    address = address.strip().strip("[]")
    if not _ADDR_RE.match(address):
        raise ValueError("Invalid machine address.")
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
    _set_json(db, "model_targets", [t for t in _get_json(db, "model_targets", []) if t.get("id") != target_id])


def list_deployments(db) -> Dict[str, Dict[str, Any]]:
    d = _get_json(db, "model_deployments", {})
    return d if isinstance(d, dict) else {}


def _save_deployment(db, model_id: str, data: Optional[Dict[str, Any]]) -> None:
    deps = list_deployments(db)
    if data is None:
        deps.pop(model_id, None)
    else:
        deps[model_id] = dict(deps.get(model_id, {}), **data, updated_at=_now())
    _set_json(db, "model_deployments", deps)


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


def _register_custom_model(db, model: Dict[str, Any], url: str, actor_id: Optional[int]) -> Optional[int]:
    """Create or refresh the shared custom model that runs this endpoint. Never fails the caller."""
    spec = RUN_SPECS.get(model["id"])
    if not spec or not actor_id:
        return None
    from .user_models import create_user_model, update_user_model

    fields = {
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
            model_name=f"{model['name']} (self-hosted)",
            model_description=f"{model['task']}. Managed by Server Settings -> Model Library.",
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


# --------------------------------------------------------------------------- health / detection
def probe_info(url_base: str, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
    """Health payload of a ready model server (``{}`` if it has no JSON body), else ``None``."""
    try:
        req = urllib.request.Request(url_base.rstrip("/") + HEALTH_PATH, headers={"User-Agent": "phonos-model-scan/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - admin-configured LAN hosts
            if not 200 <= resp.status < 300:
                return None
            try:
                body = json.loads(resp.read(4096).decode("utf-8", "replace"))
            except ValueError:
                return {}
            return body if isinstance(body, dict) else {}
    except Exception:  # noqa: BLE001
        return None


def probe(url_base: str, timeout: float = 1.5) -> bool:
    return probe_info(url_base, timeout) is not None


def identify(info: Dict[str, Any]) -> Optional[str]:
    """Catalog id for a Phonos container, which names its model in the health payload."""
    name = str(info.get("model") or "").strip().lower()
    if not name:
        return None
    for m in CATALOG:
        if name in (m["id"], m["name"].lower()) or m["name"].lower().startswith(name):
            return m["id"]
    return None


def scan(db) -> List[Dict[str, Any]]:
    """Find running model servers on all known hosts.

    Returns ``[{model_id, base_url, source}]``. ``model_id`` is ``None`` for a healthy
    server on the shared port 8000 that does not say which model it is (e.g. an NVIDIA
    NIM container): the admin picks the model instead of Phonos guessing.
    """
    hosts = ["127.0.0.1"] + [t["address"] for t in list_targets(db) if t["id"] != "local"] + get_scan_hosts(db)
    hosts = list(dict.fromkeys(hosts))
    default_ports = {m["default_port"]: m["id"] for m in CATALOG}
    candidates = []
    for h in hosts:
        host = f"[{h}]" if ":" in h and not h.startswith("[") else h
        candidates.extend((f"http://{host}:{port}", port) for port in [*default_ports, CONTAINER_PORT])
    with ThreadPoolExecutor(max_workers=32) as pool:
        results = list(pool.map(lambda c: (c, probe_info(c[0])), candidates))

    found: List[Dict[str, Any]] = []
    for (base, port), info in results:
        if info is None:
            continue
        model_id = identify(info)
        if model_id:
            found.append({"model_id": model_id, "base_url": base, "source": "reported by the server", "running": True})
        elif port in default_ports:
            found.append({"model_id": default_ports[port], "base_url": base,
                          "source": "assumed from the port number", "running": True})
        else:
            found.append({"model_id": None, "base_url": base, "source": "unidentified model server", "running": True})

    for t in list_targets(db):
        for c in docker_ps(t):
            mid = c.get("model_id")
            if mid in CATALOG_BY_ID and c.get("host_port"):
                base = f"http://{t['address']}:{c['host_port']}"
                if not any(f["model_id"] == mid and f["base_url"] == base for f in found):
                    found.append({"model_id": mid, "base_url": base, "source": f"docker on {t['name']}",
                                  "running": c.get("state") == "running"})
    return found


# --------------------------------------------------------------------------- docker helpers
def _docker(target: Dict[str, Any], *args: str) -> List[str]:
    exe = shutil.which("docker") or "docker"
    return [exe] + (["-H", target["docker_host"]] if target.get("docker_host") else []) + list(args)


def docker_ps(target: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not shutil.which("docker"):
        return []
    try:
        out = subprocess.run(
            _docker(target, "ps", "-a", "--filter", "label=phonos.model", "--format", "{{json .}}"),
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        labels = dict(kv.split("=", 1) for kv in (d.get("Labels") or "").split(",") if "=" in kv)
        m = re.search(r":(\d+)->%d/tcp" % CONTAINER_PORT, d.get("Ports") or "")
        rows.append({"name": d.get("Names"), "model_id": labels.get("phonos.model"), "state": d.get("State"),
                     "status": d.get("Status"), "host_port": int(m.group(1)) if m else None})
    return rows


def container_action(db, model_id: str, action: str) -> str:
    dep = list_deployments(db).get(model_id)
    if not dep:
        raise ValueError("This model is not deployed.")
    target = get_target(db, dep["target"])
    if not target:
        raise ValueError("Deploy target no longer exists.")
    name = dep.get("container") or f"phonos-model-{model_id}"
    if action == "logs":
        out = subprocess.run(_docker(target, "logs", "--tail", "200", name), capture_output=True, text=True, timeout=30, check=False)
        return (out.stdout + out.stderr)[-20000:]
    if action not in ("start", "stop", "restart", "remove"):
        raise ValueError("Unknown action.")
    cmd = _docker(target, "rm", "-f", name) if action == "remove" else _docker(target, action, name)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    if out.returncode != 0 and action != "remove":
        raise RuntimeError((out.stderr or out.stdout or "docker failed").strip()[:400])
    if action == "remove":
        stop_using(db, model_id)
        _save_deployment(db, model_id, None)
        return "Removed. The built-in model uses its default endpoint again after a restart."
    _save_deployment(db, model_id, {"status": "running" if action in ("start", "restart") else "stopped"})
    return "Done."


# --------------------------------------------------------------------------- deploy jobs
def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    with _JOBS_LOCK:
        j = _JOBS.get(job_id)
        return dict(j, log=list(j["log"][-400:])) if j else None


def active_job_for(model_id: str) -> Optional[str]:
    with _JOBS_LOCK:
        for jid, j in _JOBS.items():
            if j["model_id"] == model_id and j["state"] in ("queued", "running"):
                return jid
    return None


def start_deploy(app, db, model_id: str, target_id: str, *, expose_lan: bool, use_gpu: Optional[bool],
                 port: Optional[int], actor_id: Optional[int]) -> str:
    model = CATALOG_BY_ID.get(model_id)
    if not model or not model.get("deployable"):
        raise ValueError("This model cannot be deployed automatically yet.")
    if not os.path.isfile(recipe_dockerfile(model_id)):
        raise ValueError("Container recipe missing for this model.")
    target = get_target(db, target_id)
    if not target:
        raise ValueError("Unknown deploy target.")
    if target["id"] != "local" and not expose_lan:
        raise ValueError("Models on another machine must be exposed to the LAN so Phonos can reach them.")
    if active_job_for(model_id):
        raise ValueError("A deployment for this model is already running.")
    port = int(port or model["default_port"])
    if not 1024 <= port <= 65535:
        raise ValueError("Port must be between 1024 and 65535.")
    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _JOBS[job_id] = {"id": job_id, "model_id": model_id, "target": target_id, "state": "queued",
                         "step": "Queued", "log": [], "started_at": _now(), "url": None}
    th = threading.Thread(
        target=_run_deploy, name=f"deploy-{model_id}",
        args=(app, job_id, model, target, expose_lan, use_gpu, port, actor_id), daemon=True,
    )
    th.start()
    return job_id


def _log(job_id: str, line: str, *, step: Optional[str] = None, state: Optional[str] = None) -> None:
    with _JOBS_LOCK:
        j = _JOBS[job_id]
        if line:
            j["log"].append(line.rstrip()[:500])
            if len(j["log"]) > 2000:
                del j["log"][:500]
        if step:
            j["step"] = step
        if state:
            j["state"] = state


def _stream(job_id: str, cmd: List[str], timeout: float) -> int:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    t0 = time.monotonic()
    assert proc.stdout is not None
    for line in proc.stdout:
        _log(job_id, line)
        if time.monotonic() - t0 > timeout:
            proc.kill()
            _log(job_id, f"Timed out after {int(timeout)} s.")
            return 124
    return proc.wait()


def _run_deploy(app, job_id, model, target, expose_lan, use_gpu, port, actor_id) -> None:  # pragma: no cover - needs Docker
    from .database import get_db

    mid = model["id"]
    name = f"phonos-model-{mid}"
    image = f"phonos/model-{mid}:latest"
    try:
        _log(job_id, f"Target: {target['name']} {target.get('docker_host') or '(local Docker)'}", step="Checking Docker", state="running")
        info = docker_info(target.get("docker_host", ""))
        if not info.get("available"):
            raise RuntimeError(info.get("detail") or "Docker not available.")
        gpu = info.get("gpu_runtime") if use_gpu is None else bool(use_gpu)
        if gpu and not info.get("gpu_runtime"):
            raise RuntimeError("GPU requested but the NVIDIA container runtime is not installed on the target.")
        if model["gpu"] == "required" and not gpu:
            raise RuntimeError(f"{model['name']} needs an NVIDIA GPU, but none is available on {target['name']}.")
        device = "cuda" if gpu else "cpu"
        _log(job_id, f"Docker {info.get('server_version')} · {info.get('cpus')} CPUs · {info.get('ram_gb')} GB RAM · device={device}")

        _log(job_id, "", step="Building container (downloads code and libraries)")
        rc = _stream(job_id, _docker(target, "build", "--pull", "-t", image, "--build-arg", f"DEVICE={device}",
                                     "-f", recipe_dockerfile(mid), recipes_root()), 3 * 3600)
        if rc != 0:
            raise RuntimeError(f"docker build failed (exit {rc}).")

        _log(job_id, "", step="Starting container")
        subprocess.run(_docker(target, "rm", "-f", name), capture_output=True, timeout=60, check=False)
        bind = "0.0.0.0" if expose_lan else "127.0.0.1"
        run = ["run", "-d", "--name", name, "--restart", "unless-stopped", "-p", f"{bind}:{port}:{CONTAINER_PORT}",
               "-v", f"phonos-model-{mid}-cache:/cache", "--label", f"phonos.model={mid}", "-e", f"PHONOS_DEVICE={device}"]
        if gpu:
            run += ["--gpus", "all"]
        rc = _stream(job_id, _docker(target, *run, image), 600)
        if rc != 0:
            raise RuntimeError(f"docker run failed (exit {rc}).")

        base = f"http://{target['address']}:{port}"
        _log(job_id, f"Waiting for {base}{HEALTH_PATH} (first start downloads the model weights — can take a while)",
             step="Downloading weights / warming up")
        deadline = time.monotonic() + 3 * 3600
        while time.monotonic() < deadline:
            if probe(base, timeout=3):
                break
            time.sleep(10)
        else:
            raise RuntimeError("Container did not become healthy in time. Check the logs.")

        url = base + model["api_path"]
        with app.app_context():
            db = get_db()
            _set_override(db, model, url, actor_id)
            runnable = _register_custom_model(db, model, url, actor_id)
            _save_deployment(db, mid, {"target": target["id"], "port": port, "expose_lan": expose_lan, "device": device,
                                       "status": "running", "container": name, "image": image, "url": url, "error": ""})
        with _JOBS_LOCK:
            _JOBS[job_id]["url"] = url
        if runnable:
            _log(job_id, f"Registered '{model['name']} (self-hosted)' under Custom Models - you can run it right away.")
        _log(job_id, f"Ready: {url}. Restart Phonos so the built-in {model['name']} pages use it too.", step="Ready", state="done")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Deploy of %s failed: %s", mid, exc)
        try:
            with app.app_context():
                _save_deployment(get_db(), mid, {"target": target["id"], "port": port, "expose_lan": expose_lan,
                                                 "status": "failed", "error": str(exc)[:400], "container": name})
        except Exception:  # noqa: BLE001
            pass
        _log(job_id, f"Failed: {exc}", step="Failed", state="failed")
