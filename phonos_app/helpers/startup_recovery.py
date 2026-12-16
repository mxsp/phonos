"""At startup, resolve work that a previous server process left half done.

Built-in model jobs that run inside the server (``helpers/inprocess_runner``) and Pandora
background runs (``agent/bgruns``) live in threads of the server process. A restart kills those
threads, and nothing else would ever finish their rows: the jobs stayed "processing" until the
8-hour timeout and the Pandora run stayed "running".

:func:`recover_interrupted_work` runs once when the server starts (``start_job_update_listener``):

* an in-process job whose owner process is gone is marked **failed** through the normal status
  handler (job_logs entry, notification, live update) with :data:`JOB_MESSAGE`. It is not
  re-queued: the run may have half-written outputs and costs compute, so the user decides.
  Exception (owner 2026-12-12): a job that waited for a FyreFly Cloud GPU is started again **once**
  (its payload is kept by the runner); a second interruption marks it failed as above.
  Jobs from before claims existed are recognised by their last log line, the in-process
  runner's "Running on this server" message, with no claim (nothing can still run them).
* a Pandora run left "running" whose owner process is gone (or that has no claim at all, from
  before claims existed) becomes **interrupted** with ``finished_at`` and :data:`RUN_MESSAGE`.

Jobs that external workers or NIM queues run are never touched: they carry no claim and never
log the in-process message.
"""
from __future__ import annotations

import logging

from . import process_claims

logger = logging.getLogger(__name__)

JOB_KIND = process_claims.INPROCESS_JOB
RUN_KIND = process_claims.AGENT_RUN
JOB_MESSAGE = ("Interrupted by a server restart: this server was running the job itself and stopped "
               "before it finished. Submit it again to rerun it.")
RUN_MESSAGE = "Interrupted by a server restart before the answer finished."
RESUBMIT_MESSAGE = ("Interrupted by a server restart while it waited for its FyreFly Cloud GPU; submitted again "
                    "automatically (once). GPU time is charged again for the new run.")
_TERMINAL = ("completed", "failed", "cancelled", "canceled")


def _last_log(db, job_id: str):
    return db.execute("SELECT status, message FROM job_logs WHERE job_id = %s ORDER BY id DESC LIMIT 1",
                      (job_id,)).fetchone()


def interrupted_jobs(db) -> list[str]:
    """Job ids of in-process jobs whose server process is gone (and that have not finished)."""
    from .inprocess_runner import RUNNING_MESSAGE

    open_claims = process_claims.claims(db, JOB_KIND)
    found = [ref for ref, owner in open_claims.items() if not process_claims.owner_alive(owner)]
    # Before claims existed: a job still "processing" whose last log line is the runner's own.
    rows = db.execute("SELECT job_id FROM jobs WHERE status = 'processing'").fetchall()
    for row in rows:
        job_id = str(row["job_id"])
        if job_id in open_claims:
            continue
        last = _last_log(db, job_id)
        if last and last["status"] == "processing" and (last["message"] or "") == RUNNING_MESSAGE:
            found.append(job_id)
    if not found:
        return []
    placeholders = ", ".join(["%s"] * len(found))
    live = db.execute(f"SELECT job_id, status FROM jobs WHERE job_id IN ({placeholders})", tuple(found)).fetchall()
    unfinished = {str(r["job_id"]) for r in live if str(r["status"] or "").lower() not in _TERMINAL}
    # Claims of jobs that are finished or gone are stale either way.
    for ref in set(found) - unfinished:
        if ref in open_claims:
            process_claims.release(db, JOB_KIND, ref)
    return [job_id for job_id in found if job_id in unfinished]


def recover_jobs(app) -> list[str]:
    from .database import get_db
    from .listeners import handle_job_status_update

    from . import inprocess_runner

    with app.app_context():
        db = get_db()
        job_ids = interrupted_jobs(db)
    resubmitted = []
    for job_id in list(job_ids):
        # FyreFly Cloud jobs: the work runs remotely, only the wait here was cut; start them again, once.
        with app.app_context():
            payload = inprocess_runner.payload_for_resubmit(get_db(), job_id)
        if not payload:
            continue
        try:
            with app.app_context():
                db = get_db()
                db.execute("UPDATE jobs SET status = 'queued', message = %s, updated_at = CURRENT_TIMESTAMP "
                           "WHERE job_id = %s AND status NOT IN ('completed', 'failed')", (RESUBMIT_MESSAGE, job_id))
                db.execute("INSERT INTO job_logs (job_id, status, message) VALUES (%s, 'queued', %s)",
                           (job_id, RESUBMIT_MESSAGE))
                db.commit()
                process_claims.release(db, JOB_KIND, job_id)
            inprocess_runner.start(app, payload)
            resubmitted.append(job_id)
            job_ids.remove(job_id)
        except Exception:  # noqa: BLE001 - fall back to the normal "failed" path
            logger.exception("Could not resubmit interrupted FyreFly Cloud job %s", job_id)
    if resubmitted:
        logger.warning("Startup recovery: %d FyreFly Cloud job(s) resubmitted once: %s", len(resubmitted),
                       ", ".join(resubmitted))
    for job_id in job_ids:
        try:
            handle_job_status_update({"job_id": job_id, "status": "failed", "message": JOB_MESSAGE}, None)
        except Exception:  # noqa: BLE001 - one bad row must not stop the others
            logger.exception("Could not mark interrupted job %s as failed", job_id)
            continue
        with app.app_context():
            process_claims.release(get_db(), JOB_KIND, job_id)
    if job_ids:
        logger.warning("Startup recovery: %d in-process job(s) interrupted by a restart marked failed: %s",
                       len(job_ids), ", ".join(job_ids))
    return job_ids


def recover_agent_runs(app) -> list[int]:
    from ..agent import locks
    from ..agent.db import ensure_schema
    from .database import get_db

    with app.app_context():
        db = get_db()
        ensure_schema(db)
        open_claims = process_claims.claims(db, RUN_KIND)
        rows = db.execute("SELECT id, chat_id FROM phonos_agent_runs WHERE status = 'running'").fetchall()
        run_ids = []
        chat_ids = set()
        for row in rows:
            owner = open_claims.get(str(row["id"]))
            if owner is None or not process_claims.owner_alive(owner):
                run_ids.append(int(row["id"]))
                if row["chat_id"] is not None:
                    chat_ids.add(int(row["chat_id"]))
        for run_id in run_ids:
            db.execute("UPDATE phonos_agent_runs SET status = 'interrupted', error = %s, "
                       "finished_at = CURRENT_TIMESTAMP WHERE id = %s AND status = 'running'",
                       (RUN_MESSAGE, run_id))
        for cid in chat_ids:
            try:
                db.execute(
                    "UPDATE phonos_agent_session_graph_nodes SET status = 'error', updated_at = CURRENT_TIMESTAMP "
                    "WHERE chat_id = %s AND status IN ('running', 'pending')",
                    (cid,),
                )
            except Exception:  # noqa: BLE001
                pass
        db.commit()
        for run_id in run_ids:
            if str(run_id) in open_claims:
                process_claims.release(db, RUN_KIND, run_id)
        for cid in chat_ids:
            locks.release(cid)
            locks.clear_cancel(cid)
    if run_ids:
        logger.warning("Startup recovery: %d Pandora run(s) interrupted by a restart: %s",
                       len(run_ids), ", ".join(map(str, run_ids)))
    return run_ids


def recover_interrupted_work(app) -> dict:
    """Run all startup recoveries (including on-demand activity reconciliation); never raises."""
    out = {"jobs": [], "agent_runs": []}
    for key, step in (("jobs", recover_jobs), ("agent_runs", recover_agent_runs)):
        try:
            out[key] = step(app)
        except Exception:  # noqa: BLE001
            logger.exception("Startup recovery step '%s' failed", key)
    try:
        from . import ondemand
        from .database import get_db

        with app.app_context():
            ondemand.reconcile_on_startup(get_db())
    except Exception:  # noqa: BLE001
        logger.exception("Startup recovery step 'ondemand' failed")
    return out
