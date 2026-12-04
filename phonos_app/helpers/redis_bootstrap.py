"""Make sure Phonos has a working Redis when it starts (called by the launcher).

Order:

1. ``PHONOS_REDIS_MODE=memory`` (or ``PHONOS_MANAGED_REDIS=0``, or running inside the
   compose stack) → leave the configuration alone.
2. The configured Redis (environment or ``.env``: REDIS_HOST / REDIS_PORT / REDIS_PASSWORD)
   answers PING with those credentials → use it.
3. Otherwise run a **Phonos-managed Redis** on 127.0.0.1 with a generated password,
   stored in ``<data>/redis.json`` (mode 0600) and reused on every start:
   a. via Docker — container ``phonos-db-core`` from the ``redis-7`` template of
      Server Settings → Containers (labelled ``phonos.core``, so it cannot be removed there);
   b. via a local ``redis-server`` binary (config file with the password, daemonised).
4. Neither possible → the app keeps its in-memory single-process fallback, and this
   function says why.

Playground and Production share the managed Redis on different databases (1 and 0).
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_PORT = 6381  # not 6379: keeps clear of a Redis that another install may already run
PORT_RANGE = range(6381, 6400)
CONTAINER_NAME = "core"  # -> phonos-db-core
MODE_DB = {"production": 0, "playground": 1}
WAIT_S = 20.0


def _ping(host: str, port: int, password: Optional[str], timeout: float = 2.0) -> Tuple[bool, str]:
    try:
        import redis

        client = redis.Redis(host=host, port=port, password=password or None, socket_connect_timeout=timeout,
                             socket_timeout=timeout)
        client.ping()
        return True, "ok"
    except Exception as exc:  # noqa: BLE001 - any failure means "not usable"
        return False, f"{type(exc).__name__}: {exc}"[:200]


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) != 0


def _configured() -> Optional[Dict[str, Any]]:
    """Redis settings from the environment or .env, or None when nothing is configured."""
    values = {k: os.environ.get(k) for k in ("REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD")}
    if not values["REDIS_HOST"]:
        try:
            from dotenv import dotenv_values

            env_file = Path(__file__).resolve().parents[2] / ".env"
            file_vals = dotenv_values(env_file) if env_file.is_file() else {}
            for k in values:
                values[k] = values[k] or file_vals.get(k)
        except Exception:  # noqa: BLE001
            pass
    if not values["REDIS_HOST"]:
        return None
    try:
        port = int(values["REDIS_PORT"] or 6379)
    except ValueError:
        port = 6379
    return {"host": values["REDIS_HOST"], "port": port, "password": values["REDIS_PASSWORD"] or None}


def state_path(base_dir: Path) -> Path:
    return Path(base_dir) / "redis.json"


def load_state(base_dir: Path) -> Dict[str, Any]:
    path = state_path(base_dir)
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict) and data.get("password") and int(data.get("port", 0)) in PORT_RANGE:
            return data
    except (OSError, ValueError, TypeError):
        pass
    port = next((p for p in PORT_RANGE if _port_free(p)), DEFAULT_PORT)
    data = {"port": port, "password": secrets.token_urlsafe(24), "backend": ""}
    save_state(base_dir, data)
    return data


def save_state(base_dir: Path, data: Dict[str, Any]) -> None:
    path = state_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _wait(port: int, password: str, deadline_s: Optional[float] = None) -> bool:
    end = time.monotonic() + (WAIT_S if deadline_s is None else deadline_s)
    while time.monotonic() < end:
        if _ping("127.0.0.1", port, password, timeout=1.0)[0]:
            return True
        time.sleep(0.5)
    return False


def _start_docker(state: Dict[str, Any]) -> Tuple[bool, str]:
    from . import container_manager as cm

    st = cm.status()
    if not st.get("available"):
        return False, st.get("detail") or "Docker not available"
    name = f"phonos-db-{CONTAINER_NAME}"
    try:
        info = cm.client().json("GET", f"/containers/{name}/json")
    except cm.DockerError as exc:
        if exc.status != 404:
            return False, str(exc)
        info = None
    if info:
        labels = (info.get("Config") or {}).get("Labels") or {}
        if labels.get("phonos.core") != "true":
            return False, f"A container named {name} exists but was not created by Phonos for this purpose."
        env = dict(e.split("=", 1) for e in (info.get("Config") or {}).get("Env") or [] if "=" in e)
        binding = (((info.get("HostConfig") or {}).get("PortBindings") or {}).get("6379/tcp") or [{}])[0]
        if env.get("REDIS_PASSWORD") != state["password"] or str(binding.get("HostPort")) != str(state["port"]):
            # Credentials file was replaced: recreate so they match again (the data volume is kept).
            cm.client().json("DELETE", f"/containers/{info['Id']}", params={"force": "1"})
            info = None
        elif (info.get("State") or {}).get("Status") != "running":
            cm.client().json("POST", f"/containers/{info['Id']}/start", timeout=40)
            return True, "started existing container"
        else:
            return True, "container already running"
    spec = cm.validate_create({"template": "redis-7", "name": CONTAINER_NAME, "host_port": state["port"],
                               "memory_mb": 512, "cpus": 1.0})
    if cm._published_host_ports() & {state["port"]}:
        return False, f"port {state['port']} is used by another container"
    cm._ensure_image(spec, lambda msg: logger.info("Redis: %s", msg))
    cm._create_and_start(spec, "phonos", lambda msg: None, keep_secrets={"REDIS_PASSWORD": state["password"]},
                         extra_labels={"phonos.core": "true"})
    return True, "created container"


def _start_binary(state: Dict[str, Any], base_dir: Path) -> Tuple[bool, str]:
    exe = shutil.which("redis-server")
    if not exe:
        return False, "redis-server is not installed"
    work = Path(base_dir) / "redis"
    work.mkdir(parents=True, exist_ok=True)
    conf = work / "redis.conf"
    fd = os.open(str(conf), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join([
            "bind 127.0.0.1", f"port {int(state['port'])}", f"requirepass {state['password']}",
            f"dir {work}", "save 60 1", "appendonly no", "daemonize yes",
            f"pidfile {work / 'redis.pid'}", f"logfile {work / 'redis.log'}", "protected-mode yes", "",
        ]))
    proc = subprocess.run([exe, str(conf)], capture_output=True, text=True, timeout=15, check=False)
    if proc.returncode != 0:
        return False, f"redis-server failed: {(proc.stderr or proc.stdout).strip()[:200]}"
    return True, "started redis-server"


def _apply(host: str, port: int, password: Optional[str], db: Optional[int]) -> None:
    os.environ["REDIS_HOST"] = host
    os.environ["REDIS_PORT"] = str(port)
    if password:
        os.environ["REDIS_PASSWORD"] = password
    else:
        os.environ.pop("REDIS_PASSWORD", None)
    if db is not None:
        os.environ["REDIS_DB"] = str(db)


def ensure_redis(base_dir: Path, mode: Optional[str] = None) -> Dict[str, Any]:
    """Configure REDIS_* in the environment for a working Redis. Never raises.

    Returns ``{"backend": "configured" | "docker" | "binary" | "memory" | "skipped", "detail": str}``.
    """
    if os.environ.get("PHONOS_REDIS_MODE", "").strip().lower() in ("memory", "inmemory", "disabled", "none") \
            or os.environ.get("PHONOS_MANAGED_REDIS", "1") == "0" or os.environ.get("PHONOS_IN_DOCKER") == "1":
        return {"backend": "skipped", "detail": "managed Redis disabled by configuration"}
    db = MODE_DB.get(mode or "")
    try:
        cfg = _configured()
        if cfg:
            ok, why = _ping(cfg["host"], cfg["port"], cfg["password"])
            if ok:
                # The launcher's parent process may already have pointed us at the managed Redis:
                # then keep Playground and Production on their own databases.
                managed = state_path(base_dir).is_file() and cfg["host"] in ("127.0.0.1", "localhost") \
                    and cfg["port"] == load_state(base_dir)["port"]
                _apply(cfg["host"], cfg["port"], cfg["password"], db if managed else None)
                return {"backend": "managed" if managed else "configured", "detail": f"{cfg['host']}:{cfg['port']}"}
            logger.info("Configured Redis %s:%s is not usable (%s); using a Phonos-managed Redis.",
                        cfg["host"], cfg["port"], why)
        state = load_state(base_dir)
        if _ping("127.0.0.1", state["port"], state["password"])[0]:
            _apply("127.0.0.1", state["port"], state["password"], db)
            return {"backend": state.get("backend") or "managed", "detail": f"127.0.0.1:{state['port']} (already running)"}
        reasons = []
        for backend, starter in (("docker", lambda: _start_docker(state)), ("binary", lambda: _start_binary(state, base_dir))):
            try:
                ok, why = starter()
                if backend == "docker" and ok and why == "container already running" and not _ping("127.0.0.1", state["port"], state["password"], timeout=1.0)[0]:
                    from . import container_manager as cm
                    cm.client().json("POST", f"/containers/phonos-db-{CONTAINER_NAME}/restart", timeout=40)
                    why = "restarted unresponsive container"
            except Exception as exc:  # noqa: BLE001 - try the next backend
                ok, why = False, f"{type(exc).__name__}: {exc}"
            if ok and _wait(state["port"], state["password"]):
                state["backend"] = backend
                save_state(base_dir, state)
                _apply("127.0.0.1", state["port"], state["password"], db)
                return {"backend": backend, "detail": f"127.0.0.1:{state['port']} ({why})"}
            reasons.append(f"{backend}: {why if not ok else 'did not answer in time'}")
        return {"backend": "memory", "detail": "; ".join(reasons)}
    except Exception as exc:  # noqa: BLE001 - startup must continue
        logger.warning("Redis bootstrap failed: %s", exc)
        return {"backend": "memory", "detail": str(exc)[:200]}
