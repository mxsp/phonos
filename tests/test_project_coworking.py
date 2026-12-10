"""Tests for Project Coworking: Direct Project Chat (reference images, file links, @copilot)
and Project Graph Auto-Map."""
from __future__ import annotations

import io
import os
import tempfile

import pytest

os.environ["ENABLE_COPILOT"] = "true"

from PIL import Image

from production.database import init_db
from production.main import app
from phonos_app.helpers.database import get_db


def _make_png_bytes(width: int = 96, height: int = 64, color=(20, 120, 235)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color)
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def cowork_env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=db_path, DATABASE_URL="sqlite:///" + db_path)

    with app.app_context():
        init_db()
        db = get_db()
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("u-alice", "alice", "pro", 500, 0, 50_000_000, 0),
        )
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("u-bob", "bob", "pro", 500, 0, 50_000_000, 0),
        )
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("u-eve", "eve", "free", 100, 0, 50_000_000, 0),
        )
        db.commit()

        alice_id = db.execute("SELECT id FROM users WHERE username = %s", ("alice",)).fetchone()["id"]
        bob_id = db.execute("SELECT id FROM users WHERE username = %s", ("bob",)).fetchone()["id"]
        eve_id = db.execute("SELECT id FROM users WHERE username = %s", ("eve",)).fetchone()["id"]

        db.execute(
            "INSERT INTO projects (name, description, creator_id, project_type) VALUES (%s, %s, %s, %s)",
            ("EGFR Binder Sprint", "Targeting EGFR with PDB 1L2Y and CHEMBL25 controls", alice_id, "private"),
        )
        db.commit()
        project_id = db.execute(
            "SELECT id FROM projects WHERE name = %s", ("EGFR Binder Sprint",)
        ).fetchone()["id"]

        from config import Config
        db.execute(
            "INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, %s)",
            (project_id, alice_id, Config.PROJECT_ROLE_MANAGER),
        )
        db.execute(
            "INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, %s)",
            (project_id, bob_id, Config.PROJECT_ROLE_CONTRIBUTOR),
        )

        # Create realistic project files on disk
        fasta_path = tmp_path / "egfr_target.fasta"
        fasta_path.write_text(
            ">sp|P00533|EGFR_HUMAN Epidermal growth factor receptor OS=Homo sapiens GN=EGFR\n"
            "MRPSGTAGAALLALLAALCPASRALEEKKVCQGTSNKLTQLGTFEDHFLSLQRMFNNCEV\n",
            encoding="utf-8",
        )
        pdb_path = tmp_path / "1L2Y_complex.pdb"
        pdb_path.write_text(
            "HEADER    MINIPROTEIN                             28-FEB-02   1L2Y\n"
            "TITLE     NMR STRUCTURE OF TRP-CAGE MINIPROTEIN CONSTRUCT TC5B\n"
            "COMPND   2 MOLECULE: TC5B;\n"
            "SOURCE   2 ORGANISM_SCIENTIFIC: HOMO SAPIENS;\n"
            "REMARK   1 REFERENCE 1  PMID: 38291042\n"
            "ATOM      1  N   ASN A   1       1.000   2.000   3.000  1.00  0.00           N\n"
            "HETATM    2  PG  ATP A 101       4.000   5.000   6.000  1.00  0.00           P\n"
            "END\n",
            encoding="utf-8",
        )
        smi_path = tmp_path / "ligands.smi"
        smi_path.write_text("CC(=O)Oc1ccccc1C(=O)O aspirin_CHEMBL25\n", encoding="utf-8")

        db.execute(
            "INSERT INTO files (project_id, creator_id, name, path, size, notes) VALUES (%s, %s, %s, %s, %s, %s)",
            (project_id, alice_id, "egfr_target.fasta", str(fasta_path), fasta_path.stat().st_size, "Target sequence"),
        )
        db.execute(
            "INSERT INTO files (project_id, creator_id, name, path, size, notes) VALUES (%s, %s, %s, %s, %s, %s)",
            (project_id, bob_id, "1L2Y_complex.pdb", str(pdb_path), pdb_path.stat().st_size, "Reference structure"),
        )
        db.execute(
            "INSERT INTO files (project_id, creator_id, name, path, size, notes) VALUES (%s, %s, %s, %s, %s, %s)",
            (project_id, bob_id, "ligands.smi", str(smi_path), smi_path.stat().st_size, "Candidate ligands"),
        )
        db.commit()

        fasta_file_id = db.execute(
            "SELECT id FROM files WHERE project_id = %s AND name = %s",
            (project_id, "egfr_target.fasta"),
        ).fetchone()["id"]

        db.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, name, model, sequence, status, input_file_id, message) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                "job-egfr-001",
                project_id,
                alice_id,
                "Boltz2 EGFR Fold",
                "boltz2",
                "MRPSGTAGAALLALLAALCPASRA",
                "completed",
                fasta_file_id,
                "Aligned against PDB 1L2Y",
            ),
        )
        db.commit()

    client = app.test_client()

    def login_as(uid: int, uname: str, is_admin: bool = False):
        with client.session_transaction() as sess:
            sess["user_id"] = uid
            sess["username"] = uname
            sess["is_admin"] = is_admin

    login_as(alice_id, "alice")
    yield {
        "client": client,
        "login_as": login_as,
        "alice_id": alice_id,
        "bob_id": bob_id,
        "eve_id": eve_id,
        "project_id": project_id,
        "fasta_file_id": fasta_file_id,
    }

    try:
        os.unlink(db_path)
    except OSError:
        pass


def test_project_chat_context_upload_copilot_and_reactions(cowork_env):
    client = cowork_env["client"]
    pid = cowork_env["project_id"]
    fasta_file_id = cowork_env["fasta_file_id"]

    # 1. Context endpoint returns members, project files, and copilot metadata
    res = client.get(f"/api/projects/{pid}/chat/context")
    assert res.status_code == 200, res.get_json()
    ctx = res.get_json()
    usernames = {m["username"] for m in ctx["members"]}
    assert {"alice", "bob"} <= usernames
    assert "eve" not in usernames
    assert any(f["name"] == "egfr_target.fasta" for f in ctx["files"])
    assert "copilot" in ctx

    # 2. Upload reference PNG image
    png_bytes = _make_png_bytes()
    up = client.post(
        f"/api/projects/{pid}/messages/upload",
        data={"file": (io.BytesIO(png_bytes), "binding_curve.png")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 201, up.get_json()
    up_body = up.get_json()
    up_data = up_body["file"]
    assert up_data["is_image"] is True
    assert up_data["token"]
    assert up_data["preview_url"].startswith(f"/api/projects/{pid}/messages/uploads/")
    assert "file_path" not in up_data  # never leak server paths

    # 3. Preview uploaded image before sending (thumbnail is JPEG, original is PNG)
    prev = client.get(up_data["preview_url"])
    assert prev.status_code == 200
    assert prev.mimetype in ("image/png", "image/jpeg")
    assert prev.headers.get("X-Content-Type-Options") == "nosniff"

    # 4. Post message with reference image + project file link + @copilot mention
    send = client.post(
        f"/api/projects/{pid}/messages",
        json={
            "content": "@copilot Review binding_curve.png and summarize DOI: 10.1038/s41586-021-03819-2",
            "attachments": [up_data],
            "file_id": fasta_file_id,
            "sync_copilot": True,
        },
    )
    assert send.status_code == 201, send.get_json()
    payload = send.get_json()
    assert payload["copilot_triggered"] is True
    user_msg = payload["message"]
    assert user_msg["is_copilot"] is False
    assert user_msg["referenced_file"]["id"] == fasta_file_id
    assert user_msg["referenced_file"]["name"] == "egfr_target.fasta"
    assert len(user_msg["attachments"]) == 1
    att = user_msg["attachments"][0]
    assert att["is_image"] is True
    assert att["url"].startswith(f"/api/projects/{pid}/messages/attachments/")
    assert "file_path" not in att

    copilot_msg = payload["copilot_message"]
    assert copilot_msg is not None
    assert copilot_msg["is_copilot"] is True
    assert copilot_msg["message_type"] == "copilot"
    assert copilot_msg["sender_display"] == "Phonos Copilot"
    assert copilot_msg["parent_message_id"] == user_msg["id"]
    assert "EGFR Binder Sprint" in copilot_msg["content"] or len(copilot_msg["content"]) > 20

    # 5. Serve persisted attachment + thumbnail
    att_res = client.get(att["url"])
    assert att_res.status_code == 200
    assert att_res.mimetype == "image/png"
    if att.get("thumbnail_url"):
        thumb_res = client.get(att["thumbnail_url"])
        assert thumb_res.status_code == 200

    # 6. Reactions work on SQLite
    rx = client.post(f"/api/projects/{pid}/messages/{copilot_msg['id']}/reactions", json={"reaction": "👍"})
    assert rx.status_code == 201, rx.get_json()
    msgs = client.get(f"/api/projects/{pid}/messages").get_json()["messages"]
    assert len(msgs) >= 2
    by_id = {m["id"]: m for m in msgs}
    assert any(r["reaction"] == "👍" for r in by_id[copilot_msg["id"]]["reactions"])

    # 7. Access control: non-member Eve cannot read context, messages, or attachment
    cowork_env["login_as"](cowork_env["eve_id"], "eve")
    assert client.get(f"/api/projects/{pid}/chat/context").status_code == 403
    assert client.get(f"/api/projects/{pid}/messages").status_code == 403
    assert client.get(att["url"]).status_code == 403


def test_project_graph_auto_map(cowork_env):
    client = cowork_env["client"]
    pid = cowork_env["project_id"]

    # Add a chat message mentioning a DOI so Auto-Map picks it up too
    msg_res = client.post(
        f"/api/projects/{pid}/messages",
        json={"content": "Check literature DOI: 10.1038/s41586-021-03819-2 for AlphaFold benchmarks."},
    )
    assert msg_res.status_code == 201

    # Run Auto-Map endpoint (deterministic extraction, no external LLM required)
    res = client.post(
        "/api/agent/graph/auto-map",
        json={"project_id": pid, "use_ai": False},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()
    assert data["status"] == "success"
    assert data["nodes_created"] > 0
    assert data["edges_created"] > 0
    assert isinstance(data["summary"], dict)

    snap = client.get(f"/api/agent/graph?project={pid}").get_json()
    labels = set(snap["stats"]["labels"].keys())
    keys = {n["key"] for n in snap["nodes"]}
    rels = {e["rel"] for e in snap["edges"]}

    # Core Phonos + Members + Extracted Scientific Entities
    assert {"Project", "Member", "File", "Job", "Model"} <= labels
    assert "Structure" in labels
    assert "Protein" in labels
    assert "Gene" in labels
    assert "Organism" in labels
    assert "Compound" in labels
    assert "Paper" in labels

    assert any(k.lower().startswith("structure:") and "1l2y" in k.lower() for k in keys), keys
    assert any(k.lower().startswith("protein:") and "p00533" in k.lower() for k in keys), keys
    assert any(k.lower().startswith("gene:") and "egfr" in k.lower() for k in keys), keys
    assert any(k.lower().startswith("compound:") for k in keys), keys
    assert any(k.lower().startswith("paper:") for k in keys), keys
    assert "HAS_MEMBER" in rels, rels
    assert "ENCODES" in rels, rels
    assert "HAS_LIGAND" in rels, rels
