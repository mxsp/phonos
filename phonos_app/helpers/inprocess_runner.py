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
    "diffdock": ("diffdock_re_worker.py", "process_diffdock_re_job"),
    "proteinmpnn": ("proteinmpnn_re_worker.py", "process_proteinmpnn_job"),
    "esmfold": ("esmfold_re_worker.py", "process_esmfold_re_job"),
    "alphafold2": ("alphafold2_re_worker.py", "process_alphafold2_re_job"),
    "chai1": ("chai1_worker.py", "process_chai1_job"),
    "evo2": ("evo2_worker.py", "process_evo2_job"),
    "molmim": ("molmim_worker.py", "process_molmim_job"),
    "genmol": ("genmol_worker.py", "process_genmol_job"),
    "msa-search": ("msa_search_worker.py", "process_msa_search_job"),
    "cellgemma": ("cellgemma_worker.py", "process_cellgemma_job"),
    "alphagenome": ("alphagenome_worker.py", "process_alphagenome_job"),
}


def canonical_model_type(model_type: Optional[str]) -> Optional[str]:
    """Map legacy built-in ids (``type-9``, ``esmfold-re``) onto the current model id."""
    if not model_type:
        return model_type
    try:
        from .models import canonical_model_id

        return canonical_model_id(str(model_type).strip())
    except Exception:  # noqa: BLE001
        return model_type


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
    model_type = canonical_model_type(model_type) or model_type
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
    model_type = canonical_model_type(model_type) or model_type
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
    model_type = canonical_model_type(model_type) or model_type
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


# --------------------------------------------------------------------------- FyreFly Cloud: resubmit once after a restart
# Owner 2026-12-12 ("Auto-resubmit once"): a job that waits here for a FyreFly Cloud GPU does its work remotely, so a
# server restart only cut the wait. Its payload is kept while it runs; startup_recovery starts it again, once.
_PAYLOADS_DDL = ("CREATE TABLE IF NOT EXISTS inprocess_payloads (job_id TEXT PRIMARY KEY, model TEXT, payload TEXT, "
                 "resubmits INTEGER DEFAULT 0, created DOUBLE PRECISION)")


CLOUD_RUNNING_MESSAGE = "Sent to the FyreFly Cloud GPU; this server waits for its answer."


def catalog_id(model_type: Optional[str]) -> Optional[str]:
    """Catalog id (``boltz2``) for a job's model type (``type-9``)."""
    from .model_catalog import CATALOG_BY_ID

    if not model_type:
        return None
    model_type = canonical_model_type(model_type) or model_type
    if model_type in CATALOG_BY_ID:
        return model_type
    return next((mid for mid, m in CATALOG_BY_ID.items() if model_type in (m.get("builtin_ids") or [])), None)


def runs_on_fyrefly_cloud(db, model_type: Optional[str]) -> bool:
    try:
        from . import fyrefly_cloud_client as fcc

        mid = catalog_id(model_type)
        return bool(mid) and fcc.connected(db) and mid in fcc.cloud_models(db)
    except Exception:  # noqa: BLE001
        return False


def keep_payload(db, job_payload: Dict[str, Any]) -> None:
    """Remember a FyreFly Cloud job's payload while it runs (best effort)."""
    try:
        if not runs_on_fyrefly_cloud(db, job_payload.get("model")):
            return
        db.execute(_PAYLOADS_DDL)
        row = db.execute("SELECT resubmits FROM inprocess_payloads WHERE job_id = %s", (job_payload.get("job_id"),)).fetchone()
        if row:
            db.execute("UPDATE inprocess_payloads SET payload = %s WHERE job_id = %s",
                       (json.dumps(job_payload, default=str), job_payload.get("job_id")))
        else:
            db.execute("INSERT INTO inprocess_payloads (job_id, model, payload, resubmits, created) VALUES (%s, %s, %s, 0, %s)",
                       (job_payload.get("job_id"), job_payload.get("model"), json.dumps(job_payload, default=str), time.time()))
        db.commit()
    except Exception:  # noqa: BLE001
        logger.debug("Could not keep the payload of job %s", job_payload.get("job_id"), exc_info=True)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def drop_payload(db, job_id: str) -> None:
    try:
        db.execute(_PAYLOADS_DDL)
        db.execute("DELETE FROM inprocess_payloads WHERE job_id = %s", (job_id,))
        db.commit()
    except Exception:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def payload_for_resubmit(db, job_id: str) -> Optional[Dict[str, Any]]:
    """The payload if this job may be resubmitted (FyreFly Cloud, not resubmitted before); marks it used."""
    try:
        db.execute(_PAYLOADS_DDL)
        row = db.execute("SELECT payload, resubmits FROM inprocess_payloads WHERE job_id = %s", (job_id,)).fetchone()
        if not row or int(row["resubmits"] or 0) >= 1:
            return None
        payload = json.loads(row["payload"])
        if not runs_on_fyrefly_cloud(db, payload.get("model")):
            return None
        db.execute("UPDATE inprocess_payloads SET resubmits = resubmits + 1 WHERE job_id = %s", (job_id,))
        db.commit()
        return payload
    except Exception:  # noqa: BLE001
        logger.warning("Could not read the payload of job %s for a resubmit", job_id, exc_info=True)
        return None


def _endpoint_candidate_ids(model_type: Optional[str]) -> tuple[str, ...]:
    """All override keys under which ``model_type`` may be stored in phonos_model_endpoint_overrides."""
    from .model_catalog import CATALOG_BY_ID

    seen: list[str] = []

    def _add(val: Optional[str]) -> None:
        s = str(val or "").strip()
        if s and s not in seen:
            seen.append(s)

    _add(model_type)
    model_type = canonical_model_type(model_type) or model_type
    _add(model_type)
    mid = catalog_id(model_type)
    _add(mid)
    if mid and mid in CATALOG_BY_ID:
        for bid in CATALOG_BY_ID[mid].get("builtin_ids") or ():
            _add(bid)
    return tuple(seen)


def _heal_fyrefly_forwarders(app=None) -> None:
    """Actively re-bind FyreFly Cloud local forwarders inside an app context (best effort)."""
    try:
        from . import fyrefly_cloud_client as fcc
        from .database import get_db

        target_app = app
        if target_app is None:
            from ..app import app as _app
            target_app = _app
        with target_app.app_context():
            fcc.ensure_forwarders(get_db())
    except Exception:  # noqa: BLE001 - best effort healing
        logger.debug("Could not heal FyreFly Cloud forwarders while waiting for endpoint", exc_info=True)


def wait_for_endpoint(
    model_type: Optional[str],
    job_id: str,
    *,
    timeout: float = 180.0,
    app=None,
    url: Optional[str] = None,
) -> bool:
    """Wait until a FyreFly Cloud model's local forwarder accepts connections.

    Startup recovery resubmits a waiting FyreFly job as soon as the server boots, which is *before* the model
    forwarders and the SSH links are up (2026-12-13: six Boltz2 jobs were resubmitted and failed within 6 s with
    "connection refused" on their own forwarder). A refused connection here means "not ready yet", not "failed".
    """
    from urllib.parse import urlsplit

    from production import nim_endpoints

    resolved_url = (url or "").strip()
    if not resolved_url:
        candidate_ids = _endpoint_candidate_ids(model_type)
        if not candidate_ids:
            return True
        try:
            nim_endpoints.reset_cache()
            resolved_url = nim_endpoints.nim_url(candidate_ids, "", "") or ""
        except Exception:  # noqa: BLE001
            return True
    parts = urlsplit(resolved_url)
    if parts.hostname not in ("127.0.0.1", "localhost") or not parts.port:
        return True  # a real remote endpoint: let the model answer for itself
    host, port = parts.hostname, int(parts.port)

    def _can_connect() -> bool:
        try:
            with socket.socket() as probe:
                probe.settimeout(0.5)
                return probe.connect_ex((host, port)) == 0
        except OSError:
            return False

    if _can_connect():
        return True

    # Port refused on first probe (or loopback FyreFly forwarder not yet bound): actively heal forwarders!
    _heal_fyrefly_forwarders(app)
    if _can_connect():
        return True

    deadline = time.monotonic() + max(0.0, timeout)
    last_heal = time.monotonic()
    announced = False
    while True:
        if _can_connect():
            return True
        now = time.monotonic()
        if now >= deadline:
            return False
        if now - last_heal >= 10.0:
            last_heal = now
            _heal_fyrefly_forwarders(app)
            if _can_connect():
                return True
        if not announced:
            announced = True
            try:
                from .listeners import handle_job_status_update

                handle_job_status_update({"job_id": job_id, "status": "processing",
                                          "message": "Waiting for the FyreFly Cloud model endpoint to come up."},
                                         _redis())
            except Exception:  # noqa: BLE001
                pass
        time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))


def _job_identity(db, job_id: Optional[str], job_payload: Dict[str, Any]) -> tuple[Optional[int], Optional[int]]:
    """Resolve ``(user_id, project_id)`` for ``job_id`` from DB (falling back to ``job_payload``)."""
    uid = job_payload.get("creator_id") or job_payload.get("user_id")
    pid = job_payload.get("project_id")
    if job_id and (uid is None or pid is None):
        try:
            row = db.execute("SELECT creator_id, project_id FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
            if row:
                r = dict(row) if not isinstance(row, dict) else row
                if uid is None:
                    uid = r.get("creator_id")
                if pid is None:
                    pid = r.get("project_id")
        except Exception:  # noqa: BLE001
            pass
    try:
        uid = int(uid) if uid is not None else None
    except (TypeError, ValueError):
        uid = None
    try:
        pid = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        pid = None
    return uid, pid


def run_job(app, job_payload: Dict[str, Any]) -> None:
    """Run one job synchronously and record its result (used by :func:`start`)."""
    from . import process_claims
    from .database import get_db
    from .listeners import _clear_job_progress, handle_job_status_update

    job_id = job_payload.get("job_id")
    model_type = canonical_model_type(job_payload.get("model")) or job_payload.get("model")
    worker_id = f"inprocess-{socket.gethostname()}"
    r = _redis()

    with app.app_context():
        db = get_db()
        # This process now runs the job: if it stops first, the next start marks the job failed (or, for a
        # FyreFly Cloud job, resubmits it once).
        process_claims.claim(db, process_claims.INPROCESS_JOB, job_id)
        keep_payload(db, job_payload)
        job_user_id, job_project_id = _job_identity(db, job_id, job_payload)
    try:
        with app.app_context():
            # FyreFly Cloud models compute on the relay's GPU; this server only waits for the answer
            msg = CLOUD_RUNNING_MESSAGE if runs_on_fyrefly_cloud(get_db(), model_type) else RUNNING_MESSAGE
            handle_job_status_update({"job_id": job_id, "status": "processing", "message": msg}, r)
        started = time.time()
        od_mid = None
        od_is_cloud = False
        od_lease = None
        try:
            # On-demand model (helpers/ondemand): start or build its container first and wait until it answers.
            from . import ondemand

            with app.app_context():
                cfg = ondemand.config_for(get_db(), model_type)
            if cfg:
                od_mid = cfg["model_id"]
                od_is_cloud = cfg.get("target") == "fyrefly-cloud"
                # Skip ondemand.note for fyrefly-cloud: ondemand.tick() skips fyrefly-cloud (cloud_pool manages
                # GPU idle shutdown), so incrementing running there would leak the counter forever.
                if not od_is_cloud:
                    with app.app_context():
                        od_lease = ondemand.note(get_db(), od_mid, "start")

                def _progress(msg: str) -> None:
                    from . import fyrefly_cloud_client as fcc  # the job's loading bar (no percent: indeterminate)

                    fcc._job_progress(job_id, {"progress": {"label": msg.rstrip("…."), "pct": None}},  # noqa: SLF001
                                      prefix="Model container", kind="container")
                with app.app_context():
                    ondemand.ensure_started(app, get_db(), od_mid, _progress)
                if not od_is_cloud:
                    from . import fyrefly_cloud_client as fcc

                    fcc._job_progress(job_id, None)  # noqa: SLF001
            with app.app_context():
                on_fyrefly = runs_on_fyrefly_cloud(get_db(), model_type)
            if on_fyrefly:  # a resubmitted job must not race its own forwarder
                wait_for_endpoint(model_type, job_id, app=app)
            _fresh_endpoints()
            from production import nim_endpoints

            nim_endpoints.set_job_context(job_id=job_id, user_id=job_user_id, project_id=job_project_id)
            try:
                result = _call_worker(model_type, job_payload, worker_id) or {}
            finally:
                nim_endpoints.set_job_context(None)
        except Exception as exc:  # noqa: BLE001
            logger.error("In-process job %s (%s) crashed", job_id, model_type, exc_info=True)
            result = {"job_id": job_id, "status": "error", "message": f"Error: {exc}"}
        finally:
            if od_mid and not od_is_cloud:
                with app.app_context():
                    ondemand.note(get_db(), od_mid, "end", lease_id=od_lease)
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
            db = get_db()
            _clear_job_progress(db, job_id)
            db.commit()
        logger.info("In-process job %s (%s) %s in %.1fs", job_id, model_type,
                    "completed" if ok else "failed", time.time() - started)
        with app.app_context():
            drop_payload(get_db(), job_id)
    finally:
        with app.app_context():
            db = get_db()
            _clear_job_progress(db, job_id)
            db.commit()
            process_claims.release(db, process_claims.INPROCESS_JOB, job_id)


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
    model_type = canonical_model_type(job_payload.get("model")) or job_payload.get("model")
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
