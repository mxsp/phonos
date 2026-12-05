"""Endpoints that answered 500 on a fresh install (found by calling every GET route).

* /api/public_projects: default "hot" sort used PostgreSQL-only interval SQL.
* /api/keys, /api/keys/stats: the api_usage table was never created.
* /api/analytics/export: MySQL-style ``INTERVAL %s DAY``.
* /api/collaboration/my-sessions: queried cs.creator_id; the column is host_user_id.
* /api/calls/*: passed a database path to helpers that no longer take one.
* /api/subscription/status: relative import in a module loaded without a package.
"""
import csv
import io
import os
import tempfile

import pytest

os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402


@pytest.fixture()
def client():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    with app.app_context():
        init_db()
        db = get_db()
        for name in ("alice", "bob"):
            db.execute(
                "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                "VALUES (%s, %s, 'free', 100, 0, 10000000, 0)", (name, name))
        db.commit()
        ids = {r["username"]: r["id"] for r in db.execute("SELECT id, username FROM users").fetchall()}
        db.execute(
            "INSERT INTO projects (name, description, creator_id, project_type, is_private, is_archived, vote_score) "
            "VALUES ('Old \"quoted\", project', 'd', %s, 'public', 0, 0, 3)", (ids["alice"],))
        db.execute(
            "INSERT INTO usage_analytics (user_id, project_id, event_type, credits_used) "
            "VALUES (%s, 1, 'job', 2)", (ids["alice"],))
        db.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s.update(user_id=ids["alice"], username="alice", is_admin=False)
    c.ids = ids
    yield c
    os.unlink(path)


def test_public_projects_hot_sort(client):
    resp = client.get("/api/public_projects")
    assert resp.status_code == 200, resp.get_data(as_text=True)


@pytest.mark.parametrize("path", ["/api/keys", "/api/keys/stats", "/api/collaboration/my-sessions",
                                  "/api/calls/invitations", "/api/calls/active", "/api/subscription/status"])
def test_endpoint_answers(client, path):
    resp = client.get(path)
    assert resp.status_code < 500, resp.get_data(as_text=True)


def test_analytics_export_csv(client):
    resp = client.get("/api/analytics/export?days=7")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True))))
    assert rows[0][0] == "Event Type"
    assert "Credits Used" not in rows[0]
    assert rows[1][3] == 'Old "quoted", project'
    assert client.get("/api/analytics/export?days=abc").status_code == 400


def test_api_usage_is_logged_and_counted(client):
    from phonos_app.helpers.api_keys import check_rate_limit, log_api_usage

    with app.app_context():
        log_api_usage(1, client.ids["alice"], "/api/external/v1/jobs", "general", 200, 12, 0)
        assert check_rate_limit(1, 1) is False
        assert check_rate_limit(1, 5) is True


def test_collaboration_session_round_trip(client):
    from phonos_app.helpers.collaboration import create_collaboration_session, get_user_active_sessions

    with app.app_context():
        create_collaboration_session("notebook", 1, client.ids["alice"])
        sessions = get_user_active_sessions(client.ids["alice"])
    assert sessions and sessions[0]["creator_id"] == client.ids["alice"]


def test_instant_call_flow(client):
    resp = client.post("/api/calls/instant", json={})
    assert resp.status_code < 500, resp.get_data(as_text=True)


def test_retry_local_custom_model_job(client):
    import json
    from unittest.mock import patch
    from phonos_app.helpers.custom_endpoint_runner import ensure_byom_schema

    alice_id = client.ids["alice"]
    with app.app_context():
        db = get_db()
        ensure_byom_schema(db)
        db.execute(
            "INSERT INTO project_assignments (project_id, user_id, role) VALUES (1, %s, 'Project Manager')",
            (alice_id,),
        )
        cur = db.execute(
            """
            INSERT INTO user_models (model_id, user_id, project_id, model_name, model_type, worker_endpoint_url,
                                     endpoint_mode, is_active, credit_cost)
            VALUES ('omegafold-local', %s, 1, 'OmegaFold (self-hosted)', 'custom', 'http://127.0.0.1:8128/biology/helixon/omegafold/predict',
                    'direct_http', 1, 0)
            RETURNING id
            """,
            (alice_id,),
        )
        row = cur.fetchone()
        um_id = row["id"] if hasattr(row, "keys") else row[0]
        payload = json.dumps({"job_id": "custom-retry-1", "model_id": um_id, "input_data": {"sequence": "MKTAYIAK"}})
        jcur = db.execute(
            """
            INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, message, job_data)
            VALUES ('custom-retry-1', 1, %s, 'OmegaFold run', %s, 'failed', 'Connection refused', %s)
            RETURNING id
            """,
            (alice_id, f"user-model-{um_id}", payload.encode("utf-8")),
        )
        jrow = jcur.fetchone()
        job_db_id = jrow["id"] if hasattr(jrow, "keys") else jrow[0]
        db.execute(
            "INSERT INTO external_job_queue (job_id, user_model_id, status) VALUES (%s, %s, 'failed')",
            (job_db_id, um_id),
        )
        db.commit()

    dispatched = []
    with patch("phonos_app.helpers.custom_endpoint_runner.execute_custom_model_job_async",
               side_effect=lambda **kw: dispatched.append(kw)):
        resp = client.post("/api/jobs/custom-retry-1/retry", json={})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert len(dispatched) == 1
    assert dispatched[0]["job_id"] == "custom-retry-1"
    assert dispatched[0]["input_data"] == {"sequence": "MKTAYIAK"}
    with app.app_context():
        db = get_db()
        j = db.execute("SELECT status, message FROM jobs WHERE job_id = 'custom-retry-1'").fetchone()
        eq = db.execute("SELECT status FROM external_job_queue WHERE job_id = %s", (job_db_id,)).fetchone()
        assert j["status"] == "queued" and j["message"] is None
        assert eq["status"] == "pending"
