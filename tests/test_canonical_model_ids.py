"""Canonical model ids (esmfold/alphafold2/diffdock/proteinmpnn/chai1) and recipe readiness."""
import base64
import os

os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

from phonos_app.helpers import cloud_pool as cp  # noqa: E402
from phonos_app.helpers import inprocess_runner as ipr  # noqa: E402
from phonos_app.helpers import model_catalog as cat  # noqa: E402
from phonos_app.helpers import model_io  # noqa: E402
from phonos_app.helpers import models  # noqa: E402
from production.config import Config  # noqa: E402


CANONICAL = ("esmfold", "alphafold2", "diffdock", "proteinmpnn", "chai1")
LEGACY = {
    "type-0": "esmfold", "esmfold-re": "esmfold",
    "type-2": "alphafold2", "alphafold2-re": "alphafold2", "alphafold2-re-multimer": "alphafold2",
    "type-3": "diffdock", "diffdock-re": "diffdock",
    "type-4": "proteinmpnn", "proteinmpnn-re": "proteinmpnn",
}


def test_canonical_cards_and_catalog_alignment():
    for mid in CANONICAL:
        model = Config.get_model_definition(mid)
        assert model and model["is_active"] and not model.get("retired"), mid
        entry = cat.CATALOG_BY_ID[mid]
        assert entry["builtin_ids"][0] == mid, mid
        assert os.path.isfile(cat.recipe_dockerfile(mid)), mid
        assert mid in ipr.RUNNERS, mid
        assert ipr.catalog_id(mid) == mid, mid
        assert model_io.MODEL_INPUT_KINDS.get(mid), mid


def test_legacy_ids_are_aliases_not_active_cards():
    for legacy, canonical in LEGACY.items():
        assert models.canonical_model_id(legacy) == canonical, legacy
        assert Config.get_model_definition(canonical) is not None
        definition = Config.get_model_definition(legacy)
        assert definition is None or definition.get("retired"), legacy


def test_chai1_diffdock_and_alphafold2_recipes_are_blackwell_ready():
    for mid in ("esmfold", "alphafold2", "diffdock", "proteinmpnn", "chai1"):
        assert cp.blackwell_ready(mid) is True, mid
    diffdock_recipe = open(cat.recipe_dockerfile("diffdock"), encoding="utf-8").read()
    assert "TORCH_CUDA" in diffdock_recipe
    # torch and its PyG extension wheels must be replaced as a matched set (otherwise the old
    # torch_sparse .so fails to load against the new libtorch ABI on cloud GPUs).
    assert "torch-sparse" in diffdock_recipe and "data.pyg.org" in diffdock_recipe
    diffdock_server = open(os.path.join(os.path.dirname(cat.recipe_dockerfile("diffdock")), "server.py"),
                           encoding="utf-8").read()
    assert "_warmup_sample" in diffdock_server and "examples" in diffdock_server
    assert "TORCH_CUDA" in open(cat.recipe_dockerfile("chai1"), encoding="utf-8").read()
    assert "jax[cuda12]" in open(cat.recipe_dockerfile("alphafold2"), encoding="utf-8").read()


def test_chai1_worker_extracts_structure(monkeypatch):
    from production import chai1_worker as cw

    seen = {}

    def fake_call(payload):
        seen.update(payload)
        return {"structures": [{"structure": "data_model\nATOM 1\n"}], "scores": [{"ptm": 0.9}]}

    monkeypatch.setattr(cw, "call_chai1_api", fake_call)
    out = cw.process_chai1_job({
        "job_id": "chai-job",
        "params": {"sequence": "MKT", "ligand_smiles": "CCO", "num_diffn_timesteps": 50},
        "output_path": "/tmp/chai-job.cif",
    }, "w1")
    assert out["status"] == "success" and seen == {
        "sequence": "MKT", "ligand_smiles": "CCO", "num_diffn_timesteps": 50,
    }
    assert base64.b64decode(out["output_file_content"]).decode() == "data_model\nATOM 1\n"
    assert out["structure_format"] == "cif"


def test_alphafold2_worker_sends_multimer_sequences(monkeypatch):
    from production import alphafold2_re_worker as af2

    seen = {}

    def fake_call(**kwargs):
        seen.update(kwargs)
        return {"pdbs": ["ATOM      1  CA  ALA A   1       0.000   0.000   0.000  1.00 90.00"]}

    monkeypatch.setattr(af2, "call_alphafold2_re_api", fake_call)
    out = af2.process_alphafold2_re_job({
        "job_id": "af2-complex",
        "params": {"chains": [{"sequence": "ACDE"}, {"sequence": "FGHI"}]},
        "output_path": "/tmp/af2-complex.pdb",
    }, "w1")
    assert out["status"] == "success" and seen["sequences"] == ["ACDE", "FGHI"]


def test_diffdock_worker_keeps_smiles_for_self_hosted_endpoint(monkeypatch):
    from production import diffdock_re_worker as dd

    class Resp:
        status_code = 200
        headers = {"Content-Type": "application/json"}
        def json(self): return {"ligand_positions": ["M  END"], "position_confidence": [-0.2]}

    seen = {}
    monkeypatch.setattr(dd, "_key_missing", lambda *a: False)
    monkeypatch.setattr(dd, "_is_nvidia_url", lambda url: False)
    monkeypatch.setattr(dd, "_post_job", lambda url, headers, json, **kw: (seen.update(json), Resp())[1])
    def boom(_s): raise AssertionError("SMILES must not be converted for self-hosted DiffDock")
    monkeypatch.setattr(dd, "smiles_to_sdf", boom)
    out = dd.call_diffdock_re_api("ATOM", "CCO", "smiles", num_poses=2, steps=5)
    assert out["position_confidence"] == [-0.2]
    assert seen["ligand"] == "CCO" and seen["ligand_file_type"] == "smiles"
