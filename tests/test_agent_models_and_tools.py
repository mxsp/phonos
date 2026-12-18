"""Tests for Copilot custom model (BYOM), Model Library, fleet/provider, and 3D analysis tools."""
from __future__ import annotations

import json
import os
import tempfile

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402


SAMPLE_PDB = (
    "ATOM      1  N   ALA A   1      10.000  10.000  10.000  1.00 92.00           N\n"
    "ATOM      2  CA  ALA A   1      11.458  10.000  10.000  1.00 92.00           C\n"
    "ATOM      3  C   ALA A   1      12.009  11.420  10.000  1.00 92.00           C\n"
    "ATOM      4  O   ALA A   1      11.250  12.390  10.000  1.00 92.00           O\n"
    "ATOM      5  N   GLY A   2      13.330  11.530  10.000  1.00 85.00           N\n"
    "ATOM      6  CA  GLY A   2      13.990  12.830  10.000  1.00 85.00           C\n"
    "ATOM      7  C   GLY A   2      15.500  12.710  10.000  1.00 85.00           C\n"
    "ATOM      8  O   GLY A   2      16.120  11.650  10.000  1.00 85.00           O\n"
    "ATOM      9  N   SER A   3      16.100  13.890  10.000  1.00 88.00           N\n"
    "ATOM     10  CA  SER A   3      17.540  14.030  10.000  1.00 88.00           C\n"
    "ATOM     11  CB  SER A   3      17.950  15.490  10.000  1.00 88.00           C\n"
    "ATOM     12  OG  SER A   3      17.300  16.200  11.050  1.00 88.00           O\n"
    "ATOM     13  C   SER A   3      18.200  13.200  11.100  1.00 88.00           C\n"
    "ATOM     14  O   SER A   3      19.400  13.300  11.300  1.00 88.00           O\n"
    "HETATM   15  O1  LIG B 101      17.200  16.400  13.800  1.00 50.00           O\n"
    "HETATM   16  C1  LIG B 101      16.000  16.000  14.200  1.00 50.00           C\n"
    "END\n"
)

SHIFTED_PDB = SAMPLE_PDB.replace("11.458", "12.458").replace("13.990", "14.990").replace("17.540", "18.540")


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    job_out_dir = tmp_path / "job_outputs"
    job_out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JOB_OUTPUT_DIR", str(job_out_dir))
    monkeypatch.setenv("JOB_OUTPUT_DIR_FALLBACK", str(job_out_dir))
    fd, path = tempfile.mkstemp(suffix=".db", dir=str(tmp_path))
    os.close(fd)
    app.config.update(
        TESTING=True,
        DATABASE_FILE=path,
        DATABASE_URL="sqlite:///" + path,
        JOB_OUTPUT_DIR=str(job_out_dir),
        JOB_OUTPUT_DIR_FALLBACK=str(job_out_dir),
    )
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        for uname, admin in (("madmin", 1), ("muser", 0), ("mother", 0)):
            db.execute(
                "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (uname, uname, "free", 200, admin, 50_000_000, 0),
            )
        db.commit()
        users = {r["username"]: r["id"] for r in db.execute("SELECT id, username FROM users").fetchall()}

        db.execute(
            "INSERT INTO projects (name, description, creator_id, project_type) VALUES (%s, %s, %s, %s)",
            ("BioProj", "Main bio project", users["muser"], "private"),
        )
        db.execute(
            "INSERT INTO projects (name, description, creator_id, project_type) VALUES (%s, %s, %s, %s)",
            ("OtherProj", "Other project", users["mother"], "private"),
        )
        db.commit()
        projs = {r["name"]: r["id"] for r in db.execute("SELECT id, name FROM projects").fetchall()}

        from phonos_app.helpers.user_models import create_user_model
        from phonos_app.helpers.lab_accounts import set_lab_setting

        # 1. Public self-hosted Model Library custom model (OmegaFold) on localhost -> 0 credits
        omega = create_user_model(
            user_id=users["madmin"],
            model_name="OmegaFold (self-hosted)",
            model_description="Protein structure from a single sequence. Managed by Server Settings -> Model Library.",
            input_schema=[{"name": "sequence", "label": "Protein sequence", "type": "sequence", "required": True}],
            output_format="pdb",
            worker_endpoint_url="http://127.0.0.1:8128/biology/helixon/omegafold/predict",
            is_public=True,
            endpoint_mode="direct_http",
        )
        set_lab_setting(db, "model_custom_ids", json.dumps({"omegafold": {"id": omega["id"], "owner": users["madmin"]}}))
        set_lab_setting(db, "model_deployments", json.dumps({
            "omegafold": {"target": "local", "port": 8128, "status": "running", "device": "cuda"},
        }))

        # 2. User-owned custom model taking a PDB file + parameter
        scorer = create_user_model(
            user_id=users["muser"],
            project_id=projs["BioProj"],
            model_name="Lab Pocket Scorer",
            model_description="Scores PDB binding pockets",
            input_schema=[
                {"name": "protein", "label": "Protein PDB", "type": "file", "required": True, "extensions": [".pdb"]},
                {"name": "mode", "label": "Mode", "type": "select", "required": False, "default": "fast",
                 "options": [{"value": "fast", "label": "Fast"}, {"value": "accurate", "label": "Accurate"}]},
            ],
            output_format="json",
            worker_endpoint_url="https://scorer.example.org/predict",
            is_public=False,
            endpoint_mode="direct_http",
        )

        # 3. Private custom model owned by 'mother' (must NEVER be visible or runnable by 'muser')
        secret = create_user_model(
            user_id=users["mother"],
            model_name="Private Secret Model",
            model_description="Not shared",
            input_schema=[{"name": "sequence", "label": "Seq", "type": "sequence", "required": True}],
            output_format="json",
            worker_endpoint_url="https://private.example.org/run",
            is_public=False,
            endpoint_mode="direct_http",
        )

        # Register a PDB file in BioProj and another in OtherProj
        pdb_path = tmp_path / "receptor.pdb"
        pdb_path.write_text(SAMPLE_PDB, encoding="utf-8")
        other_pdb = tmp_path / "other.pdb"
        other_pdb.write_text(SAMPLE_PDB, encoding="utf-8")
        db.execute(
            "INSERT INTO files (project_id, creator_id, name, path, size) VALUES (%s, %s, %s, %s, %s)",
            (projs["BioProj"], users["muser"], "receptor.pdb", str(pdb_path), len(SAMPLE_PDB)),
        )
        db.execute(
            "INSERT INTO files (project_id, creator_id, name, path, size) VALUES (%s, %s, %s, %s, %s)",
            (projs["OtherProj"], users["mother"], "other.pdb", str(other_pdb), len(SAMPLE_PDB)),
        )
        db.commit()
        files = {r["name"]: r["id"] for r in db.execute("SELECT id, name FROM files").fetchall()}

    client = app.test_client()

    def login(name: str):
        with client.session_transaction() as sess:
            sess.clear()
            sess["user_id"] = users[name]
            sess["username"] = name
            sess["is_admin"] = name == "madmin"

    login("muser")
    yield {
        "client": client,
        "login": login,
        "users": users,
        "projects": projs,
        "models": {"omega": omega, "scorer": scorer, "secret": secret},
        "files": files,
        "job_out_dir": job_out_dir,
    }
    try:
        os.unlink(path)
    except OSError:
        pass


def _tool(client, name, arguments=None, context=None, project_id=None):
    payload = {"arguments": arguments or {}, "context": context or {}}
    if project_id is not None:
        payload["project_id"] = project_id
    resp = client.post(f"/api/agent/tools/{name}/run", json=payload)
    return resp.status_code, resp.get_json()


def test_custom_models_discovery_privacy_and_unified_lookup(env):
    client = env["client"]
    omega = env["models"]["omega"]
    scorer = env["models"]["scorer"]
    secret = env["models"]["secret"]

    # list_custom_models sees own + public, hides other user's private model
    st, data = _tool(client, "list_custom_models")
    assert st == 200
    ids = {m["id"] for m in data["result"]["custom_models"]}
    assert omega["id"] in ids and scorer["id"] in ids
    assert secret["id"] not in ids
    omega_row = next(m for m in data["result"]["custom_models"] if m["id"] == omega["id"])
    assert omega_row["effective_credit_cost"] == 0
    assert omega_row["library_id"] == "omegafold"
    assert omega_row["runs_on"]["kind"] == "local-container"

    # list_models includes both built-in AND custom models
    st, data = _tool(client, "list_models")
    assert st == 200
    sources = {m["source"] for m in data["result"]["models"]}
    assert sources == {"builtin", "custom"}
    assert any(m["id"] == f"user-model-{omega['id']}" for m in data["result"]["models"])

    # get_custom_model & model_input_schema resolve by slug, library key, user-model-<id>, and name
    for ref in (str(omega["id"]), f"user-model-{omega['id']}", omega["model_id"], "omegafold", "OmegaFold (self-hosted)"):
        st, d = _tool(client, "get_custom_model", {"model_id": ref})
        assert st == 200, f"failed for {ref}: {d}"
        assert d["result"]["model"]["id"] == omega["id"]

        st, s = _tool(client, "model_input_schema", {"model_id": ref})
        assert st == 200 and s["result"]["model"]["source"] == "custom"

    # Non-owner cannot inspect private model
    st, _ = _tool(client, "get_custom_model", {"model_id": f"user-model-{secret['id']}"})
    assert st == 400


def test_propose_custom_model_job_emits_client_action_and_validates_files(env):
    client = env["client"]
    proj_id = env["projects"]["BioProj"]
    omega = env["models"]["omega"]
    scorer = env["models"]["scorer"]
    pdb_file_id = env["files"]["receptor.pdb"]
    other_file_id = env["files"]["other.pdb"]

    # propose_custom_model_job returns client_action (confirm_job) and defaults project from context
    st, data = _tool(
        client,
        "propose_custom_model_job",
        {"custom_model_id": "omegafold", "sequence": "MKTAYIAKQRQISFVKSHFSRQ"},
        context={"entity": {"type": "project", "id": proj_id}},
    )
    assert st == 200
    action = data["result"]["client_action"]
    assert action["type"] == "confirm_job"
    assert action["draft"]["model"] == f"user-model-{omega['id']}"
    assert action["cost"] == 0
    assert action["runs_on"]["kind"] == "local-container"

    # Unified propose_job also routes custom models seamlessly and validates file_id fields
    st, data = _tool(
        client,
        "propose_job",
        {"model_id": f"user-model-{scorer['id']}", "project_id": proj_id, "file_id": pdb_file_id},
    )
    assert st == 200
    action = data["result"]["client_action"]
    assert action["type"] == "confirm_job"
    assert action["draft"]["custom_params"]["protein"] == pdb_file_id
    assert action["draft"]["custom_params"]["mode"] == "fast"
    assert action["files"][0]["name"] == "receptor.pdb"

    # Cross-project file_id is refused
    st, err = _tool(
        client,
        "propose_custom_model_job",
        {"custom_model_id": scorer["id"], "project_id": proj_id, "inputs": {"protein": other_file_id}},
    )
    assert st == 400


def test_submit_custom_model_job_security_and_artifact_discovery(env, monkeypatch):
    client = env["client"]
    proj_id = env["projects"]["BioProj"]
    omega = env["models"]["omega"]
    secret = env["models"]["secret"]
    job_out_dir = env["job_out_dir"]

    # Prevent background HTTP thread during unit test
    dispatched = []
    import phonos_app.helpers.custom_endpoint_runner as cer

    monkeypatch.setattr(cer, "execute_custom_model_job_async", lambda **kw: dispatched.append(kw))

    # Security: muser cannot submit another user's private custom model
    resp = client.post("/api/agent/jobs", json={
        "draft": {"model": f"user-model-{secret['id']}", "project_id": proj_id, "sequence": "MKT"},
    })
    assert resp.status_code == 404

    # Submitting accessible self-hosted custom model succeeds, writes job_data, costs 0
    resp = client.post("/api/agent/jobs", json={
        "draft": {"model": f"user-model-{omega['id']}", "project_id": proj_id, "sequence": "MKTAYIAK"},
    })
    assert resp.status_code == 202
    job = resp.get_json()["job"]
    assert job["cost"] == 0 and job["model"] == f"user-model-{omega['id']}"
    assert len(dispatched) == 1

    # Simulate completed custom job writing relative filename <job_id>.pdb into JOB_OUTPUT_DIR
    # alongside another user's unrelated file (must NOT leak into artifacts!)
    jid = job["job_id"]
    (job_out_dir / f"{jid}.pdb").write_text(SAMPLE_PDB, encoding="utf-8")
    (job_out_dir / "other-secret-job.pdb").write_text("SECRET", encoding="utf-8")
    with app.app_context():
        db = get_db()
        db.execute(
            "UPDATE jobs SET status = 'completed', output_file = %s, output_file_size = %s, message = %s WHERE job_id = %s",
            (f"{jid}.pdb", len(SAMPLE_PDB), json.dumps({"format": "pdb", "latency_ms": 420}), jid),
        )
        db.commit()

    st, res = _tool(client, "get_custom_model_job_result", {"job_id": jid})
    assert st == 200
    names = [a["name"] for a in res["result"]["artifacts"]]
    assert names == [f"{jid}.pdb"]
    assert "other-secret-job.pdb" not in names
    assert res["result"]["inputs"]["sequence"] == "MKTAYIAK"

    st, summ = _tool(client, "summarize_job_result", {"job_id": jid})
    assert st == 200
    assert summ["result"]["model_name"] == "OmegaFold (self-hosted)"
    assert summ["result"]["structure"]["mean_plddt"] is not None


def test_model_library_provider_fleet_and_admin_gates(env):
    client = env["client"]

    # list_model_library shows omegafold deployed & runnable_as user-model-<id>
    st, lib = _tool(client, "list_model_library", {"deployed_only": True})
    assert st == 200
    assert any(m["id"] == "omegafold" and m["runnable_now"] for m in lib["result"]["models"])

    # get_library_model resolves hyphenated name "chai-1" -> "chai1"
    st, chai = _tool(client, "get_library_model", {"model_id": "chai-1", "check_health": False})
    assert st == 200
    assert chai["result"]["model"]["id"] == "chai1"
    assert chai["result"]["license"]["commercial_use"] == "yes"
    assert chai["result"]["input_schema"]

    # chai1 is a built-in model card now: propose_job returns a confirmation draft
    st, prop = _tool(client, "propose_job", {"model_id": "chai1", "project_id": env["projects"]["BioProj"], "sequence": "MKT"})
    assert st == 200 and prop["result"]["draft"]["model"] == "chai1"

    # check_model_providers reports missing NVIDIA key without exposing secrets
    st, prov = _tool(client, "check_model_providers")
    assert st == 200
    assert prov["result"]["nvidia_key_configured"] is False
    assert "omegafold" in prov["result"]["deployed_library_ids"]

    # check_model_ready flags missing NVIDIA key for cloud-routed openfold3
    st, ready = _tool(client, "check_model_ready", {"model_id": "openfold3"})
    assert st == 200 and ready["result"]["model"]["ready"] is False
    assert ready["result"]["model"]["needs_nvidia_key"] is True

    # recommend_model returns local/custom + library candidates
    st, rec = _tool(client, "recommend_model", {"task": "pocket"})
    assert st == 200
    assert any(m["id"] == "p2rank" for m in rec["result"]["library_candidates"])

    # match_models_to_input includes custom models
    st, match = _tool(client, "match_models_to_input", {"text": "MKTAYIAKQRQISFVKSHFSRQ"})
    assert st == 200
    assert any(m["name"] == "OmegaFold (self-hosted)" for m in match["result"]["custom_models"])

    # Non-admin cannot invoke deploy_library_model
    st, err = _tool(client, "deploy_library_model", {"model_id": "p2rank"})
    assert st == 400 and "administrators" in err["message"]

    # Admin hits license gate on omegafold when accept_license is omitted
    env["login"]("madmin")
    st, err = _tool(client, "deploy_library_model", {"model_id": "omegafold"})
    assert st == 400 and "accept_license=true" in err["message"]

    # GET /api/agent/model-catalog exposes custom_models and runs_on
    cat_resp = client.get("/api/agent/model-catalog").get_json()
    assert cat_resp["custom_models"]
    assert any(m.get("runs_on") for m in cat_resp["models"])

    # System prompt harness preview contains Model fleet snapshot
    hdata = client.get("/api/agent/harness").get_json()
    assert "Model fleet snapshot:" in hdata["preview"]
    assert "omegafold" in hdata["preview"]


def test_3d_rmsd_interactions_deep_analysis_and_compare_jobs(env):
    client = env["client"]
    proj_id = env["projects"]["BioProj"]
    job_out_dir = env["job_out_dir"]

    # compare_structures_rmsd
    st, r = _tool(client, "compare_structures_rmsd", {"structure_a": SAMPLE_PDB, "structure_b": SAMPLE_PDB})
    assert st == 200 and r["result"]["global_rmsd_A"] == 0.0 and r["result"]["aligned_ca_atoms"] == 3

    st, r2 = _tool(client, "compare_structures_rmsd", {"structure_a": SAMPLE_PDB, "structure_b": SHIFTED_PDB})
    assert st == 200 and r2["result"]["global_rmsd_A"] == 0.0  # pure translation aligns to 0 Å!

    # analyze_protein_ligand_interactions on embedded ligand
    st, inter = _tool(client, "analyze_protein_ligand_interactions", {"structure": SAMPLE_PDB})
    assert st == 200
    assert "counts" in inter["result"]

    # analyze_structure_deep
    st, deep = _tool(client, "analyze_structure_deep", {"structure": SAMPLE_PDB})
    assert st == 200
    assert "residue_map" not in deep["result"]

    # compare_jobs
    (job_out_dir / "cmp-1.pdb").write_text(SAMPLE_PDB, encoding="utf-8")
    (job_out_dir / "cmp-2.pdb").write_text(SHIFTED_PDB, encoding="utf-8")
    with app.app_context():
        db = get_db()
        for jid, model_id in (("cmp-1", "openfold3"), ("cmp-2", f"user-model-{env['models']['omega']['id']}")):
            db.execute(
                "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, output_file, execution_time) "
                "VALUES (%s, %s, %s, %s, %s, 'completed', %s, 12.5)",
                (jid, proj_id, env["users"]["muser"], jid, model_id, f"{jid}.pdb"),
            )
        db.commit()
    st, cmp_res = _tool(client, "compare_jobs", {"job_ids": ["cmp-1", "cmp-2"]})
    assert st == 200 and len(cmp_res["result"]["jobs"]) == 2
    assert cmp_res["result"]["jobs"][1]["model_name"] == "OmegaFold (self-hosted)"

    # ws_write inside a project scope returns registered file_id for immediate job chaining
    st, ws = _tool(
        client,
        "ws_write",
        {"path": "chains/target.fasta", "content": ">target\nMKTAYIAK\n"},
        project_id=proj_id,
    )
    assert st == 200 and ws["result"].get("file_id") is not None
