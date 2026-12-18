"""Stop and Run-again for jobs (routes/api_jobs.py).

Covers the two buttons added for the jobs view:

* ``POST /api/jobs/<id>/stop``   — a queued or running job becomes ``cancelled``; the terminal lock is
  taken so a late worker result cannot flip it back; a finished job is refused.
* ``POST /api/jobs/<id>/rerun``  — a finished job runs again as a NEW job, so the original run and its
  result stay for comparison (``/retry`` reuses the id and overwrites it). A running job is refused.

Background: tester-7's AlphaFold2 CD33 job came back with mean pLDDT 37 because the FyreFly Cloud
container had no MSA; rerunning it with a different MSA source had to keep the first run to compare.
"""
import os
import sys
import tempfile
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402


def _insert_job(db, job_id, status, creator_id, model="alphafold2", sequence="MKTAYIAK"):
    db.execute(
        "INSERT INTO jobs (job_id, project_id, creator_id, name, model, sequence, status, policy) "
        "VALUES (%s, 1, %s, %s, %s, %s, %s, %s)",
        (job_id, creator_id, f"job {job_id}", model, sequence, status,
         '{"node_id": "node-alphafold2", "task": "protein_folding", '
         '"custom_params": {"msa_source": "none", "num_recycles": 3}}'),
    )


@pytest.fixture()
def client():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    with app.app_context():
        init_db()
        db = get_db()
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES ('alice', 'alice', 'free', 100, 0, 10000000, 0)")
        db.commit()
        ids = {r["username"]: r["id"] for r in db.execute("SELECT id, username FROM users").fetchall()}
        db.execute(
            "INSERT INTO projects (name, description, creator_id, project_type, is_private, is_archived) "
            "VALUES ('p', 'd', %s, 'public', 0, 0)", (ids["alice"],))
        db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (1, %s, 'Project Manager')",
                   (ids["alice"],))
        db.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s.update(user_id=ids["alice"], username="alice", is_admin=False)
    c.ids = ids
    yield c
    os.unlink(path)


def _status_of(job_id):
    with app.app_context():
        row = get_db().execute("SELECT status, message FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    return row["status"], row["message"]


@pytest.mark.parametrize("status", ["submitted", "queued", "pending", "processing", "running"])
def test_stop_cancels_a_job_that_is_on_its_way(client, status):
    with app.app_context():
        db = get_db()
        _insert_job(db, f"stop-{status}", status, client.ids["alice"])
        db.commit()

    resp = client.post(f"/api/jobs/stop-{status}/stop", json={})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["status"] == "success"
    state, message = _status_of(f"stop-{status}")
    assert state == "cancelled"
    assert message == "Stopped by user."


def test_stop_writes_a_job_log_entry(client):
    with app.app_context():
        db = get_db()
        _insert_job(db, "stop-logged", "processing", client.ids["alice"])
        db.commit()

    assert client.post("/api/jobs/stop-logged/stop", json={}).status_code == 200

    with app.app_context():
        rows = get_db().execute(
            "SELECT status, message FROM job_logs WHERE job_id = 'stop-logged'").fetchall()
    assert [r["status"] for r in rows] == ["cancelled"]


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_stop_refuses_a_finished_job(client, status):
    with app.app_context():
        db = get_db()
        _insert_job(db, f"done-{status}", status, client.ids["alice"])
        db.commit()

    resp = client.post(f"/api/jobs/done-{status}/stop", json={})

    assert resp.status_code == 400
    assert status in resp.get_json()["message"]
    assert _status_of(f"done-{status}")[0] == status


def test_stop_takes_the_terminal_lock_so_a_late_result_cannot_win(client):
    """helpers/listeners.py skips a terminal update whose lock is already held."""
    with app.app_context():
        db = get_db()
        _insert_job(db, "stop-locked", "processing", client.ids["alice"])
        db.commit()

    locks = {}

    class FakeRedis:
        def set(self, key, value, nx=False, ex=None):
            if nx and key in locks:
                return False
            locks[key] = value
            return True

    with patch("phonos_app.routes.api_jobs.get_redis_connection", return_value=FakeRedis()):
        assert client.post("/api/jobs/stop-locked/stop", json={}).status_code == 200

    assert locks.get("job_terminal_lock:stop-locked") == "1"


def test_stop_needs_a_project_role(client):
    """A job in a project the user is not assigned to cannot be stopped."""
    with app.app_context():
        db = get_db()
        db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES ('mallory', 'mallory', 'free', 10, 0, 1000, 0)")
        db.execute("DELETE FROM project_assignments WHERE user_id = %s", (client.ids["alice"],))
        _insert_job(db, "stop-foreign", "processing", client.ids["alice"])
        db.commit()

    resp = client.post("/api/jobs/stop-foreign/stop", json={})

    assert resp.status_code == 403
    assert _status_of("stop-foreign")[0] == "processing"


def test_stop_unknown_job_is_404(client):
    assert client.post("/api/jobs/nope/stop", json={}).status_code == 404


def test_rerun_creates_a_new_job_and_keeps_the_original(client):
    with app.app_context():
        db = get_db()
        _insert_job(db, "rerun-src", "completed", client.ids["alice"])
        db.commit()

    submitted = {}

    def fake_submit(project_id, payload, **kwargs):
        submitted["project_id"] = project_id
        submitted["payload"] = payload
        submitted["kwargs"] = kwargs
        from flask import jsonify
        return jsonify({"status": "success", "job_id": "rerun-new"}), 201

    with patch("phonos_app.routes.api_jobs._handle_job_submission", side_effect=fake_submit):
        resp = client.post("/api/jobs/rerun-src/rerun", json={})

    assert resp.status_code == 202, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["job_id"] == "rerun-new"
    assert body["source_job_id"] == "rerun-src"
    # The original run is untouched, so its result stays available for comparison.
    assert _status_of("rerun-src")[0] == "completed"
    # The new job inherits the model, the sequence and the original parameters.
    assert submitted["project_id"] == 1
    assert submitted["payload"]["model"] == "alphafold2"
    assert submitted["payload"]["sequence"] == "MKTAYIAK"
    assert submitted["payload"]["custom_params"]["msa_source"] == "none"
    assert submitted["kwargs"]["user_id"] == client.ids["alice"]


def test_rerun_applies_custom_param_overrides(client):
    """The same input with a different MSA source: that is the point of a rerun."""
    with app.app_context():
        db = get_db()
        _insert_job(db, "rerun-override", "completed", client.ids["alice"])
        db.commit()

    submitted = {}

    def fake_submit(project_id, payload, **kwargs):
        submitted.update(payload)
        from flask import jsonify
        return jsonify({"status": "success", "job_id": "rerun-new"}), 201

    with patch("phonos_app.routes.api_jobs._handle_job_submission", side_effect=fake_submit):
        resp = client.post("/api/jobs/rerun-override/rerun",
                           json={"custom_params": {"msa_source": "colabfold"}, "name": "CD33 with MSA"})

    assert resp.status_code == 202, resp.get_data(as_text=True)
    assert submitted["custom_params"]["msa_source"] == "colabfold"
    # Untouched parameters survive the override.
    assert submitted["custom_params"]["num_recycles"] == 3
    assert submitted["name"] == "CD33 with MSA"


@pytest.mark.parametrize("status", ["submitted", "processing", "running"])
def test_rerun_refuses_while_the_job_still_runs(client, status):
    with app.app_context():
        db = get_db()
        _insert_job(db, f"rerun-busy-{status}", status, client.ids["alice"])
        db.commit()

    resp = client.post(f"/api/jobs/rerun-busy-{status}/rerun", json={})

    assert resp.status_code == 400
    assert "Stop it first" in resp.get_json()["message"]


def test_rerun_without_an_input_is_refused(client):
    with app.app_context():
        db = get_db()
        _insert_job(db, "rerun-empty", "completed", client.ids["alice"], sequence="")
        db.commit()

    resp = client.post("/api/jobs/rerun-empty/rerun", json={})

    assert resp.status_code == 400
    assert "input" in resp.get_json()["message"].lower()


def test_rerun_unknown_job_is_404(client):
    assert client.post("/api/jobs/nope/rerun", json={}).status_code == 404
