"""Regression tests for job status transitions and live Socket.IO synchronization."""
import os
import tempfile
import threading
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.custom_endpoint_runner import (  # noqa: E402
    _emit_custom_job_update,
    ensure_byom_schema,
    execute_custom_model_job_async,
)
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.helpers.listeners import handle_job_status_update  # noqa: E402


@pytest.fixture()
def sync_env():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    with app.app_context():
        init_db()
        db = get_db()
        ensure_byom_schema(db)
        for uname in ("alice", "bob"):
            db.execute(
                "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                "VALUES (%s, %s, 'free', 100, 0, 10000000, 0)",
                (uname, uname),
            )
        db.commit()
        ids = {r["username"]: r["id"] for r in db.execute("SELECT id, username FROM users").fetchall()}
        db.execute(
            "INSERT INTO projects (name, description, creator_id, project_type, is_private, is_archived, vote_score) "
            "VALUES ('Sync Proj', 'd', %s, 'private', 1, 0, 0)",
            (ids["alice"],),
        )
        project_id = db.execute("SELECT id FROM projects WHERE name = 'Sync Proj'").fetchone()["id"]
        for uid in (ids["alice"], ids["bob"]):
            db.execute(
                "INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, 'Project Manager')",
                (project_id, uid),
            )
        cur = db.execute(
            """
            INSERT INTO user_models (model_id, user_id, project_id, model_name, model_type,
                                     worker_endpoint_url, endpoint_mode, is_active, is_public, credit_cost, input_schema)
            VALUES ('SyncSlug12345678', %s, %s, 'OmegaFold (self-hosted)', 'custom',
                    'http://127.0.0.1:8128/predict', 'direct_http', 1, 1, 0, '[]')
            RETURNING id
            """,
            (ids["alice"], project_id),
        )
        row = cur.fetchone()
        um_id = row["id"] if hasattr(row, "keys") else row[0]
        db.commit()
    yield {"ids": ids, "project_id": project_id, "um_id": um_id}
    os.unlink(path)


def test_delayed_processing_does_not_overwrite_completed_job(sync_env):
    alice_id = sync_env["ids"]["alice"]
    project_id = sync_env["project_id"]

    with app.app_context():
        db = get_db()
        db.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status) "
            "VALUES ('done-job-1', %s, %s, 'Boltz run', 'type-9', 'completed')",
            (project_id, alice_id),
        )
        db.commit()

        # Simulate a late/out-of-order 'processing' update arriving after completion
        handle_job_status_update(
            {"job_id": "done-job-1", "status": "processing", "message": "Late processing"},
            r=None,
        )

        row = db.execute("SELECT status FROM jobs WHERE job_id = 'done-job-1'").fetchone()
        assert row["status"] == "completed"


def test_custom_job_emits_wrapped_job_envelope_to_all_project_members(sync_env, tmp_path):
    alice_id = sync_env["ids"]["alice"]
    bob_id = sync_env["ids"]["bob"]
    project_id = sync_env["project_id"]
    um_id = sync_env["um_id"]

    app.config["JOB_OUTPUT_DIR"] = str(tmp_path)
    with app.app_context():
        db = get_db()
        cur = db.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status) "
            "VALUES ('byom-sync-1', %s, %s, 'OmegaFold test', %s, 'queued') RETURNING id",
            (project_id, alice_id, f"user-model-{um_id}"),
        )
        jrow = cur.fetchone()
        job_db_id = jrow["id"] if hasattr(jrow, "keys") else jrow[0]
        db.execute(
            "INSERT INTO external_job_queue (job_id, user_model_id, status) VALUES (%s, %s, 'pending')",
            (job_db_id, um_id),
        )
        db.commit()
        model_row = dict(db.execute("SELECT * FROM user_models WHERE id = %s", (um_id,)).fetchone())

    emitted = []
    done = threading.Event()
    fake_sio = MagicMock()

    def _capture(event, *args, **kwargs):
        emitted.append((event, args, kwargs))
        if event == "job_update" and args and isinstance(args[0], dict):
            j = args[0].get("job") or {}
            if j.get("status") == "completed":
                done.set()

    fake_sio.emit.side_effect = _capture

    fake_res = {
        "extension": "pdb",
        "content": "ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00  0.00           N\nEND\n",
        "latency_ms": 1250,
    }
    with patch("phonos_app.helpers.custom_endpoint_runner.invoke_upstream_sync", return_value=fake_res):
        execute_custom_model_job_async(
            app=app,
            socketio=fake_sio,
            job_id="byom-sync-1",
            job_db_id=job_db_id,
            project_id=project_id,
            user_id=alice_id,
            model_row=model_row,
            input_data={"sequence": "MKTAY"},
        )
        assert done.wait(timeout=5), "Expected completed job_update event"

    job_events = [(args[0], kw.get("room")) for ev, args, kw in emitted if ev == "job_update"]
    # Must wrap payload in {"job": {...}} so app.js socket handler processes it
    completed_events = [(p["job"], room) for p, room in job_events if "job" in p and p["job"].get("status") == "completed"]
    rooms = {room for _, room in completed_events}
    assert f"user_{alice_id}" in rooms
    assert f"user_{bob_id}" in rooms
    sample_job = completed_events[0][0]
    assert sample_job["job_id"] == "byom-sync-1"
    assert sample_job["model_name"] == "OmegaFold (self-hosted)"
    assert sample_job["output_file"] == "byom-sync-1.pdb"

    # Also verify running event was emitted with the canonical envelope
    running_events = [p["job"] for p, _ in job_events if "job" in p and p["job"].get("status") == "running"]
    assert len(running_events) >= 1


def test_emit_custom_job_update_strips_binary_fields(sync_env):
    alice_id = sync_env["ids"]["alice"]
    project_id = sync_env["project_id"]
    um_id = sync_env["um_id"]

    with app.app_context():
        db = get_db()
        db.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, job_data) "
            "VALUES ('bin-job-1', %s, %s, 'Bin test', %s, 'completed', %s)",
            (project_id, alice_id, f"user-model-{um_id}", b"\x80\x81binary"),
        )
        db.commit()
        fake_sio = MagicMock()
        _emit_custom_job_update(
            fake_sio,
            db,
            job_id="bin-job-1",
            project_id=project_id,
            user_id=alice_id,
            fallback={"job_id": "bin-job-1", "status": "completed"},
            terminal=True,
        )
        job_calls = [c for c in fake_sio.emit.call_args_list if c.args[0] == "job_update"]
        assert job_calls
        payload = job_calls[0].args[1]["job"]
        assert "job_data" not in payload
        assert payload["model_name"] == "OmegaFold (self-hosted)"
