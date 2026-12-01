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
        return JSONResponse({"status": "loading", "model": name, "error": state["error"]}, status_code=503)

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
