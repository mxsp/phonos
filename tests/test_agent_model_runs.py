"""Copilot model runs: playbooks, readiness, validation, submission, fan-out and scoring."""
from __future__ import annotations

import json
import os
import tempfile

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import model_runs  # noqa: E402
from phonos_app.agent.tools import TOOLS, ToolContext, ToolError, execute_tool  # noqa: E402


def _atoms(chain: str, numbers, resname="GLY", hetero=False, start_serial=1):
    lines = []
    for index, number in enumerate(numbers):
        record = "HETATM" if hetero else "ATOM  "
        lines.append(f"{record}{start_serial + index:5d}  CA  {resname} {chain}{number:4d}    "
                     f"{index * 3.8:8.3f}{0:8.3f}{0:8.3f}  1.00 20.00           C")
    return lines


def make_pdb(*, gap_at: int | None = None) -> str:
    """Chain A residues 1-60 (optionally without ``gap_at``), a ligand and waters, like 1OXR."""
    numbers = [n for n in range(1, 61) if n != gap_at]
    lines = _atoms("A", numbers)
    lines.append("TER")
    lines += _atoms("A", [141], resname="AIN", hetero=True, start_serial=500)
    lines += _atoms("A", [201, 202], resname="HOH", hetero=True, start_serial=600)
    lines.append("END")
    return "\n".join(lines) + "\n"


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PHONOS_INPROCESS_JOBS", "1")
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s)", ("padmin", "padmin", "free", 100, 1, 10_000_000, 0))
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'padmin'").fetchone()["id"]
        db.execute("INSERT INTO projects (name, description, creator_id) VALUES (%s, %s, %s)", ("Design", "d", uid))
        db.commit()
        pid = db.execute("SELECT id FROM projects WHERE name = 'Design'").fetchone()["id"]
        db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, %s)",
                   (pid, uid, "Project Manager"))
        db.commit()
    # Everything below runs "as" the user with no worker online and a NVIDIA key present.
    from phonos_app.helpers import worker_runtime

    monkeypatch.setattr(worker_runtime, "collect_model_runtime_status", lambda models: {
        str(m.get("id")): {"worker_count": 0, "active_jobs": 0, "queue_depth": 0, "status": "offline",
                           "runtime_available": False, "nim_available": True} for m in models})
    monkeypatch.setattr(model_runs, "_nvidia_key_state", lambda ctx: True)
    from phonos_app.helpers import inprocess_runner

    sent: list[dict] = []
    monkeypatch.setattr(inprocess_runner, "has_live_worker", lambda *a, **k: False)
    monkeypatch.setattr(inprocess_runner, "dispatch", lambda app_, payload, r=None: sent.append(payload) or "in_process")
    yield uid, pid, sent
    try:
        os.unlink(path)
    except OSError:
        pass


def _ctx(uid):
    return ToolContext(db=get_db(), user_id=uid, is_admin=True, extras={"web_enabled": False})


def _write(uid, rel, text, *, project_id=None):
    """Write into the user's personal workspace, or into a project's ``copilot/`` folder."""
    from phonos_app.agent import project_scope, workspace

    owner = uid
    if project_id is not None:
        owner = project_scope.resolve(get_db(), {"id": uid, "is_admin": 1}, project_id)
    workspace.write_text(get_db(), owner, rel, text)


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------
def test_contigs_checked_against_the_structure():
    inventory = model_runs.pdb_inventory(make_pdb(gap_at=16))
    errors, warnings, summary = model_runs.check_contigs("A1-60/0 70-100", ["A5"], inventory)
    assert len(errors) == 1 and "16" in errors[0] and "1-15,17-60" in errors[0]  # the numbering gap of 1OXR
    errors, _, summary = model_runs.check_contigs("A17-60/0 70-100", ["A30", "A33"], inventory)
    assert errors == [] and summary["fixed_residues"] == 44 and summary["designed_residues"] == "70-100"
    errors, *_ = model_runs.check_contigs("A1-5/0 70-100", ["A50"], inventory)
    assert errors == []  # A50 exists on the fixed chain A, even if it is not inside the kept range
    errors, *_ = model_runs.check_contigs("A17-60/0 7x", [], inventory)
    assert any("7x" in e for e in errors)
    errors, *_ = model_runs.check_contigs("A17-60", [], inventory)
    assert any("design nothing" in e for e in errors)
    errors, *_ = model_runs.check_contigs("B1-10/0 50", [], inventory)
    assert any("chain B is not in the structure" in e for e in errors)
    errors, *_ = model_runs.check_contigs("A17-30/0 50", ["B3"], inventory)
    assert any("B3" in e for e in errors)
    # a hotspot on a chain the contigs do not keep: one clear message, no cascade from the gap error
    errors, *_ = model_runs.check_contigs("A1-60/0 70-100", ["A5"], inventory)
    assert not any("does not keep" in e or "do not keep" in e for e in errors)


def test_clean_pdb_strips_ligand_water_and_altlocs():
    text = make_pdb()
    cleaned = model_runs.clean_pdb(text)
    assert "AIN" not in cleaned and "HOH" not in cleaned and cleaned.rstrip().endswith("END")
    assert model_runs.pdb_inventory(cleaned)["hetero"] == {}
    alt = text.replace("GLY A   2", "GLY A   2", 1).splitlines()
    alt[1] = alt[1][:16] + "B" + alt[1][17:]
    assert len([l for l in model_runs.clean_pdb("\n".join(alt)).splitlines() if l.startswith("ATOM")]) == 59
    kept = model_runs.clean_pdb(text, strip_hetero=False)
    assert "AIN" in kept


def test_fasta_designs_skip_the_native_record():
    text = (">1abc, score=1.9, fixed_chains=[]\nAAAA/CCCC\n"
            ">T=0.1, sample=1, score=0.71, global_score=0.8, seq_recovery=0.31\nDDDD/EEEE\n"
            ">T=0.1, sample=2, score=0.65, global_score=0.7, seq_recovery=0.40\nFFFF/GGGG\n")
    records = model_runs.designed_records(model_runs.fasta_records(text))
    assert [r["sequence"] for r in records] == ["DDDD/EEEE", "FFFF/GGGG"]
    assert model_runs._fasta_scores(text) == {"sequences": 2, "best_mpnn_score": 0.65, "best_seq_recovery": 0.4}


def test_parameter_validation_reports_dropped_and_out_of_range():
    model = {"short_name": "RFDiffusion", "custom_fields": [
        {"name": "contigs", "type": "text", "required": True},
        {"name": "num_designs", "type": "range", "min": 1, "max": 8, "default": 1},
        {"name": "noise_scale", "type": "range", "min": 0.1, "max": 2.0, "default": 1.0},
        {"name": "output_format", "type": "select", "options": [{"value": "pdb"}, {"value": "cif"}]},
        {"name": "relax", "type": "checkbox"},
    ]}
    clean, errors, warnings = model_runs.validate_params(
        model, {"contigs": "50", "num_designs": "4", "noise_scale": 0.5, "relax": "true", "bogus": 1}, supplied=set())
    assert clean == {"contigs": "50", "num_designs": 4, "noise_scale": 0.5, "relax": True}
    assert errors == [] and len(warnings) == 1 and "bogus" in warnings[0]
    _, errors, _ = model_runs.validate_params(model, {"num_designs": 12, "output_format": "xyz"}, supplied=set())
    assert any("above the maximum 8" in e for e in errors) and any("one of: pdb, cif" in e for e in errors)
    assert any("required field 'contigs'" in e for e in errors)


# ---------------------------------------------------------------------------
# readiness
# ---------------------------------------------------------------------------
def test_no_worker_is_not_offline_for_built_in_models(env):
    uid, pid, sent = env
    with app.app_context():
        rows = {r["model"]["id"]: r["exec"] for r in model_runs.fleet_rows(_ctx(uid))}
        rfd = rows["type-12"]
        assert rfd["ready"] and rfd["mode"] == "in_process" and rfd["workers"] == 0
        assert "worker_count 0 is normal" in rfd["note"]
        assert rows["proteinmpnn"]["ready"] and rows["type-9"]["ready"]
        # a model the admin switched off stays not ready, with the reason
        runtime = execute_tool(_ctx(uid), "get_model_runtime", {"model_ids": ["type-12"]})
        assert runtime["models"][0]["ready"] is True and runtime["models"][0]["mode"] == "in_process"
        assert "1 of 1 model(s) ready" in runtime["summary"]


def test_missing_nvidia_key_blocks_cloud_models(env, monkeypatch):
    uid, pid, sent = env
    monkeypatch.setattr(model_runs, "_nvidia_key_state", lambda ctx: False)
    monkeypatch.setattr(model_runs, "_endpoint_for", lambda model_id: ("nvidia_cloud", "health.api.nvidia.com"))
    with app.app_context():
        with pytest.raises(ToolError) as caught:
            model_runs.prepare_run(_ctx(uid), {"model_id": "type-12", "project_id": pid})
        assert "NVIDIA API key" in str(caught.value)
        ready = execute_tool(_ctx(uid), "check_model_ready", {"model_id": "type-12"})
        assert ready["model"]["ready"] is False and "not ready" in ready["summary"]


def test_guide_and_recipes_cover_the_models(env):
    uid, pid, sent = env
    with app.app_context():
        guide = execute_tool(_ctx(uid), "model_guide", {"model_id": "RFDiffusion"})
        play = guide["playbook"]
        assert guide["readiness"]["ready"] is True
        assert any("SMALL MOLECULE" in item for item in play["not_for"])
        assert {f["name"] for f in guide["fields"]} >= {"contigs", "hotspot_res", "num_designs"}
        assert {"protein_binder", "small_molecule_binder"} <= set(guide["recipes"])
        listing = execute_tool(_ctx(uid), "model_guide", {})
        assert {"type-12", "proteinmpnn", "type-9", "diffdock"} <= {m["id"] for m in listing["models"]}
        for name in model_runs.RECIPES:
            recipe = execute_tool(_ctx(uid), "design_recipe", {"recipe": name})
            assert recipe["stages"] and all(s["step"] for s in recipe["stages"])
            for stage in recipe["stages"]:
                if stage.get("model"):
                    assert stage["model"] in model_runs.PLAYBOOKS, (name, stage)
                    # a model that is switched off on this installation is reported with a way around it
                    assert stage["ready"] or (stage["blocked_by"] and "ready" in stage), (name, stage)
        binder = execute_tool(_ctx(uid), "design_recipe", {"recipe": "protein_binder"})["stages"]
        assert [s["ready"] for s in binder if s.get("model") in ("type-12", "proteinmpnn", "type-9")] == [True] * 3
        with pytest.raises(ToolError) as caught:
            execute_tool(_ctx(uid), "design_recipe", {"recipe": "nonsense"})
        assert "protein_binder" in str(caught.value)


def test_fleet_block_goes_into_the_system_prompt(env):
    uid, pid, sent = env
    from phonos_app.agent import harness

    with app.app_context():
        prompt = harness.build(get_db(), {"id": uid, "username": "padmin", "is_admin": 1}, {}, None, mode="ask")
        assert "Model fleet (live)" in prompt and "type-12 RFDiffusion: backbone generator; ready" in prompt
        assert "worker_count 0" in prompt and "model_guide" in prompt


# ---------------------------------------------------------------------------
# running
# ---------------------------------------------------------------------------
def test_run_model_checks_then_submits_rfdiffusion(env):
    uid, pid, sent = env
    with app.app_context():
        _write(uid, "target.pdb", make_pdb(gap_at=16))
        ctx = _ctx(uid)
        ctx.extras["scope"] = None
        base = {"model_id": "type-12", "project_id": pid, "workspace_path": "target.pdb"}
        with pytest.raises(ToolError) as caught:  # the contig of the first transcript: residue 16 does not exist
            execute_tool(ctx, "check_model_run", {**base, "custom_params": {"contigs": "A1-60/0 70-90"}})
        assert "16" in str(caught.value) and sent == []
        checked = execute_tool(ctx, "check_model_run", {**base, "custom_params": {
            "contigs": "A17-60/0 70-90", "hotspot_res": "A20, A25", "num_designs": 2}})
        assert checked["preview"]["contigs"]["hotspot_res"] == ["A20", "A25"]
        assert checked["preview"]["structure"]["stripped_hetero"] == ["AIN"] and sent == []
        result = execute_tool(ctx, "run_model", {**base, "name": "Binder v1", "custom_params": {
            "contigs": "A17-60/0 70-90", "hotspot_res": "A20,A25", "num_designs": 2}})
        job_id = result["job"]["job_id"]
        assert result["ok"] and job_id and len(sent) == 1
        params = sent[0]["params"]
        assert sent[0]["model"] == "type-12" and params["contigs"] == "A17-60/0 70-90"
        assert params["hotspot_res"] == ["A20", "A25"] and params["num_designs"] == 2
        assert "AIN" not in params["input_pdb"] and "ATOM" in params["input_pdb"]
        row = get_db().execute("SELECT name, model, project_id FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
        assert row["name"] == "Binder v1" and row["model"] == "type-12" and row["project_id"] == pid


def test_submission_from_a_background_thread_gets_its_own_request(env, monkeypatch):
    """A Copilot turn runs in a thread with no request; the audit log and role lookups need one."""
    uid, pid, sent = env
    from flask import has_request_context, jsonify, request, session

    seen: dict = {}

    def fake_submission(project_id, payload, **kwargs):
        seen.update(request=has_request_context(), user=session.get("user_id"), name=session.get("username"),
                    ip=request.remote_addr, kwargs=kwargs)
        return jsonify({"status": "submitted", "job_id": "job-x", "name": payload.get("name"),
                        "model": payload.get("model"), "project_id": project_id}), 202

    monkeypatch.setattr("phonos_app.routes.api_jobs._handle_job_submission", fake_submission)
    with app.app_context():
        _write(uid, "target.pdb", make_pdb())
        ctx = _ctx(uid)
        ctx.user = {"id": uid, "username": "padmin"}
        result = execute_tool(ctx, "run_model", {"model_id": "type-12", "project_id": pid,
                                                 "workspace_path": "target.pdb",
                                                 "custom_params": {"contigs": "A1-60/0 70-90"}})
    assert result["job"]["job_id"] == "job-x"
    assert seen["request"] is True and seen["user"] == uid and seen["name"] == "padmin"
    assert seen["kwargs"] == {"user_id": uid} and seen["ip"] == "127.0.0.1"


def test_run_model_is_gated_by_approval_and_rejects_bad_input(env):
    uid, pid, sent = env
    assert TOOLS["run_model"].approval and TOOLS["run_models"].approval
    assert not TOOLS["check_model_run"].approval and not TOOLS["job_scores"].approval
    with app.app_context():
        ctx = _ctx(uid)
        with pytest.raises(ToolError) as caught:
            execute_tool(ctx, "run_model", {"model_id": "type-9", "project_id": pid, "sequence": "MKTAYIAK",
                                            "ligand_smiles": "not a smiles ((", "custom_params": {
                                                "predict_affinity": True, "sampling_steps": 5000}})
        message = str(caught.value)
        assert "not a valid SMILES" in message and "above the maximum" in message and sent == []
        with pytest.raises(ToolError):
            execute_tool(ctx, "run_model", {"model_id": "nonexistent", "project_id": pid})


def test_boltz2_complex_and_sequence_from_a_proteinmpnn_job(env, tmp_path):
    uid, pid, sent = env
    with app.app_context():
        db = get_db()
        fasta = (">1abc, score=1.9\nAAAAAAAAAA/CCCCCCCCCC\n"
                 ">T=0.2, sample=1, score=0.71, seq_recovery=0.3\nMKTAYIAKQR/GSHMLEDPVD\n"
                 ">T=0.2, sample=2, score=0.60, seq_recovery=0.4\nMKTAYIAKQL/GSHMLEDPVE\n")
        out = tmp_path / "mpnn.fasta"
        out.write_text(fasta)
        db.execute("INSERT INTO jobs (job_id, project_id, name, model, status, creator_id, output_file) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                   ("job-mpnn", pid, "MPNN", "proteinmpnn", "completed", uid, str(out)))
        db.commit()
        ctx = _ctx(uid)
        checked = execute_tool(ctx, "check_model_run", {
            "model_id": "type-9", "project_id": pid, "source_job_id": "job-mpnn", "sequence_index": 2,
            "fasta_chain": 2, "ligand_smiles": "CC(=O)OC1=CC=CC=C1C(=O)O",
            "custom_params": {"predict_affinity": True, "diffusion_samples": 3}})
        assert checked["preview"]["input"]["length"] == 10 and checked["preview"]["params"]["diffusion_samples"] == 3
        both = execute_tool(ctx, "run_model", {
            "model_id": "type-9", "project_id": pid, "source_job_id": "job-mpnn", "sequence_index": 1,
            "ligand_smiles": "CC(=O)OC1=CC=CC=C1C(=O)O"})  # no fasta_chain: both chains are co-folded
        assert both["ok"] and len(sent) == 1
        params = sent[0]["params"]
        assert [c["sequence"] for c in params["chains"]] == ["MKTAYIAKQR", "GSHMLEDPVD"]
        assert params["ligand_smiles"].startswith("CC(=O)O") and params["ligand_input_type"] == "smiles"


def test_boltz2_takes_a_fasta_project_file(env, tmp_path):
    uid, pid, sent = env
    ubq = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
    fa = tmp_path / "ubiquitin.fasta"
    fa.write_text(f">UBQ\n{ubq[:40]}\n{ubq[40:]}\n>second\nMKTAYIAKQR\n")
    pdb = tmp_path / "x.pdb"
    pdb.write_text(make_pdb())
    with app.app_context():
        db = get_db()
        ids = []
        for f in (fa, pdb):
            db.execute("INSERT INTO files (project_id, creator_id, name, path, size) VALUES (%s, %s, %s, %s, %s)",
                       (pid, uid, f.name, str(f), f.stat().st_size))
            db.commit()
            ids.append(db.execute("SELECT id FROM files WHERE name = %s", (f.name,)).fetchone()["id"])
        ctx = _ctx(uid)
        checked = execute_tool(ctx, "check_model_run", {
            "model_id": "type-9", "project_id": pid, "file_id": ids[0],
            "ligand_smiles": "CC(=O)OC1=CC=CC=C1C(=O)O"})
        assert checked["preview"]["input"]["length"] == 76
        assert "ubiquitin.fasta" in checked["preview"]["input"]["source"]
        second = execute_tool(ctx, "check_model_run", {
            "model_id": "type-9", "project_id": pid, "file_id": ids[0], "sequence_index": 2})
        assert second["preview"]["input"]["length"] == 10
        with pytest.raises(ToolError, match="structure file"):
            execute_tool(ctx, "check_model_run", {"model_id": "type-9", "project_id": pid, "file_id": ids[1]})


def test_fasta_files_with_odd_headers_and_line_breaks_give_residues_only(env, tmp_path):
    """Tester feedback 2026-12-19 again, for Pandora: header detection and wrapped lines must match the web form."""
    uid, pid, sent = env
    seq = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
    head = ">sp|P0CG48|UBC_HUMAN Polyubiquitin-C OS=Homo sapiens OX=9606 GN=UBC PE=1 SV=3"
    wrapped = "\n".join(seq[i:i + 60] for i in range(0, len(seq), 60))
    files = {
        "plain": (f"{head}\n{wrapped}\n").encode(),
        "bom": ("\ufeff" + f"{head}\n{wrapped}\n").encode("utf-8"),
        "crlf": (f"{head}\n{wrapped}\n").replace("\n", "\r\n").encode(),
        "cr_only": (f"{head}\n{wrapped}\n").replace("\n", "\r").encode(),
        "utf16": (f"{head}\n{wrapped}\n").encode("utf-16"),
        "comment": (f"; made by hand\n{head}\n; wrapped\n{wrapped}\n").encode(),
        "blank_lines": (f"\n\n{head}\n\n{wrapped[:30]}\n\n{wrapped[30:]}\n\n").encode(),
        "indented": (f"  {head}\n  " + wrapped.replace("\n", "\n  ") + "\n").encode(),
        "wrapped_10": (f"{head}\n" + "\n".join(seq[i:i + 10] for i in range(0, len(seq), 10))).encode(),
        "no_header": (wrapped + "\n").encode(),
        "spaced": (f">q\n" + " ".join(seq[i:i + 10] for i in range(0, len(seq), 10)) + "\n").encode(),
    }
    with app.app_context():
        db = get_db()
        ctx = _ctx(uid)
        for name, raw in files.items():
            f = tmp_path / f"{name}.fasta"
            f.write_bytes(raw)
            db.execute("INSERT INTO files (project_id, creator_id, name, path, size) VALUES (%s, %s, %s, %s, %s)",
                       (pid, uid, f.name, str(f), len(raw)))
            db.commit()
            fid = db.execute("SELECT id FROM files WHERE name = %s", (f.name,)).fetchone()["id"]
            by_file = model_runs._sequence_input(ctx, {"file_id": fid})[0]
            assert by_file == seq, (name, "file_id", by_file[:80])
            text = raw.decode("utf-16") if name == "utf16" else raw.decode("utf-8")
            by_text = model_runs._sequence_input(ctx, {"sequence": text})[0]
            assert by_text == seq, (name, "typed", by_text[:80])
        multi = tmp_path / "multi.fasta"
        multi.write_text(f">a\n{seq[:20]}\n{seq[20:30]}\n>b\n{seq[30:]}\n")
        db.execute("INSERT INTO files (project_id, creator_id, name, path, size) VALUES (%s, %s, %s, %s, %s)",
                   (pid, uid, "multi.fasta", str(multi), 10))
        db.commit()
        fid = db.execute("SELECT id FROM files WHERE name = 'multi.fasta'").fetchone()["id"]
        assert model_runs._sequence_input(ctx, {"file_id": fid})[0] == seq[:30]
        assert model_runs._sequence_input(ctx, {"file_id": fid, "sequence_index": 2})[0] == seq[30:]


def test_run_models_validates_everything_before_submitting(env):
    uid, pid, sent = env
    with app.app_context():
        ctx = _ctx(uid)
        _write(uid, "design.pdb", make_pdb())
        shared = {"model_id": "proteinmpnn", "project_id": pid, "workspace_path": "design.pdb"}
        with pytest.raises(ToolError) as caught:
            execute_tool(ctx, "run_models", {**shared, "runs": [
                {"name": "ok", "design_chains": "A", "custom_params": {"num_seq_per_target": 4}},
                {"name": "bad", "design_chains": "Z"}]})
        assert "run 2" in str(caught.value) and sent == []  # nothing was submitted
        result = execute_tool(ctx, "run_models", {**shared, "runs": [
            {"name": "d1", "design_chains": "A", "custom_params": {"num_seq_per_target": 4, "sampling_temp": "0.2"}},
            {"name": "d2", "design_chains": "A", "custom_params": {"num_seq_per_target": 8}}]})
        assert result["ok"] and len(result["job_ids"]) == 2 and not result["failed"]
        first = sent[0]["params"]
        assert first["pdb_path_chains"] == "A" and first["num_seq_per_target"] == 4
        assert first["sampling_temp"] == "0.2" and "ATOM" in first["input_pdb"]
        with pytest.raises(ToolError):
            execute_tool(ctx, "run_models", {**shared, "runs": [{} for _ in range(9)]})


def test_docking_takes_smiles_and_strips_the_old_ligand(env):
    uid, pid, sent = env
    with app.app_context():
        _write(uid, "complex.pdb", make_pdb())
        result = execute_tool(_ctx(uid), "run_model", {
            "model_id": "diffdock", "project_id": pid, "workspace_path": "complex.pdb",
            "ligand_smiles": "CC(=O)OC1=CC=CC=C1C(=O)O", "custom_params": {"num_poses": 5}})
        assert result["ok"]
        params = sent[-1]["params"]
        assert params["ligand"].startswith("CC(=O)O") and params["ligand_file_type"] == "smiles"
        assert "AIN" not in params["pdb_content"] and params["num_poses"] == 5


ASPIRIN = "CC(=O)OC1=CC=CC=C1C(=O)O"


def test_molmim_runs_from_a_seed_smiles(env):
    """MolMIM takes no protein: the seed goes in as ``ligand_smiles`` or as ``custom_params.smi``."""
    uid, pid, sent = env
    with app.app_context():
        ctx = _ctx(uid)
        checked = execute_tool(ctx, "check_model_run", {"model_id": "molmim", "project_id": pid,
                                                        "ligand_smiles": ASPIRIN,
                                                        "custom_params": {"num_molecules": 5}})
        assert checked["preview"]["params"]["smi"] == ASPIRIN and checked["preview"]["params"]["num_molecules"] == 5
        assert "sequence" not in checked["preview"] and sent == []
        result = execute_tool(ctx, "run_model", {"model_id": "molmim", "project_id": pid,
                                                 "ligand_smiles": ASPIRIN, "custom_params": {"num_molecules": 5}})
        assert result["ok"] and result["job"]["job_id"] and len(sent) == 1
        assert sent[0]["model"] == "molmim" and sent[0]["params"]["smi"] == ASPIRIN
        assert sent[0]["params"]["num_molecules"] == 5
        # The seed given the way the model_guide example writes it works as well.
        again = execute_tool(ctx, "run_model", {"model_id": "molmim", "project_id": pid,
                                                "custom_params": {"smi": ASPIRIN, "property_name": "QED"}})
        assert again["ok"] and sent[1]["params"]["smi"] == ASPIRIN


def test_genmol_runs_from_a_seed_or_a_masked_template(env):
    uid, pid, sent = env
    template = "C124CN3C1.S3(=O)(=O)CC.C4C#N.[*{20-20}]"
    with app.app_context():
        ctx = _ctx(uid)
        plain = execute_tool(ctx, "run_model", {"model_id": "genmol", "project_id": pid, "ligand_smiles": ASPIRIN})
        assert plain["ok"] and sent[0]["params"]["smiles"] == ASPIRIN
        masked = execute_tool(ctx, "run_model", {"model_id": "genmol", "project_id": pid,
                                                 "custom_params": {"smiles": template, "num_molecules": 20}})
        assert masked["ok"] and sent[1]["params"]["smiles"] == template and sent[1]["params"]["num_molecules"] == 20


def test_generators_reject_a_missing_or_broken_seed_without_submitting(env):
    uid, pid, sent = env
    with app.app_context():
        ctx = _ctx(uid)
        with pytest.raises(ToolError) as none_given:
            execute_tool(ctx, "run_model", {"model_id": "molmim", "project_id": pid})
        assert "SMILES" in str(none_given.value) and "sequence" not in str(none_given.value).lower()
        with pytest.raises(ToolError) as broken:
            execute_tool(ctx, "run_model", {"model_id": "molmim", "project_id": pid, "ligand_smiles": "C1CC(("})
        assert "not a valid SMILES" in str(broken.value)
        with pytest.raises(ToolError) as bad_mask:
            execute_tool(ctx, "run_model", {"model_id": "genmol", "project_id": pid,
                                            "custom_params": {"smiles": "CCO.[*{abc}]"}})
        assert "mask" in str(bad_mask.value).lower()
        assert sent == []


def test_run_models_fans_out_seeds_for_a_generator(env):
    uid, pid, sent = env
    with app.app_context():
        result = execute_tool(_ctx(uid), "run_models", {"model_id": "molmim", "project_id": pid, "runs": [
            {"name": "aspirin", "ligand_smiles": ASPIRIN}, {"name": "ethanol", "ligand_smiles": "CCO"}]})
        assert result["ok"] and len(result["job_ids"]) == 2 and not result["failed"]
        assert [s["params"]["smi"] for s in sent] == [ASPIRIN, "CCO"]


# ---------------------------------------------------------------------------
# waiting and scoring
# ---------------------------------------------------------------------------
def _job(db, uid, pid, job_id, model, status, policy=None, name=None):
    db.execute("INSERT INTO jobs (job_id, project_id, name, model, status, creator_id, policy) "
               "VALUES (%s, %s, %s, %s, %s, %s, %s)",
               (job_id, pid, name or job_id, model, status, uid, json.dumps(policy or {})))


def test_job_scores_rank_boltz_and_docking(env):
    uid, pid, sent = env
    with app.app_context():
        db = get_db()
        _job(db, uid, pid, "b1", "type-9", "completed", {"confidence_scores": [0.71, 0.8], "iptm_scores": [0.62],
                                                         "affinities": {"L": {"affinity_pred_value": [0.5, 0.7],
                                                                              "affinity_probability_binary": [0.4]}}})
        _job(db, uid, pid, "b2", "type-9", "completed", {"confidence_scores": [0.9], "iptm_scores": [0.88],
                                                         "complex_plddt_scores": [0.91]})
        _job(db, uid, pid, "b3", "type-9", "running")
        _job(db, uid, pid, "d1", "diffdock", "completed", {"pose_confidence": [-2.1, -0.4], "best_confidence": -0.4})
        db.commit()
        table = execute_tool(_ctx(uid), "job_scores", {"job_ids": ["b1", "b2", "b3", "missing"]})
        assert table["ranked_by"] == "iptm"
        assert [r["job_id"] for r in table["rows"]][:2] == ["b2", "b1"]
        b1 = next(r for r in table["rows"] if r["job_id"] == "b1")["metrics"]
        assert b1 == {"confidence": 0.8, "iptm": 0.62, "affinity": 0.5, "binder_probability": 0.4}
        assert table["not_finished"] == ["b3"] and table["errors"][0]["job_id"] == "missing"
        docking = execute_tool(_ctx(uid), "job_scores", {"job_ids": "d1"})
        assert docking["rows"][0]["metrics"] == {"pose_confidence": -0.4}
        by_affinity = execute_tool(_ctx(uid), "job_scores", {"job_ids": ["b1", "b2"], "rank_by": "affinity"})
        assert by_affinity["rows"][0]["job_id"] == "b1"  # only b1 has it


def test_wait_for_job_handles_many_jobs(env, monkeypatch):
    uid, pid, sent = env
    from phonos_app.agent import bio_tools, concurrency

    monkeypatch.setattr(bio_tools, "WAIT_INTERVAL_S", 0.0)
    monkeypatch.setattr(concurrency, "pause", lambda seconds: None)
    with app.app_context():
        db = get_db()
        _job(db, uid, pid, "w1", "type-12", "completed")
        _job(db, uid, pid, "w2", "type-12", "failed")
        _job(db, uid, pid, "w3", "type-12", "running")
        db.commit()
        ctx = _ctx(uid)
        quick = execute_tool(ctx, "wait_for_job", {"job_ids": ["w1", "w2"]})
        assert quick["finished"] is True and quick["finished_count"] == 1 and quick["failed_count"] == 1
        assert quick["failed"] is False and quick["unfinished"] == []
        timed_out = execute_tool(ctx, "wait_for_job", {"job_ids": ["w1", "w3"], "timeout_s": 5})
        assert timed_out["finished"] is False and timed_out["unfinished"] == ["w3"]
        single = execute_tool(ctx, "wait_for_job", {"job_ids": ["w1"]})
        assert single["job_id"] == "w1" and single["finished"] is True
        legacy = execute_tool(ctx, "wait_for_job", {"job_id": "w1"})
        assert legacy["status"] == "completed"


def test_fasta_patch_puts_the_pocket_back(env, tmp_path):
    uid, pid, sent = env
    with app.app_context():
        _write(uid, "native.pdb", make_pdb(gap_at=16))  # chain A: 59 residues, numbered 1-15 and 17-60
        ctx = _ctx(uid)
        designs = ["A" * 59, "C" * 59]
        with pytest.raises(ToolError) as caught:  # residue 16 does not exist in the template
            execute_tool(ctx, "fasta_patch", {"sequences": designs, "template_workspace_path": "native.pdb",
                                              "template_positions": "14-18"})
        assert "16" in str(caught.value)
        result = execute_tool(ctx, "fasta_patch", {
            "sequences": designs, "template_workspace_path": "native.pdb", "template_chain": "A",
            "template_positions": "14-15,17-18", "fixed": {"1": "m"}, "save_as": "patched.fasta"})
        first = result["sequences"][0]["sequence"]
        # numbering 17 and 18 are sequence positions 16 and 17 (the template skips 16)
        assert first[:1] == "M" and first[13:17] == "GGGG" and first[17:] == "A" * 42 and len(first) == 59
        assert result["sequences"][1]["sequence"][13:17] == "GGGG" and result["saved"] == "patched.fasta"
        from phonos_app.agent import workspace

        assert ">patched_1" in workspace.read_text(uid, "patched.fasta")["content"]
        # a complex: only the chosen chain is patched; a missing fasta_chain is an error, not a guess
        with pytest.raises(ToolError) as caught:
            execute_tool(ctx, "fasta_patch", {"sequences": ["AAAA/CCCC"], "fixed": {"2": "W"}})
        assert "fasta_chain" in str(caught.value)
        both = execute_tool(ctx, "fasta_patch", {"sequences": ["AAAA/CCCC"], "fixed": {"2": "W"}, "fasta_chain": 2})
        assert both["sequences"][0]["sequence"] == "AAAA/CWCC"
        with pytest.raises(ToolError) as caught:
            execute_tool(ctx, "fasta_patch", {"sequences": ["AAA"], "fixed": {"9": "W"}})
        assert "outside" in str(caught.value)


# ---------------------------------------------------------------------------
# a whole agent turn
# ---------------------------------------------------------------------------
def _events(body: str) -> list[dict]:
    out = []
    for block in body.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                out.append(json.loads(line[5:].strip()))
    return out


def test_agent_turn_runs_a_model_and_waits(env, monkeypatch):
    uid, pid, sent = env
    from phonos_app.agent import runner, bio_tools, concurrency

    monkeypatch.setattr(bio_tools, "WAIT_INTERVAL_S", 0.0)
    monkeypatch.setattr(concurrency, "pause", lambda seconds: None)
    with app.app_context():
        _write(uid, "target.pdb", make_pdb(), project_id=pid)
    steps = [
        [("check_model_run", {"model_id": "type-12", "project_id": pid, "workspace_path": "target.pdb",
                              "custom_params": {"contigs": "A1-60/0 70-90"}})],
        [("run_model", {"model_id": "type-12", "project_id": pid, "workspace_path": "target.pdb",
                        "custom_params": {"contigs": "A1-60/0 70-90"}})],
        "Started the design job.",
    ]
    calls = {"n": 0}

    def fake_stream(**kwargs):
        index = min(calls["n"], len(steps) - 1)
        calls["n"] += 1
        step = steps[index]
        if isinstance(step, str):
            yield {"type": "text", "text": step}
            yield {"type": "done", "tool_calls": [], "usage": {}}
        else:
            yield {"type": "done", "tool_calls": [
                {"id": f"c{index}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                for n, a in step], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = uid
        session["username"] = "padmin"
        session["is_admin"] = True
    assert client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                                   "web_enabled": False, "max_steps": 10}).status_code == 200
    chat_id = client.post("/api/agent/chats", json={"project_id": pid}).get_json()["chat"]["id"]
    assert client.put(f"/api/agent/chats/{chat_id}/prefs", json={"permission": "auto"}).status_code == 200
    response = client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "design a binder", "context": {}})
    events = _events(response.get_data(as_text=True))
    results = {e["name"]: e for e in events if e["type"] == "tool_result"}
    assert results["check_model_run"]["ok"] is True and results["run_model"]["ok"] is True, \
        {k: v["summary"] for k, v in results.items()}
    assert not [e for e in events if e["type"] == "approval"]  # auto mode: no click
    assert len(sent) == 1 and sent[0]["model"] == "type-12" and sent[0]["params"]["contigs"] == "A1-60/0 70-90"
    assert events[-1]["type"] == "done" and not events[-1]["stopped"]
    job_id = json.loads(next(e for e in events if e["type"] == "assistant" and e["tool_calls"] and
                             e["tool_calls"][0]["function"]["name"] == "run_model")["tool_calls"][0]["function"]["arguments"])
    assert job_id["model_id"] == "type-12"


def test_agent_turn_asks_for_approval_in_ask_mode(env, monkeypatch):
    uid, pid, sent = env
    from phonos_app.agent import approvals, runner

    monkeypatch.setattr(approvals, "redis_client", lambda: None)
    with app.app_context():
        _write(uid, "target.pdb", make_pdb(), project_id=pid)
    plan = [[("run_model", {"model_id": "type-12", "project_id": pid, "workspace_path": "target.pdb",
                            "custom_params": {"contigs": "A1-60/0 70-90"}})], "ok"]
    calls = {"n": 0}

    def fake_stream(**kwargs):
        step = plan[min(calls["n"], len(plan) - 1)]
        calls["n"] += 1
        if isinstance(step, str):
            yield {"type": "text", "text": step}
            yield {"type": "done", "tool_calls": [], "usage": {}}
        else:
            yield {"type": "done", "tool_calls": [
                {"id": "c0", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                for n, a in step], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    monkeypatch.setattr(runner, "APPROVAL_TIMEOUT_S", 1)
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = uid
        session["username"] = "padmin"
        session["is_admin"] = True
    assert client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                                   "web_enabled": False, "max_steps": 10}).status_code == 200
    chat_id = client.post("/api/agent/chats", json={"project_id": pid, "work_mode": "semi"}).get_json()["chat"]["id"]
    client.put(f"/api/agent/chats/{chat_id}/prefs", json={"privilege_level": "ask"})  # the default is auto-run now
    response = client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "run it", "context": {}})
    events = _events(response.get_data(as_text=True))
    assert [e for e in events if e["type"] == "approval"], "ask mode must pause for the user"
    assert sent == []  # nothing ran without the click
    result = next(e for e in events if e["type"] == "tool_result" and e["name"] == "run_model")
    assert result["ok"] is False
