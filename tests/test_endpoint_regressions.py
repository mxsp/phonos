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
    assert rows[1][4] == 'Old "quoted", project'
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
