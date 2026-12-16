"""A restart no longer leaves in-process jobs "processing" and Copilot runs "running" forever.

Built-in model jobs that the server runs itself and Copilot background runs live in threads of the
server process. Before, a restart killed them and their rows never changed again (6 Boltz-2 jobs
stayed "processing" through two restarts). Now each claims a row with its owner process, and the
next start fails / interrupts the work whose owner is gone, without touching worker or NIM jobs.
"""
import os
import socket
import tempfile
import time

import pytest

os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")
os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers import inprocess_runner, process_claims, startup_recovery  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402

HOST = socket.gethostname()
DEAD = f"{HOST}:999999:1"  # this host, a process that does not exist


@pytest.fixture()
def db_path(tmp_path):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path,
                      USER_UPLOADS_FOLDER=str(tmp_path / "uploads"), JOB_OUTPUT_DIR=str(tmp_path / "out"))
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (id, user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES (1, 'u1', 'ana', 'Standard', 500, 0, 1000000000, 0)")
        db.execute("INSERT INTO teams (id, name, slug, description, creator_id) VALUES (1, 'Lab', 'lab', 'Lab', 1)")
        db.execute("INSERT INTO team_members (team_id, user_id, role) VALUES (1, 1, 'owner')")
        db.execute("INSERT INTO projects (id, team_id, organization_id, name, description, is_private, display_anonymous) "
                   "VALUES (1, 1, 1, 'Docking', '', 1, 0)")
        db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (1, 1, 'Project Manager')")
        db.commit()
    yield path
    agent_db._READY.clear()
    os.unlink(path)


def _job(job_id, status="processing", log=None, model="type-9"):
    db = get_db()
    db.execute("INSERT INTO jobs (job_id, project_id, creator_id, name, model, status) VALUES (%s, 1, 1, %s, %s, %s)",
               (job_id, job_id, model, status))
    db.execute("INSERT INTO job_logs (job_id, status, message) VALUES (%s, 'submitted', 'Job submitted.')", (job_id,))
    if log:
        db.execute("INSERT INTO job_logs (job_id, status, message) VALUES (%s, %s, %s)", (job_id, log[0], log[1]))
    db.commit()


def _state(job_id):
    db = get_db()
    job = db.execute("SELECT status, message FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    last = db.execute("SELECT status, message FROM job_logs WHERE job_id = %s ORDER BY id DESC LIMIT 1",
                      (job_id,)).fetchone()
    return job["status"], job["message"], (last["status"], last["message"])


def _claim(kind, ref, owner):
    db = get_db()
    process_claims.ensure_table(db)
    db.execute(f"INSERT INTO {process_claims.TABLE} (kind, ref, owner) VALUES (%s, %s, %s)", (kind, str(ref), owner))
    db.commit()


def test_in_process_job_of_a_dead_process_is_failed(db_path):
    with app.app_context():
        _job("j-dead", log=("processing", inprocess_runner.RUNNING_MESSAGE))
        _claim(process_claims.INPROCESS_JOB, "j-dead", DEAD)
    assert startup_recovery.recover_jobs(app) == ["j-dead"]
    with app.app_context():
        status, message, last = _state("j-dead")
        assert status == "failed" and message == startup_recovery.JOB_MESSAGE
        assert last == ("failed", startup_recovery.JOB_MESSAGE)
        assert process_claims.claims(get_db(), process_claims.INPROCESS_JOB) == {}


def test_job_from_before_claims_is_recognised_by_its_log_line(db_path):
    """The 6 stuck Boltz-2 jobs: "processing", last log is the runner's own, no claim."""
    with app.app_context():
        _job("j-legacy", log=("processing", inprocess_runner.RUNNING_MESSAGE))
    assert startup_recovery.recover_jobs(app) == ["j-legacy"]
    with app.app_context():
        assert _state("j-legacy")[0] == "failed"


def test_worker_nim_and_queued_jobs_are_not_touched(db_path):
    with app.app_context():
        _job("j-worker", log=("processing", "Worker boltz2-1 started the job."))
        _job("j-nim", log=("processing", "Queued at NVIDIA NIM (request 42)."))
        _job("j-queued", status="submitted")
        # ran in-process once, then a retry went to a worker: the worker's line is the last one
        _job("j-retried", log=("processing", inprocess_runner.RUNNING_MESSAGE))
        db = get_db()
        db.execute("INSERT INTO job_logs (job_id, status, message) VALUES ('j-retried', 'processing', 'Worker w2.')")
        db.commit()
    assert startup_recovery.recover_jobs(app) == []
    with app.app_context():
        for job_id in ("j-worker", "j-nim", "j-retried"):
            assert _state(job_id)[0] == "processing", job_id
        assert _state("j-queued")[0] == "submitted"


def test_jobs_of_a_live_process_or_another_host_are_not_touched(db_path):
    with app.app_context():
        _job("j-mine", log=("processing", inprocess_runner.RUNNING_MESSAGE))
        _job("j-remote", log=("processing", inprocess_runner.RUNNING_MESSAGE))
        _claim(process_claims.INPROCESS_JOB, "j-mine", process_claims.owner_token())
        _claim(process_claims.INPROCESS_JOB, "j-remote", "other-host:1:1")
    assert startup_recovery.recover_jobs(app) == []
    with app.app_context():
        assert _state("j-mine")[0] == "processing" and _state("j-remote")[0] == "processing"


def test_finished_job_keeps_its_result_and_loses_a_stale_claim(db_path):
    with app.app_context():
        _job("j-done", status="completed", log=("completed", "Job finished successfully."))
        _claim(process_claims.INPROCESS_JOB, "j-done", DEAD)
    assert startup_recovery.recover_jobs(app) == []
    with app.app_context():
        assert _state("j-done")[0] == "completed"
        assert process_claims.claims(get_db(), process_claims.INPROCESS_JOB) == {}


def test_run_job_claims_while_running_and_releases_after(db_path, monkeypatch):
    seen = {}

    def fake_worker(model_type, job, worker_id):
        with app.app_context():
            seen["claims"] = process_claims.claims(get_db(), process_claims.INPROCESS_JOB)
        return {"status": "error", "message": "endpoint down"}

    monkeypatch.setattr(inprocess_runner, "_call_worker", fake_worker)
    monkeypatch.setattr(inprocess_runner, "_redis", lambda: None)
    with app.app_context():
        _job("j-run", status="submitted")
    inprocess_runner.run_job(app, {"job_id": "j-run", "model": "type-9"})
    assert seen["claims"] == {"j-run": process_claims.owner_token()}
    with app.app_context():
        assert process_claims.claims(get_db(), process_claims.INPROCESS_JOB) == {}
        assert _state("j-run")[0] == "failed"
    # what the runner logs while it works is what recovery recognises
    with app.app_context():
        logs = [r["message"] for r in get_db().execute(
            "SELECT message FROM job_logs WHERE job_id = 'j-run' AND status = 'processing'").fetchall()]
    assert logs == [inprocess_runner.RUNNING_MESSAGE]


def _agent_run(status="running"):
    from phonos_app.agent.db import ensure_schema

    db = get_db()
    ensure_schema(db)
    cursor = db.execute("INSERT INTO phonos_agent_runs (chat_id, user_id, status, prompt) VALUES (7, 1, %s, 'go')",
                        (status,))
    db.commit()
    return cursor.lastrowid


def _run_row(run_id):
    return dict(get_db().execute("SELECT status, error, finished_at FROM phonos_agent_runs WHERE id = %s",
                                 (run_id,)).fetchone())


def test_copilot_runs_left_running_become_interrupted(db_path):
    with app.app_context():
        legacy = _agent_run()  # run 11 on the live server: no claim, no finished_at
        dead = _agent_run()
        _claim(process_claims.AGENT_RUN, dead, DEAD)
        mine = _agent_run()
        _claim(process_claims.AGENT_RUN, mine, process_claims.owner_token())
        done = _agent_run("done")
    assert sorted(startup_recovery.recover_agent_runs(app)) == sorted([legacy, dead])
    with app.app_context():
        for run_id in (legacy, dead):
            row = _run_row(run_id)
            assert row["status"] == "interrupted" and row["error"] == startup_recovery.RUN_MESSAGE
            assert row["finished_at"]
        assert _run_row(mine)["status"] == "running"
        assert _run_row(done)["status"] == "done"
        assert set(process_claims.claims(get_db(), process_claims.AGENT_RUN)) == {str(mine)}


def test_background_run_claims_while_running_and_releases_after(db_path):
    from phonos_app.agent import bgruns

    seen = {}

    def produce():
        with app.app_context():
            seen["claims"] = process_claims.claims(get_db(), process_claims.AGENT_RUN)
        yield {"type": "done"}

    run = bgruns.start(app, chat_id=99, user_id=1, prompt="hi", produce=produce, on_exit=lambda: None)
    deadline = time.time() + 10
    while not run.done and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.2)  # the final record (and release) follows finish()
    bgruns._RUNS.clear()
    assert run.done and seen["claims"] == {str(run.id): process_claims.owner_token()}
    with app.app_context():
        assert process_claims.claims(get_db(), process_claims.AGENT_RUN) == {}
        assert _run_row(run.id)["status"] == "done"


def test_recovery_never_raises(monkeypatch):
    def boom(_app):
        raise RuntimeError("database is gone")

    monkeypatch.setattr(startup_recovery, "recover_jobs", boom)
    monkeypatch.setattr(startup_recovery, "recover_agent_runs", boom)
    assert startup_recovery.recover_interrupted_work(app) == {"jobs": [], "agent_runs": []}


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="pid reuse is checked through /proc")
def test_a_reused_pid_does_not_count_as_the_old_owner():
    host, pid, start = process_claims.owner_token().rsplit(":", 2)
    assert process_claims.owner_alive(f"{host}:{pid}:{start}")
    assert not process_claims.owner_alive(f"{host}:{pid}:{int(start) + 1}")
    assert not process_claims.owner_alive(DEAD)
    assert process_claims.owner_alive("elsewhere:1:1") and process_claims.owner_alive("garbage")


def test_fyrefly_cloud_job_is_resubmitted_once(db_path, monkeypatch):
    """Owner 2026-12-12: a job that waited for a FyreFly Cloud GPU is started again once after a restart."""
    started = []
    monkeypatch.setattr(inprocess_runner, "runs_on_fyrefly_cloud", lambda db, model: model == "type-9")
    monkeypatch.setattr(inprocess_runner, "start", lambda app_, payload: started.append(payload["job_id"]))
    with app.app_context():
        _job("cloud-1")
        _job("local-1", model="type-0")
        for jid, model in (("cloud-1", "type-9"), ("local-1", "type-0")):
            inprocess_runner.keep_payload(get_db(), {"job_id": jid, "model": model, "sequence": "MK"})
            _claim(process_claims.INPROCESS_JOB, jid, DEAD)
    startup_recovery.recover_interrupted_work(app)
    assert started == ["cloud-1"]
    with app.app_context():
        assert _state("cloud-1")[0] == "queued" and "once" in _state("cloud-1")[1]
        assert _state("local-1")[0] == "failed"  # not on FyreFly Cloud: unchanged behaviour
        # interrupted again: no second resubmit, it fails
        _claim(process_claims.INPROCESS_JOB, "cloud-1", DEAD)
        get_db().execute("UPDATE jobs SET status = 'processing' WHERE job_id = 'cloud-1'")
        get_db().commit()
    startup_recovery.recover_interrupted_work(app)
    assert started == ["cloud-1"]
    with app.app_context():
        assert _state("cloud-1")[0] == "failed"
