"""Model cards don't duplicate, and the RFdiffusion submission builds the worker payload.

A built-in model whose card already runs (via the in-process runner) must not also get a
"(self-hosted)" custom card when its endpoint is deployed - that was the doubled card users
saw for Boltz-2. RFdiffusion's PDB input and binder parameters must survive submission.
"""
import os

os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

from phonos_app.helpers import model_deploy as dep  # noqa: E402
from phonos_app.helpers.model_catalog import CATALOG_BY_ID  # noqa: E402
from phonos_app.helpers import rfdiffusion_params as rfd  # noqa: E402
from production.config import Config  # noqa: E402

PDB = "HEADER    TEST\nATOM      1  CA  ALA A   1       0.000   0.000   0.000  1.00  0.00\n"


def test_live_builtin_models_do_not_get_a_duplicate_card():
    # These have an active, visible built-in card, so the custom card would be the duplicate.
    for cid in ("boltz2", "diffdock", "proteinmpnn", "evo2", "rfdiffusion", "openfold3", "genmol", "molmim"):
        assert dep.has_live_builtin(CATALOG_BY_ID[cid]) is True, cid
    # Canonical cards for ESMFold/AlphaFold2/Chai-1 are live built-ins too.
    for cid in ("esmfold", "alphafold2", "chai1"):
        assert dep.has_live_builtin(CATALOG_BY_ID[cid]) is True, cid
    # AlphaFold3 has no built-in card, so it keeps its custom card.
    assert dep.has_live_builtin(CATALOG_BY_ID["alphafold3"]) is False


def test_register_custom_model_skips_live_builtins():
    calls = {"created": 0, "deactivated": 0}

    class FakeDB:
        def execute(self, *a, **k):
            return self

        def fetchone(self):
            return None

        def commit(self):
            pass

    import phonos_app.helpers.model_deploy as m

    orig = m._deactivate_custom_model
    m._deactivate_custom_model = lambda db, mid: calls.__setitem__("deactivated", calls["deactivated"] + 1)
    try:
        out = m._register_custom_model(FakeDB(), CATALOG_BY_ID["boltz2"], "http://x/predict", actor_id=1)
    finally:
        m._deactivate_custom_model = orig
    assert out is None
    assert calls["deactivated"] == 1  # a stale duplicate, if any, is retired


def test_live_primary_cards_stay_visible():
    # The live primaries are never hidden; retired siblings stay visible for their old results.
    for mid in ("type-9", "diffdock", "proteinmpnn", "evo2", "type-12", "openfold3", "esmfold", "alphafold2", "chai1"):
        assert mid not in Config.UI_HIDDEN_MODEL_IDS, mid


def test_rfdiffusion_params_from_fetched_pdb():
    params, error = rfd.build_params(
        {"input_pdb_content": PDB, "contigs": "A1-20/0 50-60", "hotspot_res": "a50, A51",
         "diffusion_steps": 30, "num_designs": 4, "noise_scale": 0.5, "partial_T": 10},
        sequence_value="")
    assert error is None
    assert params["input_pdb"] == PDB.strip()
    assert params["hotspot_res"] == ["A50", "A51"]
    assert params["num_designs"] == 4 and params["diffusion_steps"] == 30
    assert params["noise_scale"] == 0.5 and params["partial_T"] == 10


def test_rfdiffusion_params_from_uploaded_file_sequence():
    # When the PDB arrives as the loaded file contents (sequence_value), it is still used.
    params, error = rfd.build_params({"contigs": "100-100"}, sequence_value=PDB)
    assert error is None and params["input_pdb"] == PDB.strip()


def test_rfdiffusion_params_reject_bad_input():
    _, err = rfd.build_params({"contigs": "100"}, sequence_value="")
    assert err and "PDB" in err
    _, err = rfd.build_params({"input_pdb_content": PDB}, sequence_value="")
    assert err and "contig" in err
    _, err = rfd.build_params({"input_pdb_content": "not a pdb", "contigs": "100"}, sequence_value="")
    assert err and "ATOM" in err
    _, err = rfd.build_params(
        {"input_pdb_content": PDB, "contigs": "100", "num_designs": 99}, sequence_value="")
    assert err and "num_designs" in err
