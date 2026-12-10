"""Run built-in model jobs inside the Phonos server when no worker serves the model.

Built-in jobs normally go into Redis (``queue:new_jobs``), where the MRS broker hands
them to a worker process (``production/*_worker.py``), and the result comes back
through Redis to :func:`helpers.listeners.handle_job_status_update`. A standalone
server runs neither the broker nor any worker, so those jobs stayed "submitted"
forever, while the same model deployed as a Custom Model ran fine.

When no live worker reports a heartbeat for the model, the server now runs the
worker's own ``process_*_job`` function in a background thread and applies its
result with the same handler. The worker function calls the model's configured
endpoint (a self-hosted container, a lab-network server or NVIDIA cloud), so
the job runs exactly where it would have run through a worker.

``PHONOS_INPROCESS_JOBS=0`` turns this off (jobs then always wait for a worker).
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import socket
import time
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

_PRODUCTION_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "production"))

# The job's "processing" log line. Startup recovery (helpers/startup_recovery.py) also uses it to
# recognise in-process jobs from before process claims existed: keep the text stable.
RUNNING_MESSAGE = "Running on this server (no worker for this model)."

# model id (== the worker's WORKER_TYPE and its queue name) -> (worker file, function)
RUNNERS: Dict[str, tuple] = {
    "type-9": ("boltz2_worker.py", "process_boltz2_job"),
    "boltz2-enhanced": ("boltz2_enhanced_worker.py", "process_boltz2_enhanced_job"),
    "openfold3": ("openfold3_worker.py", "process_openfold3_job"),
    "type-12": ("rfdiffusion_worker.py", "process_rfdiffusion_job"),
    "diffdock-re": ("diffdock_re_worker.py", "process_diffdock_re_job"),
    "proteinmpnn-re": ("proteinmpnn_re_worker.py", "process_proteinmpnn_job"),
    "esmfold-re": ("esmfold_re_worker.py", "process_esmfold_re_job"),
    "alphafold2-re": ("alphafold2_re_worker.py", "process_alphafold2_re_job"),
    "alphafold2-re-multimer": ("alphafold2_re_multimer_worker.py", "process_alphafold2_multimer_job"),
    "evo2": ("evo2_worker.py", "process_evo2_job"),
    "molmim": ("molmim_worker.py", "process_molmim_job"),
    "genmol": ("genmol_worker.py", "process_genmol_job"),
    "msa-search": ("msa_search_worker.py", "process_msa_search_job"),
    "cellgemma": ("cellgemma_worker.py", "process_cellgemma_job"),
    "alphagenome": ("alphagenome_worker.py", "process_alphagenome_job"),
}


def enabled() -> bool:
    return (os.environ.get("PHONOS_INPROCESS_JOBS", "1").strip().lower() not in ("0", "false", "no", "off"))


def _redis():
    """A Redis client, or None when Redis is not reachable."""
    try:
        from production.mrs_service.runtime import get_redis_connection

        r = get_redis_connection()
        r.ping()
        return r
    except Exception:  # noqa: BLE001
        return None


def has_live_worker(model_type: str, r=None) -> bool:
    """Whether a worker for ``model_type`` sent a heartbeat recently (and so will take the job)."""
    r = r if r is not None else _redis()
    if r is None:
        return False
    try:
        from production.config import Config

        cutoff = time.time() - int(getattr(Config, "WORKER_HEARTBEAT_TIMEOUT", 120) or 120)
        for raw in (r.hgetall("hash:worker_health") or {}).values():
            # One malformed record (bad JSON, a non-numeric timestamp) must not hide the live workers
            # after it: the job would run in-process although a worker is ready to take it.
            try:
                info = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                if str(info.get("type") or "").strip() != model_type:
                    continue
                if float(info.get("last_seen", info.get("timestamp", 0)) or 0) >= cutoff:
                    return True
            except (AttributeError, TypeError, ValueError):
                continue
    except Exception as exc:  # noqa: BLE001
        logger.debug("Worker heartbeat check failed: %s", exc)
    return False


def should_run_in_process(model_type: str, r=None) -> bool:
    """True when the server should run this job itself instead of queueing it."""
    return enabled() and model_type in RUNNERS and not has_live_worker(model_type, r)


def _fresh_endpoints() -> None:
    """Make the worker see the endpoint configured right now (deploys change it at runtime).

    Workers import ``nim_endpoints`` (``production/`` is on ``sys.path``), while the app and
    the Model Library import ``production.nim_endpoints``. Those were two module objects with
    two caches, and a deploy cleared only one, so built-in jobs kept using the old endpoint
    until a restart. Alias them to one module and clear its cache before every job.
    """
    import sys

    from production import nim_endpoints

    sys.modules["nim_endpoints"] = nim_endpoints
    nim_endpoints.reset_cache()


def _load_worker(model_type: str) -> Callable[..., Dict[str, Any]]:
    """A fresh copy of the worker module, so it reads the endpoint configured right now."""
    _fresh_endpoints()
    filename, func = RUNNERS[model_type]
    path = os.path.join(_PRODUCTION_DIR, filename)
    spec = importlib.util.spec_from_file_location(f"phonos_inprocess_{filename[:-3]}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, func)


def _requested_backend(job_payload: Dict[str, Any]) -> str:
    raw = job_payload.get("execution_backend")
    if not raw and isinstance(job_payload.get("params"), dict):
        raw = job_payload["params"].get("execution_backend")
    if not raw and isinstance(job_payload.get("parameters"), dict):
        raw = job_payload["parameters"].get("execution_backend")
    if not raw and isinstance(job_payload.get("payload"), dict):
        raw = job_payload["payload"].get("execution_backend")
    val = str(raw or "").strip().lower()
    return val if val in ("auto", "self_hosted", "nvidia_nim", "local_worker") else "auto"


def _call_worker(model_type: str, job: Dict[str, Any], worker_id: str) -> Dict[str, Any]:
    from production import nim_endpoints

    req_backend = _requested_backend(job)
    nim_endpoints.set_backend_override(req_backend if req_backend in ("nvidia_nim", "self_hosted") else None)
    try:
        fn = _load_worker(model_type)
        if fn.__code__.co_argcount >= 2:
            return fn(job, worker_id)
        return fn(job)  # rfdiffusion takes the job only
    finally:
        nim_endpoints.set_backend_override(None)


def run_job(app, job_payload: Dict[str, Any]) -> None:
    """Run one job synchronously and record its result (used by :func:`start`)."""
    from . import process_claims
    from .database import get_db
    from .listeners import handle_job_status_update

    job_id = job_payload.get("job_id")
    model_type = job_payload.get("model")
    worker_id = f"inprocess-{socket.gethostname()}"
    r = _redis()

    with app.app_context():
        # This process now runs the job: if it stops first, the next start marks the job failed.
        process_claims.claim(get_db(), process_claims.INPROCESS_JOB, job_id)
    try:
        with app.app_context():
            handle_job_status_update({"job_id": job_id, "status": "processing", "message": RUNNING_MESSAGE}, r)
        started = time.time()
        try:
            result = _call_worker(model_type, job_payload, worker_id) or {}
        except Exception as exc:  # noqa: BLE001
            logger.error("In-process job %s (%s) crashed", job_id, model_type, exc_info=True)
            result = {"job_id": job_id, "status": "error", "message": f"Error: {exc}"}
        result.setdefault("job_id", job_id)
        result.setdefault("worker_id", worker_id)
        result.setdefault("execution_time", round(time.time() - started, 2))

        ok = result.get("status") == "success"
        # Workers disagree on the failure key: most use "message", rfdiffusion uses "error".
        message = "Job finished successfully." if ok else (
            result.get("message") or result.get("error") or "Unknown error.")
        with app.app_context():
            handle_job_status_update(
                {"job_id": job_id, "status": "completed" if ok else "failed", "message": message, "data": result}, r)
        logger.info("In-process job %s (%s) %s in %.1fs", job_id, model_type,
                    "completed" if ok else "failed", time.time() - started)
    finally:
        with app.app_context():
            process_claims.release(get_db(), process_claims.INPROCESS_JOB, job_id)


def start(app, job_payload: Dict[str, Any]) -> None:
    """Run ``job_payload`` in a real OS thread (eventlet must not block on the model call)."""
    try:
        import eventlet.patcher

        threading = eventlet.patcher.original("threading")
    except Exception:  # noqa: BLE001
        import threading

    def _target() -> None:
        try:
            run_job(app, job_payload)
        except Exception as exc:  # noqa: BLE001
            jid = job_payload.get("job_id")
            logger.error("In-process runner failed for job %s", jid, exc_info=True)
            if jid:
                try:
                    from .listeners import handle_job_status_update
                    with app.app_context():
                        handle_job_status_update(
                            {"job_id": jid, "status": "failed", "message": f"Runner error: {exc}"},
                            None,
                        )
                except Exception:  # noqa: BLE001
                    logger.error("Fallback fail-update also failed for job %s", jid, exc_info=True)

    threading.Thread(target=_target, daemon=True, name=f"job-{str(job_payload.get('job_id'))[:8]}").start()


def dispatch(app, job_payload: Dict[str, Any], r: Optional[Any] = None) -> str:
    """Send a job where it can run: ``'inprocess'`` (this server) or ``'queued'`` (a worker)."""
    model_type = job_payload.get("model")
    req_backend = _requested_backend(job_payload)
    if req_backend == "local_worker" and has_live_worker(model_type, r):
        (r if r is not None else _redis_required()).lpush("queue:new_jobs", json.dumps(job_payload))
        return "queued"
    if req_backend in ("nvidia_nim", "self_hosted") and enabled() and model_type in RUNNERS:
        start(app, job_payload)
        return "inprocess"
    if should_run_in_process(model_type, r):
        start(app, job_payload)
        return "inprocess"
    (r if r is not None else _redis_required()).lpush("queue:new_jobs", json.dumps(job_payload))
    return "queued"


def _redis_required():
    from production.mrs_service.runtime import get_redis_connection

    return get_redis_connection()
