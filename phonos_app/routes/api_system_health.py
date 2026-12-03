"""Server Settings → Overview: system health snapshot for administrators.

``GET /api/admin/system-health`` returns host resources, database, services,
API-key status and network info without any third-party dependency (no psutil).
"""
from __future__ import annotations

import os
import platform
import shutil
import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict

from flask import jsonify, request, send_file

from config import Config
from ..app import app
from ..helpers import admin_required, get_db
from ..version import APP_VERSION

_STARTED = time.time()


def _status(ok: bool | None, warn: bool = False) -> str:
    if ok is None:
        return "unknown"
    if not ok:
        return "error"
    return "warn" if warn else "ok"


def _meminfo() -> Dict[str, Any]:
    try:
        vals = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                k, v = line.split(":", 1)
                vals[k.strip()] = int(v.strip().split()[0]) * 1024
        total = vals.get("MemTotal", 0)
        avail = vals.get("MemAvailable", vals.get("MemFree", 0))
        used_pct = round(100 * (total - avail) / total, 1) if total else None
        return {"total": total, "available": avail, "used_pct": used_pct,
                "status": _status(True, warn=bool(used_pct and used_pct > 90))}
    except Exception:  # noqa: BLE001 - non-Linux hosts
        return {"total": None, "available": None, "used_pct": None, "status": "unknown"}


def _cpu() -> Dict[str, Any]:
    cores = os.cpu_count() or 1
    try:
        l1, l5, l15 = os.getloadavg()
    except (AttributeError, OSError):
        return {"cores": cores, "load": None, "load_pct": None, "status": "unknown"}
    pct = round(100 * l1 / cores, 1)
    return {"cores": cores, "load": [round(l1, 2), round(l5, 2), round(l15, 2)], "load_pct": pct,
            "status": _status(True, warn=pct > 90)}


def _disk(path: Path) -> Dict[str, Any]:
    try:
        path.mkdir(parents=True, exist_ok=True)
        from ..helpers.disk_space import disk_usage

        du = disk_usage(path)
        free_pct = round(100 * du.free / du.total, 1) if du.total else None
        low = du.free < 5 * 1024 ** 3  # models and databases need tens of GB
        return {"path": str(path), "total": du.total, "free": du.free, "free_pct": free_pct,
                "limited_by": du.limited_by,
                "status": _status(free_pct is None or (free_pct > 5 and du.free > 1024 ** 3),
                                  warn=bool(low or (free_pct is not None and free_pct < 15)))}
    except Exception as exc:  # noqa: BLE001
        return {"path": str(path), "status": "error", "error": str(exc)}


def _database() -> Dict[str, Any]:
    url = str(getattr(Config, "DATABASE_URL", "") or os.environ.get("DATABASE_URL", ""))
    backend = "sqlite" if url.startswith("sqlite") else "postgresql"
    info: Dict[str, Any] = {"backend": backend}
    t0 = time.perf_counter()
    try:
        db = get_db()
        db.execute("SELECT 1").fetchone()
        info["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        info["users"] = int(list(dict(db.execute("SELECT COUNT(*) AS c FROM users").fetchone()).values())[0])
        info["status"] = _status(True, warn=info["latency_ms"] > 250)
    except Exception as exc:  # noqa: BLE001
        info.update(status="error", error=str(exc)[:200])
    if backend == "sqlite":
        try:
            info["size"] = os.path.getsize(url.split("sqlite:///", 1)[-1])
        except OSError:
            info["size"] = None
    return info


def _redis() -> Dict[str, Any]:
    try:
        from ..app import get_redis_connection

        conn = get_redis_connection()
        if conn is None or type(conn).__name__ == "_InMemoryRedis":
            return {"status": "unknown", "label": "In-memory",
                    "detail": "No Redis server — single-process fallback. Queued dashboard jobs need Redis, MRS and workers."}
        conn.ping()
        return {"status": "ok", "label": "OK", "detail": "Connected"}
    except Exception as exc:  # noqa: BLE001
        return {"status": "warn", "detail": f"Unavailable: {str(exc)[:120]} (in-memory fallback)"}


def _docker() -> Dict[str, Any]:
    exe = shutil.which("docker")
    sock = os.path.exists("/var/run/docker.sock")
    if exe or sock:
        return {"status": "ok", "detail": "Available — notebooks can run in container isolation"}
    return {"status": "unknown", "detail": "Not installed — notebooks use the built-in local kernel"}


def _versions() -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "phonos": APP_VERSION,
        "python": platform.python_version(),
        "os": f"{platform.system()} {platform.release()}",
    }
    for mod, attr in (("rdkit", "__version__"), ("Bio", "__version__"), ("numpy", "__version__")):
        try:
            m = __import__(mod)
            out[mod.lower()] = getattr(m, attr, "?")
        except Exception:  # noqa: BLE001
            out[mod.lower()] = None
    return out


def _providers() -> list:
    try:
        from ..helpers.model_providers import list_providers_public

        cards = list_providers_public(get_db())
    except Exception:  # noqa: BLE001
        return []
    out = []
    for c in cards:
        last = c.get("last_test") or {}
        if not c.get("has_key"):
            st = "unknown"
        elif last:
            st = "ok" if last.get("ok") else "error"
        else:
            st = "warn"
        out.append({
            "id": c["id"],
            "label": c["label"],
            "has_key": bool(c.get("has_key")),
            "key_source": c.get("key_source"),
            "last_test": last,
            "status": st,
        })
    return out


def _is_wsl() -> bool:
    try:
        return "microsoft" in platform.release().lower() or os.path.exists("/proc/sys/fs/binfmt_misc/WSLInterop")
    except Exception:  # noqa: BLE001
        return False


def network_info() -> Dict[str, Any]:
    from ..helpers.lab_accounts import local_lan_ips
    from ..helpers.runtime_settings import bind_info, current_network_settings
    from ..helpers.tls import cert_info, https_enabled

    host_port = request.host.rsplit(":", 1)
    port = host_port[1] if len(host_port) == 2 and host_port[1].isdigit() else ("443" if request.is_secure else "80")
    scheme = "https" if (request.is_secure or https_enabled()) else "http"
    bind = bind_info(get_db())
    return {
        "bind": bind,
        "hostname": socket.gethostname(),
        "scheme": scheme,
        "port": port,
        "lan_urls": [f"{scheme}://{ip}:{port}" for ip in local_lan_ips()] if bind["exposed"] else [],
        "https": https_enabled(),
        "cert": cert_info() if https_enabled() else {},
        "wsl": _is_wsl(),
        "client_ip": request.remote_addr,
        "settings": current_network_settings(),
    }


@app.route("/api/admin/system-health", methods=["GET"])
@admin_required
def api_admin_system_health():
    data_dir = Path(os.environ.get("PHONOS_DATA_DIR") or ".data")
    job_dir = Path(os.environ.get("JOB_OUTPUT_DIR") or (data_dir / "job_outputs"))
    checks = {
        "database": _database(),
        "memory": _meminfo(),
        "cpu": _cpu(),
        "disk_data": _disk(data_dir),
        "disk_jobs": _disk(job_dir),
        "redis": _redis(),
        "docker": _docker(),
    }
    providers = _providers()
    worst = "ok"
    order = {"ok": 0, "unknown": 0, "warn": 1, "error": 2}
    for item in list(checks.values()):
        st = item.get("status", "unknown")
        if order.get(st, 0) > order.get(worst, 0):
            worst = st
    return jsonify({
        "status": worst,
        "uptime_s": int(time.time() - _STARTED),
        "mode": os.environ.get("PHONOS_MODE", "production"),
        "notebook_backend": os.environ.get("NOTEBOOK_BACKEND", "auto"),
        "versions": _versions(),
        "checks": checks,
        "providers": providers,
        "network": network_info(),
        "pid": os.getpid(),
        "argv0": Path(sys.argv[0]).name,
    })


@app.route("/api/admin/network", methods=["GET"])
@admin_required
def api_admin_network():
    return jsonify(network_info())


@app.route("/api/admin/tls-cert", methods=["GET"])
@admin_required
def api_admin_tls_cert():
    """Download the self-signed certificate so client machines can trust it."""
    from ..helpers.tls import cert_paths

    cert, _key = cert_paths()
    if not cert.is_file():
        return jsonify({"status": "error", "message": "HTTPS is not enabled (start with --https)."}), 404
    return send_file(str(cert), mimetype="application/x-x509-ca-cert", as_attachment=True,
                     download_name="phonos-server.crt")
