"""CellGemma Studio page and its relay to the self-hosted CellGemma container."""
from __future__ import annotations

import io
import json
import os
import tempfile
import urllib.error

import pytest

from production.database import init_db
from production.main import app
from phonos_app.helpers.database import get_db
from phonos_app.routes import api_cellgemma as cg


@pytest.fixture()
def client(monkeypatch):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    monkeypatch.delenv("PHONOS_CELLGEMMA_URL", raising=False)
    with app.app_context():
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s)", ("cg", "cg", "free", 10, 0, 1000, 0))
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = %s", ("cg",)).fetchone()["id"]
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = uid
        s["username"] = "cg"
    yield c
    os.unlink(path)


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


SAMPLE = {"up_genes": ["CDKN1A", "GADD45A"], "down_genes": ["MYC"], "raw_output": "+CDKN1A +GADD45A -MYC",
          "dataset": "tahoe", "count_up": 2, "count_down": 1, "decoded": True, "prompt": "PROMPT",
          "cell": {"source": "sample", "cell_index": 3, "cell_line": "A549"},
          "all_genes": [{"gene": "CDKN1A", "direction": "up", "lfc": 1.0, "baseline": 1, "predicted": 2},
                        {"gene": "GADD45A", "direction": "up", "lfc": 0.2, "baseline": 1, "predicted": 1.2},
                        {"gene": "MYC", "direction": "down", "lfc": -1.5, "baseline": 3, "predicted": 1.5}]}


def test_page_and_bootstrap_without_a_server(client):
    page = client.get("/cellgemma")
    assert page.status_code == 200 and b"CellGemma Studio" in page.data and b"cellgemma.js" in page.data
    data = client.get("/api/cellgemma/bootstrap").get_json()
    assert {p["id"] for p in data["presets"]} >= {"panobinostat", "dasatinib", "trametinib", "myc_kd", "dnmt1_kd"}
    assert data["server"]["connected"] is False and data["server"]["state"] == "missing"
    assert any(d["id"] == "k562" for d in data["datasets"]) and "MYC" in data["featured_genes"]
    r = client.post("/api/cellgemma/predict", json={"kind": "drug", "smiles": "CCO"})
    assert r.status_code == 503 and "Model Library" in r.get_json()["message"]


def test_molecule_preview(client):
    pytest.importorskip("rdkit")
    data = client.get("/api/cellgemma/molecule?smiles=" + cg.PRESETS[0]["smiles"]).get_json()
    assert data["status"] == "success" and data["num_atoms"] == 26 and data["svg"].startswith("<svg")
    assert "<script" not in data["svg"]
    assert client.get("/api/cellgemma/molecule?smiles=not-a-molecule").status_code == 400
    for preset in cg.PRESETS:  # every curated SMILES parses
        if preset["kind"] == "drug":
            assert client.get("/api/cellgemma/molecule?smiles=" + preset["smiles"]).status_code == 200, preset["id"]


def test_build_request_validates_and_translates():
    body = cg.build_request({"kind": "drug", "drug_name": "Panobinostat", "smiles": " C C O ", "concentration_um": 0.5,
                             "cell_idx": 4, "temperature": 0})
    assert body["perturbation_type"] == "drug" and body["smiles"] == "CCO" and body["concentration"] == "0.5 uM"
    assert body["cell_index"] == 4 and body["return_prompt"] and body["all_genes"]
    assert cg.build_request({"kind": "crispr", "gene": "myc", "dataset": "k562"})["gene"] == "MYC"
    for bad in ({"kind": "drug"}, {"kind": "crispr", "gene": "no spaces"}, {"dataset": "mars"},
                {"kind": "drug", "smiles": "C", "concentration_um": 500}, {"kind": "teleport"}):
        with pytest.raises(ValueError):
            cg.build_request(bad)


def test_predict_relays_and_enriches(client, monkeypatch):
    monkeypatch.setenv("PHONOS_CELLGEMMA_URL", "http://127.0.0.1:8119")
    sent = {}

    def fake_urlopen(req, timeout):
        sent["url"] = req.full_url
        sent["body"] = json.loads(req.data)
        return _Resp(json.dumps(SAMPLE).encode())

    monkeypatch.setattr(cg.urllib.request, "urlopen", fake_urlopen)
    r = client.post("/api/cellgemma/predict", json={"kind": "drug", "drug_name": "Panobinostat", "smiles": "CCO"})
    assert r.status_code == 200, r.get_json()
    result = r.get_json()["result"]
    assert sent["url"] == "http://127.0.0.1:8119/biology/google/cellgemma/predict"
    assert sent["body"]["perturbation_type"] == "drug" and sent["body"]["return_prompt"] is True
    assert [g["gene"] for g in result["top_up"]] == ["CDKN1A", "GADD45A"]
    assert result["top_down"][0]["gene"] == "MYC" and result["top_down"][0]["pct_change"] == pytest.approx(-77.69, abs=0.01)
    assert result["top_up"][0]["fold_change"] == pytest.approx(2.7183, abs=1e-3)
    assert "strongest: MYC" in result["headline"]

    def failing(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 422, "bad", {}, io.BytesIO(b'{"detail": "Give the gene as an HGNC symbol"}'))

    monkeypatch.setattr(cg.urllib.request, "urlopen", failing)
    r = client.post("/api/cellgemma/predict", json={"kind": "crispr", "gene": "MYC"})
    assert r.status_code == 400 and "HGNC" in r.get_json()["message"]
