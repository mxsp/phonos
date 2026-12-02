"""Request/response translation of the self-hosted model containers (models stubbed, no Docker needed)."""
import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

MODELS = Path(__file__).resolve().parents[1] / "deploy" / "models"
PDB = "ATOM      1  CA  ALA A   1       0.000   0.000   0.000  1.00  0.00\n"


def load_server(name):
    """Import ``deploy/models/<name>/server.py`` with the HTTP wrapper stubbed out."""
    stub = types.ModuleType("phonos_server")
    stub.DEVICE = "cpu"
    stub.create_app = lambda *a, **k: None
    sys.modules["phonos_server"] = stub
    try:
        spec = importlib.util.spec_from_file_location(f"model_{name}", MODELS / name / "server.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.modules.pop("phonos_server", None)


def completed(code=0, stderr=""):
    return types.SimpleNamespace(returncode=code, stdout="", stderr=stderr)


def arg(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def test_every_catalog_recipe_is_complete():
    sys.path.insert(0, str(MODELS.parents[1]))
    from phonos_app.helpers.model_catalog import CATALOG, RUN_SPECS

    for model in CATALOG:
        if not model.get("deployable"):
            continue
        dockerfile = (MODELS / model["id"] / "Dockerfile").read_text()
        server = (MODELS / model["id"] / "server.py").read_text()
        assert "common/phonos_server.py" in dockerfile
        assert "HEALTHCHECK" in dockerfile, model["id"]
        assert f'"{model["api_path"]}"' in server, model["id"]
        assert model["id"] in RUN_SPECS
    assert (MODELS / ".dockerignore").is_file()


def test_proteinmpnn_translates_request_and_scores(monkeypatch):
    server = load_server("proteinmpnn")
    seen = {}

    def fake_run(cmd, **_):
        seen["cmd"] = cmd
        os.makedirs(os.path.join(arg(cmd, "--out_folder"), "seqs"))
        with open(os.path.join(arg(cmd, "--out_folder"), "seqs", "input.fa"), "w") as fh:
            fh.write(">input, score=1.5000, global_score=1.6\nAAAA\n>T=0.1, sample=1, score=0.9000\nACDE\n")
        return completed()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    out = server.infer({"input_pdb": PDB, "num_seq_per_target": "4", "sampling_temp": "0.2"})
    assert out["scores"] == [1.5, 0.9] and "ACDE" in out["mfasta"]
    assert arg(seen["cmd"], "--num_seq_per_target") == "4"
    assert arg(seen["cmd"], "--sampling_temp") == "0.2"


def test_proteinmpnn_rejects_non_pdb():
    with pytest.raises(ValueError):
        load_server("proteinmpnn").infer({"input_pdb": "hello"})


def test_boltz_spec_defaults_to_no_external_msa_server(tmp_path):
    server = load_server("boltz2")
    spec = server.build_spec({"sequence": "mkta", "ligand_smiles": "CCO"}, str(tmp_path))
    assert spec["sequences"][0]["protein"] == {"id": "A", "sequence": "MKTA", "msa": "empty"}
    assert spec["sequences"][1]["ligand"] == {"id": "L", "smiles": "CCO"}
    assert server.USE_MSA_SERVER is False


def test_boltz_refuses_unsupported_features_instead_of_ignoring_them(tmp_path):
    server = load_server("boltz2")
    with pytest.raises(ValueError):
        server.build_spec({"polymers": [{"sequence": "MK"}], "constraints": [{"x": 1}]}, str(tmp_path))
    with pytest.raises(ValueError):
        server.build_spec({"polymers": [{"structure": "data_x"}]}, str(tmp_path))


def test_boltz_returns_nim_shaped_response(monkeypatch):
    server = load_server("boltz2")

    def fake_run(cmd, **_):
        out = os.path.join(arg(cmd, "--out_dir"), "predictions", "input")
        os.makedirs(out)
        Path(out, "input_model_0.cif").write_text("data_model")
        Path(out, "confidence_input_model_0.json").write_text('{"confidence_score": 0.8, "ptm": 0.7}')
        assert "--use_msa_server" not in cmd
        return completed()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    out = server.infer({"polymers": [{"id": "A", "molecule_type": "protein", "sequence": "MKTA"}]})
    assert out["structures"][0]["structure"] == "data_model"
    assert out["confidence_scores"] == [0.8]


def test_diffdock_orders_poses_by_rank(monkeypatch, tmp_path):
    server = load_server("diffdock")
    (tmp_path / "default_inference_args.yaml").write_text("samples_per_complex: 10\ninference_steps: 20\nactual_steps: 19\nfoo: 1\n")
    server.STATE["repo"] = str(tmp_path)
    seen = {}

    def fake_run(cmd, **_):
        seen["config"] = Path(arg(cmd, "--config")).read_text()
        seen["ligand"] = arg(cmd, "--ligand")
        out = Path(arg(cmd, "--out_dir"), "complex_0")
        out.mkdir(parents=True)
        (out / "rank1.sdf").write_text("duplicate-without-score")
        (out / "rank2_confidence-1.20.sdf").write_text("second")
        (out / "rank1_confidence0.35.sdf").write_text("first")
        return completed()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    out = server.infer({"protein": PDB, "ligand": "CCO", "ligand_file_type": "txt", "num_poses": 2, "steps": 10})
    assert out["ligand_positions"] == ["first", "second"]
    assert out["position_confidence"] == [0.35, -1.2]
    assert "samples_per_complex: 2" in seen["config"] and "inference_steps: 10" in seen["config"]
    assert "foo: 1" in seen["config"] and seen["ligand"] == "CCO"


def test_diffdock_rejects_option_like_smiles(tmp_path):
    server = load_server("diffdock")
    server.STATE["repo"] = str(tmp_path)
    (tmp_path / "default_inference_args.yaml").write_text("")
    with pytest.raises(ValueError):
        server.infer({"protein": PDB, "ligand": "--config=/etc/passwd", "ligand_file_type": "txt"})


def test_evo2_passes_generation_parameters():
    server = load_server("evo2")
    calls = {}

    class Fake:
        def generate(self, **kwargs):
            calls.update(kwargs)
            return types.SimpleNamespace(sequences=["GGCC"])

    server.MODEL["model"] = Fake()
    out = server.infer({"sequence": "atg", "num_tokens": "8", "temperature": 0.5, "top_k": 4})
    assert out["sequence"] == "GGCC" and out["sampled_probs"] == []
    assert calls == {"prompt_seqs": ["ATG"], "n_tokens": 8, "temperature": 0.5, "top_k": 4}


def test_esmfold_validates_input():
    server = load_server("esmfold")
    pytest.importorskip("torch")
    with pytest.raises(ValueError):
        server.infer({"sequence": "123"})
