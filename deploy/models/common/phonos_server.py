"""Shared HTTP wrapper for Phonos self-hosted model containers.

Each model supplies ``load()`` and ``infer(body) -> dict``. The wrapper serves the
NVIDIA-cloud-compatible API Phonos already speaks, at the same path:

* ``GET /v1/health/ready`` -> 200 once weights are loaded, 503 while loading
* ``POST <path>``          -> ``infer(request_json)``; ValueError becomes HTTP 422
"""
import logging
import os
import threading
import traceback

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("phonos-model")

DEVICE = os.environ.get("PHONOS_DEVICE", "cpu")

_PROGRESS = {"phase": "", "downloaded_bytes": 0, "total_bytes": 0, "percent": None, "detail": ""}


def set_progress(*, phase="", downloaded_bytes=0, total_bytes=0, percent=None, detail=""):
    """Update startup / weight-download progress surfaced by ``GET /v1/health/ready``."""
    pct = percent
    if pct is None and total_bytes and total_bytes > 0:
        pct = min(100.0, round(downloaded_bytes * 100.0 / total_bytes, 1))
    _PROGRESS.update({
        "phase": str(phase or ""),
        "downloaded_bytes": int(downloaded_bytes or 0),
        "total_bytes": int(total_bytes or 0),
        "percent": pct,
        "detail": str(detail or ""),
    })


GIB = 1024 ** 3


def memory_limit_bytes():
    """The memory this container may use: its cgroup limit, else the machine's RAM (None if unknown)."""
    limits = []
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path, encoding="utf-8") as fh:
                raw = fh.read().strip()
        except OSError:
            continue
        if raw.isdigit() and int(raw) < (1 << 60):
            limits.append(int(raw))
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    limits.append(int(line.split()[1]) * 1024)
                    break
    except (OSError, ValueError, IndexError):
        pass
    return min(limits) if limits else None


def require_memory(need_bytes, what):
    """Refuse to load ``what`` when it would not fit: a clear error instead of an out-of-memory crash."""
    limit = memory_limit_bytes()
    if limit is not None and limit < need_bytes:
        raise MemoryError(
            f"{what} needs about {need_bytes / GIB:.0f} GB of RAM, but this container may use only "
            f"{limit / GIB:.1f} GB. Use a GPU, a larger machine or a higher memory limit.")


def require_disk(path, need_bytes, what):
    """Refuse to download ``what`` when the cache disk is too full (a full Docker disk can hang the host)."""
    import shutil

    try:
        free = shutil.disk_usage(path).free
    except OSError:
        return
    if free < need_bytes:
        raise OSError(f"{what} needs about {need_bytes / GIB:.0f} GB of free disk in {path}, but only "
                      f"{free / GIB:.1f} GB are free. Free space (docker system prune) or move the cache.")


def create_app(name, path, load, infer):
    app = FastAPI(title=f"Phonos {name}")
    state = {"ready": False, "error": None}
    one_at_a_time = threading.Lock()

    def _load():
        try:
            load()
            state["ready"] = True
            log.info("%s ready on %s", name, DEVICE)
        except Exception as exc:  # noqa: BLE001
            state["error"] = f"{type(exc).__name__}: {exc}"
            log.error("Model load failed:\n%s", traceback.format_exc())

    @app.on_event("startup")
    def _startup():
        threading.Thread(target=_load, daemon=True).start()

    @app.get("/v1/health/ready")
    def ready():
        if state["ready"]:
            return {"status": "ready", "model": name, "device": DEVICE}
        payload = {"status": "loading", "model": name, "error": state["error"]}
        if _PROGRESS.get("phase") or _PROGRESS.get("total_bytes") or _PROGRESS.get("downloaded_bytes"):
            payload["progress"] = dict(_PROGRESS)
        return JSONResponse(payload, status_code=503)

    @app.get("/v1/health/live")
    def live():
        return {"status": "live", "model": name}

    # A plain ``def`` runs in a worker thread, so health checks stay responsive during inference.
    @app.post(path)
    def predict(body: dict = Body(...)):
        if not state["ready"]:
            raise HTTPException(503, state["error"] or "Model is still loading.")
        try:
            with one_at_a_time:
                return infer(body)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        except Exception as exc:  # noqa: BLE001
            log.error("Inference failed:\n%s", traceback.format_exc())
            raise HTTPException(500, f"{type(exc).__name__}: {exc}")

    return app
