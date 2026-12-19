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
  before claims existed) becomes **interrupted** with ``finished_at`` and :data:`RUN_MESSAGE`, and
  (owner 2026-12-18) its turn is then **resumed** a few seconds later: the model is told, in a note only
  it sees, to continue where it stopped, and the user just sees the answer finish. At most
  :data:`MAX_RESUMES` times per chat within :data:`RESUME_WINDOW_S`, and not for runs older than
  :data:`RESUME_MAX_AGE_S`, so a turn that itself crashes the server cannot loop.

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
RESUME_DELAY_S = 8          # let the server finish starting before the resumed turn calls the model
RESUME_MAX_AGE_S = 3 * 3600  # older runs are left interrupted (same limit as bgruns.STALE_AFTER_S)
RESUME_WINDOW_S = 3600
MAX_RESUMES = 2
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
        rows = db.execute("SELECT id, chat_id, user_id, started_at, prompt, input_id, control FROM phonos_agent_runs "
                          "WHERE status = 'running'").fetchall()
        run_ids = []
        chat_ids = set()
        resumable: list[tuple[int, ...]] = []
        for row in rows:
            owner = open_claims.get(str(row["id"]))
            if owner is None or not process_claims.owner_alive(owner):
                run_ids.append(int(row["id"]))
                if row["chat_id"] is not None:
                    chat_ids.add(int(row["chat_id"]))
        for row in rows:
            run_id = int(row["id"])
            if run_id not in run_ids:
                continue
            cur = db.execute("UPDATE phonos_agent_runs SET status = 'interrupted', error = %s, "
                             "finished_at = CURRENT_TIMESTAMP WHERE id = %s AND status = 'running'",
                             (RUN_MESSAGE, run_id))
            won = getattr(cur, "rowcount", 1) != 0  # another worker process may have taken this row first
            if won and row["chat_id"] is not None and row["user_id"] is not None and _may_resume(db, row):
                pair = (int(row["chat_id"]), int(row["user_id"]))
                resumable.append((*pair, run_id) if row["input_id"] is not None else pair)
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
            locks.release_abandoned(cid)
    if resumable:
        _schedule_resumes(app, resumable)
    if run_ids:
        logger.warning("Startup recovery: %d Pandora run(s) interrupted by a restart: %s",
                       len(run_ids), ", ".join(map(str, run_ids)))
    return run_ids


def _may_resume(db, row) -> bool:
    from ..agent.bgruns import _age_s

    if row["control"] or _age_s(row["started_at"]) > RESUME_MAX_AGE_S:
        return False
    try:
        # Resume reads the last saved user message. Never replay a previous turn
        # when this worker died before it committed the queued input.
        newer = db.execute(
            "SELECT 1 FROM phonos_agent_runs WHERE chat_id = %s AND id > %s LIMIT 1",
            (row["chat_id"], row["id"])).fetchone()
        if newer:
            return False
        if row["input_id"] is not None:
            from ..agent.store import last_user_message
            last = last_user_message(db, row["chat_id"])
            if not last or last["id"] != row["input_id"]:
                return False
            # A request may have been accepted externally before the process died.
            if db.execute("SELECT 1 FROM phonos_agent_actions WHERE input_id=%s AND action_key IS NOT NULL "
                          "AND state='running' LIMIT 1", (row["input_id"],)).fetchone():
                return False
        else:
            # Only pre-migration runs lack an exact input binding.
            waiting = db.execute(
                "SELECT prompt FROM phonos_agent_queue WHERE chat_id = %s AND user_id = %s",
                (row["chat_id"], row["user_id"])).fetchall()
            if any(item["prompt"][:500] == row["prompt"] for item in waiting):
                return False
        recent = db.execute(
            "SELECT started_at FROM phonos_agent_runs WHERE chat_id = %s AND status = 'interrupted' AND error = %s",
            (row["chat_id"], RUN_MESSAGE)).fetchall()
    except Exception:  # noqa: BLE001
        return False
    # the row just marked counts too: MAX_RESUMES + 1 restarts in a row stop the loop
    return sum(1 for r in recent if _age_s(r["started_at"]) <= RESUME_WINDOW_S) <= MAX_RESUMES


def _schedule_resumes(app, items: list[tuple[int, ...]]) -> None:
    import threading

    def go() -> None:
        from ..agent.router import resume_turn

        for chat_id, user_id, *expected in items:
            try:
                ok = resume_turn(app, chat_id, user_id, *expected)
                logger.warning("Startup recovery: Pandora chat %s %s", chat_id,
                               "resumed after the restart" if ok else "not resumed (busy or gone)")
            except Exception:  # noqa: BLE001
                logger.exception("Startup recovery: resuming Pandora chat %s failed", chat_id)

    timer = threading.Timer(RESUME_DELAY_S, go)
    timer.daemon = True
    timer.start()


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
