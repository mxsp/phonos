"""AlphaFold2 returns its metadata JSON as the main output and the structure as ``structure_content``.

2026-12-18: the receiver dropped ``structure_content``, so an AlphaFold2 job had only ``<job>.pdb.json`` and Pandora
reported that it produced no output file. The structure is now written beside the JSON (as Boltz-2's already was).
2026-12-19: testers expect the result of ColabFold to be the PDB: for the AlphaFold2 family the structure is the main
output and the metadata JSON is the artifact ``<job>_metadata.json``.
"""
import base64
import json
import os
import tempfile
from unittest.mock import patch

import pytest

os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers import listeners  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402

PDB = "ATOM      1  N   MET A   1      15.876  -2.016   0.695  1.00 53.56           N\nEND\n"


@pytest.fixture()
def env(tmp_path):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    with app.app_context():
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES ('alice', 'alice', 'free', 100, 0, 10000000, 0)")
        uid = db.execute("SELECT id FROM users WHERE username = 'alice'").fetchone()["id"]
        db.execute("INSERT INTO projects (name, description, creator_id, project_type, is_private, is_archived, vote_score) "
                   "VALUES ('P', 'd', %s, 'private', 1, 0, 0)", (uid,))
        pid = db.execute("SELECT id FROM projects WHERE name = 'P'").fetchone()["id"]
        db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, 'Project Manager')", (pid, uid))
        db.execute("INSERT INTO jobs (job_id, project_id, creator_id, name, model, status) "
                   "VALUES ('af2-job-1', %s, %s, 'Retry: AlphaFold2', 'alphafold2', 'processing')", (pid, uid))
        db.commit()
    root = tmp_path / "jobs" / "af2-job-1"
    root.mkdir(parents=True)
    yield root
    os.unlink(path)


def _result(**extra):
    meta = json.dumps({"plddt_avg": 90.0, "api_response": {"pdbs": [PDB]}})
    data = {"execution_time": 1.0,
            "output_file_content": base64.b64encode(meta.encode()).decode(), "output_filename": "af2-job-1.pdb.json",
            "structure_content": base64.b64encode(PDB.encode()).decode(), "structure_filename": "af2-job-1.pdb"}
    data.update(extra)
    return {"job_id": "af2-job-1", "status": "completed", "data": data}


def _files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def _job(job_id="af2-job-1"):
    return get_db().execute("SELECT output_file, policy FROM jobs WHERE job_id = %s", (job_id,)).fetchone()


def test_an_alphafold2_result_is_the_structure_and_the_metadata_json_an_artifact(env):
    # Testers 2026-12-19: the result of ColabFold was "<job>.pdb.json", not a PDB file, and the 3D viewer could not open it.
    with app.app_context(), patch.object(listeners, "get_job_output_path", return_value=str(env)):
        listeners.handle_job_status_update(_result(), r=None)
        job = _job()
        policy = json.loads(job["policy"])
    assert _files(env) == ["branches/main/af2-job-1.pdb", "branches/main/af2-job-1_metadata.json"]
    assert job["output_file"].endswith("af2-job-1.pdb")                      # the main output is the structure
    assert next(p for p in env.rglob("af2-job-1.pdb")).read_text() == PDB
    assert "plddt_avg" in json.loads(next(p for p in env.rglob("*_metadata.json")).read_text())
    assert [a["filename"] for a in policy["artifacts"]] == ["af2-job-1_metadata.json"]


def test_a_boltz2_result_keeps_its_json_main_output(env):
    # Boltz-2's own pages read the JSON main output: only the AlphaFold2 family is changed.
    with app.app_context():
        db = get_db()
        db.execute("UPDATE jobs SET model = 'type-9' WHERE job_id = 'af2-job-1'")
        db.commit()
    with app.app_context(), patch.object(listeners, "get_job_output_path", return_value=str(env)):
        listeners.handle_job_status_update(_result(), r=None)
        job = _job()
    assert job["output_file"].endswith("af2-job-1.pdb.json")
    assert any(f.endswith("af2-job-1.pdb") for f in _files(env))            # the structure is still written, as an artifact


def test_a_structure_already_sent_as_an_artifact_is_not_written_twice(env):
    artifact = {"filename": "af2-job-1.pdb", "content_b64": base64.b64encode(PDB.encode()).decode(), "name": "structure_model"}
    with app.app_context(), patch.object(listeners, "get_job_output_path", return_value=str(env)):
        listeners.handle_job_status_update(_result(artifacts=[artifact]), r=None)
    assert sum(1 for f in _files(env) if f.endswith("af2-job-1.pdb")) == 1


def test_a_worker_whose_main_output_is_the_structure_gets_no_duplicate(env):
    # Chai-1 / ESMFold: the main output file IS the structure; structure_filename names the same file.
    data = _result(output_filename="af2-job-1.pdb", structure_filename="af2-job-1.pdb")
    with app.app_context(), patch.object(listeners, "get_job_output_path", return_value=str(env)):
        listeners.handle_job_status_update(data, r=None)
    assert sum(1 for f in _files(env) if f.endswith("af2-job-1.pdb")) == 1
