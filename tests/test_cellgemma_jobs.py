"""CellGemma classic job, model-picker visibility and the CellGemma Live add-on helpers."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import tempfile

import pytest

from production.database import init_db
from production.main import app
from phonos_app.helpers import cellgemma_addon, cellgemma_io, cellgemma_view
from phonos_app.helpers.database import get_db
from phonos_app.routes import api_cellgemma as cg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

RESULT = {
    "up_genes": ["CDKN1A", "GADD45A"], "down_genes": ["MYC"], "raw_output": "+CDKN1A +GADD45A -MYC -NOTAGENE",
    "dataset": "tahoe", "count_up": 2, "count_down": 1, "decoded": True, "prompt": cellgemma_io.PROMPT_INSTRUCTION
    + "\n\nDrug name: Panobinostat\nDrug SMILES: CCO\nConcentration: 0.5 uM\n\nSource: GAPDH\n\nMean Global prediction: GAPDH\nTarget: ",
    "perturbation_text": "Drug name: Panobinostat\nDrug SMILES: CCO\nConcentration: 0.5 uM",
    "cell": {"source": "sample", "cell_index": 3, "cell_line": "A549", "cell_id": "c3"},
    "truncated": True, "generated_tokens": 1024, "max_new_tokens": 1024, "temperature": 0.7, "seed": 7,
    "warnings": ["The gene list stopped at the 1024-token budget"],
    "all_genes": [
        {"gene": "CDKN1A", "direction": "up", "rank": 0, "control": 1.0, "mean_baseline": 1.2, "mean_shift": 0.2,
         "residual": 0.8, "predicted": 2.0, "lfc": 1.0, "baseline": 1.0, "global_mean": 1.2},
        {"gene": "GADD45A", "direction": "up", "rank": 1, "control": 1.0, "mean_baseline": 1.0, "mean_shift": 0.0,
         "residual": 0.2, "predicted": 1.2, "lfc": 0.2, "baseline": 1.0, "global_mean": 1.0},
        {"gene": "MYC", "direction": "down", "rank": 0, "control": 3.0, "mean_baseline": 2.5, "mean_shift": -0.5,
         "residual": -1.0, "predicted": 1.5, "lfc": -1.5, "baseline": 3.0, "global_mean": 2.5},
    ],
}


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("PHONOS_CELLGEMMA_URL", raising=False)
    monkeypatch.delenv("CELLGEMMA_API_URL", raising=False)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    with app.app_context():
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s)", ("cgj", "cgj", "free", 100, 1, 10_000_000, 0))
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'cgj'").fetchone()["id"]
        db.execute("INSERT INTO projects (name, description, creator_id) VALUES (%s, %s, %s)", ("Cells", "d", uid))
        db.commit()
        pid = db.execute("SELECT id FROM projects WHERE name = 'Cells'").fetchone()["id"]
        db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, %s)",
                   (pid, uid, "Project Manager"))
        db.commit()
    from phonos_app.helpers import inprocess_runner

    sent: list[dict] = []
    monkeypatch.setattr(inprocess_runner, "dispatch", lambda app_, payload, r=None: sent.append(payload) or "inprocess")
    cg._READY_CACHE.update(at=0.0, url=None, ready=False)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = uid
        s["username"] = "cgj"
        s["is_admin"] = True
    yield client, pid, sent
    os.unlink(path)


def _ids(client):
    return {m["id"] for m in client.get("/api/available_models").get_json()}


def test_picker_lists_cellgemma_only_while_its_container_runs(env, monkeypatch):
    client, pid, _sent = env
    assert "cellgemma" not in _ids(client)  # no server configured
    monkeypatch.setenv("PHONOS_CELLGEMMA_URL", "http://127.0.0.1:8119")
    monkeypatch.setattr(cg, "server_status", lambda url: {"connected": True, "state": "loading"})
    cg._READY_CACHE.update(at=0.0, url=None)
    assert "cellgemma" not in _ids(client)  # container up but still loading
    monkeypatch.setattr(cg, "server_status", lambda url: {"connected": True, "state": "ready"})
    cg._READY_CACHE.update(at=0.0, url=None)
    assert "cellgemma" in _ids(client)
    from phonos_app.helpers.model_catalog import CATALOG_BY_ID

    assert CATALOG_BY_ID["cellgemma"]["builtin_ids"] == ["cellgemma"]  # deploys set the built-in's endpoint


def test_classic_job_submit_runs_worker_and_renders(env, monkeypatch):
    client, pid, sent = env
    body = {"model": "cellgemma", "name": "pano", "input_type": "perturbation", "sequence": "",
            "custom_params": {"perturbation_type": "drug", "dataset": "tahoe", "drug_name": "Panobinostat",
                              "drug_smiles": "CCO", "concentration_um": 0.5, "drug2_name": "Dasatinib",
                              "drug2_smiles": "CCN", "cell_idx": 3, "temperature": 0.7, "max_new_tokens": 1024, "seed": 7}}
    r = client.post(f"/api/projects/{pid}/jobs", json=body)
    assert r.status_code == 400 and "not running" in r.get_json()["message"]

    monkeypatch.setattr(cg, "is_running", lambda db: True)
    bad = dict(body, custom_params=dict(body["custom_params"], dataset="parse"))
    r = client.post(f"/api/projects/{pid}/jobs", json=bad)
    assert r.status_code == 400 and "no sample control cells" in r.get_json()["message"]
    r = client.post(f"/api/projects/{pid}/jobs", json=body)
    assert r.status_code in (200, 201, 202), r.get_json()
    assert r.get_json()["sequence"].startswith("Panobinostat")
    payload = sent[-1]
    assert payload["model"] == "cellgemma" and payload["params"]["drug_smiles"] == "CCO"

    # The worker turns the job into the relay request (drug combination included) and stores the answer.
    seen = {}

    def fake_predict(url, req, timeout=None):
        seen.update(req)
        return cg.enrich(dict(json.loads(json.dumps(RESULT)), request=req, label=cg.label_for(req)))

    monkeypatch.setattr(cg, "resolve_endpoint_url", lambda: "http://127.0.0.1:8119/biology/google/cellgemma/predict")
    monkeypatch.setattr(cg, "call_predict", fake_predict)
    spec = importlib.util.spec_from_file_location("cg_worker_t", os.path.join(ROOT, "production", "cellgemma_worker.py"))
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    out = worker.process_cellgemma_job(payload)
    assert out["status"] == "success", out
    assert seen["perturbation_type"] == "drug" and seen["concentration"] == "0.5 uM" and seen["seed"] == 7
    assert [d["drug_name"] for d in seen["perturbations"]] == ["Panobinostat", "Dasatinib"]
    saved = json.loads(base64.b64decode(out["output_file_content"]))
    assert saved["headline"].startswith("2 genes up")
    csv_text = base64.b64decode(out["artifacts"][0]["content_b64"]).decode()
    assert csv_text.splitlines()[0].startswith("gene,direction,model_rank") and "MYC,down,0" in csv_text
    assert out["cellgemma_output"]["count_up"] == 2 and "budget" in out["message"]

    view = cellgemma_view.build_cellgemma_view(saved, {})
    assert view["count_down"] == 1 and view["top_down"][0]["gene"] == "MYC" and view["truncated"]
    assert [g["gene"] for g in view["genes"]] == ["CDKN1A", "GADD45A", "MYC"]  # model rank order
    with app.app_context():
        html = app.jinja_env.get_template("partials/_cellgemma_overview.html").render(cellgemma_view=view)
    assert "Strongest decreases" in html and "MYC" in html and "Stage-1 prompt" in html


def test_addon_prediction_shape_and_prompt_fallback(env, monkeypatch):
    monkeypatch.setenv("PHONOS_CELLGEMMA_URL", "http://127.0.0.1:8119")
    sent = {}

    def fake_predict(url, req, timeout=None):
        sent.update(req)
        return cg.enrich(dict(json.loads(json.dumps(RESULT)), request=req, label=cg.label_for(req)))

    monkeypatch.setattr(cg, "call_predict", fake_predict)
    with app.app_context():
        db = get_db()
        out = cellgemma_addon.predict_for_addon(db, {
            "perturbation_type": "cytokine", "dataset": "parse", "target_gene": "ifng",
            "control_expression": "GAPDH 5\nACTB 4", "temperature": 0.7, "seed": 3})
        assert sent["perturbation_type"] == "cytokine" and sent["gene"] == "IFNG" and sent["seed"] == 3
        assert [g["gene"] for g in out["up_degs"]] == ["CDKN1A", "GADD45A"] and out["down_degs"][0]["gene"] == "MYC"
        myc = out["down_degs"][0]
        assert myc["mean_shift"] == -0.5 and myc["residual"] == -1.0 and myc["log_fold_change"] == -1.5
        assert out["truncated"] and out["warnings"] and out["prompt_preview"].startswith(cellgemma_io.PROMPT_INSTRUCTION)
        assert "mean_shift" in cellgemma_addon.genes_csv(out).splitlines()[0]
        with pytest.raises(ValueError):  # no sample cells for parse and no profile
            cellgemma_addon.predict_for_addon(db, {"perturbation_type": "cytokine", "dataset": "parse", "target_gene": "IFNG"})

        def no_prompt(url, body, timeout=60):
            raise cg.CellGemmaError("offline", 502)

        monkeypatch.setattr(cg, "call_prompt", no_prompt)
        prev = cellgemma_addon.prompt_preview({"perturbation_type": "crispr", "target_gene": "MYC+DNMT1"}, db)
        assert prev["exact"] is False and "Gene knockdown: MYC" in prev["perturbation_text"]
        assert prev["perturbation_text"].count("Gene knockdown:") == 2
        drug = cellgemma_addon.prompt_preview({"perturbation_type": "drug", "drug_name": "A", "drug_smiles": "CC",
                                               "concentration_um": 5, "combination": [{"drug_name": "B", "drug_smiles": "CO"}]}, db)
        assert drug["perturbation_text"] == ("Drug name: A\nDrug SMILES: CC\nConcentration: 5.0 uM\n\n"
                                             "Drug name: B\nDrug SMILES: CO\nConcentration: 5.0 uM")
        graph = cellgemma_addon.gene_graph("MYC", None)
        assert graph["source"] == "illustrative" and graph["nodes"][0]["is_target"]

        # Default max_new_tokens: 2048 since 2026-12-12 (owner: faster; 8192 = full list on request).
        assert cg.build_request({"kind": "drug", "smiles": "CCO"})["max_new_tokens"] == 2048

        # Saved add-on runs carry a job name and appear in project and dashboard job lists.
        from phonos_app.helpers.paths import get_safe_project_path
        client, pid, _sent = env
        uid = db.execute("SELECT id FROM users WHERE username = 'cgj'").fetchone()["id"]
        saved = cellgemma_addon.save_for_addon(db, pid, uid, get_safe_project_path, "Panobinostat · 0.5 uM (tahoe)", out)
        proj_jobs = client.get(f"/api/projects/{pid}/jobs").get_json()
        assert any(j["job_id"] == saved["job_id"] and j["name"] == "Panobinostat · 0.5 uM (tahoe)" for j in proj_jobs)
        all_jobs = client.get("/api/jobs").get_json()
        assert any(j["job_id"] == saved["job_id"] and j["model"] == "cellgemma" for j in all_jobs)

        # Async add-on run returns immediately, lists as processing/completed, and resolves via get_run_status.
        import time as _time
        started = cellgemma_addon.start_run_for_addon(
            app, db, pid, uid, get_safe_project_path,
            {"perturbation_type": "drug", "dataset": "tahoe", "drug_name": "Panobinostat", "drug_smiles": "CCO", "concentration_um": 0.5},
        )
        assert started["status"] == "processing" and started["job_id"]
        for _ in range(50):
            st = cellgemma_addon.get_run_status(db, pid, started["job_id"])
            if st["status"] != "processing":
                break
            _time.sleep(0.05)
        assert st["status"] == "completed" and st["result"]["saved_job_id"] == started["job_id"]
        runs = cellgemma_addon.list_project_runs(db, pid)
        assert any(r["job_id"] == started["job_id"] and r["status"] == "completed" for r in runs)


def test_io_formats_match_the_model_card():
    kg = {"IFNG": "IFNG\nIFNG functional IFNGR1", "TNF": "TNF functional TNFRSF1A"}
    assert cellgemma_io.cytokine_perturbation_text("ifng", kg) == "IFNG\nIFNG functional IFNGR1"
    assert cellgemma_io.cytokine_perturbation_text("TNF", kg) == "TNF functional TNFRSF1A"
    assert cellgemma_io.clinical_perturbation_text("  Pembrolizumab ") == "Pembrolizumab"
    assert cellgemma_io.format_concentration(5) == "5.0 uM" and cellgemma_io.format_concentration("10 nM") == "10 nM"
    assert cellgemma_io.normalize_kind("knockdown") == "crispr" and cellgemma_io.normalize_kind("custom") == "other"
    up, down, order = cellgemma_io.parse_output_tokens("+A -B +a -C", ["A", "B", "C"])
    assert up == ["A"] and down == ["B", "C"] and order == [("+", "A"), ("-", "B"), ("-", "C")]
    rows = cellgemma_io.decoder_feature_rows(["A"], ["B"], truncated=True)
    assert rows[0][1][:4] == [1.0, 0.0, 550.0, 550.0] and rows[1][1][:4] == [0.0, 0.0, 550.0, 550.0]
    assert cellgemma_io.mean_shift_baseline([1.0, 0.0], ["a", "b"], {"A": -2.0, "B": 0.3}) == [0.0, 0.3]
