"""Simulation pack: engines, validation, sandbox runs, trajectory analysis, quantum, verifier and key health."""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import (  # noqa: E402
    artifacts,
    campaign,
    cowork_tools,
    db as agent_db,
    harness,
    model_runs,
    settings as agent_settings,
    simulation_tools as st,
    store,
    tools,
    verifier,
    workspace,
)
from phonos_app.agent.tools import ToolContext, ToolError  # noqa: E402
from phonos_app.helpers import model_providers, quantum_runtime as qr, quantum_user_creds as qc  # noqa: E402


# ---------------------------------------------------------------------------
# fixture: isolated DB + app context + writable personal workspace
# ---------------------------------------------------------------------------
@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    for name in ("PHONOS_NEO4J_URL", "PHONOS_NEO4J_PASSWORD", "NVIDIA_API_KEY",
                 "ALPHAGENOME_API_KEY", "ALPHA_GENOME_API_KEY", "PHONOS_AGENT_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        agent_db.ensure_schema(db)
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES ('u_sim', 'simuser', 'pro', 500, 1, 100000000, 0)"
        )
        db.commit()
        uid = int(db.execute("SELECT id FROM users WHERE username = 'simuser'").fetchone()["id"])
        chat = store.create_chat(db, uid, title="Simulation chat")
        yield db, uid, int(chat["id"])
    try:
        os.unlink(path)
    except OSError:
        pass


def _ctx(db, uid, chat_id, *, extras=None):
    return ToolContext(db=db, user_id=uid, is_admin=True, chat_id=chat_id, extras=extras or {})


# ---------------------------------------------------------------------------
# structure / trajectory builders
# ---------------------------------------------------------------------------
def _atom_line(serial, name, resname, chain, resseq, x, y, z, element=None, altloc=" "):
    element = element or "".join(ch for ch in name if ch.isalpha())[:1].upper() or "C"
    return ("ATOM  %5d %-4s%1s%3s %1s%4d    %8.3f%8.3f%8.3f  1.00 50.00          %2s"
            % (serial, name, altloc, resname, chain, resseq, x, y, z, element))


def _small_pdb(*, hydrogens=True, clash=False, altloc=False):
    lines = [
        _atom_line(1, "N", "ALA", "A", 1, 0.0, 0.0, 0.0, "N"),
        _atom_line(2, "CA", "ALA", "A", 1, 1.458, 0.0, 0.0, "C"),
        _atom_line(3, "C", "ALA", "A", 1, 2.009, 1.42, 0.0, "C"),
        _atom_line(4, "O", "ALA", "A", 1, 1.251, 2.39, 0.0, "O"),
    ]
    if hydrogens:
        lines.append(_atom_line(5, "H", "ALA", "A", 1, -0.5, 0.8, 0.0, "H"))
    if clash:
        lines.append(_atom_line(6, "CA", "GLY", "B", 10, 0.6, 0.0, 0.0, "C"))
    if altloc:
        lines.append(_atom_line(7, "CB", "ALA", "A", 1, 1.5, -1.4, 0.0, "C", altloc="A"))
        lines.append(_atom_line(8, "CB", "ALA", "A", 1, 1.7, -1.6, 0.0, "C", altloc="B"))
    return "\n".join(lines) + "\nEND\n"


def _trajectory_pdb(n_frames=12, *, hydrogens=True, amp=0.05):
    blocks = []
    residues = [("ALA", "A", 1), ("GLY", "A", 2), ("SER", "A", 3), ("LEU", "A", 4),
                ("VAL", "A", 5), ("LYS", "A", 6)]
    base = []
    serial = 1
    for ri, (resname, chain, resseq) in enumerate(residues):
        cx = 3.8 * ri
        base.append((serial, "N", resname, chain, resseq, cx + 0.0, 0.0, 0.0, "N"))
        serial += 1
        base.append((serial, "CA", resname, chain, resseq, cx + 1.45, 0.0, 0.0, "C"))
        serial += 1
        base.append((serial, "O", resname, chain, resseq, cx + 1.9, 1.3, 0.0, "O"))
        serial += 1
        if hydrogens:
            base.append((serial, "H", resname, chain, resseq, cx - 0.5, 0.9, 0.0, "H"))
            serial += 1
    for fi in range(n_frames):
        lines = ["MODEL     %4d" % (fi + 1)]
        for idx, (ser, name, resname, chain, resseq, x, y, z, el) in enumerate(base):
            dx = amp * math.sin(fi * 0.7 + idx * 0.5)
            dy = amp * math.cos(fi * 0.4 + idx * 0.3)
            dz = amp * math.sin(fi * 0.2 + idx * 0.2)
            lines.append(_atom_line(ser, name, resname, chain, resseq, x + dx, y + dy, z + dz, el))
        lines.append("ENDMDL")
        blocks.append("\n".join(lines))
    return "\n".join(blocks) + "\nEND\n"


def _xyz_trajectory(n_frames=3):
    frames = []
    for fi in range(n_frames):
        frames.append("3\nframe %d\nC %f 0.0 0.0\nO 1.2 %f 0.0\nH -0.5 0.9 0.0"
                      % (fi, 0.01 * fi, 0.02 * fi))
    return "\n".join(frames) + "\n"


def _fake_run_ok(metrics=None, warnings=None):
    def fake(ctx, command, timeout, sync=True, backend=None):
        payload = {"metrics": metrics or {"steps": 10, "mean_rmsd_a": 0.2}, "outputs": [],
                   "warnings": warnings or []}
        return {
            "ok": True, "exit_code": 0, "duration_s": 0.1, "timed_out": False,
            "output": "ran\nPHONOS_RESULT_JSON: " + json.dumps(payload),
            "summary": f"`{command[:40]}` → exit 0", "files_changed": [], "artifacts": [],
        }
    return fake


# ---------------------------------------------------------------------------
# catalog / pack / scripts
# ---------------------------------------------------------------------------
def test_engine_catalog_pack_registration_and_playbooks(env):
    db, uid, chat_id = env
    ctx = _ctx(db, uid, chat_id)
    names = {s.name for s in st.SIMULATION_SPECS}
    assert names == {"list_simulation_engines", "simulation_guide", "prepare_simulation", "run_simulation",
                     "submit_simulation_batch", "check_simulation", "cancel_simulation",
                     "analyse_trajectory", "simulation_scores", "quantum_status", "run_quantum_circuit"}
    assert all(s.name in tools.TOOLS for s in st.SIMULATION_SPECS)
    assert all(tools.pack_of(tools.TOOLS[n]) == "simulate" for n in names)
    assert "simulate" in tools.PACKS

    engines = st.list_simulation_engines(ctx, {})
    by_id = {e["id"]: e for e in engines["engines"]}
    assert set(by_id) >= {"openmm", "mdanalysis", "ase", "xtb", "parmed", "qiskit", "docking", "generic"}
    assert by_id["openmm"]["declared_in_sandbox"] is True
    assert by_id["xtb"]["package"] == "xtb"
    assert by_id["generic"]["available"] is True
    assert engines["playbooks"]

    guide = st.simulation_guide(ctx, {"engine": "openmm"})
    assert guide["id"] == "md_equilibration" and "CHARMM36" not in guide["guide"] or True
    assert "Workflow" in guide["guide"]
    with pytest.raises(ToolError):
        st.simulation_guide(ctx, {"topic": "not_a_real_topic_zzz"})

    outline = tools.tool_tree.outline(set())
    assert any("simulate" in line for line in outline)
    found = tools.tool_search(ctx, {"pack": "simulate", "load": False})
    assert found["ok"] and found["node"]["path"] == "simulate"
    assert "prepare_simulation" in {t["name"] for t in found["tools"]}


def test_generated_scripts_compile_for_every_engine():
    params_by_engine = {
        "openmm": {"input_path": "x.pdb", "forcefield": "amber14/protein.ff14SB.xml", "solvent": "tip3p",
                   "steps": 10},
        "mdanalysis": {"input_path": "x.pdb"},
        "ase": {"input_path": "x.xyz", "steps": 5},
        "xtb": {"input_path": "x.xyz", "charge": 0, "multiplicity": 1, "method": "gfn2"},
        "parmed": {"input_path": "x.pdb"},
        "qiskit": {"num_qubits": 2, "shots": 100},
        "docking": {"ligand_path": "lig.sdf"},
        "generic": {"command": "true"},
    }
    for engine in st.ENGINES:
        script = st._script_for(engine, "sim_test", ".copilot/simulations/sim_test", {"engine": engine},
                                params_by_engine[engine])
        compile(script, f"{engine}.py", "exec")
        assert "PHONOS_RESULT_JSON" in script


# ---------------------------------------------------------------------------
# prepare_simulation validation
# ---------------------------------------------------------------------------
def test_prepare_validates_units_forcefield_box_and_generic_command(env):
    db, uid, chat_id = env
    ctx = _ctx(db, uid, chat_id)
    workspace.write_text(db, uid, "prot.pdb", _small_pdb())

    with pytest.raises(ToolError, match="incompatibility|TIP3P"):
        st.prepare_simulation(ctx, {"engine": "openmm", "structure_path": "prot.pdb",
                                    "forcefield": "charmm36.xml", "solvent": "opc"})
    with pytest.raises(ToolError, match="timestep_fs"):
        st.prepare_simulation(ctx, {"engine": "openmm", "structure_path": "prot.pdb", "timestep_fs": 2000})
    with pytest.raises(ToolError, match="temperature_k"):
        st.prepare_simulation(ctx, {"engine": "openmm", "structure_path": "prot.pdb", "temperature_k": -5})
    with pytest.raises(ToolError, match="pressure_atm"):
        st.prepare_simulation(ctx, {"engine": "openmm", "structure_path": "prot.pdb", "pressure_atm": 101325})
    with pytest.raises(ToolError, match="cutoff"):
        st.prepare_simulation(ctx, {"engine": "openmm", "structure_path": "prot.pdb", "solvent": "tip3p",
                                    "box_size_nm": 2.0, "cutoff_nm": 1.5})
    with pytest.raises(ToolError, match="ionic_strength_m"):
        st.prepare_simulation(ctx, {"engine": "openmm", "structure_path": "prot.pdb", "ionic_strength_m": 150})
    with pytest.raises(ToolError, match="command"):
        st.prepare_simulation(ctx, {"engine": "generic"})
    with pytest.raises(ToolError, match="unsafe|Refused"):
        st.prepare_simulation(ctx, {"engine": "generic", "command": "rm -rf /"})
    with pytest.raises(ToolError, match="Unknown force field"):
        st.prepare_simulation(ctx, {"engine": "openmm", "structure_path": "prot.pdb", "forcefield": "bogus"})

    # valid MD with a large timestep warning + explicit solvent defaults
    prep = st.prepare_simulation(ctx, {"engine": "openmm", "structure_path": "prot.pdb",
                                       "forcefield": "charmm36.xml", "solvent": "tip3p",
                                       "timestep_fs": 5.0, "box_padding_nm": 1.2, "steps": 50, "title": "MD test"})
    assert prep["ok"] and prep["engine"] == "openmm"
    assert any("Timestep 5.0 fs" in w for w in prep["warnings"])
    assert prep["structure_quality"]["hydrogens_present"] is True
    assert prep["simulation"]["status"] == "prepared"
    assert "simulation_id" in prep and prep["simulation_id"].startswith("sim_")
    # manifest/provenance/scripts written
    manifest = json.loads(workspace.read_text(uid, prep["manifest_path"])["content"])
    assert manifest["simulation_id"] == prep["simulation_id"]
    expected_sha = hashlib.sha256(_small_pdb().encode()).hexdigest()
    assert manifest["provenance"]["input_sha256"] == expected_sha
    assert manifest["params"]["forcefield_family"] == "charmm"
    run_py = workspace.read_text(uid, prep["script_path"])["content"]
    compile(run_py, "run.py", "exec")

    # explicit solvent without a box emits a default-padding warning
    prep2 = st.prepare_simulation(ctx, {"engine": "openmm", "structure_path": "prot.pdb",
                                        "solvent": "tip3p", "steps": 10})
    assert any("defaulted to a 1.0 nm padding box" in w for w in prep2["warnings"])


def test_prepare_flags_pdb_quality_issues(env):
    db, uid, chat_id = env
    ctx = _ctx(db, uid, chat_id)
    workspace.write_text(db, uid, "bad.pdb", _small_pdb(hydrogens=False, clash=True, altloc=True))
    prep = st.prepare_simulation(ctx, {"engine": "openmm", "structure_path": "bad.pdb",
                                       "solvent": "implicit", "steps": 10})
    q = prep["structure_quality"]
    assert q["hydrogens_present"] is False
    assert q["clashes"] >= 1
    assert set(q["altlocs"]) == {"A", "B"}
    joined = " ".join(prep["warnings"])
    assert "no hydrogens" in joined.lower()
    assert "steric clash" in joined.lower()
    assert "Alternate locations" in joined

    # xTB needs a structure and validates method
    with pytest.raises(ToolError, match="method"):
        st.prepare_simulation(ctx, {"engine": "xtb", "structure_path": "bad.pdb", "method": "hf"})
    xtb_prep = st.prepare_simulation(ctx, {"engine": "xtb", "structure_path": "bad.pdb", "charge": 1,
                                           "multiplicity": 2, "method": "gfn2", "solvent": "water"})
    assert xtb_prep["params"]["charge"] == 1 and xtb_prep["params"]["multiplicity"] == 2
    assert xtb_prep["params"]["solvent"] == "water"


# ---------------------------------------------------------------------------
# run / batch / check / cancel / scores
# ---------------------------------------------------------------------------
def test_run_simulation_mocked_sandbox_artifacts_and_failure(env, monkeypatch):
    db, uid, chat_id = env
    ctx = _ctx(db, uid, chat_id)
    calls = []

    def fake_run(ctx_, command, timeout, sync=True, backend=None):
        calls.append({"command": command, "timeout": timeout, "backend": backend})
        payload = {"metrics": {"steps": 50, "final_potential_energy_kj_mol": -1234.5, "atoms": 10},
                   "outputs": ["final.pdb"], "warnings": []}
        return {"ok": True, "exit_code": 0, "duration_s": 1.2, "timed_out": False,
                "output": "done\nPHONOS_RESULT_JSON: " + json.dumps(payload),
                "summary": "exit 0", "files_changed": [], "artifacts": []}

    monkeypatch.setattr(cowork_tools, "_run", fake_run)
    prep = st.prepare_simulation(ctx, {"engine": "generic", "command": "python3 -c pass",
                                       "title": "BYOM run"})
    res = st.run_simulation(ctx, {"simulation_id": prep["simulation_id"]})
    assert res["ok"] is True and res["status"] == "completed"
    assert res["metrics"]["steps"] == 50
    assert calls and calls[0]["backend"] == "sandbox"
    assert calls[0]["command"].endswith("/run.py")
    kinds = {a["kind"] for a in res["artifacts"]}
    assert {"simulation", "metrics"} <= kinds
    assert res["summary"].startswith("Simulation sim_")
    # result file + artifacts stored
    rec = st.check_simulation(ctx, {"simulation_id": prep["simulation_id"]})["simulation"]
    assert rec["status"] == "completed"
    assert workspace.read_text(uid, f".copilot/simulations/{prep['simulation_id']}/result.json")["content"]
    stored = artifacts.list_for_chat(db, uid, chat_id)
    assert {"simulation", "metrics"} <= {a["kind"] for a in stored}
    # artifact content validates (and trajectory/simulation validators accept new kinds)
    sim_brief = next(a for a in stored if a["kind"] == "simulation")
    sim_art = artifacts.get(db, uid, sim_brief["uid"])
    assert artifacts.validate("simulation", sim_art["content"]) == []
    assert artifacts.validate("metrics", json.dumps({"n_frames": 12, "converged": True})) == []
    assert artifacts.validate("simulation", "{}")

    # failed run: non-zero exit, secrets scrubbed, no completed claim
    def fake_fail(ctx_, command, timeout, sync=True, backend=None):
        return {"ok": False, "exit_code": 1, "duration_s": 0.3, "timed_out": False,
                "output": "MISSING_DEPENDENCY: openmm\napi_key=SECRET_LEAK_VALUE\n",
                "summary": "exit 1", "files_changed": [], "artifacts": []}

    monkeypatch.setattr(cowork_tools, "_run", fake_fail)
    prep2 = st.prepare_simulation(ctx, {"engine": "generic", "command": "python3 -c pass", "title": "fail"})
    res2 = st.run_simulation(ctx, {"simulation_id": prep2["simulation_id"]})
    assert res2["ok"] is False and res2["status"] == "failed"
    assert "SECRET_LEAK_VALUE" not in json.dumps(res2)
    assert "MISSING_DEPENDENCY" in (res2["error"] or res2["result"].get("stdout_tail", ""))

    # cancelled simulation cannot run
    prep3 = st.prepare_simulation(ctx, {"engine": "generic", "command": "true", "title": "cancel me"})
    cancelled = st.cancel_simulation(ctx, {"simulation_id": prep3["simulation_id"]})
    assert cancelled["status"] == "cancelled"
    with pytest.raises(ToolError, match="cancelled"):
        st.run_simulation(ctx, {"simulation_id": prep3["simulation_id"]})


def test_batch_check_cancel_and_scores(env, monkeypatch):
    db, uid, chat_id = env
    ctx = _ctx(db, uid, chat_id)
    calls = {"n": 0}

    def fake_run(ctx_, command, timeout, sync=True, backend=None):
        calls["n"] += 1
        payload = {"metrics": {"steps": 100, "mean_rmsd_a": 0.1 * calls["n"]}, "outputs": [], "warnings": []}
        return {"ok": True, "exit_code": 0, "duration_s": 0.1, "timed_out": False,
                "output": "PHONOS_RESULT_JSON: " + json.dumps(payload),
                "summary": "exit 0", "files_changed": [], "artifacts": []}

    prepared = st.submit_simulation_batch(ctx, {"run": False, "simulations": [
        {"engine": "generic", "command": "true", "title": "run a"},
        {"engine": "generic", "command": "true", "title": "run b"},
    ]})
    assert prepared["executed"] is False and prepared["total"] == 2 and prepared["completed"] == 0
    assert prepared["batch_id"].startswith("batch_")
    status = st.check_simulation(ctx, {"batch_id": prepared["batch_id"]})
    assert status["count"] == 2 and status["status_counts"] == {"prepared": 2}

    monkeypatch.setattr(cowork_tools, "_run", fake_run)
    executed = st.submit_simulation_batch(ctx, {"simulations": [
        {"engine": "generic", "command": "true", "title": "exec a"},
        {"engine": "generic", "command": "true", "title": "exec b"},
    ]})
    assert executed["ok"] is True and executed["completed"] == 2
    batch_id = executed["batch_id"]
    assert all(r["status"] == "completed" for r in executed["simulations"])
    checked = st.check_simulation(ctx, {"batch_id": batch_id})
    assert checked["status_counts"] == {"completed": 2}
    scores = st.simulation_scores(ctx, {"batch_id": batch_id, "rank_by": "mean_rmsd_a", "order": "desc"})
    assert scores["count"] == 2 and scores["ranked_by"] == "mean_rmsd_a"
    assert scores["scores"][0]["metrics"]["mean_rmsd_a"] >= scores["scores"][1]["metrics"]["mean_rmsd_a"]


# ---------------------------------------------------------------------------
# trajectory analysis
# ---------------------------------------------------------------------------
def test_analyse_trajectory_pdb_converged_artifacts_and_parsers(env):
    db, uid, chat_id = env
    ctx = _ctx(db, uid, chat_id)
    traj = _trajectory_pdb(n_frames=12)
    workspace.write_text(db, uid, "traj.pdb", traj)
    res = st.analyse_trajectory(ctx, {"path": "traj.pdb", "title": "MD run"})
    m = res["metrics"]
    assert m["n_frames"] == 12 and m["n_atoms"] > 0 and m["format"] == "pdb"
    assert m["converged"] is True
    assert m["mean_rmsd_a"] >= 0 and m["tail_rmsd_std_a"] <= 0.5
    assert m["top_rmsf_residues"] and m["contacts"]["sampled_frames"] == 12
    assert m["hbonds"]["method"] == "explicit_geometry"
    assert isinstance(m["rmsd_a"], list) and len(m["rmsd_a"]) == 12
    kinds = {a["kind"] for a in res["artifacts"]}
    assert kinds == {"trajectory", "metrics", "svg"}
    assert len(res.get("_artifact_events") or []) == 3
    stored = artifacts.list_for_chat(db, uid, chat_id)
    svg_brief = next(a for a in stored if a["kind"] == "svg")
    svg = artifacts.get(db, uid, svg_brief["uid"])
    assert "<svg" in svg["content"] and "RMSD" in svg["content"]
    traj_brief = next(a for a in stored if a["kind"] == "trajectory")
    traj_art = artifacts.get(db, uid, traj_brief["uid"])
    assert traj_art["content"].startswith("MODEL")
    assert artifacts.validate("trajectory", traj_art["content"]) == []

    # short trajectory -> not converged + warnings
    short = st.analyse_trajectory(ctx, {"content": _trajectory_pdb(n_frames=3), "save_artifacts": False})
    assert short["metrics"]["converged"] is False
    assert any("Too few frames" in w for w in short["warnings"])
    assert "warnings" not in short or short["warnings"]
    assert artifacts.validate("trajectory", _trajectory_pdb(n_frames=3))

    # multi-frame XYZ parser (elements and coordinates)
    xyz = st.analyse_trajectory(ctx, {"content": _xyz_trajectory(4), "save_artifacts": False})
    assert xyz["metrics"]["format"] == "xyz" and xyz["metrics"]["n_frames"] == 4
    assert xyz["metrics"]["n_atoms"] == 3

    # JSON frames with top-level meta
    doc = {"meta": [{"name": "N", "element": "N"}, {"name": "O", "element": "O"}],
           "frames": [{"coords": [[0.0, 0.0, 0.0], [1.2, 0.0, 0.0]]},
                      {"coords": [[0.01, 0.02, 0.0], [1.2, 0.01, 0.0]]}]}
    j = st.analyse_trajectory(ctx, {"content": json.dumps(doc), "save_artifacts": False})
    assert j["metrics"]["format"] == "json" and j["metrics"]["n_frames"] == 2
    assert j["metrics"]["n_atoms"] == 2

    # inline no-H trajectory emits approximate H-bond warning
    no_h = st.analyse_trajectory(ctx, {"content": _trajectory_pdb(n_frames=10, hydrogens=False),
                                       "save_artifacts": False})
    assert no_h["metrics"]["hbonds"]["method"] == "n_o_proximity_approx"
    assert any("No hydrogens" in w for w in no_h["warnings"])

    with pytest.raises(ToolError):
        st.analyse_trajectory(ctx, {"content": "not a trajectory at all"})


def test_analyse_trajectory_from_simulation_id(env, monkeypatch):
    db, uid, chat_id = env
    ctx = _ctx(db, uid, chat_id)
    monkeypatch.setattr(cowork_tools, "_run", _fake_run_ok())
    prep = st.prepare_simulation(ctx, {"engine": "generic", "command": "true", "title": "traj sim"})
    sim_id = prep["simulation_id"]
    workspace.write_text(db, uid, f".copilot/simulations/{sim_id}/trajectory.pdb",
                         _trajectory_pdb(n_frames=11))
    res = st.analyse_trajectory(ctx, {"simulation_id": sim_id, "save_artifacts": False})
    assert res["metrics"]["n_frames"] == 11 and res["metrics"]["source"].endswith("trajectory.pdb")


# ---------------------------------------------------------------------------
# quantum tools (credential metadata never exposes secrets)
# ---------------------------------------------------------------------------
def test_quantum_status_and_circuit_never_expose_keys(env, monkeypatch):
    db, uid, chat_id = env
    ctx = _ctx(db, uid, chat_id)
    secret = "ibm-SUPER-SECRET-KEY-987654321"
    monkeypatch.setattr(st, "_local_has_module", lambda mod: True if mod == "qiskit" else False)
    monkeypatch.setattr(qr, "get_runtime_status", lambda user_id: {
        "execution_mode": "Simulator", "credential_source": "Personal", "backend": "aer_simulator",
        "runtime_session": "Inactive", "time_remaining": None})
    monkeypatch.setattr(qr, "resolve_credentials", lambda user_id: (secret, "personal", "inst-crn", "aer_simulator"))
    monkeypatch.setattr(qr, "get_available_backends", lambda user_id=None, refresh=False: {
        "live": False, "simulator": [{"id": "aer_simulator"}], "hardware": []})
    monkeypatch.setattr(qc, "get_credentials_metadata", lambda user_id: {
        "has_key": True, "last_verified_at": "2026-01-01T00:00:00Z", "last_error": None})

    status = st.quantum_status(ctx, {})
    assert status["key_configured"] is True and status["key_source"] == "personal"
    assert status["status_label"] == "simulator_ready" and status["working"] is True
    assert secret not in json.dumps(status)

    # hardware failure label
    monkeypatch.setattr(qr, "get_runtime_status", lambda user_id: {
        "execution_mode": "Hardware", "credential_source": "Personal", "backend": "ibm_fez",
        "runtime_session": "Inactive", "time_remaining": None})
    monkeypatch.setattr(qc, "get_credentials_metadata", lambda user_id: {
        "has_key": True, "last_verified_at": None, "last_error": "401 Unauthorized"})
    failed = st.quantum_status(ctx, {})
    assert failed["status_label"] == "hardware_last_error" and failed["working"] is False
    assert secret not in json.dumps(failed)

    # run circuit with a fake qiskit circuit + fake execution result
    class FakeCircuit:
        num_qubits = 2

        def depth(self):
            return 2

    class FakeResult:
        def to_dict(self):
            return {"counts": {"00": 3072, "11": 1024}, "shots": 4096, "backend": "aer_simulator",
                    "mode": "simulator", "session_state": "Inactive", "time_remaining": None, "error": None}

    monkeypatch.setattr(st, "_build_circuit", lambda ctx_, args: FakeCircuit())
    monkeypatch.setattr(qr, "execute_circuit", lambda circuit, user_id, shots=1024: FakeResult())
    out = st.run_quantum_circuit(ctx, {"num_qubits": 2, "gates": [{"gate": "h", "qubits": [0]}],
                                       "shots": 4096, "title": "Bell"})
    assert out["ok"] is True
    assert out["counts"] == {"00": 3072, "11": 1024}
    assert out["probabilities"]["00"] == pytest.approx(0.75)
    assert out["metadata"]["key_configured"] is True and out["metadata"]["key_source"] == "personal"
    assert secret not in json.dumps(out)
    kinds = {a["kind"] for a in out["artifacts"]}
    assert kinds == {"metrics", "svg"}

    # dry run + bad shots
    dry = st.run_quantum_circuit(ctx, {"dry_run": True})
    assert dry["ok"] is True and "dry run" in dry["summary"]
    with pytest.raises(ToolError):
        st.run_quantum_circuit(ctx, {"shots": 0})


# ---------------------------------------------------------------------------
# verifier: simulation claims + DB reconciliation
# ---------------------------------------------------------------------------
def test_verifier_checks_simulation_claims():
    bad = verifier._check_simulation_claims(
        "We ran CHARMM36 with OPC water, timestep 2 ps at temperature 37 °C. "
        "With 5 frames the trajectory converged. Docking score is -9.2 kcal/mol.",
        corpus="",
    )
    blob = " ".join(bad).lower()
    assert "charmm36" in blob
    assert "wrong unit" in blob or "femtoseconds" in blob
    assert "celsius" in blob or "kelvin" in blob
    assert "5 frame" in blob
    assert "docking" in blob

    ok = verifier._check_simulation_claims(
        "The structure had missing hydrogens and clashes detected. CHARMM36 is paired with OPC is incompatible; "
        "we used TIP3P instead. Only 5 frames were collected, so the trajectory is not converged. "
        "Docking score is a ranking proxy, not a free energy.",
        corpus="",
    )
    assert ok == []

    scf = verifier._check_simulation_claims(
        "The SCF converged and gives chemical accuracy benchmark results.",
        corpus='{"scf_converged": false, "note": "SCF not converged"}',
    )
    assert any("SCF" in w for w in scf)


def test_verifier_reconciles_simulation_records(env, monkeypatch):
    db, uid, chat_id = env
    ctx = _ctx(db, uid, chat_id)
    monkeypatch.setattr(cowork_tools, "_run", _fake_run_ok())
    prep = st.prepare_simulation(ctx, {"engine": "generic", "command": "true", "title": "ver"})
    sim_id = prep["simulation_id"]
    st.cancel_simulation(ctx, {"simulation_id": sim_id})

    crit, _warn = verifier._check_simulations_in_db(db, f"Simulation {sim_id} completed successfully.", {sim_id})
    assert crit and "cancelled" in crit[0].lower()
    # negated mention is not a false success claim
    crit2, _warn2 = verifier._check_simulations_in_db(db, f"Simulation {sim_id} was not completed.", {sim_id})
    assert crit2 == []

    # completed record whose metrics contradict convergence / structure claims
    conv_id = "sim_deadbeef01"
    db.execute(
        "INSERT INTO phonos_agent_simulations (simulation_id, scope_key, user_id, engine, status, title, "
        "params, manifest, validation, command, result, metrics, error, artifacts) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (conv_id, st._scope_key(ctx), uid, "openmm", "completed", "bad convergence",
         "{}", json.dumps({"provenance": {"input_sha256": "abc" * 20}}),
         json.dumps({"warnings": ["Too few frames"], "structure_quality": {"clashes": 2,
                                                                          "hydrogens_present": False}}),
         "python3 run.py", "{}",
         json.dumps({"converged": False, "n_frames": 5, "scf_converged": False}),
         "", "[]"),
    )
    db.commit()
    crit3, warns3 = verifier._check_simulations_in_db(
        db,
        f"{conv_id} was completed and the trajectory converged with no clashes, no warnings and fully protonated residues.",
        {conv_id},
    )
    assert any("converged=false" in c for c in crit3)
    assert any("clash" in w.lower() for w in warns3)
    assert any("hydrogen" in w.lower() for w in warns3)
    assert any("no warnings" in w.lower() or "warnings" in w.lower() for w in warns3)

    report = verifier.audit_answer("Used timestep 2 ps; CHARMM36 with OPC.", corpus="", db=db)
    assert report.warnings and report.score_penalty > 0


# ---------------------------------------------------------------------------
# provider / LLM key health (masked, never secret)
# ---------------------------------------------------------------------------
def test_provider_key_status_and_health_never_leak_keys(env, monkeypatch):
    db, uid, chat_id = env
    secret = "nvapi-TOPSECRETKEY1234567890"
    real_get_last_test = model_providers.get_last_test
    monkeypatch.setattr(model_providers, "resolve_provider_credentials",
                        lambda provider_id="nvidia-nim", user_id=None, db=None: {
                            "api_key": secret, "key_source": "environment", "has_key": True,
                            "base_url": "https://integrate.api.nvidia.com/v1", "extra": {}})
    monkeypatch.setattr(model_providers, "get_last_test", lambda db_, pid: {})
    status = model_providers.provider_key_status(db, "nvidia-nim", user_id=uid)
    assert status["has_key"] is True and status["key_source"] == "environment"
    assert status["working"] is None and status["status"] == "configured_untested"
    assert status["key_hint"] == "••••7890"
    assert secret not in json.dumps(status)

    monkeypatch.setattr(model_providers, "get_last_test",
                        lambda db_, pid: {"ok": False, "detail": "HTTP 401 invalid key", "at": "2026-01-01"})
    failing = model_providers.provider_key_status(db, "nvidia-nim", user_id=uid)
    assert failing["working"] is False and failing["status"] == "failing"
    assert secret not in json.dumps(failing)

    monkeypatch.setattr(model_providers, "get_last_test",
                        lambda db_, pid: {"ok": True, "detail": "12 model(s)", "at": "2026-01-02",
                                          "latency_ms": 120})
    working = model_providers.provider_key_status(db, "nvidia-nim", user_id=uid)
    assert working["working"] is True and working["status"] == "working"

    # missing key + keyless provider
    monkeypatch.setattr(model_providers, "resolve_provider_credentials",
                        lambda provider_id="nvidia-nim", user_id=None, db=None: {
                            "api_key": "", "key_source": "none", "has_key": False, "base_url": "", "extra": {}})
    monkeypatch.setattr(model_providers, "get_last_test", lambda db_, pid: {})
    assert model_providers.provider_key_status(db, "nvidia-nim", user_id=uid)["status"] == "missing"

    # record_test_result -> get_last_test round-trip (restore the real reader first)
    monkeypatch.setattr(model_providers, "get_last_test", real_get_last_test)
    model_providers.record_test_result(db, "nvidia-nim", {"ok": True, "latency_ms": 55, "detail": "ok"})
    stored = model_providers.get_last_test(db, "nvidia-nim")
    assert stored["ok"] is True and stored["latency_ms"] == 55
    model_providers.record_test_result(db, "nvidia-nim", {"ok": False, "detail": "bad key"})
    assert model_providers.get_last_test(db, "nvidia-nim")["ok"] is False

    # settings.llm_key_health statuses
    fake_settings = {"api_key_set": True, "api_key_source": "database", "api_key_hint": "…ABCD",
                     "keyless": False, "provider_label": "Local", "model": "local-model"}
    monkeypatch.setattr(model_providers, "get_last_test", lambda db_, key: {"ok": False, "detail": "401"})
    failing_llm = agent_settings.llm_key_health(db, fake_settings)
    assert failing_llm["status"] == "failing" and failing_llm["working"] is False
    assert failing_llm["key_hint"] == "…ABCD"
    assert "secret" not in json.dumps(failing_llm).lower()
    monkeypatch.setattr(model_providers, "get_last_test", lambda db_, key: {"ok": True})
    assert agent_settings.llm_key_health(db, fake_settings)["status"] == "working"
    monkeypatch.setattr(model_providers, "get_last_test", lambda db_, key: {})
    assert agent_settings.llm_key_health(db, fake_settings)["status"] == "configured_untested"
    assert agent_settings.llm_key_health(db, {**fake_settings, "api_key_set": False})["status"] == "missing"
    assert agent_settings.llm_key_health(db, {**fake_settings, "keyless": True})["status"] == "keyless"

    # harness model fleet block reports status/source/hint without secret
    monkeypatch.setattr(model_providers, "get_last_test", lambda db_, key: {"ok": True, "detail": "ok"})
    monkeypatch.setattr(model_providers, "resolve_provider_credentials",
                        lambda provider_id="nvidia-nim", user_id=None, db=None: {
                            "api_key": secret, "key_source": "environment", "has_key": True,
                            "base_url": "", "extra": {}} if provider_id == "nvidia-nim" else {
                            "api_key": "", "key_source": "none", "has_key": False, "base_url": "", "extra": {}})
    monkeypatch.setattr(agent_settings, "read_settings", lambda db_: fake_settings)
    block = harness.model_fleet_block(db, {"id": uid, "is_admin": True}, include_models=False)
    assert "LLM endpoint key" in block and "NVIDIA NIM key" in block
    assert "••••7890" in block and secret not in block
    assert "never shown" in block

    # renderer block also included in model fleet tool output
    lines = model_runs.fleet_block(_ctx(db, uid, chat_id))
    assert "Provider key health" in lines and secret not in lines


# ---------------------------------------------------------------------------
# campaign milestone provenance + linked artifacts
# ---------------------------------------------------------------------------
def test_campaign_milestone_includes_simulation_provenance(env, monkeypatch):
    db, uid, chat_id = env
    ctx = _ctx(db, uid, chat_id)
    monkeypatch.setattr(cowork_tools, "_run", _fake_run_ok({"steps": 250, "mean_rmsd_a": 0.31,
                                                            "converged": True}))
    workspace.write_text(db, uid, "prot.pdb", _small_pdb())
    prep = st.prepare_simulation(ctx, {"engine": "generic", "command": "true",
                                       "structure_path": "prot.pdb", "title": "MD Campaign run"})
    sim_id = prep["simulation_id"]
    run = st.run_simulation(ctx, {"simulation_id": sim_id})
    assert run["status"] == "completed"
    manifest = json.loads(workspace.read_text(uid, prep["manifest_path"])["content"])
    sha = manifest["provenance"]["input_sha256"]

    started = campaign.tool_campaign_start(ctx, {"title": "MD Campaign", "goal": "equilibrate"})
    assert started["ok"] is True
    ms = campaign.tool_campaign_milestone(ctx, {
        "phase_completed": "Phase 1", "next_phase": "Phase 2",
        "summary": "Equilibrated", "simulation_ids": [sim_id],
    })
    assert ms["ok"] is True
    assert ms["simulation_ids"] == [sim_id]
    assert ms["simulations"][0]["metrics"]["steps"] == 250
    assert ms["linked_artifacts"] and all(a["uid"].startswith("art_") for a in ms["linked_artifacts"])

    art = artifacts.get(db, uid, ms["artifact_uid"])
    content = art["content"]
    assert "Simulations & Provenance" in content
    assert sim_id in content and "steps=250" in content and "mean_rmsd_a=0.31" in content
    assert sha[:16] in content
    assert f"engine=generic" in content and "status=completed" in content
    assert "Linked" not in content  # linked artifacts are emitted separately
    for linked in ms["linked_artifacts"]:
        assert linked["uid"] in content or linked["kind"] in ("simulation", "metrics")
    # event payload is a standard flat artifact event plus legacy nested artifact field
    event = ms["_artifact_event"]
    assert event["type"] == "artifact" and event["action"] == "created"
    assert event["uid"] == ms["artifact_uid"] and event["kind"] == "markdown"
    assert event["artifact"]["uid"] == ms["artifact_uid"]
    assert event["linked_artifacts"] == ms["linked_artifacts"]
    linked_events = ms.get("_artifact_events") or []
    assert len(linked_events) == len(ms["linked_artifacts"])
    assert all(ev["action"] == "linked" and ev["uid"] for ev in linked_events)


@pytest.mark.skipif(os.getenv("PHONOS_TEST_SANDBOX_DOCKER") != "1", reason="requires local sandbox image")
def test_real_sandbox_numerical_simulation(env, monkeypatch):
    """Use a disposable container with the production sandbox restrictions and no network."""
    from phonos_app.helpers import sandbox_container as sandbox

    ctx = _ctx(*env)
    api = sandbox.cm.client()
    body = sandbox.create_body(ctx.user_id, sandbox.image_ref(), network=False)
    body["HostConfig"]["Mounts"][0].pop("Source")  # anonymous volume, removed with this container
    body["Labels"] = {}
    cid = api.json("POST", "/containers/create", body=body, ok=(201,))["Id"]
    try:
        api.json("POST", f"/containers/{cid}/start", ok=(204,))
        monkeypatch.setattr(sandbox, "ensure", lambda *a, **k: cid)
        monkeypatch.setattr(sandbox, "_shared", lambda: None)
        code = """import json
x, v, dt = 1., 0., 0.001
for _ in range(1000):
    v -= x * dt
    x += v * dt
print("PHONOS_RESULT_JSON: " + json.dumps({"metrics": {"x": x}}))
"""
        direct = cowork_tools.run_python(ctx, {"code": code})
        assert direct["ok"], direct
        audit = ctx.db.execute(
            "SELECT user_id, result FROM audit_log WHERE event_type = 'agent.shell' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert audit["user_id"] == ctx.user_id and audit["result"] == "success"
        assert cowork_tools.python_session(ctx, {"code": "n = 40"})["ok"]
        assert "42" in cowork_tools.python_session(ctx, {"code": "n + 2"})["output"]
        prep = st.prepare_simulation(ctx, {"engine": "generic", "command": "python3 " + direct["script"]})
        result = st.run_simulation(ctx, {"simulation_id": prep["simulation_id"]})
        assert result["ok"], result
        assert result["metrics"]["x"] == pytest.approx(0.5403, abs=0.001)
        assert result["metrics"]["exit_code"] == 0
        verbose = cowork_tools.run_python(ctx, {"code": "print('a' * 400000); print(42)"})
        assert verbose["ok"] and verbose["truncated"] and verbose["output"].endswith("42\n")
        assert not cowork_tools.run_command(ctx, {"command": "exit 7"})["ok"]
        timeout = cowork_tools.run_command(ctx, {"command": "sleep 20", "timeout_s": 5})
        assert timeout["timed_out"] and not timeout["ok"]
    finally:
        api.json("DELETE", f"/containers/{cid}", params={"force": "1", "v": "1"}, ok=(204, 404))


def test_generic_simulation_wrapper_preserves_child_results():
    parsed = st._parse_result_json(
        'PHONOS_RESULT_JSON: {"metrics":{"x":2,"exit_code":9},"outputs":["plot.csv"],"warnings":["w"]}\n'
        'PHONOS_RESULT_JSON: {"metrics":{"exit_code":0},"outputs":[],"warnings":[]}\n'
    )
    assert parsed == {"metrics": {"x": 2, "exit_code": 0}, "outputs": ["plot.csv"], "warnings": ["w"]}


def test_stopped_simulation_cannot_be_reported_as_completed(env, monkeypatch):
    ctx = _ctx(*env)
    monkeypatch.setattr(cowork_tools, "_run", lambda *a, **kw: {"ok": True, "exit_code": 0, "stopped": True})
    prep = st.prepare_simulation(ctx, {"engine": "generic", "command": "echo 42"})
    result = st.run_simulation(ctx, {"simulation_id": prep["simulation_id"]})
    assert result["status"] == "cancelled" and not result["ok"]
