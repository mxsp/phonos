"""Model Library: extra catalog entries and options, Hugging Face access, endpoint table, adoption.

    .venv/bin/python -m pytest tests/test_model_library_more.py -q
"""
import os
import types
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from phonos_app.helpers import hf_access  # noqa: E402
from phonos_app.helpers import model_catalog as cat  # noqa: E402
from phonos_app.helpers import model_deploy as dep  # noqa: E402
from phonos_app.helpers import model_location as loc  # noqa: E402
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401


# --------------------------------------------------------------------------- catalog
def test_catalog_has_families_and_unique_ids_and_ports():
    ids = [m["id"] for m in cat.CATALOG]
    assert len(ids) == len(set(ids)) >= 24
    ports = [m["default_port"] for m in cat.CATALOG]
    assert len(ports) == len(set(ports)), "default ports must not collide"
    for m in cat.CATALOG:
        assert m["category"] in cat.CATEGORIES, m["id"]
        assert isinstance(m["options"], list)
    assert cat.CATALOG_BY_ID["esm2"]["deployable"] is True
    assert os.path.isfile(cat.recipe_dockerfile("esm2"))


def test_every_deployable_model_has_a_recipe_and_run_spec():
    for m in cat.CATALOG:
        if m.get("deployable"):
            assert os.path.isfile(cat.recipe_dockerfile(m["id"])), m["id"]
            assert m["id"] in cat.RUN_SPECS, m["id"]


def test_connectable_only_when_phonos_can_route_jobs():
    by = {m["id"]: m for m in cat.public_catalog()}
    assert by["esmfold"]["connectable"] and by["esm2"]["connectable"]
    assert by["foldseek"]["connectable"] and not by["vina"]["connectable"]  # catalog only, nothing to route to


def test_options_validate_and_map_to_env():
    assert cat.validate_options("esmfold", None) == {"PHONOS_ESMFOLD_CHUNK": "64", "PHONOS_ESMFOLD_MAXLEN": "1024"}
    assert cat.validate_options("esmfold", {"chunk_size": "16", "max_length": "300"}) == {
        "PHONOS_ESMFOLD_CHUNK": "16", "PHONOS_ESMFOLD_MAXLEN": "300"}
    assert cat.validate_options("boltz2", {"msa_server": True}) == {"PHONOS_BOLTZ_MSA_SERVER": "1"}
    assert cat.validate_options("boltz2", {})["PHONOS_BOLTZ_MSA_SERVER"] == "0"  # data stays local by default
    assert cat.validate_options("vina", None) == {}  # no options defined


@pytest.mark.parametrize("model, raw, msg", [
    ("esmfold", {"chunk_size": "7"}, "choose one of"),
    ("esmfold", {"max_length": "99999"}, "between"),
    ("esmfold", {"max_length": "abc"}, "enter a number"),
    ("esmfold", {"image": "evil"}, "Unknown option"),
    ("esmfold", ["x"], "object"),
])
def test_options_reject_bad_input(model, raw, msg):
    with pytest.raises(ValueError, match=msg):
        cat.validate_options(model, raw)


# --------------------------------------------------------------------------- Hugging Face
@pytest.fixture(autouse=True)
def fresh_hf_cache():
    hf_access._CACHE.clear()
    yield
    hf_access._CACHE.clear()


def test_hf_status_without_token_marks_gated_models():
    with patch.object(hf_access, "token", return_value=""):
        st = hf_access.status(cat.public_catalog())
    assert st["token"] is False
    assert st["models"]["openfold3"]["state"] == "no-token"
    assert st["models"]["openfold3"]["repo"] == "OpenFold/OpenFold3"


@pytest.mark.parametrize("code, body, state", [
    (200, {}, "granted"),
    (403, {"error": "Access request pending"}, "pending"),
    (403, {"error": "Access denied"}, "denied"),
    (401, {}, "denied"),
    (404, {}, "error"),
    (None, {}, "error"),
])
def test_hf_repo_access_states(code, body, state):
    with patch.object(hf_access, "_get", return_value=(code, body)):
        assert hf_access.repo_access("OpenFold/OpenFold3", "hf_x", fresh=True)["state"] == state


def test_hf_bad_token_reported_once_for_all_models():
    calls = []

    def fake_get(path, tok, timeout=8.0):
        calls.append(path)
        return 401, {}

    with patch.object(hf_access, "token", return_value="hf_bad"), patch.object(hf_access, "_get", fake_get):
        st = hf_access.status(cat.public_catalog(), fresh=True)
    assert st["error"] and st["models"]["openfold3"]["state"] == "error"
    assert calls == ["/api/whoami-v2"]  # no per-repo calls with a rejected token


def test_hf_result_is_cached():
    n = []

    def fake_get(path, tok, timeout=8.0):
        n.append(path)
        return 200, {"name": "me"}

    with patch.object(hf_access, "_get", fake_get):
        hf_access.whoami("hf_tok")
        hf_access.whoami("hf_tok")
        hf_access.whoami("hf_tok", fresh=True)
    assert len(n) == 2


def test_hf_provider_registered_and_token_not_listed_in_clear():
    from phonos_app.helpers.model_providers import PRESET_BY_ID, PROVIDER_ALIASES

    assert PRESET_BY_ID["huggingface"]["env_var"] == "HF_TOKEN"
    assert PROVIDER_ALIASES["hf"] == "huggingface"


def test_gated_deploy_refused_without_token_or_access(monkeypatch):
    gated = {"id": "fakegated", "name": "Fake", "deployable": True, "gpu": "optional", "default_port": 8999, "options": [],
             "hf_gated": {"repo": "org/fake"}}
    monkeypatch.setitem(cat.CATALOG_BY_ID, "fakegated", gated)
    monkeypatch.setitem(dep.CATALOG_BY_ID, "fakegated", gated)
    monkeypatch.setattr(hf_access, "token", lambda db=None: "")
    with pytest.raises(ValueError, match="Hugging Face token"):
        dep.start_deploy(None, None, "fakegated", "local", expose_lan=False, use_gpu=None, port=None, actor_id=1)
    monkeypatch.setattr(hf_access, "token", lambda db=None: "hf_tok")
    monkeypatch.setattr(hf_access, "repo_access", lambda repo, tok, fresh=False: {"state": "denied", "detail": "Accept terms"})
    with pytest.raises(ValueError, match="not granted"):
        dep.start_deploy(None, None, "fakegated", "local", expose_lan=False, use_gpu=None, port=None, actor_id=1)


def test_deploy_rejects_unknown_option_before_anything_runs():
    with pytest.raises(ValueError, match="Unknown option"):
        dep.start_deploy(None, None, "esmfold", "local", expose_lan=False, use_gpu=None, port=None, actor_id=1,
                         options={"privileged": True})


# --------------------------------------------------------------------------- endpoint table
CLOUD = loc.CLOUD_PREFIX


def test_resolve_endpoint_precedence():
    r = loc.resolve_endpoint("type-0", {}, "", env={})
    assert r["source"] == "default" and r["url"] == CLOUD + "/biology/meta/esmfold"
    r = loc.resolve_endpoint("type-0", {}, "http://gpu-box:8000", env={})
    assert r["source"] == "base" and r["url"] == "http://gpu-box:8000/biology/meta/esmfold"
    r = loc.resolve_endpoint("type-0", {"esmfold": "http://127.0.0.1:8101/biology/meta/esmfold"}, "http://gpu-box:8000", env={})
    assert r["source"] == "override" and r["url"].startswith("http://127.0.0.1:8101")  # canonical alias of type-0
    r = loc.resolve_endpoint("type-0", {"type-0": "http://a/x"}, "", env={"ESMFOLD_RE_API_URL": "http://env/x"})
    assert r["source"] == "env" and r["url"] == "http://env/x" and r["source_detail"] == "ESMFOLD_RE_API_URL"
    assert loc.resolve_endpoint("type-5", {}, "", env={}) is None  # pipeline: no single endpoint


def test_split_url_hides_credentials_and_query():
    d = loc.split_url("http://user:pw@gpu-box:8000/biology/x?token=abc")
    assert d == {"origin": "http://gpu-box:8000", "path": "/biology/x", "host": "gpu-box"}


MODELS = [{"id": "type-0", "name": "ESMFold", "is_active": True}, {"id": "type-3", "name": "DiffDock"},
          {"id": "type-5", "name": "Fold+Dock Pipeline"}]


def test_endpoint_table_rows_summary_and_library_link():
    deployments = {"esmfold": {"target": "local", "port": 8101, "status": "running"}}
    t = loc.endpoint_table(MODELS, cat.CATALOG, deployments,
                           overrides={"type-0": "http://127.0.0.1:8101/biology/meta/esmfold"}, base="", env={})
    rows = {r["id"]: r for r in t["rows"]}
    esm = rows["type-0"]
    assert esm["location"]["kind"] == "local-container" and esm["source"] == "override"
    assert esm["host_kind"] == "local" and esm["data_leaves"] is False and esm["needs_key"] is False
    assert esm["library"]["deployed"] is True
    assert esm["library"]["suggested_url"] == "http://127.0.0.1:8101/biology/meta/esmfold"
    dd = rows["type-3"]
    assert dd["location"]["kind"] == "cloud" and dd["data_leaves"] is True and dd["needs_key"] is True
    assert rows["type-5"]["configurable"] is False
    assert t["summary"] == {"local-container": 1, "cloud": 2} and t["leaving"] == 2 and t["base_is_cloud"] is True


def test_endpoint_table_flags_restart_pending(monkeypatch):
    monkeypatch.setattr(loc, "_live_url", lambda spec: CLOUD + "/biology/meta/esmfold")
    t = loc.endpoint_table(MODELS[:1], cat.CATALOG, {}, overrides={"type-0": "http://127.0.0.1:8101/biology/meta/esmfold"},
                           base="", env={})
    row = t["rows"][0]
    assert row["restart_pending"] is True and row["live_url"].startswith(CLOUD)


def test_endpoint_table_workers_win_and_data_stays():
    t = loc.endpoint_table([{"id": "type-3", "name": "DiffDock", "worker_count": 2}], cat.CATALOG, {}, overrides={}, base="", env={})
    row = t["rows"][0]
    assert row["location"]["kind"] == "local-worker" and row["data_leaves"] is False


def test_endpoint_routes_admin_only_and_test_endpoint(flask_app):  # noqa: F811
    assert _client(flask_app, None).get("/api/admin/endpoints").status_code == 401
    assert _client(flask_app, 2).get("/api/admin/endpoints").status_code == 403
    admin = _client(flask_app, 1)
    data = admin.get("/api/admin/endpoints").get_json()
    assert data["status"] == "success" and data["rows"] and "summary" in data
    assert all("override" not in r or r.get("url") for r in data["rows"])
    # Reachability test: loopback server that is not there, and a bad URL.
    with patch.object(dep, "probe_status", return_value=(None, {})):
        r = admin.post("/api/admin/endpoints/test", json={"url": "http://127.0.0.1:9/biology/meta/esmfold"}).get_json()
    assert r["ok"] is False and "No answer" in r["detail"]
    with patch.object(dep, "probe_status", return_value=(200, {"model": "ESMFold"})):
        r = admin.post("/api/admin/endpoints/test", json={"url": "http://127.0.0.1:8101/biology/meta/esmfold"}).get_json()
    assert r["ok"] is True and r["model"] == "ESMFold"
    with patch.object(dep, "probe_status", return_value=(503, {"status": "loading"})):
        r = admin.post("/api/admin/endpoints/test", json={"url": "http://127.0.0.1:8101/x"}).get_json()
    assert r["ok"] is False and r["loading"] is True
    assert admin.post("/api/admin/endpoints/test", json={"url": "ftp://x"}).status_code == 400


def test_model_providers_list_hides_override_urls_from_non_admins(flask_app):  # noqa: F811
    # builtin_models carry an override URL only for admins
    user = _client(flask_app, 2).get("/api/model-providers").get_json()
    assert all(m["override"] is None for m in user["builtin_models"])


# --------------------------------------------------------------------------- adoption of unknown containers
def test_adopt_containers_without_record(monkeypatch):
    saved = {}
    monkeypatch.setattr(dep, "docker_info", lambda host="": {"available": True})
    monkeypatch.setattr(dep, "docker_ps", lambda t: [
        {"name": "phonos-model-esmfold", "model_id": "esmfold", "state": "running", "status": "Up", "host_port": 8101},
        {"name": "phonos-model-nope", "model_id": "not-in-catalog", "state": "running", "status": "Up", "host_port": 8999},
    ])
    monkeypatch.setattr(dep, "_set_json", lambda db, key, val: saved.update({key: val}))
    deps = {}
    assert dep._adopt_containers(None, deps) is True
    d = deps["esmfold"]
    assert d["status"] == "running" and d["port"] == 8101 and d["adopted"] is True
    assert d["url"] == "http://127.0.0.1:8101/biology/meta/esmfold" and "not-in-catalog" not in deps
    assert dep._adopt_containers(None, deps) is False  # already known


def test_adoption_skipped_without_docker(monkeypatch):
    monkeypatch.setattr(dep, "docker_info", lambda host="": {"available": False})
    assert dep._adopt_containers(None, {}) is False


def test_remove_reports_docker_errors_and_keeps_the_record(monkeypatch):
    import types

    saved = []
    monkeypatch.setattr(dep, "list_deployments", lambda db: {"esmfold": {"target": "local", "container": "phonos-model-esmfold"}})
    monkeypatch.setattr(dep, "get_target", lambda db, tid: dict(dep.LOCAL_TARGET))
    monkeypatch.setattr(dep, "_save_deployment", lambda db, mid, data: saved.append((mid, data)))
    monkeypatch.setattr(dep, "stop_using", lambda db, mid: saved.append(("stop_using", mid)))
    monkeypatch.setattr(dep.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
        returncode=1, stdout="", stderr="Error response from daemon: permission denied"))
    with pytest.raises(RuntimeError, match="Could not remove"):
        dep.container_action(None, "esmfold", "remove")
    assert saved == []  # record kept, so the container is not "found running" again as a stranger
    monkeypatch.setattr(dep.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
        returncode=1, stdout="", stderr="Error: No such container: phonos-model-esmfold"))
    assert "Removed" in dep.container_action(None, "esmfold", "remove")  # already gone is fine
    assert ("stop_using", "esmfold") in saved and ("esmfold", None) in saved


def test_hugging_face_hosted_models_link_to_their_repo():
    by = {m["id"]: m for m in cat.public_catalog()}
    for mid in ("esmfold", "esm2", "evo2", "openfold3", "prott5", "chemberta", "dnabert2", "nucleotide-transformer"):
        assert by[mid]["hf_url"].startswith("https://huggingface.co/"), mid
    assert by["openfold3"]["hf_url"].endswith("OpenFold/OpenFold3")


def test_text_option_accepts_urls_only():
    assert cat.validate_options("alphafold2", {"msa_url": "http://host.docker.internal:8120"})["PHONOS_MSA_URL"] == "http://host.docker.internal:8120"
    assert cat.validate_options("alphafold2", {})["PHONOS_MSA_URL"] == ""
    for bad in ("file:///etc/passwd", "http://x y", "javascript:alert(1)"):
        with pytest.raises(ValueError):
            cat.validate_options("alphafold2", {"msa_url": bad})


# What each model container returns (the shape its server.py produces), pushed through the real extraction code
# that turns a custom-model response into a saved file. ``ext`` is the file type Phonos must end up with.
PDB_TEXT = "ATOM      1  N   MET A   1      27.340  24.430   2.614  1.00 92.00           N\nEND\n"
CIF_TEXT = "data_model\nloop_\n_atom_site.group_PDB\n_atom_site.id\nATOM 1\n"
SDF_TEXT = "mol\n  gnina\n\n  1  0  0  0  0  0  0  0  0  0999 V2000\n    0.0000    0.0000    0.0000 C   0  0\nM  END\n$$$$\n"
RESPONSES = {
    "esmfold": ({"pdbs": [PDB_TEXT]}, "pdb"),
    "omegafold": ({"pdbs": [PDB_TEXT]}, "pdb"),
    "alphafold2": ({"pdbs": ["MODEL        1\n" + PDB_TEXT]}, "pdb"),
    "rfdiffusion": ({"pdbs": ["REMARK PDBinfo-LINE    1 design\n" + PDB_TEXT]}, "pdb"),
    "proteinmpnn": ({"mfasta": ">input, score=1.5\nAAAA\n>T=0.1, sample=1\nACDE\n", "scores": [1.5]}, "fasta"),
    "boltz2": ({"structures": [{"structure": CIF_TEXT, "format": "mmcif"}]}, "cif"),
    "bioemu2": ({"model": "bioemu2", "num_samples": 2, "num_passed": 2,
                 "pdbs": ["MODEL        1\n" + PDB_TEXT + "ENDMDL\nMODEL        2\n" + PDB_TEXT + "ENDMDL\n"]}, "pdb"),
    "chai1": ({"structures": [{"structure": CIF_TEXT, "format": "cif"}]}, "cif"),
    "openfold3": ({"structures": [{"structure": CIF_TEXT, "format": "cif"}]}, "cif"),
    "alphafold3": ({"structures": [{"structure": CIF_TEXT, "format": "cif"}]}, "cif"),
    "diffdock": ({"ligand_positions": [SDF_TEXT]}, "sdf"),
    "gnina": ({"sdf": SDF_TEXT + SDF_TEXT, "ligand_positions": [SDF_TEXT], "scores": []}, "sdf"),
    "evo2": ({"sequence": "ACGTACGTACGTACGT", "sampled_probs": []}, "fasta"),
    "esm2": ({"model": "m", "dim": 2, "embeddings": [{"length": 3, "mean": [0.1, 0.2]}]}, "json"),
    "amplify": ({"model": "chandar-lab/AMPLIFY_120M", "mode": "embeddings", "dim": 640,
                 "embeddings": [{"length": 3, "mean": [0.1, 0.2]}]}, "json"),
    "prott5": ({"model": "m", "dim": 2, "embeddings": [{"length": 3, "mean": [0.1, 0.2]}]}, "json"),
    "chemberta": ({"model": "m", "dim": 2, "embeddings": [{"smiles": "CCO", "mean": [0.1, 0.2]}]}, "json"),
    "admet-ai": ({
        "model": "admet-ai",
        "version": "2.0.1",
        "count": 1,
        "molecules": [{
            "name": "aspirin",
            "smiles": "CC(=O)Oc1ccccc1C(=O)O",
            "canonical_smiles": "CC(=O)Oc1ccccc1C(=O)O",
            "summary": {"molecular_weight": 180.159, "QED": 0.5501, "hERG": 0.04},
            "groups": {"Physicochemical": {"molecular_weight": 180.159}, "Toxicity": {"hERG": 0.04}},
            "predictions": {"molecular_weight": 180.159, "hERG": 0.04},
            "drugbank_percentiles": {"molecular_weight": 22.5, "hERG": 12.3},
        }],
    }, "json"),
    "reinvent4": ({
        "model": "reinvent4",
        "mode": "de_novo",
        "prior": "reinvent_pubchem.prior",
        "count": 1,
        "smiles_list": ["CC(=O)Oc1ccccc1C(=O)O"],
        "molecules": [{"smiles": "CC(=O)Oc1ccccc1C(=O)O", "nll": 12.3, "mw": 180.16, "qed": 0.55}],
    }, "json"),
    "dnabert2": ({"model": "m", "dim": 2, "embeddings": [{"length": 4, "mean": [0.1, 0.2]}]}, "json"),
    "nucleotide-transformer": ({"model": "m", "dim": 2, "embeddings": [{"length": 4, "mean": [0.1, 0.2]}]}, "json"),
    "segmentnt": ({"model": "segment_nt", "length": 4, "padded_nt": 20, "features": ["exon"], "threshold": 0.5,
                   "min_length": 1, "segment_count": 1,
                   "segments": [{"feature": "exon", "start": 2, "end": 3, "length": 2, "score": 0.9, "max_score": 0.95}],
                   "tracks": {"exon": [0.1, 0.9, 0.95, 0.2]}}, "json"),
    "p2rank": ({"pockets": [{"rank": 1, "score": 9.0, "probability": 0.8, "center": [1, 2, 3], "residues": ["A_1"]}]}, "json"),
    "foldseek": ({"database": "pdb", "hits": [{"target": "1abc_A", "identity": 0.9, "length": 50, "evalue": 1e-9, "bits": 99.0}]}, "json"),
    "ligandmpnn": ({"mfasta": ">input, T=0.1\nAAAA\n>input, id=1, overall_confidence=0.4\nACDE\n", "scores": [0.4],
                    "model_type": "ligand_mpnn"}, "fasta"),
    "thermompnn": ({
        "model": "thermompnn",
        "checkpoint": "thermoMPNN_default.pt",
        "chain": "A",
        "mode": "ssm",
        "units": "kcal/mol",
        "ddg_sign_convention": "negative_is_stabilizing",
        "sequence_length": 3,
        "wildtype_sequence": "AKG",
        "num_mutations_scored": 57,
        "top_stabilizing": [{"rank": 1, "mutation": "A1V", "ddg": -1.2, "sequence": "VKG"}],
        "per_position": [{"pdb_resnum": "1", "seq_index": 0, "wildtype": "A", "best_mutation": "A1V", "best_ddg": -1.2, "ddg_by_aa": {"V": -1.2}}],
    }, "json"),
    "prostt5": ({"mode": "aa2fold", "three_di": "dvvlq", "length": 5}, "json"),
    "protgpt2": ({"sequences": ["MGEAAKL"], "mfasta": ">protgpt2_1\nMGEAAKL\n", "model": "nferruz/ProtGPT2"}, "fasta"),
    "cellgemma": ({"up_genes": ["CDKN1A"], "down_genes": ["MYC"], "raw_output": "+CDKN1A -MYC", "dataset": "tahoe",
                   "changes": [{"gene": "MYC", "baseline": 3.2, "predicted": 1.9, "lfc": -1.3, "direction": "down"}],
                   "model": "google/cellgemma-e4b", "decoded": True}, "json"),
    "alphagenome": ({
        "status": "success",
        "model": "alphagenome",
        "backend": "self_hosted_container",
        "mode": "sequence",
        "organism": "HOMO_SAPIENS",
        "sequence_length": 16384,
        "requested_outputs": ["RNA_SEQ", "DNASE"],
        "tracks": {
            "RNA_SEQ": {"shape": [16384, 2], "num_positions": 16384, "num_tracks": 2, "resolution": 1, "tracks_returned": 1, "tracks": [{"track_index": 0, "min": 0.0, "max": 1.2, "mean": 0.25}]},
        },
    }, "json"),
}


def test_every_deployable_model_output_becomes_the_right_file():
    from phonos_app.helpers.custom_endpoint_runner import _detect_bio_payload, _extract_dot_path

    deployable = {m["id"] for m in cat.CATALOG if m.get("deployable") or m.get("containers")}
    assert deployable == set(RESPONSES), sorted(deployable ^ set(RESPONSES))  # a new model needs a sample here
    for mid, (body, ext) in RESPONSES.items():
        spec = cat.RUN_SPECS[mid]
        extracted = _extract_dot_path(body, spec["result_path"]) if spec["result_path"] else body
        content, got = _detect_bio_payload(extracted, preferred_ext=spec["output"])
        assert got == ext == spec["output"], (mid, got, ext)
        assert content and content.strip(), mid
        if ext == "fasta":
            assert content.lstrip().startswith(">"), mid  # a FASTA file needs its header line
        if ext in ("pdb", "cif", "sdf"):
            assert isinstance(extracted, str), mid  # a file, not JSON text


UI_TYPES = {"sequence", "smiles", "file", "number", "text", "textarea", "select", "boolean"}


def test_input_forms_use_known_types_and_match_the_containers():
    models_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy", "models")
    for mid, spec in cat.RUN_SPECS.items():
        names = [f["name"] for f in spec["schema"]]
        assert len(names) == len(set(names)), mid
        server = os.path.join(models_dir, mid, "server.py")
        for f in spec["schema"]:
            assert f["type"] in UI_TYPES, (mid, f["name"], f["type"])
            assert f.get("label"), (mid, f["name"])
            if f["type"] == "number" and "min" in f:
                assert f["min"] <= float(f["default"]) <= f["max"], (mid, f["name"])  # defaults inside their own limits
            if f["type"] == "file":
                assert f.get("extensions"), (mid, f["name"])
            if os.path.isfile(server):  # the container must actually read this field
                assert f'"{f["name"]}"' in open(server).read() or f"'{f['name']}'" in open(server).read(), (mid, f["name"])
        if spec["schema"] and mid in ("esmfold", "esm2", "omegafold", "alphafold2", "prott5", "boltz2", "chai1", "openfold3"):
            assert spec["schema"][0]["type"] == "sequence" and spec["schema"][0]["required"], mid


def test_plain_sequence_strips_fasta_and_takes_the_first_record():
    from phonos_app.helpers.custom_endpoint_runner import plain_sequence

    assert plain_sequence(">a\nMKT\nAYI\n>b\nGGG") == "MKTAYI"
    assert plain_sequence("  mkt ay\n") == "mkt ay"
    assert plain_sequence("") == ""


class _Rows:
    def __init__(self, rows): self.rows = rows
    def execute(self, sql, params):
        self.params = params
        row = self.rows.get((params[0], params[1]))
        return types.SimpleNamespace(fetchone=lambda: row)


def test_file_inputs_resolve_inside_the_project_only(tmp_path):
    from phonos_app.helpers.custom_endpoint_runner import resolve_file_inputs

    pdb = tmp_path / "a.pdb"
    pdb.write_text("ATOM      1  N   MET A   1\n")
    db = _Rows({(7, 3): {"name": "a.pdb", "path": str(pdb), "size": 10}})
    model = {"input_schema": [{"name": "protein", "type": "file", "label": "Protein"},
                              {"name": "sequence", "type": "sequence"}, {"name": "n", "type": "number"}]}
    out = resolve_file_inputs(db, model, {"protein": 7, "sequence": ">q\nMKT", "n": 5}, 3)
    assert out == {"protein": "ATOM      1  N   MET A   1\n", "sequence": "MKT", "n": 5}
    assert resolve_file_inputs(db, model, {"protein": None}, 3) == {"protein": None}
    with pytest.raises(ValueError, match="not part of this project"):
        resolve_file_inputs(db, model, {"protein": 7}, 99)  # same id, other project
    with pytest.raises(ValueError, match="choose a file"):
        resolve_file_inputs(db, model, {"protein": "abc"}, 3)
    big = tmp_path / "big.pdb"
    big.write_bytes(b"A" * (5 * 1024 * 1024 + 1))
    db2 = _Rows({(8, 3): {"name": "big.pdb", "path": str(big), "size": 1}})
    with pytest.raises(ValueError, match="larger than"):
        resolve_file_inputs(db2, model, {"protein": 8}, 3)


def _remove_env(monkeypatch, runner):
    saved = []
    monkeypatch.setattr(dep, "list_deployments", lambda db: {"esm2": {"target": "local", "container": "phonos-model-esm2"}})
    monkeypatch.setattr(dep, "get_target", lambda db, tid: dict(dep.LOCAL_TARGET))
    monkeypatch.setattr(dep, "_save_deployment", lambda db, mid, data: saved.append((mid, data)))
    monkeypatch.setattr(dep, "stop_using", lambda db, mid: None)
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return runner(cmd)

    monkeypatch.setattr(dep.subprocess, "run", run)
    return calls, saved


def test_removing_a_model_deletes_its_weights_volume(monkeypatch):
    ok = types.SimpleNamespace(returncode=0, stdout="", stderr="")
    calls, saved = _remove_env(monkeypatch, lambda cmd: ok)
    msg = dep.container_action(None, "esm2", "remove")
    assert calls[-1][-3:] == ["volume", "rm", "phonos-model-esm2-cache"]
    assert calls[0][-3:] == ["rm", "-f", "phonos-model-esm2"]  # the container goes first, then its volume
    assert "weights deleted" in msg and ("esm2", None) in saved


# --------------------------------------------------------------------------- remove while deploying
def _deploy_job(monkeypatch, model_id="esm2", state="running"):
    jid = "job-" + model_id
    monkeypatch.setitem(dep._JOBS, jid, {"id": jid, "model_id": model_id, "target": "local", "port": 8101,
                                         "state": state, "step": "Building", "log": [], "started_at": "", "url": None})
    return jid


def test_removing_a_model_cancels_its_running_deploy_even_without_a_record(monkeypatch):
    ok = types.SimpleNamespace(returncode=0, stdout="", stderr="")
    calls, saved = _remove_env(monkeypatch, lambda cmd: ok)
    monkeypatch.setattr(dep, "list_deployments", lambda db: {})  # first deploy: no record yet
    jid = _deploy_job(monkeypatch)
    proc = types.SimpleNamespace(killed=False)
    proc.kill = lambda: setattr(proc, "killed", True)
    monkeypatch.setitem(dep._PROCS, jid, proc)
    msg = dep.container_action(None, "esm2", "remove")
    assert dep._JOBS[jid]["cancelled"] is True and proc.killed  # the docker build is stopped
    assert calls[0][-3:] == ["rm", "-f", "phonos-model-esm2"] and ("esm2", None) in saved
    assert "cancelled" in msg


def test_remove_without_record_or_job_still_says_not_deployed(monkeypatch):
    monkeypatch.setattr(dep, "list_deployments", lambda db: {})
    with pytest.raises(ValueError, match="not deployed"):
        dep.container_action(None, "esm2", "remove")


def _run_deploy_env(monkeypatch, *, on_build=None, on_probe=None):
    from phonos_app.helpers import resource_guard

    jid = _deploy_job(monkeypatch, state="queued")
    monkeypatch.setattr(dep, "target_docker_info", lambda t: {"available": True, "gpu_runtime": False, "cpus": 4,
                                                              "ram_gb": 16, "mem_total": 16 << 30,
                                                              "server_version": "test"})
    monkeypatch.setattr(dep, "committed_memory", lambda t, exclude="": 0)
    monkeypatch.setattr(resource_guard, "plan_memory", lambda *a, **k: {"limit": 4 << 30})
    monkeypatch.setattr(resource_guard, "docker_run_args", lambda plan, autostart=False: ["--restart", "no"])
    monkeypatch.setattr(dep.time, "sleep", lambda s: None)
    monkeypatch.setattr(dep, "_docker_inspect", lambda t, n: None)
    monkeypatch.setattr(dep, "_tail_container_logs", lambda *a, **k: "")
    monkeypatch.setattr(dep, "probe_status", lambda base, timeout=3: (on_probe and on_probe()) or (None, {}))
    saved, popen_cmds, run_cmds = [], [], []
    monkeypatch.setattr(dep, "_save_deployment", lambda db, mid, data: saved.append((mid, data)))
    monkeypatch.setattr(dep, "_set_override", lambda *a: saved.append(("override",)))
    monkeypatch.setattr(dep.subprocess, "run", lambda cmd, **kw: run_cmds.append(cmd) or types.SimpleNamespace(
        returncode=0, stdout="", stderr=""))

    class Proc:
        def __init__(self, cmd, **kw):
            popen_cmds.append(cmd)
            self.is_build = "build" in cmd

            def lines():
                if self.is_build and on_build:
                    on_build()  # the admin removes the model while the image builds
                yield "step\n"
            self.stdout = lines()

        def wait(self):
            return -9 if dep._cancelled(jid) else 0

        def kill(self):
            pass

    monkeypatch.setattr(dep.subprocess, "Popen", Proc)
    return jid, saved, popen_cmds, run_cmds


def test_model_removed_during_build_is_never_created_afterwards(monkeypatch):
    jid, saved, popen_cmds, run_cmds = _run_deploy_env(monkeypatch, on_build=lambda: dep.cancel_deploy("esm2"))
    dep._run_deploy(None, jid, cat.CATALOG_BY_ID["esm2"], dict(dep.LOCAL_TARGET), False, False, 8101, 1)
    assert not any("run" in cmd for cmd in popen_cmds)  # no "docker run" after the removal
    assert saved == []  # no deployment record (not even "failed") comes back
    assert dep._JOBS[jid]["step"] == "Cancelled" and dep._JOBS[jid]["state"] == "failed"
    assert run_cmds and run_cmds[-1][-3:] == ["rm", "-f", "phonos-model-esm2"]


def test_model_removed_while_warming_up_is_not_recorded(monkeypatch):
    def remove_now():
        dep.cancel_deploy("esm2")
        return None

    jid, saved, popen_cmds, run_cmds = _run_deploy_env(monkeypatch, on_probe=remove_now)
    dep._run_deploy(None, jid, cat.CATALOG_BY_ID["esm2"], dict(dep.LOCAL_TARGET), False, False, 8101, 1)
    assert any("run" in cmd for cmd in popen_cmds)  # it had been started
    assert saved == [] and dep._JOBS[jid]["step"] == "Cancelled"
    assert run_cmds[-1][-3:] == ["rm", "-f", "phonos-model-esm2"]  # and is taken away again
    assert dep.active_job_for("esm2") is None


def test_keep_cache_leaves_the_volume(monkeypatch):
    ok = types.SimpleNamespace(returncode=0, stdout="", stderr="")
    calls, _ = _remove_env(monkeypatch, lambda cmd: ok)
    msg = dep.container_action(None, "esm2", "remove", keep_cache=True)
    assert not any("volume" in c for c in calls) and "weights" not in msg


def test_volume_problems_never_fail_the_removal(monkeypatch):
    def runner(cmd):
        if "volume" in cmd:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="Error: volume is in use - [abc123]")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    _, saved = _remove_env(monkeypatch, runner)
    msg = dep.container_action(None, "esm2", "remove")
    assert "could not be deleted" in msg and "in use" in msg and ("esm2", None) in saved  # still removed
    _remove_env(monkeypatch, lambda cmd: types.SimpleNamespace(
        returncode=1 if "volume" in cmd else 0, stdout="", stderr="Error: No such volume: x"))
    assert "No weights cache was left" in dep.container_action(None, "esm2", "remove")


def test_reconcile_recovers_failed_record_when_container_running(monkeypatch):
    import sqlite3
    from phonos_app.helpers.database import SQLiteCompatCursor

    class _MemDb:
        def __init__(self):
            self.conn = sqlite3.connect(":memory:")
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("CREATE TABLE lab_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT, updated_at TEXT)")

        def execute(self, q, p=None):
            return SQLiteCompatCursor(self.conn.cursor()).execute(q, p)

        def commit(self):
            self.conn.commit()

    db = _MemDb()
    dep._save_deployment(db, "dnabert2", {
        "target": "local", "port": 8125, "status": "failed",
        "error": "old error", "container": "phonos-model-dnabert2",
    })
    monkeypatch.setattr(dep.shutil, "which", lambda _n: "/usr/bin/docker")
    monkeypatch.setattr(dep, "docker_info", lambda _h="": {"available": True})
    monkeypatch.setattr(dep, "docker_ps", lambda _t: [
        {"name": "phonos-model-dnabert2", "model_id": "dnabert2", "state": "running", "status": "Up 2 minutes", "host_port": 8125},
    ])
    merged = dep.reconcile_deployments(db)
    assert merged["dnabert2"]["status"] == "running"
    assert merged["dnabert2"]["error"] == ""
    assert merged["dnabert2"]["url"] == "http://127.0.0.1:8125/biology/magics/dnabert2/embeddings"


def test_use_library_only_model_tracks_active_url_without_restart(flask_app):  # noqa: F811
    admin = _client(flask_app, 1)
    r_use = admin.post("/api/admin/models/dnabert2/use", json={"base_url": "http://127.0.0.1:8125"})
    assert r_use.status_code == 200
    body = r_use.get_json()
    assert body["restart_required"] is False
    assert body["url"] == "http://127.0.0.1:8125/biology/magics/dnabert2/embeddings"

    listing = admin.get("/api/admin/models").get_json()["models"]
    row = next(m for m in listing if m["id"] == "dnabert2")
    assert row["has_builtin"] is False
    assert row["active_url"] == "http://127.0.0.1:8125/biology/magics/dnabert2/embeddings"

    r_unuse = admin.post("/api/admin/models/dnabert2/unuse")
    assert r_unuse.status_code == 200 and r_unuse.get_json()["restart_required"] is False
    listing2 = admin.get("/api/admin/models").get_json()["models"]
    row2 = next(m for m in listing2 if m["id"] == "dnabert2")
    assert row2["active_url"] is None


def test_available_models_prioritises_self_hosted_over_nim(flask_app):  # noqa: F811
    admin = _client(flask_app, 1)
    # Point openfold3 to a local container override
    with flask_app.app_context():
        from phonos_app.helpers.database import get_db
        from phonos_app.helpers.model_providers import ensure_provider_schema

        db = get_db()
        ensure_provider_schema(db)
        db.execute("DELETE FROM phonos_model_endpoint_overrides")
        db.execute(
            "INSERT INTO phonos_model_endpoint_overrides (model_id, endpoint_url, provider_id) VALUES (%s, %s, %s)",
            ("openfold3", "http://127.0.0.1:8102/biology/openfold/openfold3/predict", "self-hosted"),
        )
        db.commit()

    resp = admin.get("/api/available_models")
    assert resp.status_code == 200
    models = resp.get_json()
    active_ids = [m["id"] for m in models if m.get("is_active") and not m.get("retired")]
    assert active_ids[0] == "openfold3"
    of3 = next(m for m in models if m["id"] == "openfold3")
    assert of3["runs_on"]["kind"] == "local-container"


def test_batch_sequences_input_turns_multiline_string_into_list():
    from phonos_app.helpers.custom_endpoint_runner import resolve_file_inputs

    model = {"input_schema": [{"name": "sequence", "type": "sequence"}, {"name": "sequences", "type": "textarea"}]}
    out = resolve_file_inputs(None, model, {"sequence": "ATGG", "sequences": ">a\nATGGCGT\nTTAGCA\n"}, 1)
    assert out["sequence"] == "ATGG"
    assert out["sequences"] == ["ATGGCGT", "TTAGCA"]


# --------------------------------------------------------------------------- bug hunt: deployment and routing
def test_options_survive_odd_input():
    # "inf" used to raise OverflowError (HTTP 500) instead of the "enter a number" message.
    with pytest.raises(ValueError, match="enter a number"):
        cat.validate_options("esmfold", {"max_length": "inf"})
    with pytest.raises(ValueError, match="enter a number"):
        cat.validate_options("esmfold", {"max_length": "nan"})
    # Checkbox values arrive as booleans or as strings from forms and scripts.
    for on in (True, "1", "true", "True", " ON ", "yes"):
        assert cat.validate_options("boltz2", {"msa_server": on}) == {"PHONOS_BOLTZ_MSA_SERVER": "1"}, on
    for off in (False, "0", "false", "False", "", None, "off"):
        assert cat.validate_options("boltz2", {"msa_server": off}) == {"PHONOS_BOLTZ_MSA_SERVER": "0"}, off


def test_nvidia_host_must_be_nvidia_dot_com_itself():
    assert loc._host_kind("https://health.api.nvidia.com/v1/x") == "nvidia"
    assert loc._host_kind("https://nvidia.com/x") == "nvidia"
    for lookalike in ("https://evilnvidia.com/x", "https://nvidia.com.evil.example/x", "https://notnvidia.com/x"):
        assert loc._host_kind(lookalike) == "remote", lookalike


def test_stuck_silent_build_is_killed_at_the_timeout(monkeypatch):
    # The old check ran only when the process printed a line, so a silent hang waited forever.
    import time

    job = "silent-hang"
    dep._JOBS[job] = {"id": job, "model_id": "esmfold", "state": "running", "log": []}
    started = time.monotonic()
    code = dep._stream(job, [sys.executable, "-c", "import time; time.sleep(60)"], timeout=1)
    assert code == 124 and time.monotonic() - started < 30
    assert any("Timed out" in line for line in dep._JOBS[job]["log"])
    assert dep._stream(job, [sys.executable, "-c", "print('hello')"], timeout=30) == 0
    assert any("hello" in line for line in dep._JOBS[job]["log"])
    dep._JOBS.pop(job)


class _SettingsDb:
    """lab_settings in memory, enough for the deployment records."""

    def __init__(self):
        import sqlite3

        from phonos_app.helpers.database import SQLiteCompatCursor

        self._cursor = SQLiteCompatCursor
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("CREATE TABLE lab_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT, updated_at TEXT)")

    def execute(self, q, p=None):
        return self._cursor(self.conn.cursor()).execute(q, p)

    def commit(self):
        self.conn.commit()


def test_reconcile_does_not_overwrite_a_deployment_saved_meanwhile(monkeypatch):
    db = _SettingsDb()
    dep._save_deployment(db, "dnabert2", {"target": "local", "port": 8125, "status": "running",
                                          "container": "phonos-model-dnabert2"})
    dep._save_deployment(db, "esm2", {"target": "local", "port": 8113, "status": "running",
                                      "container": "phonos-model-esm2"})
    monkeypatch.setattr(dep.shutil, "which", lambda _n: "/usr/bin/docker")
    monkeypatch.setattr(dep, "docker_info", lambda _h="": {"available": True})

    def slow_ps(_target):
        # While Docker is being asked, a deploy of another model finishes and esm2 is removed.
        dep._save_deployment(db, "chemberta", {"target": "local", "port": 8131, "status": "running",
                                               "container": "phonos-model-chemberta"})
        dep._save_deployment(db, "esm2", None)
        return [{"name": "phonos-model-dnabert2", "model_id": "dnabert2", "state": "exited", "status": "Exited (0)",
                 "host_port": 8125}]

    monkeypatch.setattr(dep, "docker_ps", slow_ps)
    merged = dep.reconcile_deployments(db)
    assert merged["dnabert2"]["status"] == "stopped"
    saved = dep.list_deployments(db)
    assert saved["dnabert2"]["status"] == "stopped"  # the reconciled state is stored
    assert saved["chemberta"]["status"] == "running"  # the record saved during the reconcile survives
    assert "esm2" not in saved  # and the removed one is not resurrected


def test_save_deployment_ignores_a_caller_supplied_updated_at():
    db = _SettingsDb()
    dep._save_deployment(db, "esm2", {"status": "running", "updated_at": "1999-01-01"})  # used to raise TypeError
    assert dep.list_deployments(db)["esm2"]["updated_at"] != "1999-01-01"


def test_deployment_for_builtin_follows_catalog_aliases(monkeypatch):
    monkeypatch.setattr(dep, "CATALOG", [{"id": "esmfold", "builtin_ids": ["esmfold", "type-0"]}])
    db = _SettingsDb()
    dep._save_deployment(db, "cellgemma", {"status": "running"})
    dep._save_deployment(db, "esmfold", {"status": "missing"})
    assert dep.deployment_for_builtin(db, "cellgemma")["status"] == "running"
    assert dep.deployment_for_builtin(db, "type-0")["status"] == "missing"
    assert dep.deployment_for_builtin(db, "not-a-model") is None


def test_deployment_running_requires_a_running_untouched_record():
    assert dep.deployment_running({"status": "running"})
    assert not dep.deployment_running({"status": "missing"})
    assert not dep.deployment_running({"status": "failed"})
    assert not dep.deployment_running({"status": "running", "target_unreachable": True})
    assert not dep.deployment_running(None)


def test_has_configured_endpoint_detects_overrides_and_self_hosted_env():
    assert not loc.has_configured_endpoint("cellgemma", overrides={}, nim_base="", env={})
    assert loc.has_configured_endpoint("cellgemma", overrides={"cellgemma": "http://127.0.0.1:8119/x"},
                                       nim_base="", env={})
    assert loc.has_configured_endpoint("cellgemma", overrides={}, nim_base="",
                                       env={"CELLGEMMA_API_URL": "http://127.0.0.1:8119"})
    # NVIDIA's default URL is not an explicit endpoint; an alias override is.
    assert not loc.has_configured_endpoint("type-9", overrides={}, nim_base="", env={})
    assert loc.has_configured_endpoint("type-9", overrides={"boltz2-enhanced": "http://127.0.0.1:8103/x"},
                                       nim_base="", env={})


def test_apply_runtime_status_marks_self_hosted_model_offline_without_backend(monkeypatch):
    from phonos_app.helpers import worker_runtime

    monkeypatch.setattr(worker_runtime, "collect_model_runtime_status", lambda models: {
        "cellgemma": {"worker_count": 0, "active_jobs": 0, "queue_depth": 0, "status": "offline",
                      "runtime_available": False, "nim_available": True, "self_hosted_backend": False}})
    out = worker_runtime.apply_runtime_status_to_models(
        [{"id": "cellgemma", "is_active": True, "available": True}])[0]
    assert out["is_active"] is False and out["available"] is False
    assert "self-hosted" in out["offline_reason"].lower()


def test_workers_report_self_hosted_model_offline_without_a_deployment(flask_app, monkeypatch):  # noqa: F811
    from config import Config
    from phonos_app.helpers import get_db
    from phonos_app.helpers.lab_accounts import set_lab_setting
    from phonos_app.helpers.model_providers import ensure_provider_schema
    from phonos_app.routes import api_admin

    monkeypatch.delenv("CELLGEMMA_API_URL", raising=False)
    monkeypatch.delenv("PHONOS_CELLGEMMA_URL", raising=False)
    monkeypatch.setattr(api_admin, "collect_model_runtime_status", lambda models: {
        str(m.get("id")): {"worker_count": 0, "active_jobs": 0, "queue_depth": 0,
                           "avg_uptime_seconds": 0.0, "uptime_seconds_max": 0.0, "usage_ratio": None}
        for m in models})
    cellgemma = dict(Config.get_model_definition("cellgemma"))
    with flask_app.app_context():
        db = get_db()
        ensure_provider_schema(db)
        db.execute("DELETE FROM phonos_model_endpoint_overrides")
        set_lab_setting(db, "model_deployments", "{}")
        db.commit()
        entries, _ = api_admin._build_worker_model_entries(db, [cellgemma])
        entry = entries[0]
        assert entry["ready"] is False and entry["status"] == "offline"
        assert entry["execution_mode"] == "remote_endpoint"

        dep._save_deployment(db, "cellgemma", {"target": "local", "status": "running", "port": 8119})
        entries, _ = api_admin._build_worker_model_entries(db, [cellgemma])
        entry = entries[0]
        assert entry["ready"] is True and entry["status"] == "online"


def test_workers_report_a_stopped_deployment_as_offline(flask_app, monkeypatch):  # noqa: F811
    from config import Config
    from phonos_app.helpers import get_db
    from phonos_app.helpers.model_providers import ensure_provider_schema
    from phonos_app.routes import api_admin

    monkeypatch.delenv("CELLGEMMA_API_URL", raising=False)
    monkeypatch.delenv("PHONOS_CELLGEMMA_URL", raising=False)
    monkeypatch.setattr(api_admin, "collect_model_runtime_status", lambda models: {
        str(m.get("id")): {"worker_count": 0, "active_jobs": 0, "queue_depth": 0,
                           "avg_uptime_seconds": 0.0, "uptime_seconds_max": 0.0, "usage_ratio": None}
        for m in models})
    cellgemma = dict(Config.get_model_definition("cellgemma"))
    with flask_app.app_context():
        db = get_db()
        ensure_provider_schema(db)
        db.execute("DELETE FROM phonos_model_endpoint_overrides")
        dep._save_deployment(db, "cellgemma", {"target": "local", "status": "missing", "port": 8119})
        entries, _ = api_admin._build_worker_model_entries(db, [cellgemma])
        entry = entries[0]
        assert entry["ready"] is False and entry["status"] == "offline"


def test_concurrent_deploys_do_not_lose_each_others_record():
    import threading

    db = _SettingsDb()
    ids = [m["id"] for m in cat.CATALOG][:12]
    threads = [threading.Thread(target=dep._save_deployment, args=(db, mid, {"status": "running", "port": 9000 + i}))
               for i, mid in enumerate(ids)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert set(dep.list_deployments(db)) == set(ids)


def test_adopted_container_keeps_its_lan_exposure(monkeypatch):
    rows = [{"name": "phonos-model-esmfold", "model_id": "esmfold", "state": "running", "status": "Up",
             "host_port": 8101, "lan": True},
            {"name": "phonos-model-proteinmpnn", "model_id": "proteinmpnn", "state": "running", "status": "Up",
             "host_port": 8102, "lan": False}]
    monkeypatch.setattr(dep, "docker_info", lambda host="": {"available": True})
    monkeypatch.setattr(dep, "docker_ps", lambda t: rows)
    monkeypatch.setattr(dep, "_set_json", lambda db, key, val: None)
    deps = {}
    assert dep._adopt_containers(None, deps) is True
    assert deps["esmfold"]["expose_lan"] is True and deps["proteinmpnn"]["expose_lan"] is False


def test_docker_ps_reports_whether_a_port_is_published_on_all_interfaces(monkeypatch):
    import json
    import types

    def row(name, ports):
        return json.dumps({"Names": name, "Labels": "phonos.model=esmfold", "State": "running", "Status": "Up",
                           "Ports": ports})

    out = "\n".join([row("a", "0.0.0.0:8101->8000/tcp, [::]:8101->8000/tcp"), row("b", "127.0.0.1:8102->8000/tcp")])
    monkeypatch.setattr(dep.shutil, "which", lambda _n: "/usr/bin/docker")
    monkeypatch.setattr(dep.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=out, stderr=""))
    a, b = dep.docker_ps(dict(dep.LOCAL_TARGET))
    assert (a["host_port"], a["lan"]) == (8101, True) and (b["host_port"], b["lan"]) == (8102, False)


def test_one_malformed_heartbeat_does_not_hide_a_live_worker():
    import json
    import time

    from phonos_app.helpers import inprocess_runner as ipr

    class FakeRedis:
        def hgetall(self, _key):
            return {b"w0": b"not json", b"w1": json.dumps({"type": "type-9", "last_seen": "yesterday"}).encode(),
                    b"w2": json.dumps({"type": "type-9", "last_seen": time.time()}).encode()}

    assert ipr.has_live_worker("type-9", FakeRedis()) is True
    assert ipr.has_live_worker("evo2", FakeRedis()) is False


def test_self_hosted_endpoints_get_long_read_timeouts(monkeypatch):
    from production import nim_endpoints as nim

    monkeypatch.delenv("PHONOS_SELFHOSTED_READ_TIMEOUT", raising=False)
    cloud = "https://health.api.nvidia.com/v1/biology/mit/boltz2/predict"
    assert nim.post_read_timeout(cloud, 300) == 300  # NVIDIA answers 202 quickly; the worker polls
    for own in ("http://127.0.0.1:8103/biology/mit/boltz2/predict", "http://gpu-box:8000/x", "http://lab.example/x"):
        assert nim.post_read_timeout(own, 300) == nim.SELF_HOSTED_READ_TIMEOUT >= 3600, own
    monkeypatch.setenv("PHONOS_SELFHOSTED_READ_TIMEOUT", "7200")
    assert nim.post_read_timeout("http://127.0.0.1:8103/x", 300) == 7200
    monkeypatch.setenv("PHONOS_SELFHOSTED_READ_TIMEOUT", "10")
    assert nim.post_read_timeout("http://127.0.0.1:8103/x", 300) == 300  # never shorter than the cloud value
    for junk in ("abc", "nan", "inf", "-5"):
        monkeypatch.setenv("PHONOS_SELFHOSTED_READ_TIMEOUT", junk)
        assert nim.post_read_timeout("http://127.0.0.1:8103/x", 300) == nim.SELF_HOSTED_READ_TIMEOUT, junk


def test_every_worker_that_posts_to_a_model_endpoint_uses_the_self_hosted_timeout():
    root = os.path.join(os.path.dirname(__file__), "..", "production")
    for name in ("esmfold_re", "proteinmpnn_re", "alphafold2_re", "alphafold2_re_multimer", "diffdock_re",
                 "boltz2_enhanced", "boltz2", "evo2", "openfold3"):
        with open(os.path.join(root, f"{name}_worker.py"), encoding="utf-8") as fh:
            text = fh.read()
        # directly, or through nim_endpoints.post_job (its timeout is checked in test_nim_hosted_post.py)
        assert "_read_timeout(NVIDIA_" in text or "_post_job(\n" in text, name


def test_custom_job_timeout_covers_the_slow_library_models():
    from phonos_app.helpers.custom_endpoint_runner import MAX_JOB_TIMEOUT_S, _job_timeout_s

    assert _job_timeout_s({}) == 540 and _job_timeout_s({"estimated_runtime_seconds": None}) == 540
    assert _job_timeout_s({"estimated_runtime_seconds": "junk"}) == 540
    assert _job_timeout_s({"estimated_runtime_seconds": 1}) == 30
    for mid in ("alphafold3", "openfold3", "alphafold2"):
        spec = cat.RUN_SPECS[mid]
        assert _job_timeout_s({"estimated_runtime_seconds": spec["runtime_s"]}) > spec["runtime_s"], mid
    assert _job_timeout_s({"estimated_runtime_seconds": 10 ** 9}) == MAX_JOB_TIMEOUT_S


def test_new_library_models_are_wired_end_to_end():
    for mid, category, port in (("ligandmpnn", "design", 8114), ("protgpt2", "design", 8118), ("prostt5", "embeddings", 8116)):
        m = cat.CATALOG_BY_ID[mid]
        assert m["deployable"] and m["category"] == category and m["default_port"] == port, mid
        assert os.path.isfile(cat.recipe_dockerfile(mid)) and mid in cat.RUN_SPECS, mid
        assert m["commercial_use"] == "yes" and m["links"]["paper"].startswith("https://doi.org/"), mid
        # no builtin card to duplicate, so Phonos registers a runnable custom card for it
        assert m["builtin_ids"] == [] and not dep.has_live_builtin(m), mid
    # Model Library docs promise this range; new models pick free ports inside it
    assert all(8101 <= m["default_port"] <= 8140 for m in cat.CATALOG)
    assert cat.CATALOG_BY_ID["prostt5"]["hf_url"].endswith("Rostlab/ProstT5")
    assert cat.CATALOG_BY_ID["protgpt2"]["hf_url"].endswith("nferruz/ProtGPT2")
    # ProtGPT2: the card says Apache-2.0, the repository file says MIT. Both permissive, flagged for a human to confirm.
    assert cat.CATALOG_BY_ID["protgpt2"]["license_verify"] is True and cat.CATALOG_BY_ID["ligandmpnn"]["license_verify"] is False
    # BioEmu-2: GPU CC 7.5+ ensemble model with privacy-preserving MSA options
    b2 = cat.CATALOG_BY_ID["bioemu2"]
    assert b2["deployable"] and b2["category"] == "dynamics" and b2["default_port"] == 8135
    assert b2["min_compute_capability"] == "7.5" and b2["hf_url"].endswith("microsoft/bioemu2")
    assert not b2.get("hf_gated")
    assert cat.validate_options("bioemu2", {}) == {
        "PHONOS_MSA_URL": "", "PHONOS_BIOEMU2_MSA_SERVER": "0", "PHONOS_BIOEMU2_PRECISION": "bf16-mixed",
    }
    assert cat.validate_options("bioemu2", {"msa_url": "http://host.docker.internal:8120", "precision": "32-true"}) == {
        "PHONOS_MSA_URL": "http://host.docker.internal:8120", "PHONOS_BIOEMU2_MSA_SERVER": "0", "PHONOS_BIOEMU2_PRECISION": "32-true",
    }


def test_target_address_is_taken_from_the_docker_host_even_for_ipv6(monkeypatch):
    saved = {}
    monkeypatch.setattr(dep, "_get_json", lambda db, key, default: saved.get(key, default))
    monkeypatch.setattr(dep, "_set_json", lambda db, key, val: saved.update({key: val}))
    cases = {
        "tcp://192.168.1.20:2375": "192.168.1.20",
        "tcp://gpu-box.lan:2375": "gpu-box.lan",
        "tcp://[fd00::5]:2375": "fd00::5",
        "ssh://phonos@192.168.1.20": "192.168.1.20",
        "ssh://phonos@gpu-box.lan:2222": "gpu-box.lan",
        "ssh://phonos@[fe80::1]": "fe80::1",  # used to become "fe80"
    }
    for host, address in cases.items():
        assert dep.save_target(None, "box", host)["address"] == address, host
    assert dep.save_target(None, "box", "ssh://phonos@192.168.1.20", address="  lab-gpu  ")["address"] == "lab-gpu"
    with pytest.raises(ValueError):
        dep.save_target(None, "box", "ssh://phonos@host; rm -rf /")
    assert dep._url_host("fe80::1") == "[fe80::1]" and dep._url_host("[::1]") == "[::1]" and dep._url_host("10.0.0.2") == "10.0.0.2"


# --------------------------------------------------------------------------- direct-run routes resolve per request
def test_resolve_url_precedence_without_touching_the_database(monkeypatch):
    from production import nim_endpoints as nim

    ids = ("boltz2-enhanced", "type-9")
    default = nim.CLOUD_BASE + "/biology/mit/boltz2/predict"
    monkeypatch.delenv("BOLTZ2_API_URL", raising=False)
    assert nim.resolve_url(ids, "BOLTZ2_API_URL", default, {}, "") == default
    assert nim.resolve_url(ids, "BOLTZ2_API_URL", default, {}, nim.CLOUD_BASE) == default
    assert nim.resolve_url(ids, "BOLTZ2_API_URL", default, {}, "http://gpu-box:8000") == "http://gpu-box:8000/biology/mit/boltz2/predict"
    own = "http://127.0.0.1:8103/biology/mit/boltz2/predict"
    assert nim.resolve_url(ids, "BOLTZ2_API_URL", default, {"type-9": own}, "http://gpu-box:8000") == own  # override beats base
    assert nim.resolve_url("type-9", "BOLTZ2_API_URL", default, {"type-9": own}, "") == own  # a single id is fine too
    monkeypatch.setenv("BOLTZ2_API_URL", " http://env-box:9/x ")
    assert nim.resolve_url(ids, "BOLTZ2_API_URL", default, {"type-9": own}, "http://gpu-box:8000") == "http://env-box:9/x"


class _ProviderDb(_SettingsDb):
    def rollback(self):
        self.conn.rollback()


def test_live_nim_url_follows_the_database_without_a_restart(monkeypatch):
    from flask import Flask

    from phonos_app.helpers import database as database_module
    from phonos_app.helpers import nim_endpoints as ne

    db = _ProviderDb()
    monkeypatch.setattr(database_module, "get_db", lambda: db)
    monkeypatch.delenv("BOLTZ2_API_URL", raising=False)
    ids, default = ("boltz2-enhanced", "type-9"), ne.CLOUD_BASE + "/biology/mit/boltz2/predict"
    own = "http://127.0.0.1:8103/biology/mit/boltz2/predict"
    with Flask(__name__).app_context():
        assert ne.live_nim_url(ids, "BOLTZ2_API_URL", default) == default
        db.execute("INSERT INTO phonos_model_endpoint_overrides (model_id, endpoint_url, provider_id) VALUES (%s, %s, %s)",
                   ("type-9", own, "self-hosted"))
        db.commit()
        assert ne.live_nim_url(ids, "BOLTZ2_API_URL", default) == own  # the very next call: no reset_cache, no re-import
        db.execute("DELETE FROM phonos_model_endpoint_overrides WHERE model_id = %s", ("type-9",))
        db.commit()
        assert ne.live_nim_url(ids, "BOLTZ2_API_URL", default) == default  # and removing it applies just as fast
        db.execute("INSERT INTO phonos_model_providers (provider_id, base_url) VALUES (%s, %s)", ("nvidia-nim", "http://gpu-box:8000/"))
        db.commit()
        assert ne.live_nim_url(ids, "BOLTZ2_API_URL", default) == "http://gpu-box:8000/biology/mit/boltz2/predict"
        monkeypatch.setenv("BOLTZ2_API_URL", "http://env-box:9/x")
        assert ne.live_nim_url(ids, "BOLTZ2_API_URL", default) == "http://env-box:9/x"


def test_live_nim_url_falls_back_to_a_fresh_shared_load(monkeypatch):
    from flask import Flask

    from phonos_app.helpers import database as database_module
    from phonos_app.helpers import nim_endpoints as ne
    from production import nim_endpoints as nim

    calls = []
    monkeypatch.delenv("EVO2_API_URL", raising=False)
    monkeypatch.setattr(nim, "_load", lambda: ({"evo2": "http://127.0.0.1:8105/x"}, ""))
    monkeypatch.setattr(ne, "reset_cache", lambda: calls.append("reset"))
    ids, default = ("evo2", "type-8"), nim.CLOUD_BASE + "/biology/arc/evo2-40b/generate"
    # outside a request there is no connection to borrow: the shared loader is re-read, not trusted from cache
    assert ne.live_nim_url(ids, "EVO2_API_URL", default) == "http://127.0.0.1:8105/x" and calls == ["reset"]

    def broken():
        raise RuntimeError("database down")

    monkeypatch.setattr(database_module, "get_db", broken)
    with Flask(__name__).app_context():  # inside a request but the database cannot be read
        assert ne.live_nim_url(ids, "EVO2_API_URL", default) == "http://127.0.0.1:8105/x" and calls == ["reset", "reset"]


def test_routes_with_per_request_urls_report_no_pending_restart(monkeypatch):
    import types

    mod = types.ModuleType("phonos_app.routes.api_fake_model")
    mod.NVIDIA_FAKE_URL = "https://health.api.nvidia.com/v1/fake"
    monkeypatch.setitem(sys.modules, "phonos_app.routes.api_fake_model", mod)
    spec = {"live": ("api_fake_model", "NVIDIA_FAKE_URL")}
    assert loc._live_url(spec) == "https://health.api.nvidia.com/v1/fake"  # frozen at start: a restart would change it
    mod.current_nvidia_fake_url = lambda: "http://127.0.0.1:8103/x"
    assert loc._live_url(spec) is None  # looked up per request: nothing is pending


ROUTE_MODULES = ("alphafold2_re", "boltz2", "diffdock_re", "esmfold_re", "evo2", "molmim", "msa_search", "openfold3",
                 "proteinmpnn_re", "rfdiffusion")


def _route_tree(name):
    import ast

    path = os.path.join(os.path.dirname(__file__), "..", "phonos_app", "routes", f"api_{name}.py")
    with open(path, encoding="utf-8") as fh:
        return ast.parse(fh.read())


def test_direct_run_routes_never_read_the_url_frozen_at_import():
    import ast

    for name in ROUTE_MODULES:
        tree = _route_tree(name)
        frozen = {n.targets[0].id for n in tree.body
                  if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                  and isinstance(n.value, ast.Call) and getattr(n.value.func, "id", "") == "_nim_url"}
        assert frozen, name
        defs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
        for const in frozen:
            assert f"current_{const.lower()}" in defs, (name, const)
        for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef) and not n.name.startswith("current_")):
            used = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id in frozen}
            assert not used, f"{name}.{fn.name} reads {sorted(used)} instead of resolving the endpoint per request"


def test_direct_run_routes_wait_long_for_self_hosted_models_and_resolve_once():
    import ast

    for name in ROUTE_MODULES:
        tree = _route_tree(name)
        posts = 0
        for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef)):
            for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
                f = call.func
                if not (isinstance(f, ast.Attribute) and f.attr == "post" and getattr(f.value, "id", "") == "requests"):
                    continue
                url_arg = next((k.value for k in call.keywords if k.arg == "url"), call.args[0] if call.args else None)
                if not (isinstance(url_arg, ast.Name) and url_arg.id == "endpoint_url"):
                    continue  # not the call to the model endpoint
                posts += 1
                timeout = next(k.value for k in call.keywords if k.arg == "timeout")
                assert "_read_timeout(endpoint_url" in ast.unparse(timeout), f"{name}.{fn.name}: short fixed timeout"
                # the same resolved value goes into the key check, the auth header and the POST
                resolved = [n for n in fn.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "endpoint_url"]
                assert len(resolved) == 1, f"{name}.{fn.name} must resolve the endpoint once"
        assert posts >= 1, name
