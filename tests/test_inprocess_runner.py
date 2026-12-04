"""Built-in model jobs run on the server itself when no worker serves the model.

Before, a built-in Boltz-2 job from the dashboard went into Redis and waited for the
MRS broker and a Boltz-2 worker. A standalone server runs neither, so the job stayed
"submitted" forever while the same model deployed as a Custom Model ran.
"""
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest
import redis

os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers import inprocess_runner  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402

CIF = "data_model\n_entry.id model\nATOM 1 N N . MET A 1 1 ? 0.0 0.0 0.0 1.0 90.0 ? 1 A 1\n"


class FakeBoltz(BaseHTTPRequestHandler):
    """Answers like the self-hosted Boltz-2 container (NVIDIA Boltz-2 API shape)."""
    requests = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeBoltz.requests.append(body)
        out = json.dumps({"structures": [{"format": "mmcif", "structure": CIF}],
                          "confidence_scores": [0.91], "complex_plddt_scores": [88.0]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


class NoRedis:
    """A Redis client for a server that has no Redis: every call fails."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise redis.ConnectionError("Redis is not running")
        return fail


@pytest.fixture()
def boltz(monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), FakeBoltz)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    FakeBoltz.requests = []
    monkeypatch.setenv("BOLTZ2_API_URL", f"http://127.0.0.1:{server.server_port}/biology/mit/boltz2/predict")
    yield FakeBoltz
    server.shutdown()


@pytest.fixture()
def client(tmp_path):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path,
                      USER_UPLOADS_FOLDER=str(tmp_path / "uploads"), JOB_OUTPUT_DIR=str(tmp_path / "out"))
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
    c = app.test_client()
    with c.session_transaction() as s:
        s.update(user_id=1, username="ana")
    yield c
    os.unlink(path)


def _submit(client):
    return client.post("/submit_job", json={
        "project_id": 1, "model": "type-9", "name": "boltz-advanced",
        "sequence": "MKTAYIAKQRQISFVKSHFSRQ",
        "custom_params": {"ligand_input_type": "smiles", "ligand_smiles": "CC(=O)Oc1ccccc1C(=O)O",
                          "recycling_steps": 4, "sampling_steps": 100, "diffusion_samples": 2},
    })


def _patched_submission(redis_client):
    return (patch("phonos_app.routes.api.get_redis_connection", return_value=redis_client),
            patch("phonos_app.routes.api.get_model_state", return_value=(True, True)),
            patch("phonos_app.routes.api.determine_job_target_queue", return_value=None),
            patch.object(inprocess_runner, "start", side_effect=inprocess_runner.run_job))


def test_boltz2_advanced_card_runs_without_redis_or_worker(client, boltz):
    patches = _patched_submission(NoRedis())
    with patches[0], patches[1], patches[2], patches[3]:
        resp = _submit(client)
    assert resp.status_code == 202, resp.get_json()
    job_id = resp.get_json()["job_id"]

    # The advanced parameters reached the model endpoint.
    assert len(boltz.requests) == 1
    sent = boltz.requests[0]
    assert sent["recycling_steps"] == 4 and sent["sampling_steps"] == 100 and sent["diffusion_samples"] == 2
    assert sent["ligands"][0]["smiles"] == "CC(=O)Oc1ccccc1C(=O)O"

    with app.app_context():
        job = get_db().execute("SELECT status, output_file, message FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
        logs = [r["status"] for r in get_db().execute(
            "SELECT status FROM job_logs WHERE job_id = %s ORDER BY id", (job_id,)).fetchall()]
    assert job["status"] == "completed", job["message"]
    assert job["output_file"] and os.path.exists(job["output_file"])
    assert logs[:2] == ["submitted", "processing"]


def test_endpoint_error_fails_the_job_instead_of_hanging(client, monkeypatch):
    monkeypatch.setenv("BOLTZ2_API_URL", "http://127.0.0.1:9/biology/mit/boltz2/predict")  # nothing listens
    monkeypatch.setattr("production.boltz2_worker.BOLTZ2_INITIAL_REQUEST_RETRIES", 1, raising=False)
    patches = _patched_submission(NoRedis())
    with patches[0], patches[1], patches[2], patches[3]:
        resp = _submit(client)
    job_id = resp.get_json()["job_id"]
    with app.app_context():
        job = get_db().execute("SELECT status, message FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    assert job["status"] == "failed"
    assert job["message"]


class FakeRedis:
    def __init__(self, workers):
        self.pushed = []
        self.workers = workers

    def hgetall(self, key):
        return self.workers if key == "hash:worker_health" else {}

    def lpush(self, queue, payload):
        self.pushed.append((queue, json.loads(payload)))


def test_live_worker_still_gets_the_job(client, boltz):
    import time

    r = FakeRedis({b"w1": json.dumps({"type": "type-9", "last_seen": time.time()}).encode()})
    patches = _patched_submission(r)
    with patches[0], patches[1], patches[2], patches[3]:
        resp = _submit(client)
    assert resp.status_code == 202
    assert [q for q, _ in r.pushed] == ["queue:new_jobs"]
    assert boltz.requests == []


def test_stale_worker_does_not_count():
    r = FakeRedis({b"w1": json.dumps({"type": "type-9", "last_seen": 0}).encode()})
    assert inprocess_runner.has_live_worker("type-9", r) is False
    assert inprocess_runner.should_run_in_process("type-9", r) is True
    assert inprocess_runner.should_run_in_process("simplefold", r) is False  # no runner for it


def test_switch_off(monkeypatch):
    monkeypatch.setenv("PHONOS_INPROCESS_JOBS", "0")
    assert inprocess_runner.should_run_in_process("type-9", FakeRedis({})) is False


def test_every_runner_loads():
    for model_type in inprocess_runner.RUNNERS:
        assert callable(inprocess_runner._load_worker(model_type)), model_type
