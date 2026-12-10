"""Regression tests for the NIM, Google, and Self-Hosted model I/O crosscheck fixes."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
MODELS = ROOT / "deploy" / "models"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_server(model_id: str):
    common = str(MODELS / "common")
    if common not in sys.path:
        sys.path.insert(0, common)
    stub = types.ModuleType("phonos_server")
    stub.DEVICE = "cpu"
    stub.create_app = lambda *a, **kw: None
    stub.set_progress = lambda **kw: None
    prev = sys.modules.get("phonos_server")
    sys.modules["phonos_server"] = stub
    try:
        return _load_module(f"test_srv_{model_id}", MODELS / model_id / "server.py")
    finally:
        if prev is not None:
            sys.modules["phonos_server"] = prev
        else:
            sys.modules.pop("phonos_server", None)


PDB = "ATOM      1  CA  MET A   1      27.340  24.430   2.614  1.00 92.00           C\nEND\n"


# ---------------------------------------------------------------------------
# 1. MolMIM NIM worker & config
# ---------------------------------------------------------------------------

def test_molmim_normalizes_stringified_molecules_and_scaled_radius(monkeypatch):
    from production import molmim_worker
    from production.config import Config

    molmim_cfg = next(m for m in Config.SUPPORTED_MODELS if m["id"] == "molmim")
    assert molmim_cfg["output_extension"] == ".json"
    assert any(f["name"] == "scaled_radius" for f in molmim_cfg["custom_fields"])

    # Stringified JSON array with NIM's "sample" key
    raw = {"molecules": json.dumps([{"sample": "CCO", "score": 0.42}, {"sample": "CCC", "score": 0.51}])}
    norm = molmim_worker.normalize_molmim_response(raw)
    assert isinstance(norm["molecules"], list) and len(norm["molecules"]) == 2
    assert norm["molecules"][0]["smiles"] == "CCO"
    assert norm["molecules"][0]["score"] == 0.42

    # Payload check: scaled_radius, plogP normalization, string "false" minimize
    sent = {}

    class FakeResp:
        status_code = 200
        headers = {"Content-Type": "application/json"}
        def json(self):
            return raw

    monkeypatch.setattr(molmim_worker, "_key_missing", lambda *a: False)
    monkeypatch.setattr(molmim_worker, "requests", types.SimpleNamespace(
        post=lambda url, headers, json, timeout: (sent.update(json), FakeResp())[1]
    ))
    res = molmim_worker.process_molmim_job({
        "job_id": "job123",
        "output_path": "/tmp/job123.smi",
        "params": {
            "smi": "CC(=O)Oc1ccccc1C(=O)O",
            "property_name": "plogP",
            "minimize": "false",
            "scaled_radius": 1.4,
        },
    }, "w1")
    assert sent["smi"] == "CC(=O)Oc1ccccc1C(=O)O"
    assert sent["property_name"] == "plogp"
    assert sent["minimize"] is False
    assert sent["scaled_radius"] == 1.4
    assert res["status"] == "success"
    assert res["num_molecules_generated"] == 2
    assert res["output_filename"] == "job123.json"
    decoded = json.loads(base64.b64decode(res["output_file_content"]).decode("utf-8"))
    assert len(decoded["molecules"]) == 2
    assert len(res["artifacts"]) == 1
    assert res["artifacts"][0]["filename"].endswith(".smi")


# ---------------------------------------------------------------------------
# 2. GenMol de novo mode & deprecated step_size handling
# ---------------------------------------------------------------------------

def test_genmol_allows_denovo_empty_smiles_and_optional_step_size(monkeypatch):
    from production import genmol_worker

    sent = {}

    class FakeResp:
        status_code = 200
        headers = {"Content-Type": "application/json"}
        def json(self):
            return {"molecules": json.dumps([{"smiles": "CCO", "score": 0.4}])}

    monkeypatch.setattr(genmol_worker, "_key_missing", lambda *a: False)
    monkeypatch.setattr(genmol_worker, "requests", types.SimpleNamespace(
        post=lambda url, headers, json, timeout: (sent.update(json), FakeResp())[1]
    ))
    res = genmol_worker.process_genmol_job({
        "job_id": "gm1",
        "params": {"smiles": "", "num_molecules": 5, "unique": "false"},
    }, "w1")
    assert res["status"] == "success"
    assert "smiles" not in sent
    assert "step_size" not in sent
    assert sent["unique"] is False
    assert res["num_molecules_generated"] == 1


# ---------------------------------------------------------------------------
# 3. MSA Search NIM alignment extraction, DB normalization & base64 output
# ---------------------------------------------------------------------------

def test_msa_search_nim_alignments_databases_and_base64(monkeypatch):
    from production import msa_search_worker

    assert msa_search_worker.normalize_msa_databases(["uniref90", "all", "Uniref30_2302"]) == [
        "Uniref30_2302", "all"
    ]
    nim_resp = {"alignments": {"Uniref30_2302": {"a3m": {"alignment": ">query\nMKTAYIAK\n>hit1\nMKTAYIAK\n", "format": "a3m"}}}}
    a3m = msa_search_worker.extract_msa_alignment_text(nim_resp)
    assert a3m.startswith(">query\nMKTAYIAK")

    sent = {}

    class FakeResp:
        status_code = 200
        headers = {"Content-Type": "application/json"}
        def json(self):
            return nim_resp

    monkeypatch.setattr(msa_search_worker, "_key_missing", lambda *a: False)
    monkeypatch.setattr(msa_search_worker, "requests", types.SimpleNamespace(
        post=lambda url, headers, json, timeout: (sent.update(json), FakeResp())[1]
    ))
    res = msa_search_worker.process_msa_search_job({
        "job_id": "msa1",
        "params": {"sequence": "MKTAYIAK", "search_type": "colabfold", "iterations": 2},
    }, "w1")
    assert "iterations" not in sent  # colabfold hardcodes 3 on NIM
    assert res["status"] == "success"
    decoded = base64.b64decode(res["output_file_content"]).decode("utf-8")
    assert ">query\nMKTAYIAK" in decoded


# ---------------------------------------------------------------------------
# 4. Evo2 self-hosted top_k=0 and timing/logits keys
# ---------------------------------------------------------------------------

def test_evo2_server_allows_top_k_zero_and_timing():
    srv = _load_server("evo2")
    captured = {}

    class FakeModel:
        def generate(self, **kw):
            captured.update(kw)
            return types.SimpleNamespace(sequences=["ACGT"])

    srv.MODEL["model"] = FakeModel()
    out = srv.infer({
        "sequence": "ATGC",
        "num_tokens": 4,
        "top_k": 0,
        "enable_elapsed_ms_per_token": True,
        "enable_logits": True,
    })
    assert "top_k" not in captured
    assert out["sequence"] == "ACGT"
    assert isinstance(out["elapsed_ms_per_token"], list) and len(out["elapsed_ms_per_token"]) == 4
    assert out["logits"] == []


# ---------------------------------------------------------------------------
# 5. custom_endpoint_runner coercion & sidecar metadata preservation
# ---------------------------------------------------------------------------

def test_custom_runner_coerces_types_and_preserves_sidecar_metadata(monkeypatch):
    from phonos_app.helpers import custom_endpoint_runner as cer

    model_row = {
        "id": 99,
        "model_name": "AlphaFold 3 (self-hosted)",
        "worker_endpoint_url": "http://127.0.0.1:8111/biology/deepmind/alphafold3/predict",
        "endpoint_mode": "direct_http",
        "auth_type": "none",
        "output_format": "cif",
        "response_output_path": "structures.0.structure",
        "input_schema": [
            {"name": "sequence", "type": "sequence"},
            {"name": "run_data_pipeline", "type": "boolean"},
            {"name": "num_samples", "type": "number"},
            {"name": "temperature", "type": "number"},
            {"name": "optional_num", "type": "number"},
        ],
    }
    _url, _hdrs, payload = cer.build_upstream_request(model_row, {
        "sequence": "MKTAYIAK",
        "run_data_pipeline": "false",
        "num_samples": "8",
        "temperature": "0.25",
        "optional_num": "",
    })
    assert payload["run_data_pipeline"] is False
    assert payload["num_samples"] == 8 and isinstance(payload["num_samples"], int)
    assert payload["temperature"] == 0.25 and isinstance(payload["temperature"], float)
    assert "optional_num" not in payload

    # Sidecar metadata preservation in invoke_upstream_sync
    class FakeResp:
        ok = True
        status_code = 200
        headers = {"Content-Type": "application/json"}
        text = ""
        def json(self):
            return {
                "structures": [{"format": "mmcif", "structure": "data_model\n_atom_site.id 1\n"}],
                "confidences": {"ptm": 0.91, "iptm": 0.87, "ranking_score": 0.89},
                "data_pipeline": False,
            }

    monkeypatch.setattr(cer.requests, "post", lambda *a, **kw: FakeResp())
    res = cer.invoke_upstream_sync(model_row, {"sequence": "MKTAYIAK", "run_data_pipeline": "false"})
    assert res["extension"] == "cif"
    assert res["content"].startswith("data_model")
    assert res["metadata"]["confidences"]["ptm"] == 0.91
    assert res["metadata"]["structures_count"] == 1
    assert res["metadata"]["data_pipeline"] is False


# ---------------------------------------------------------------------------
# 6. model_io covers newly registered models and MolMIM 'sample' JSON
# ---------------------------------------------------------------------------

def test_model_io_covers_all_deployable_models_and_molmim_sample_key():
    from phonos_app.helpers import model_io

    for mid in (
        "alphafold3", "chai1", "omegafold", "esm2", "prott5", "prostt5",
        "ligandmpnn", "gnina", "p2rank", "foldseek", "chemberta",
        "dnabert2", "nucleotide-transformer", "cellgemma",
    ):
        assert mid in model_io.MODEL_INPUT_KINDS, f"{mid} missing from MODEL_INPUT_KINDS"

    classified = model_io.classify_payload(
        "molmim.json",
        json.dumps({"molecules": [{"sample": "CC(=O)Oc1ccccc1C(=O)O", "score": 0.7}]}),
    )
    assert model_io.KIND_SMILES in classified["kinds"]
    assert classified["smiles"][0]["smiles"] == "CC(=O)Oc1ccccc1C(=O)O"


# ---------------------------------------------------------------------------
# 7. OpenFold3, Chai-1, AlphaFold 3, AlphaFold 2, LigandMPNN, OmegaFold, GNINA
# ---------------------------------------------------------------------------

def test_openfold3_list_schema_msa_and_scores(tmp_path):
    srv = _load_server("openfold3")
    q = srv.build_query({
        "inputs": [{"molecules": [
            {"type": "protein", "id": "A", "sequence": "MKT", "msa": {"a3m": {"alignment": ">q\nMKT\n"}}},
            {"type": "ligand", "id": "L", "ccd_codes": ["ATP"]},
        ]}],
    }, workdir=str(tmp_path))
    entry = q["queries"]["query"]
    assert entry["use_msas"] is True
    assert entry["chains"][0]["chain_ids"] == ["A"]
    assert len(entry["chains"][0]["main_msa_file_paths"]) == 1
    assert entry["chains"][1]["chain_ids"] == ["L"]
    assert entry["chains"][1]["ccd_codes"] == ["ATP"]


def test_chai1_multichain_fasta_and_score_ranking(tmp_path):
    srv = _load_server("chai1")
    fasta = srv.build_fasta({
        "sequence": "MKT:GGG",
        "additional_chains": "dna:ACGTACGT\nrna:AUGCAUGC",
        "ligand_smiles": "CCO",
    })
    assert ">protein|name=A\nMKT\n" in fasta
    assert ">protein|name=B\nGGG\n" in fasta
    assert ">dna|name=" in fasta
    assert ">rna|name=" in fasta
    assert ">ligand|name=L\nCCO\n" in fasta

    # Ranking: model_idx_1 has higher aggregate_score than model_idx_0
    (tmp_path / "pred.model_idx_0.cif").write_text("data_m0\n")
    (tmp_path / "pred.model_idx_1.cif").write_text("data_m1\n")
    np.savez(tmp_path / "scores.model_idx_0.npz", aggregate_score=np.array(0.45), ptm=np.array(0.5))
    np.savez(tmp_path / "scores.model_idx_1.npz", aggregate_score=np.array(0.92), ptm=np.array(0.9))
    ranked = srv.rank_outputs(str(tmp_path))
    assert [r["model_idx"] for r in ranked] == [1, 0]
    assert ranked[0]["structure"] == "data_m1\n"
    assert ranked[0]["scores"]["aggregate_score"] == pytest.approx(0.92)


def test_alphafold3_official_fields_and_string_false_pipeline():
    srv = _load_server("alphafold3")
    fold_in, pipeline = srv.build_input({
        "sequences": [
            {"protein": {"id": ["A", "B"], "sequence": "MKTAY", "modifications": [{"ptmType": "SEP", "ptmPosition": 3}]}},
            {"ligand": {"id": "C", "ccdCodes": ["ATP"]}},
        ],
        "bondedAtomPairs": [[["A", 1, "SG"], ["C", 1, "C1"]]],
        "userCCD": "data_MYLIG\n",
        "model_seeds": "1, 2",
        "run_data_pipeline": "false",
    })
    assert pipeline is False
    assert fold_in["modelSeeds"] == [1, 2]
    assert fold_in["sequences"][0]["protein"]["id"] == ["A", "B"]
    assert fold_in["sequences"][0]["protein"]["modifications"] == [{"ptmType": "SEP", "ptmPosition": 3}]
    assert "bondedAtomPairs" in fold_in and "userCCD" in fold_in


def test_alphafold2_per_request_params_and_scores(tmp_path, monkeypatch):
    srv = _load_server("alphafold2")
    seen = {}

    def fake_run(cmd, **_):
        seen["cmd"] = cmd
        out_dir = Path(cmd[2])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "query_unrelaxed_rank_001_model_1.pdb").write_text(PDB)
        (out_dir / "query_scores_rank_001_model_1.json").write_text(json.dumps({"plddt": [90.0, 80.0], "ptm": 0.88}))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(srv.subprocess, "run", fake_run)
    monkeypatch.setattr(srv, "MSA_URL", "")
    monkeypatch.setattr(srv, "PUBLIC_MSA", False)
    out = srv.infer({"sequence": "MKT", "num_recycles": 6, "num_models": 2, "num_relax": 1})
    assert "--num-recycle" in seen["cmd"] and seen["cmd"][seen["cmd"].index("--num-recycle") + 1] == "6"
    assert "--num-models" in seen["cmd"] and seen["cmd"][seen["cmd"].index("--num-models") + 1] == "2"
    assert "--num-relax" in seen["cmd"] and seen["cmd"][seen["cmd"].index("--num-relax") + 1] == "1"
    assert out["scores"][0]["mean_plddt"] == 85.0 and out["scores"][0]["ptm"] == 0.88


def test_alphagenome_worker_blocks_v2_modalities_on_self_hosted():
    from production import alphagenome_worker

    with pytest.raises(ValueError, match="v2 output modality"):
        alphagenome_worker.call_alphagenome_api(
            prediction_mode="sequence",
            sequence="ACGTACGTACGTACGT",
            requested_outputs=["METHYLATION"],
            endpoint_url="http://127.0.0.1:8121/biology/deepmind/alphagenome/predict",
        )


def test_ligandmpnn_gnina_omegafold_and_boltz_bool_safety():
    lmpnn = _load_server("ligandmpnn")
    spec = lmpnn.parse({
        "input_pdb": PDB,
        "fixed_residues": "A1 A2",
        "omit_AA": "cm",
        "ligand_mpnn_use_atom_context": "false",
        "pack_side_chains": "true",
    })
    cmd = lmpnn.build_command(spec, "in.pdb", "out")
    assert "--fixed_residues" in cmd and "A1 A2" in cmd
    assert "--omit_AA" in cmd and "CM" in cmd
    assert "--ligand_mpnn_use_atom_context" in cmd
    assert "--pack_side_chains" in cmd

    gnina = _load_server("gnina")
    sdf = "m\nM  END\n> <minimizedAffinity>\n-8.1\n\n> <CNNscore>\n0.85\n\n> <CNNaffinity>\n7.2\n\n$$$$\n"
    _, scores = gnina.split_poses(sdf)
    assert scores[0] == {"affinity": -8.1, "cnn_score": 0.85, "cnn_affinity": 7.2}

    boltz = _load_server("boltz2")
    cmd = boltz.build_command({"without_potentials": "false", "write_full_pae": "false"}, "in.yaml", "out")
    assert "--use_potentials" in cmd
    assert "--write_full_pae" not in cmd
