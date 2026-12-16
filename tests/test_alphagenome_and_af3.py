"""Tests for AlphaGenome (hosted API + HF gated container) and AlphaFold 3 Model Library deploy.

    .venv/bin/python -m pytest tests/test_alphagenome_and_af3.py -q
"""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "deploy" / "models" / "common"))

from phonos_app.helpers import model_catalog as cat  # noqa: E402
from phonos_app.helpers import model_deploy as dep  # noqa: E402
from phonos_app.helpers import model_location as loc  # noqa: E402
from phonos_app.helpers import model_providers as mp  # noqa: E402
from production import alphagenome_worker as agw  # noqa: E402
from production.config import Config  # noqa: E402
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401


def _load_server(model_id: str, monkeypatch):
    stub = types.ModuleType("phonos_server")
    stub.create_app = lambda *a, **k: None
    stub.set_progress = lambda **k: None
    monkeypatch.setitem(sys.modules, "phonos_server", stub)
    path = ROOT / "deploy" / "models" / model_id / "server.py"
    spec = importlib.util.spec_from_file_location(f"test_server_{model_id}", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- AlphaGenome: config, catalog & routing
def test_alphagenome_registered_in_config_and_catalog():
    m = Config.get_model_definition("alphagenome")
    assert m is not None
    assert m["is_active"] is True
    assert m["task"] == "regulatory_genomics"
    assert m["hosted_by"]["provider"] == "Google DeepMind AlphaGenome API"
    assert any(row["id"] == "alphagenome" for row in Config.public_model_table())
    assert Config.pipeline_category_for_model("alphagenome") == "analysis"

    cm = cat.CATALOG_BY_ID["alphagenome"]
    assert cm["deployable"] is True
    assert cm["default_port"] == 8121
    assert cm["builtin_ids"] == ["alphagenome"]
    assert cm["hf_gated"]["repo"] == "google/alphagenome-all-folds"
    assert cm["hf_url"] == "https://huggingface.co/google/alphagenome-all-folds"
    assert cm["requires_acceptance"] is True
    assert cm["commercial_use"] == "no"
    assert cm["open"] is False
    assert cm["links"]["code"] == "https://github.com/google-deepmind/alphagenome_research"
    assert cm["links"]["terms"] == "https://deepmind.google.com/science/alphagenome/model-terms"
    assert cm["links"]["paper"] == "https://doi.org/10.1038/s41586-025-10014-0"
    assert dep.has_live_builtin(cm) is True  # avoids duplicate custom card when deployed


def test_alphagenome_location_and_nim_isolation():
    m = Config.get_model_definition("alphagenome")
    assert m is not None

    # Default resolves to Google DeepMind API cloud — even when NVIDIA NIM base URL is overridden!
    res = loc.resolve_endpoint("alphagenome", overrides={}, base="http://192.168.1.50:8000", env={})
    assert res["url"] == "https://gdmscience.googleapis.com"
    assert res["source"] == "default"
    assert res["provider_id"] == "alphagenome"

    run_loc = loc.resolve_run_location(m, overrides={}, nim_base="http://192.168.1.50:8000")
    assert run_loc["kind"] == "cloud"
    assert "Google DeepMind API" in run_loc["label"]
    assert run_loc["data_leaves"] is True

    table = loc.endpoint_table([m], cat.CATALOG, {}, overrides={}, base="http://192.168.1.50:8000", env={})
    row = table["rows"][0]
    assert row["needs_key"] is True
    assert row["key_provider"] == "alphagenome"
    assert row["library"]["id"] == "alphagenome"

    # Local container override flips location to local-container with no cloud key required.
    ov = {"alphagenome": "http://127.0.0.1:8121/biology/deepmind/alphagenome/predict"}
    local_loc = loc.resolve_run_location(m, overrides=ov, nim_base="")
    assert local_loc["kind"] == "local-container"
    assert local_loc["data_leaves"] is False
    local_table = loc.endpoint_table([m], cat.CATALOG, {}, overrides=ov, base="", env={})
    assert local_table["rows"][0]["needs_key"] is False
    assert local_table["rows"][0]["key_provider"] == ""


def test_alphagenome_host_guard_blocks_lookalikes():
    assert agw.is_google_alphagenome_url("https://gdmscience.googleapis.com") is True
    assert agw.is_google_alphagenome_url("https://gdmscience.googleapis.com:443") is True
    assert agw.is_google_alphagenome_url("https://evilgoogleapis.com") is False
    assert agw.is_google_alphagenome_url("http://127.0.0.1:8121/biology/deepmind/alphagenome/predict") is False
    assert agw.is_google_alphagenome_url("http://192.168.1.50:8121/predict") is False


# --------------------------------------------------------------------------- AlphaGenome: worker (hosted & self-hosted)
class _FakeTrack:
    def __init__(self, values, resolution=1, metadata=None):
        self.values = values
        self.resolution = resolution
        self.metadata = metadata or []


class _FakeOutput:
    def __init__(self, rna_vals, dnase_vals, condition_curie="UBERON:0001157"):
        self.rna_seq = _FakeTrack(
            rna_vals,
            resolution=1,
            metadata=[{
                "name": f"{condition_curie}_rna",
                "ontology_curie": condition_curie,
                "biosample_curie": condition_curie,
                "biosample_name": "transverse colon" if condition_curie == "UBERON:0001157" else condition_curie,
                "imputation_mode": "observed",
            }],
        )
        self.dnase = _FakeTrack(
            dnase_vals,
            resolution=1,
            metadata=[{
                "name": f"{condition_curie}_dnase",
                "ontology_curie": condition_curie,
                "biosample_curie": condition_curie,
                "biosample_name": "transverse colon" if condition_curie == "UBERON:0001157" else condition_curie,
                "imputation_mode": "imputed_supported",
            }],
        )


def _install_fake_alphagenome_sdk(monkeypatch):
    import numpy as np

    calls = []

    class _Organism:
        HOMO_SAPIENS = "HOMO_SAPIENS"
        MUS_MUSCULUS = "MUS_MUSCULUS"

    class _ModelVersion:
        ALL_FOLDS = "ALL_FOLDS"
        FOLD_1 = "FOLD_1"

    class _OutputType:
        RNA_SEQ = "RNA_SEQ"
        DNASE = "DNASE"
        ATAC = "ATAC"
        CAGE = "CAGE"
        METHYLATION = "METHYLATION"
        SC_GENE_EXPRESSION = "SC_GENE_EXPRESSION"
        SC_ATAC = "SC_ATAC"
        SC_GENE_EXPRESSION_DENOISED = "SC_GENE_EXPRESSION_DENOISED"
        CELL_EMBEDDINGS = "CELL_EMBEDDINGS"
        CHIP_HISTONE = "CHIP_HISTONE"
        CHIP_TF = "CHIP_TF"
        SPLICE_SITES = "SPLICE_SITES"
        SPLICE_SITE_USAGE = "SPLICE_SITE_USAGE"
        SPLICE_JUNCTIONS = "SPLICE_JUNCTIONS"
        CONTACT_MAPS = "CONTACT_MAPS"

    class _FakeClient:
        def __init__(self, api_key, address=None, model_version=None):
            self.api_key = api_key
            self.address = address
            self.model_version = model_version
            calls.append(("create", model_version))

        def output_metadata(self, organism):
            return {"organism": organism}

        def supported_conditions(self, organism):
            import pandas as pd

            return pd.DataFrame([
                {
                    "condition": "EFO:0002067",
                    "biosample_name": "K562",
                    "biosample_type": "cell_line",
                    "rna_seq": "observed",
                    "dnase": "observed",
                    "atac": "observed",
                    "methylation": "observed",
                },
                {
                    "condition": "UBERON:0002107",
                    "biosample_name": "liver",
                    "biosample_type": "tissue",
                    "rna_seq": "observed",
                    "dnase": "observed",
                    "atac": "imputed_supported",
                    "methylation": "imputed_exploratory",
                },
            ])

        def predict_sequence(
            self,
            *,
            sequence,
            organism,
            requested_outputs,
            ontology_terms=None,
            condition=None,
            cell_conditioning=None,
            cell_condition_name=None,
        ):
            cond = condition or (ontology_terms[0] if ontology_terms else "EFO:0002067")
            calls.append(("sequence", len(sequence), organism, requested_outputs, condition if condition is not None else ontology_terms))
            return _FakeOutput([[0.1], [0.9], [0.5], [0.2]], [[0.3], [0.4], [0.8], [0.1]], condition_curie=str(cond))

        def predict_interval(
            self,
            *,
            interval,
            organism,
            requested_outputs,
            ontology_terms=None,
            condition=None,
            cell_conditioning=None,
            cell_condition_name=None,
        ):
            cond = condition or (ontology_terms[0] if ontology_terms else "EFO:0002067")
            calls.append(("interval", interval.chromosome, interval.start, interval.end, organism, cond))
            return _FakeOutput([[0.2], [0.6]], [[0.1], [0.7]], condition_curie=str(cond))

        def predict_variant(
            self,
            *,
            interval,
            variant,
            organism,
            requested_outputs,
            ontology_terms=None,
            condition=None,
            cell_conditioning=None,
            cell_condition_name=None,
        ):
            cond = condition or (ontology_terms[0] if ontology_terms else "EFO:0002067")
            calls.append(("variant", variant.chromosome, variant.position, variant.reference_bases, variant.alternate_bases, cond))
            return types.SimpleNamespace(
                reference=_FakeOutput([[0.2], [0.6]], [[0.1], [0.5]], condition_curie=str(cond)),
                alternate=_FakeOutput([[0.4], [1.0]], [[0.2], [0.9]], condition_curie=str(cond)),
            )

        def encode_cells(self, adata, *, organism=None):
            n = int(adata.shape[0])
            calls.append(("encode_cells", n, organism))
            rng = np.random.default_rng(42)
            return rng.normal(0.0, 1.0, size=(n, 16)).astype(np.float32)

    dna_client_mod = types.ModuleType("alphagenome.models.v2.dna_client")
    dna_client_mod.Organism = _Organism
    dna_client_mod.ModelVersion = _ModelVersion
    dna_client_mod.OutputType = _OutputType
    dna_client_mod.create = lambda api_key, address=None, model_version=None: _FakeClient(api_key, address, model_version)

    genome_mod = types.ModuleType("alphagenome.data.genome")

    class _Interval:
        def __init__(self, chromosome, start, end, strand="."):
            self.chromosome = chromosome
            self.start = start
            self.end = end
            self.strand = strand

    class _Variant:
        def __init__(self, chromosome, position, reference_bases, alternate_bases):
            self.chromosome = chromosome
            self.position = position
            self.reference_bases = reference_bases
            self.alternate_bases = alternate_bases

    genome_mod.Interval = _Interval
    genome_mod.Variant = _Variant

    pkg = types.ModuleType("alphagenome")
    pkg.__path__ = []
    models_pkg = types.ModuleType("alphagenome.models")
    models_pkg.__path__ = []
    models_v1_pkg = types.ModuleType("alphagenome.models.v1")
    models_v1_pkg.__path__ = []
    models_v2_pkg = types.ModuleType("alphagenome.models.v2")
    models_v2_pkg.__path__ = []
    data_pkg = types.ModuleType("alphagenome.data")
    data_pkg.__path__ = []

    models_v1_pkg.dna_client = dna_client_mod
    models_v2_pkg.dna_client = dna_client_mod
    models_pkg.v1 = models_v1_pkg
    models_pkg.v2 = models_v2_pkg
    models_pkg.dna_client = dna_client_mod
    data_pkg.genome = genome_mod
    pkg.models = models_pkg
    pkg.data = data_pkg

    monkeypatch.setitem(sys.modules, "alphagenome", pkg)
    monkeypatch.setitem(sys.modules, "alphagenome.models", models_pkg)
    monkeypatch.setitem(sys.modules, "alphagenome.models.v1", models_v1_pkg)
    monkeypatch.setitem(sys.modules, "alphagenome.models.v1.dna_client", dna_client_mod)
    monkeypatch.setitem(sys.modules, "alphagenome.models.v2", models_v2_pkg)
    monkeypatch.setitem(sys.modules, "alphagenome.models.v2.dna_client", dna_client_mod)
    monkeypatch.setitem(sys.modules, "alphagenome.models.dna_client", dna_client_mod)
    monkeypatch.setitem(sys.modules, "alphagenome.data", data_pkg)
    monkeypatch.setitem(sys.modules, "alphagenome.data.genome", genome_mod)
    return calls


def test_alphagenome_worker_hosted_modes_and_provider_test(monkeypatch):
    calls = _install_fake_alphagenome_sdk(monkeypatch)
    monkeypatch.setenv("ALPHAGENOME_API_KEY", "test-ag-key-12345")
    monkeypatch.delenv("ALPHAGENOME_API_URL", raising=False)

    # Sequence mode auto-pads short DNA to 16,384 bp
    res = agw.process_alphagenome_job({
        "job_id": "job-ag-001",
        "sequence": ">demo\nACGTACGT",
        "params": {"requested_outputs": ["RNA_SEQ", "DNASE"], "ontology_terms": "UBERON:0001157"},
    })
    assert res["status"] == "success"
    payload = json.loads(base64.b64decode(res["output_file_content"]).decode("utf-8"))
    assert payload["backend"] == "google_deepmind_api"
    assert payload["api_version"] == "v2"
    assert payload["model_version"] == "ALL_FOLDS"
    assert payload["sequence_length"] == 16384
    assert payload["input_sequence_length"] == 8
    assert "RNA_SEQ" in payload["tracks"] and payload["tracks"]["RNA_SEQ"]["tracks"][0]["ontology_curie"] == "UBERON:0001157"
    seq_calls = [c for c in calls if c[0] == "sequence"]
    assert seq_calls and seq_calls[0][1] == 16384

    # Variant mode computes ref vs alt deltas
    res_var = agw.process_alphagenome_job({
        "job_id": "job-ag-002",
        "sequence": "",
        "params": {
            "prediction_mode": "variant",
            "chromosome": "chr22",
            "variant_position": 36201698,
            "reference_bases": "A",
            "alternate_bases": "C",
            "sequence_length": "16384",
            "requested_outputs": ["RNA_SEQ", "DNASE"],
        },
    })
    assert res_var["status"] == "success"
    var_payload = json.loads(base64.b64decode(res_var["output_file_content"]).decode("utf-8"))
    assert var_payload["mode"] == "variant"
    assert var_payload["variant_effects"]["RNA_SEQ"]["max_abs_diff"] > 0

    # Provider test verifies key via mocked SDK
    probe = mp.test_provider_connection("alpha-genome", raw_key="test-ag-key-12345")
    assert probe["ok"] is True
    assert "verified" in probe["detail"].lower()


def test_alphagenome_worker_self_hosted_never_sends_api_key(monkeypatch):
    monkeypatch.setenv("ALPHAGENOME_API_KEY", "super-secret-deepmind-key")
    captured = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"status": "success", "model": "alphagenome", "mode": "sequence", "tracks": {"RNA_SEQ": {}}}

    def _fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = dict(headers or {})
        captured["json"] = json
        captured["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr(agw.requests, "post", _fake_post)
    out = agw.call_alphagenome_api(
        sequence="ACGTACGT",
        endpoint_url="http://127.0.0.1:8121/biology/deepmind/alphagenome/predict",
    )
    assert out["status"] == "success"
    assert out["backend"] == "self_hosted_container"
    assert captured["url"] == "http://127.0.0.1:8121/biology/deepmind/alphagenome/predict"
    assert "Authorization" not in captured["headers"]
    assert "super-secret-deepmind-key" not in json.dumps(captured["headers"])
    assert "super-secret-deepmind-key" not in json.dumps(captured["json"])
    assert captured["timeout"][1] >= 3600


# --------------------------------------------------------------------------- AlphaGenome: self-hosted container server
def test_alphagenome_container_server_parse_load_and_infer(monkeypatch, tmp_path):
    calls = _install_fake_alphagenome_sdk(monkeypatch)
    srv = _load_server("alphagenome", monkeypatch)

    parsed = srv.parse({"sequence": ">seq\nACGT", "requested_outputs": "RNA_SEQ,DNASE"})
    assert parsed["sequence_length"] == 16384
    assert len(parsed["sequence"]) == 16384
    assert parsed["requested_outputs"] == ["RNA_SEQ", "DNASE"]

    with pytest.raises(ValueError, match="Invalid DNA characters"):
        srv.parse({"sequence": "ACGTXYZ"})
    with pytest.raises(ValueError, match="chromosome.*required"):
        srv.parse({"prediction_mode": "interval"})

    # Missing HF_TOKEN and empty cache refuses cleanly
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setenv("HF_HOME", str(tmp_path))
    with pytest.raises(RuntimeError, match="google/alphagenome-all-folds"):
        srv.load()

    # Stub alphagenome_research.model.dna_model and verify HF load + infer
    loaded_folds = []
    res_pkg = types.ModuleType("alphagenome_research")
    res_model_pkg = types.ModuleType("alphagenome_research.model")
    dna_model_mod = types.ModuleType("alphagenome_research.model.dna_model")

    class _FakeLocalModel:
        def predict_sequence(self, **kw):
            calls.append(("local_seq", len(kw["sequence"])))
            return _FakeOutput([[0.1], [0.5]], [[0.2], [0.8]])

        def predict_variant(self, **kw):
            calls.append(("local_var", kw["variant"].position))
            return types.SimpleNamespace(
                reference=_FakeOutput([[0.1], [0.5]], [[0.2], [0.8]]),
                alternate=_FakeOutput([[0.3], [0.9]], [[0.1], [0.4]]),
            )

    def _create_from_hf(fold, **kw):
        loaded_folds.append(fold)
        return _FakeLocalModel()

    dna_model_mod.create_from_huggingface = _create_from_hf
    res_model_pkg.dna_model = dna_model_mod
    res_pkg.model = res_model_pkg
    monkeypatch.setitem(sys.modules, "alphagenome_research", res_pkg)
    monkeypatch.setitem(sys.modules, "alphagenome_research.model", res_model_pkg)
    monkeypatch.setitem(sys.modules, "alphagenome_research.model.dna_model", dna_model_mod)

    monkeypatch.setenv("HF_TOKEN", "hf_test_token")
    srv.load()
    assert loaded_folds == ["all_folds"]

    seq_out = srv.infer({"sequence": "ACGTACGT", "requested_outputs": ["RNA_SEQ", "DNASE"]})
    assert seq_out["backend"] == "self_hosted_container"
    assert "RNA_SEQ" in seq_out["tracks"]

    var_out = srv.infer({
        "prediction_mode": "variant",
        "chromosome": "chr22",
        "variant_position": 36201698,
        "reference_bases": "A",
        "alternate_bases": "G",
        "requested_outputs": ["RNA_SEQ"],
    })
    assert var_out["variant_effects"]["RNA_SEQ"]["max_abs_diff"] > 0


# --------------------------------------------------------------------------- AlphaFold 3: Model Library deploy + server
def test_alphafold3_options_validation_and_catalog():
    m = cat.CATALOG_BY_ID["alphafold3"]
    assert m["deployable"] is True
    assert m["containers"] is True
    assert m["builtin_ids"] == []
    assert m["requires_acceptance"] is True
    assert m["commercial_use"] == "no"
    assert dep.has_live_builtin(m) is False

    defaults = cat.validate_options("alphafold3", None)
    assert defaults["PHONOS_AF3_WEIGHTS_SOURCE"] == "gcs_official"
    assert defaults["PHONOS_AF3_WEIGHTS_FILE"] == "af3.bin.zst"
    assert defaults["PHONOS_AF3_WEIGHTS_URL"] == ""
    assert defaults["PHONOS_AF3_HF_REPO"] == ""

    signed = "https://storage.googleapis.com/alphafold3/af3.bin.zst?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Signature=abc123"
    custom = cat.validate_options("alphafold3", {
        "weights_source": "custom_url",
        "weights_url": signed,
    })
    assert custom["PHONOS_AF3_WEIGHTS_URL"] == signed

    hf_ok = cat.validate_options("alphafold3", {
        "weights_source": "huggingface",
        "hf_repo": "my-lab/af3-authorized-weights",
    })
    assert hf_ok["PHONOS_AF3_HF_REPO"] == "my-lab/af3-authorized-weights"

    with pytest.raises(ValueError):
        cat.validate_options("alphafold3", {"weights_source": "invalid_source"})
    with pytest.raises(ValueError):
        cat.validate_options("alphafold3", {"weights_url": "file:///etc/passwd"})
    with pytest.raises(ValueError):
        cat.validate_options("alphafold3", {"hf_repo": "../../etc/passwd"})


def test_alphafold3_server_weights_sources_and_mount_fallback(monkeypatch, tmp_path):
    srv = _load_server("alphafold3", monkeypatch)
    mounted_dir = tmp_path / "mounted"
    cache_dir = tmp_path / "cache"
    mounted_dir.mkdir()
    cache_dir.mkdir()
    monkeypatch.setattr(srv, "MODELS", str(mounted_dir))
    monkeypatch.setattr(srv, "CACHE_MODELS", str(cache_dir))

    # 1. Default mounted_only fails cleanly when no weights exist
    monkeypatch.delenv("PHONOS_AF3_WEIGHTS_SOURCE", raising=False)
    with pytest.raises(RuntimeError, match="AlphaFold 3 weights not found"):
        srv.load()

    # 2. gcs_official downloads atomically into CACHE_MODELS and command() picks CACHE_MODELS
    monkeypatch.setenv("PHONOS_AF3_WEIGHTS_SOURCE", "gcs_official")
    monkeypatch.setenv("PHONOS_AF3_WEIGHTS_FILE", "af3_synthid.bin.zst")

    class _FakeResp(io.BytesIO):
        def __init__(self, data: bytes):
            super().__init__(data)
            self.headers = {"Content-Length": str(len(data))}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    requested_urls = []

    def _fake_urlopen(req, timeout=None):
        requested_urls.append(req.full_url)
        return _FakeResp(b"fake-af3-weights-binary")

    monkeypatch.setattr(srv.urllib.request, "urlopen", _fake_urlopen)
    srv.load()
    assert requested_urls == ["https://storage.googleapis.com/alphafold3/af3_synthid.bin.zst"]
    assert (cache_dir / "af3_synthid.bin.zst").read_bytes() == b"fake-af3-weights-binary"
    cmd = srv.command("/tmp/in.json", "/tmp/out", pipeline=False)
    assert f"--model_dir={cache_dir}" in cmd

    # 3. Mounted /root/models takes precedence over /cache/models (Containers backwards compatibility)
    (mounted_dir / "af3.bin.zst").write_bytes(b"mounted-weights")
    cmd_mounted = srv.command("/tmp/in.json", "/tmp/out", pipeline=False)
    assert f"--model_dir={mounted_dir}" in cmd_mounted

    # 4. huggingface source downloads into CACHE_MODELS using HF_TOKEN
    (mounted_dir / "af3.bin.zst").unlink()
    (cache_dir / "af3_synthid.bin.zst").unlink()
    monkeypatch.setenv("PHONOS_AF3_WEIGHTS_SOURCE", "huggingface")
    monkeypatch.setenv("PHONOS_AF3_WEIGHTS_FILE", "af3.bin.zst")
    monkeypatch.setenv("PHONOS_AF3_HF_REPO", "my-lab/af3-weights")
    monkeypatch.setenv("HF_TOKEN", "hf_private_tok")

    hf_calls = []
    fake_hf = types.ModuleType("huggingface_hub")

    def _fake_hf_download(repo_id, filename, local_dir, token=None):
        hf_calls.append((repo_id, filename, local_dir, token))
        dest = Path(local_dir) / filename
        dest.write_bytes(b"hf-weights")
        return str(dest)

    fake_hf.hf_hub_download = _fake_hf_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)
    srv.load()
    assert hf_calls == [("my-lab/af3-weights", "af3.bin.zst", str(cache_dir), "hf_private_tok")]
    assert (cache_dir / "af3.bin.zst").read_bytes() == b"hf-weights"

    # 5. build_input supports convenience ligand_ccd alongside ligand_smiles
    monkeypatch.setattr(srv, "databases_present", lambda: False)
    fold_in, pipe = srv.build_input({
        "sequence": "MKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQ",
        "ligand_smiles": "CCO",
        "ligand_ccd": "ATP",
        "run_data_pipeline": False,
    })
    assert pipe is False
    assert len(fold_in["sequences"]) == 3
    assert fold_in["sequences"][1] == {"ligand": {"id": "B", "smiles": "CCO"}}
    assert fold_in["sequences"][2] == {"ligand": {"id": "C", "ccdCodes": ["ATP"]}}


# --------------------------------------------------------------------------- Flask routes & deploy gates
def test_alphagenome_and_af3_flask_routes_and_gates(flask_app, monkeypatch):  # noqa: F811
    admin = _client(flask_app, 1)
    monkeypatch.delenv("ALPHAGENOME_API_KEY", raising=False)
    monkeypatch.delenv("ALPHA_GENOME_API_KEY", raising=False)
    monkeypatch.delenv("ALPHAGENOME_API_URL", raising=False)

    # 1. /api/alphagenome/info exposes links & capabilities
    r_info = admin.get("/api/alphagenome/info")
    assert r_info.status_code == 200
    info = r_info.get_json()
    assert info["model"] == "alphagenome"
    assert info["backend"] == "google_deepmind_api"
    assert info["api_key_configured"] is False
    assert info["links"]["weights_hf"] == "https://huggingface.co/google/alphagenome-all-folds"

    # 2. /api/alphagenome/predict refuses cleanly without key
    r_nokey = admin.post("/api/alphagenome/predict", json={"sequence": "ACGTACGT"})
    assert r_nokey.status_code == 400
    assert "api key" in r_nokey.get_json()["message"].lower()

    # 3. With key + mocked SDK, /api/alphagenome/predict succeeds
    _install_fake_alphagenome_sdk(monkeypatch)
    monkeypatch.setenv("ALPHAGENOME_API_KEY", "ag-flask-test-key")
    r_pred = admin.post("/api/alphagenome/predict", json={
        "sequence": "ACGTACGT",
        "requested_outputs": ["RNA_SEQ"],
    })
    assert r_pred.status_code == 200, r_pred.get_data(as_text=True)
    pred = r_pred.get_json()
    assert pred["status"] == "success"
    assert "RNA_SEQ" in pred["tracks"]

    # 4. Model Library deploy gate refuses AlphaGenome and AlphaFold 3 until non-commercial terms accepted
    started = []
    monkeypatch.setattr(dep, "start_deploy", lambda *a, **k: started.append((a, k)) or "job-xyz")
    for mid in ("alphagenome", "alphafold3"):
        r_gate = admin.post(f"/api/admin/models/{mid}/deploy", json={"target": "local"})
        assert r_gate.status_code == 409, mid
        assert r_gate.get_json()["license"]["commercial_use"] == "no"
        r_ok = admin.post(f"/api/admin/models/{mid}/deploy", json={"target": "local", "accept_license": True})
        assert r_ok.status_code == 200 and r_ok.get_json()["job_id"] == "job-xyz"
    assert len(started) == 2

    # 5. AlphaFold 3 start_deploy validates required URL / HF repo for custom_url and huggingface modes
    monkeypatch.undo()
    with flask_app.app_context():
        from phonos_app.helpers.database import get_db

        db = get_db()
        with pytest.raises(ValueError, match="Custom weights URL is required"):
            dep.start_deploy(flask_app, db, "alphafold3", "local", expose_lan=False, use_gpu=True, port=8111,
                             actor_id=1, options={"weights_source": "custom_url", "weights_url": ""})
        with pytest.raises(ValueError, match="Hugging Face repository"):
            dep.start_deploy(flask_app, db, "alphafold3", "local", expose_lan=False, use_gpu=True, port=8111,
                             actor_id=1, options={"weights_source": "huggingface", "hf_repo": ""})


# --------------------------------------------------------------------------- AlphaGenome client auto-install
def test_alphagenome_is_declared_and_auto_installed(tmp_path, monkeypatch):
    from phonos_app.helpers import dep_installer as inst
    from phonos_app.helpers import dependencies as deps

    assert "alphagenome" in (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "alphagenome" in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert any(mod == "alphagenome" and req == "alphagenome" for mod, req, _reqd, _what in deps.PACKAGES)
    assert "alphagenome" in inst.AUTO_OPTIONAL

    # dep_installer.plan() marks missing alphagenome as auto-fixable under "packages"
    fake_rep = {"ok": True, "items": [
        {"name": "Python package alphagenome", "ok": False, "required": False, "detail": "missing", "fix": "pip install -e ."},
    ]}
    monkeypatch.setattr(deps, "report", lambda *_a, **_k: fake_rep)
    monkeypatch.setattr(inst, "is_frozen", lambda: False)
    plan = inst.plan(tmp_path)
    assert "packages" in plan["fixable"]
    assert plan["items"][0]["auto_fix"] is True
    assert plan["items"][0]["fix_key"] == "packages"

    # ensure_alphagenome_client respects PHONOS_AUTO_INSTALL=0 and auto-runs pip when enabled
    real_import = __import__
    state = {"installed": False}
    pip_cmds = []

    def _fake_import(name, *args, **kwargs):
        if (name == "alphagenome" or name.startswith("alphagenome.")) and not state["installed"]:
            raise ImportError("No module named 'alphagenome'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setenv("PHONOS_AUTO_INSTALL", "0")
    with patch("builtins.__import__", side_effect=_fake_import):
        with pytest.raises(RuntimeError, match="pip install alphagenome"):
            agw.ensure_alphagenome_client()

    _install_fake_alphagenome_sdk(monkeypatch)
    monkeypatch.setenv("PHONOS_AUTO_INSTALL", "1")

    def _fake_run(cmd, **kwargs):
        pip_cmds.append(cmd)
        state["installed"] = True
        return types.SimpleNamespace(returncode=0, stdout="Successfully installed alphagenome", stderr="")

    monkeypatch.setattr(agw.subprocess, "run", _fake_run)
    with patch("builtins.__import__", side_effect=_fake_import):
        dna_client, genome = agw.ensure_alphagenome_client()
    assert pip_cmds and pip_cmds[0][-1] == "alphagenome"
    assert hasattr(dna_client, "create") and hasattr(genome, "Interval")


def test_real_alphagenome_package_is_installed_and_importable():
    dna_client, genome = agw.ensure_alphagenome_client(auto_install=False)
    assert callable(dna_client.create)
    assert hasattr(dna_client.Organism, "HOMO_SAPIENS")
    assert hasattr(dna_client.OutputType, "RNA_SEQ")
    iv = genome.Interval("chr22", 1000, 17384)
    assert iv.chromosome == "chr22"
    var = genome.Variant("chr22", 5000, "A", "C")
    assert var.alternate_bases == "C"




def test_alphagenome_interval_variant_parsers_and_api_version_auto():
    iv = agw.parse_interval_string("chr22:35,677,410-36,725,986:+")
    assert iv == {"chromosome": "chr22", "start": 35677410, "end": 36725986, "strand": "+"}

    v1 = agw.parse_variant_string("chr22:36201698:A>C")
    assert v1["chromosome"] == "chr22" and v1["position"] == 36201698
    assert v1["reference_bases"] == "A" and v1["alternate_bases"] == "C"

    v2 = agw.parse_variant_string("chr1-1024-G-T")
    assert v2["label"] == "chr1:1024:G>T"

    v3 = agw.parse_variant_string("chr7 55191822 rs121434568 T G")
    assert v3["label"] == "chr7:55191822:T>G"

    batch = agw.parse_variants_input(variant_str="# header\nchr22:36201698:A>C\nchr1:1024:G>T\n")
    assert [v["label"] for v in batch] == ["chr22:36201698:A>C", "chr1:1024:G>T"]

    # AlphaGenome 2 (v2) is always the default; v1 is only used when explicitly requested and compatible
    assert agw.normalize_api_version("", mode="variant", outputs=["RNA_SEQ", "DNASE"]) == "v2"
    assert agw.normalize_api_version("auto", mode="variant", outputs=["RNA_SEQ", "DNASE"]) == "v2"
    assert agw.normalize_api_version("v1", mode="variant", outputs=["RNA_SEQ", "DNASE"]) == "v1"
    assert agw.normalize_api_version("auto", mode="variant", outputs=["METHYLATION"]) == "v2"
    assert agw.normalize_api_version("auto", mode="gradients", outputs=["RNA_SEQ"]) == "v2"
    assert agw.normalize_api_version("auto", mode="encode_cells") == "v2"
    assert agw.normalize_api_version("auto", mode="interval", outputs=["RNA_SEQ"], observed_only=True) == "v2"
    assert agw.normalize_api_version("auto", mode="variant", outputs=["RNA_SEQ"], condition="UBERON:0000178_CL:0001054") == "v2"


def test_alphagenome_rich_modalities_scorers_ism_gradients_and_artifacts(monkeypatch):
    import numpy as np
    import pandas as pd

    class _FakeTrack:
        def __init__(self, vals, resolution=1, meta=None, interval=None):
            self.values = vals
            self.resolution = resolution
            self.metadata = meta
            self.interval = interval

        def align_alternate(self, _variant):
            return self

    class _FakeJunction:
        def __init__(self, chrom, start, end, strand="+"):
            self.chromosome, self.start, self.end, self.strand = chrom, start, end, strand

    class _FakeJunctionData:
        def __init__(self, junctions, vals, meta):
            self.junctions = junctions
            self.values = vals
            self.metadata = meta

    class _FakeGeneExprData:
        def __init__(self, vals, gmeta, tmeta):
            self.values = vals
            self.gene_metadata = gmeta
            self.track_metadata = tmeta

    class _FakeOutput:
        def __init__(self, shift=0.0):
            iv = types.SimpleNamespace(chromosome="chr22", start=36193506, end=36209890, strand=".")
            meta = pd.DataFrame([
                {"name": "colon_plus", "strand": "+", "ontology_curie": "UBERON:0001157", "biosample_name": "transverse colon"},
                {"name": "k562_minus", "strand": "-", "ontology_curie": "EFO:0002067", "biosample_name": "K562"},
            ])
            self.rna_seq = _FakeTrack(np.linspace(0.1, 2.0, 256)[:, None] * np.array([[1.0, 0.5]]) + shift, 1, meta, iv)
            self.contact_maps = _FakeTrack(np.eye(16)[:, :, None] + shift * 0.2, 2048, meta.iloc[:1], iv)
            self.splice_junctions = _FakeJunctionData(
                [_FakeJunction("chr22", 36201000, 36202000, "+")],
                np.array([[0.75 + shift, 0.2]]),
                meta,
            )
            self.sc_gene_expression = _FakeGeneExprData(
                np.array([[12.5 + shift * 4.0], [3.2]]),
                pd.DataFrame([{"gene_id": "ENSG00000188157", "gene_name": "AGRN", "strand": "+"}, {"gene_id": "ENSG00000100030", "gene_name": "MAPK1", "strand": "-"}]),
                meta.iloc[:1],
            )

        def filter_to_observed(self):
            return self

        def filter_to_strand(self, _s):
            return self

    class _FakeClient:
        def predict_variant(self, **_kw):
            return types.SimpleNamespace(reference=_FakeOutput(0.0), alternate=_FakeOutput(0.4))

        def score_variant(self, **_kw):
            return ["fake_adata"]

        def score_variants(self, **_kw):
            return [["fake_adata_1"], ["fake_adata_2"]]

        def score_ism_variants(self, interval, ism_interval, **_kw):
            out = []
            for offset in range(ism_interval.end - ism_interval.start):
                pos = ism_interval.start + offset + 1
                for alt in "ACGT":
                    v = types.SimpleNamespace(chromosome=ism_interval.chromosome, position=pos, reference_bases="A", alternate_bases=alt)
                    out.append([types.SimpleNamespace(uns={"variant": v}, X=np.array([[0.25 if alt == "G" else -0.1]]))])
            return out

        def predict_interval_gradients(self, gene_id, **_kw):
            return types.SimpleNamespace(
                gradients=np.ones((64, 4), dtype=float) * 0.15,
                interval=types.SimpleNamespace(chromosome="chr22", start=36100000, end=36231072, strand="+"),
                scalar_score=3.42,
                target_gene={"gene_id": gene_id, "gene_name": "AGRN"},
                output_type=types.SimpleNamespace(name="RNA_SEQ"),
            )

    fake_vs = types.SimpleNamespace(
        RECOMMENDED_VARIANT_SCORERS={"RNA_SEQ": "sc_rna", "DNASE": "sc_dnase", "CONTACT_MAPS": "sc_cm"},
        get_recommended_scorers=lambda _org: ["sc_rna", "sc_dnase"],
        tidy_scores=lambda _scores, **_kw: pd.DataFrame([
            {"output_type": "RNA_SEQ", "gene_name": "APOL4", "biosample_name": "transverse colon", "ontology_curie": "UBERON:0001157",
             "variant_scorer": "GeneMaskLFCScorer", "raw_score": 0.82, "quantile_score": 0.994},
            {"output_type": "DNASE", "gene_name": "", "biosample_name": "K562", "ontology_curie": "EFO:0002067",
             "variant_scorer": "CenterMaskScorer", "raw_score": -0.31, "quantile_score": -0.78},
        ]),
    )
    fake_dna = types.SimpleNamespace(
        Organism=types.SimpleNamespace(HOMO_SAPIENS="HS", MUS_MUSCULUS="MM"),
        OutputType=types.SimpleNamespace(
            RNA_SEQ="RNA_SEQ", CONTACT_MAPS="CONTACT_MAPS", SPLICE_JUNCTIONS="SPLICE_JUNCTIONS",
            SC_GENE_EXPRESSION="SC_GENE_EXPRESSION", DNASE="DNASE",
        ),
        create=lambda **_kw: _FakeClient(),
    )
    from alphagenome.data import genome as real_genome

    monkeypatch.setattr(agw, "ensure_alphagenome_client", lambda **_kw: (fake_dna, real_genome))
    monkeypatch.setattr(agw, "_import_scorers", lambda **_kw: (fake_vs, None, None))
    monkeypatch.setenv("ALPHAGENOME_API_KEY", "test-key-io")

    # 1. Variant mode with 1D tracks + 2D contact maps + splice junctions + v2 scRNA + tidy variant_scores
    res_var = agw.call_alphagenome_api(
        prediction_mode="variant",
        variant_str="chr22:36201698:A>C",
        sequence_length=16384,
        requested_outputs=["RNA_SEQ", "CONTACT_MAPS", "SPLICE_JUNCTIONS", "SC_GENE_EXPRESSION"],
        ontology_terms="UBERON:0001157",
        run_variant_scorers=True,
        zoom_bp=2048,
    )
    assert res_var["api_version"] == "v2"
    assert res_var["variant"]["label"] == "chr22:36201698:A>C"
    assert res_var["reference_tracks"]["RNA_SEQ"]["kind"] == "tracks"
    assert "zoom_ref_profile" in res_var["reference_tracks"]["RNA_SEQ"]["tracks"][0]
    assert "alt_binned_profile" in res_var["reference_tracks"]["RNA_SEQ"]["tracks"][0]
    assert res_var["reference_tracks"]["CONTACT_MAPS"]["kind"] == "contact_maps"
    assert len(res_var["reference_tracks"]["CONTACT_MAPS"]["tracks"][0]["diff_matrix"]) == 16
    assert res_var["reference_tracks"]["SPLICE_JUNCTIONS"]["kind"] == "junctions"
    assert res_var["reference_tracks"]["SPLICE_JUNCTIONS"]["junctions"][0]["delta"] == pytest.approx(0.4, abs=1e-4)
    assert res_var["reference_tracks"]["SC_GENE_EXPRESSION"]["kind"] == "gene_expression"
    assert res_var["variant_scores"]["total_scores"] == 2
    assert res_var["variant_scores"]["rows"][0]["gene_name"] == "APOL4"

    # Multi-format downloadable artifacts (TSV, BedGraph, BED, PNG)
    artifacts = agw._build_job_artifacts(res_var, "abcd1234")
    fnames = {a["filename"] for a in artifacts}
    assert "alphagenome_abcd1234_scores.tsv" in fnames
    assert "alphagenome_abcd1234_tracks.bedgraph" in fnames
    assert "alphagenome_abcd1234_junctions.bed" in fnames
    assert "alphagenome_abcd1234_summary.png" in fnames

    # View model shaping for templates/partials/_alphagenome_overview.html
    from phonos_app.helpers.alphagenome_view import build_alphagenome_view
    view = build_alphagenome_view(res_var)
    assert view is not None
    assert view["has_tracks"] and view["has_contact_maps"] and view["has_junctions"] and view["has_gene_expr"] and view["has_scores"]
    assert view["top_quantile"] == pytest.approx(0.994, abs=1e-4)

    # 2. Batch score_variant mode
    res_batch = agw.call_alphagenome_api(
        prediction_mode="score_variant",
        variant_str="chr22:36201698:A>C\nchr22:36201710:G>T",
        sequence_length=16384,
    )
    assert len(res_batch["variants"]) == 2
    assert res_batch["variant_scores"]["total_scores"] == 2

    # 3. ISM mode + TSV export
    res_ism = agw.call_alphagenome_api(
        prediction_mode="ism",
        variant_str="chr22:36201698:A>C",
        sequence_length=16384,
        ism_width=8,
        ism_scorer="DNASE",
    )
    assert res_ism["ism"]["kind"] == "ism"
    assert len(res_ism["ism"]["matrix"]) == 8
    assert agw.build_ism_tsv(res_ism).startswith("chromosome\tposition_1based\tref_base\tA\tC\tG\tT\timportance")
    ism_view = build_alphagenome_view(res_ism)
    assert ism_view["has_ism"] is True

    # 4. v2 Enhancer-to-gene gradients mode
    res_grad = agw.call_alphagenome_api(
        prediction_mode="gradients",
        gene_id="ENSG00000188157",
        sequence_length=131072,
    )
    assert res_grad["api_version"] == "v2"
    assert res_grad["gradients"]["kind"] == "gradients"
    assert res_grad["gradients"]["scalar_score"] == pytest.approx(3.42, abs=1e-4)
    assert len(res_grad["gradients"]["top_enhancer_peaks"]) > 0
    grad_view = build_alphagenome_view(res_grad)
    assert grad_view["has_gradients"] is True


def test_alphagenome_real_v2_sdk_importable():
    dna_v2, genome = agw.ensure_alphagenome_client(auto_install=False, api_version="v2")
    assert callable(dna_v2.create)
    assert hasattr(dna_v2.OutputType, "METHYLATION")
    assert hasattr(dna_v2.OutputType, "SC_GENE_EXPRESSION")
    assert hasattr(dna_v2.DnaClient, "predict_interval_gradients")
    assert hasattr(dna_v2.DnaClient, "score_variant")
    assert hasattr(genome.Interval, "from_str")
    assert hasattr(genome.Variant, "from_str")


# --------------------------------------------------------------------------- AlphaGenome: Polyadenylation + REF/ALT custom sequences
def test_alphagenome_polyadenylation_is_a_supported_derived_output():
    assert "POLYADENYLATION" in agw.SUPPORTED_OUTPUT_TYPES
    assert "POLYADENYLATION" in agw.DERIVED_OUTPUT_TYPES
    assert agw.normalize_requested_outputs("RNA_SEQ, polyadenylation") == ["RNA_SEQ", "POLYADENYLATION"]
    # Default API version is now AlphaGenome 2 (v2); explicit v1 remains supported for polyadenylation
    assert agw.normalize_api_version("auto", outputs=["POLYADENYLATION"]) == "v2"
    assert agw.normalize_api_version("v1", outputs=["POLYADENYLATION"]) == "v1"
    assert agw.normalize_requested_outputs(["POLYADENYLATION"], api_version="v2") == ["POLYADENYLATION"]
    # explicit scorer lists keep the derived scorer, blank / recommended resolve by themselves
    assert agw._with_derived_scorers("RNA_SEQ,ATAC", ["POLYADENYLATION"]) == ["RNA_SEQ", "ATAC", "POLYADENYLATION"]
    assert agw._with_derived_scorers("", ["POLYADENYLATION"]) == ""
    assert agw._with_derived_scorers("recommended", ["POLYADENYLATION"]) == "recommended"
    assert agw._with_derived_scorers("RNA_SEQ", []) == "RNA_SEQ"


def test_alphagenome_real_sdk_scores_polyadenylation_but_has_no_such_track():
    for ver in ("v1", "v2"):
        dna_client, _genome = agw.ensure_alphagenome_client(auto_install=False, api_version=ver)
        assert not hasattr(dna_client.OutputType, "POLYADENYLATION")  # derived from RNA_SEQ, never requested as a track
        vs_mod, _is_mod, _ism_mod = agw._import_scorers(api_version=ver)
        assert "POLYADENYLATION" in vs_mod.RECOMMENDED_VARIANT_SCORERS


def test_alphagenome_variant_mode_picks_polyadenylation_scorer():
    vs_mod = types.SimpleNamespace(RECOMMENDED_VARIANT_SCORERS={
        "RNA_SEQ": "rna-scorer", "DNASE": "dnase-scorer", "POLYADENYLATION": "polya-scorer",
    })
    picked = agw._resolve_variant_scorers(
        vs_mod, "HOMO_SAPIENS", agw._with_derived_scorers("", ["POLYADENYLATION"]),
        requested_outputs=["RNA_SEQ", "POLYADENYLATION"],
    )
    assert picked == ["rna-scorer", "polya-scorer"]
    explicit = agw._resolve_variant_scorers(
        vs_mod, "HOMO_SAPIENS", agw._with_derived_scorers("DNASE", ["POLYADENYLATION"]),
        requested_outputs=["DNASE", "POLYADENYLATION"],
    )
    assert explicit == ["dnase-scorer", "polya-scorer"]


def test_alphagenome_sequence_pair_padding_keeps_ref_and_alt_aligned():
    ref = "ACGT" * 10
    snv = ref[:20] + "T" + ref[21:]
    r_p, a_p, r_len, a_len, window = agw.pad_dna_sequence_pair(ref, snv)
    assert (r_len, a_len, window) == (40, 40, 16384)
    assert len(r_p) == len(a_p) == 16384
    offset = (16384 - 40) // 2
    assert r_p[:offset] == "N" * offset and a_p[:offset] == "N" * offset  # same left offset for both
    assert r_p[offset:offset + 40] == ref and a_p[offset:offset + 40] == snv

    deletion = ref[:20] + ref[23:]
    r_p, a_p, r_len, a_len, window = agw.pad_dna_sequence_pair(ref, deletion)
    assert (r_len, a_len) == (40, 37)
    assert a_p.startswith("N" * offset + ref[:20]) and len(a_p) == len(r_p) == 16384

    with pytest.raises(ValueError, match="alternative sequence"):
        agw.pad_dna_sequence_pair(ref, "ACGTX")
    with pytest.raises(ValueError, match="alternative DNA sequence"):
        agw.pad_dna_sequence_pair(ref, "")
    with pytest.raises(ValueError, match="exceeds"):
        agw.pad_dna_sequence_pair("A" * (1048576 + 1), "A")


def test_alphagenome_sequence_pair_difference_summary():
    snv = agw.summarize_sequence_pair_difference("ACGTACGT", "ACGTTCGT")
    assert snv["kind"] == "substitutions" and snv["substitution_count"] == 1
    assert snv["substitutions"] == [{"position": 5, "reference": "A", "alternate": "T"}]
    ins = agw.summarize_sequence_pair_difference("ACGTACGT", "ACGTGGACGT")
    assert ins["kind"] == "insertion" and ins["length_delta"] == 2
    dele = agw.summarize_sequence_pair_difference("ACGTACGT", "ACGT")
    assert dele["kind"] == "deletion" and dele["length_delta"] == -4
    assert agw.summarize_sequence_pair_difference("ACGT", "acgt")["kind"] == "identical"


def test_alphagenome_worker_ref_vs_alt_custom_sequence(monkeypatch):
    calls = _install_fake_alphagenome_sdk(monkeypatch)
    monkeypatch.setenv("ALPHAGENOME_API_KEY", "test-ag-key-12345")
    monkeypatch.delenv("ALPHAGENOME_API_URL", raising=False)

    res = agw.process_alphagenome_job({
        "job_id": "job-ag-pair-001",
        "sequence": "ACGTACGTAC",
        "params": {
            "prediction_mode": "sequence",
            "alt_sequence": ">alt\nACGTTCGTAC",
            "requested_outputs": "RNA_SEQ,DNASE",
        },
    })
    assert res["status"] == "success", res
    payload = json.loads(base64.b64decode(res["output_file_content"]).decode("utf-8"))
    seq_calls = [c for c in calls if c[0] == "sequence"]
    assert len(seq_calls) == 2  # reference, then alternative
    assert payload["api_version"] == "v2"
    assert payload["mode"] == "sequence"
    assert payload["input_sequence_length"] == 10 and payload["alt_sequence_length"] == 10
    assert payload["sequence_comparison"]["kind"] == "substitutions"
    assert "tracks" not in payload
    assert set(payload["reference_tracks"]) == {"RNA_SEQ", "DNASE"}
    assert set(payload["alternate_tracks"]) == {"RNA_SEQ", "DNASE"}
    assert "RNA_SEQ" in payload["variant_effects"]
    from phonos_app.helpers.alphagenome_view import build_alphagenome_view
    view = build_alphagenome_view(payload)
    assert view["title"] == "Custom DNA: Reference vs Alternative"
    assert "1 substitution" in view["headline"]
    assert view["has_tracks"] is True
    assert res["metrics"]["modalities_returned"] == ["DNASE", "RNA_SEQ"]


def test_alphagenome_worker_polyadenylation_requests_rna_track_and_warns_outside_variant_mode(monkeypatch):
    calls = _install_fake_alphagenome_sdk(monkeypatch)
    monkeypatch.setenv("ALPHAGENOME_API_KEY", "test-ag-key-12345")
    monkeypatch.delenv("ALPHAGENOME_API_URL", raising=False)

    out = agw.call_alphagenome_api(
        prediction_mode="sequence", sequence="ACGTACGT", requested_outputs=["POLYADENYLATION"],
    )
    assert out["requested_outputs"] == ["POLYADENYLATION"]
    assert out["derived_outputs"] == ["POLYADENYLATION"]
    assert calls[-1][3] == ["RNA_SEQ"]  # only the RNA-seq track is requested from the model
    assert "RNA_SEQ" in out["tracks"]
    assert "Polyadenylation" in out["warning"] and "Variant mode" in out["warning"]


def test_alphagenome_ref_vs_alt_sequence_is_hosted_only(monkeypatch):
    with pytest.raises(ValueError, match="hosted Google DeepMind AlphaGenome API"):
        agw.call_alphagenome_api(
            sequence="ACGTACGT",
            alt_sequence="ACGTTCGT",
            endpoint_url="http://127.0.0.1:8121/biology/deepmind/alphagenome/predict",
        )


def test_alphagenome_model_definition_declares_new_inputs():
    # custom_params are filtered against the model's custom_fields on submit, so all v2 fields must be declared.
    model = next(m for m in Config.SUPPORTED_MODELS if m.get("id") == "alphagenome")
    fields = {f["name"]: f for f in model["custom_fields"]}
    assert fields["alt_sequence"]["type"] == "textarea"
    assert fields["api_version"]["default"] == "v2"
    assert fields["model_version"]["default"] == "ALL_FOLDS"
    assert "condition" in fields
    assert "cell_conditioning_file" in fields and "cell_conditioning_json" in fields
    assert "interval_scorers" in fields and "include_active_scorers" in fields
    assert "encode_cells" in {o["value"] for o in fields["prediction_mode"]["options"]}
    assert "POLYADENYLATION" in {o["value"] for o in fields["requested_outputs"]["options"]}
    assert "METHYLATION" in {o["value"] for o in fields["requested_outputs"]["options"]}
    assert "POLYADENYLATION" in fields["variant_scorers"]["placeholder"]


# --------------------------------------------------------------------------- AlphaGenome 2 deep I/O & Output Page
def test_alphagenome_v2_defaults_conditions_multi_condition_and_model_version(monkeypatch):
    calls = _install_fake_alphagenome_sdk(monkeypatch)
    monkeypatch.setenv("ALPHAGENOME_API_KEY", "test-ag2-key")
    monkeypatch.delenv("ALPHAGENOME_API_URL", raising=False)

    # Organism-aware mandatory condition defaults
    c_human, def_h = agw.normalize_v2_conditions("", None, organism="HOMO_SAPIENS")
    assert c_human == ["EFO:0002067"] and def_h is True
    c_mouse, def_m = agw.normalize_v2_conditions("", None, organism="MUS_MUSCULUS")
    assert c_mouse == ["UBERON:0002107"] and def_m is True

    # Composite UBERON_CL + multi-condition list
    c_multi, def_multi = agw.normalize_v2_conditions("EFO:0002067, UBERON:0000178_CL:0001054", None, organism="HOMO_SAPIENS")
    assert c_multi == ["EFO:0002067", "UBERON:0000178_CL:0001054"] and def_multi is False

    # Invalid CURIE rejected
    with pytest.raises(ValueError, match="Invalid AlphaGenome 2 condition CURIE"):
        agw.normalize_v2_conditions("not-a-curie", None, organism="HOMO_SAPIENS")

    # Multi-condition v2 prediction merges tracks & forwards model_version=FOLD_1
    out = agw.call_alphagenome_api(
        prediction_mode="interval",
        interval_str="chr22:36193506-36209890",
        sequence_length=16384,
        requested_outputs=["RNA_SEQ", "DNASE"],
        condition="EFO:0002067,UBERON:0002107",
        model_version="FOLD_1",
    )
    assert out["api_version"] == "v2"
    assert out["model_version"] == "FOLD_1"
    assert out["conditions"] == ["EFO:0002067", "UBERON:0002107"]
    assert ("create", "FOLD_1") in calls
    iv_calls = [c for c in calls if c[0] == "interval"]
    assert len(iv_calls) == 2
    assert len(out["tracks"]["RNA_SEQ"]["tracks"]) == 2
    assert {t["biosample_curie"] for t in out["tracks"]["RNA_SEQ"]["tracks"]} == {"EFO:0002067", "UBERON:0002107"}
    assert out["imputation_summary"]["observed"] == 2
    assert out["imputation_summary"]["imputed_supported"] == 2


def test_alphagenome_v2_cell_conditioning_and_encode_cells(monkeypatch, tmp_path):
    calls = _install_fake_alphagenome_sdk(monkeypatch)
    monkeypatch.setenv("ALPHAGENOME_API_KEY", "test-ag2-sc-key")
    monkeypatch.delenv("ALPHAGENOME_API_URL", raising=False)

    # Inline JSON single-cell count matrix
    sc_json = json.dumps({
        "genes": ["ENSG00000141510", "ENSG00000139618", "ENSG00000157764"],
        "cells": [
            {"cell_id": "cell_a", "label": "T_cell", "counts": [12, 0, 5]},
            {"cell_id": "cell_b", "label": "T_cell", "counts": [15, 1, 4]},
            {"cell_id": "cell_c", "label": "B_cell", "counts": [1, 20, 0]},
            {"cell_id": "cell_d", "label": "B_cell", "counts": [0, 18, 2]},
        ],
    })
    out = agw.call_alphagenome_api(
        prediction_mode="encode_cells",
        organism="HOMO_SAPIENS",
        cell_conditioning_json=sc_json,
        cell_condition_name="pbmc_subset",
    )
    assert out["api_version"] == "v2"
    assert out["mode"] == "encode_cells"
    assert any(c[0] == "encode_cells" and c[1] == 4 for c in calls)
    emb = out["cell_embeddings"]
    assert emb["num_cells"] == 4 and emb["latent_dim"] == 16
    assert len(emb["cells"]) == 4
    assert emb["cells"][0]["cell_id"] == "cell_a"
    assert emb["cells"][0]["label"] == "T_cell"
    assert emb["cells"][0]["total_umi"] == 17
    assert emb["mean_pairwise_cosine"] is not None

    # Embeddings TSV + artifacts + view model
    tsv = agw.build_embeddings_tsv(out)
    assert tsv and tsv.startswith("cell_id\tlabel\tpc1\tpc2\ttotal_umi\tdetected_genes\tembedding_norm\tdim_0")
    arts = agw._build_job_artifacts(out, "sc123456")
    fnames = {a["filename"] for a in arts}
    assert "alphagenome_sc123456_embeddings.tsv" in fnames
    assert "alphagenome_sc123456_summary.png" in fnames

    # CSV file loader also works
    csv_path = tmp_path / "counts.csv"
    csv_path.write_text("cell_id,ENSG00000141510,ENSG00000139618\nc1,10,2\nc2,0,15\n", encoding="utf-8")
    adata, meta = agw._load_cell_conditioning_anndata(cell_conditioning_path=str(csv_path))
    assert adata.shape == (2, 2)
    assert meta["num_cells"] == 2 and meta["num_genes"] == 2

    from phonos_app.helpers.alphagenome_view import build_alphagenome_view

    view = build_alphagenome_view(out, metadata={"artifacts_info": arts}, job_id="sc123456")
    assert view is not None
    assert view["has_cell_embeddings"] is True
    assert view["cells_encoded"] == 4 and view["latent_dim"] == 16
    assert "encode_cells" in view["python_snippet"]


def test_alphagenome_v2_raw_scores_cpg_methylation_and_gradients_enhancers(monkeypatch):
    import numpy as np
    import pandas as pd

    # v2 raw-score-only tidy_scores with CpG methylation position and imputation_mode
    fake_vs = types.SimpleNamespace(
        tidy_scores=lambda _scores, **_kw: pd.DataFrame([
            {
                "output_type": "METHYLATION",
                "gene_name": None,
                "cpg_position": 36201700,
                "biosample_name": "K562",
                "biosample_curie": "EFO:0002067",
                "imputation_mode": "observed",
                "variant_scorer": "MethylationScorer",
                "raw_score": -0.412,
            },
            {
                "output_type": "RNA_SEQ",
                "gene_name": "APOL4",
                "gene_type": "protein_coding",
                "biosample_name": "K562",
                "biosample_curie": "EFO:0002067",
                "imputation_mode": "imputed_supported",
                "variant_scorer": "GeneMaskLFCScorer",
                "raw_score": 0.654,
            },
        ]),
    )
    tidied = agw._tidy_anndata_scores(["dummy_adata"], fake_vs)
    assert tidied["has_quantiles"] is False
    assert tidied["total_scores"] == 2
    # Sorted by |raw_score| descending: APOL4 (+0.654) then CpG:36201700 (-0.412)
    assert tidied["rows"][0]["target_label"] == "APOL4"
    assert tidied["rows"][1]["target_label"] == "CpG:36201700"
    assert tidied["rows"][0]["biosample_curie"] == "EFO:0002067"
    assert tidied["by_imputation_mode"]["observed"] == 1
    assert tidied["by_imputation_mode"]["imputed_supported"] == 1

    # Signed E2G gradients + TSS zoom + enhancer BED export
    grad_arr = np.zeros((256, 4), dtype=np.float32)
    grad_arr[60, 0] = 0.012   # strong activating peak
    grad_arr[180, 1] = -0.008  # strong repressive peak
    grad_obj = types.SimpleNamespace(
        gradients=grad_arr,
        interval=types.SimpleNamespace(chromosome="chr17", start=7500000, end=8548576, strand="-"),
        scalar_score=4.21,
        target_gene=types.SimpleNamespace(
            gene_id="ENSG00000141510",
            gene_name="TP53",
            gene_type="protein_coding",
            interval=types.SimpleNamespace(chromosome="chr17", start=7668402, end=7687550, strand="-"),
        ),
        output_type=types.SimpleNamespace(name="RNA_SEQ"),
        track_metadata=pd.DataFrame([{"biosample_name": "K562", "imputation_mode": "observed"}]),
    )
    gs = agw._summarize_gradients_output(grad_obj, profile_bins=64, condition_label="EFO:0002067")
    assert gs["calibrated_threshold"] == pytest.approx(0.0017)
    assert gs["enhancers_above_threshold"] >= 1
    assert len(gs["binned_signed_saliency"]) == 64
    assert len(gs["tss_zoom_saliency"]) > 0
    assert any(p["direction"] == "activating" for p in gs["top_enhancer_peaks"])
    assert any(p["direction"] == "repressive" for p in gs["top_enhancer_peaks"])

    bed = agw.build_enhancers_bed({"gradients": gs, "gene_id": "ENSG00000141510"})
    assert bed and 'track name="AlphaGenome2 Enhancers (TP53)"' in bed and "chr17\t" in bed and "enh_1_TP53_" in bed


def test_alphagenome_v2_output_page_view_model_and_jinja_rendering(flask_app):  # noqa: F811
    from flask import render_template_string
    from phonos_app.helpers.alphagenome_view import build_alphagenome_view

    rich_v2_payload = {
        "status": "success",
        "model": "alphagenome",
        "backend": "google_deepmind_api",
        "api_version": "v2",
        "model_version": "ALL_FOLDS",
        "mode": "variant",
        "organism": "HOMO_SAPIENS",
        "sequence_length": 131072,
        "condition": "EFO:0002067",
        "conditions": ["EFO:0002067"],
        "interval": {"chromosome": "chr22", "start": 36136162, "end": 36267234, "strand": "."},
        "variant": {"chromosome": "chr22", "position": 36201698, "reference_bases": "A", "alternate_bases": "C", "label": "chr22:36201698:A>C"},
        "requested_outputs": ["RNA_SEQ", "METHYLATION"],
        "reference_tracks": {
            "RNA_SEQ": {
                "kind": "tracks",
                "resolution": 1,
                "tracks": [{
                    "track_index": 0, "name": "K562 RNA+", "biosample_name": "K562", "biosample_curie": "EFO:0002067",
                    "imputation_mode": "observed", "strand": "+", "min": 0.0, "max": 2.4, "mean": 0.5, "p95": 1.8,
                    "max_abs_diff": 0.92, "binned_profile": [0.1, 0.5, 2.4, 0.3],
                    "alt_binned_profile": [0.1, 0.6, 1.48, 0.3], "diff_binned_profile": [0.0, 0.1, -0.92, 0.0],
                }],
            },
            "METHYLATION": {
                "kind": "tracks",
                "resolution": 1,
                "tracks": [{
                    "track_index": 0, "name": "K562 Methyl", "biosample_name": "K562", "biosample_curie": "EFO:0002067",
                    "imputation_mode": "imputed_supported", "strand": ".", "min": 0.05, "max": 0.91, "mean": 0.45,
                    "max_abs_diff": 0.31, "binned_profile": [0.2, 0.8, 0.91, 0.1],
                    "alt_binned_profile": [0.2, 0.5, 0.6, 0.1], "diff_binned_profile": [0.0, -0.3, -0.31, 0.0],
                }],
            },
        },
        "variant_effects": {
            "RNA_SEQ": {"max_abs_diff": 0.92, "signed_mean_diff": -0.21},
            "METHYLATION": {"max_abs_diff": 0.31, "signed_mean_diff": -0.15},
        },
        "variant_scores": {
            "total_scores": 2,
            "has_quantiles": False,
            "by_modality": {"RNA_SEQ": {"count": 1, "max_raw": -0.88}, "METHYLATION": {"count": 1, "max_raw": -0.31}},
            "rows": [
                {"output_type": "RNA_SEQ", "gene_name": "APOL4", "gene_type": "protein_coding", "biosample_name": "K562",
                 "biosample_curie": "EFO:0002067", "imputation_mode": "observed", "variant_scorer": "GeneMaskLFCScorer", "raw_score": -0.88},
                {"output_type": "METHYLATION", "cpg_position": 36201698, "biosample_name": "K562",
                 "biosample_curie": "EFO:0002067", "imputation_mode": "imputed_supported", "variant_scorer": "MethylationScorer", "raw_score": -0.31},
            ],
        },
        "elapsed_seconds": 2.15,
    }
    arts_meta = {"artifacts_info": [{"filename": "alphagenome_job1_scores.tsv", "size_bytes": 2048}]}
    view = build_alphagenome_view(rich_v2_payload, metadata=arts_meta, job_id="job1")
    assert view is not None
    assert view["model_family"] == "AlphaGenome 2"
    assert view["has_quantiles"] is False
    assert view["imputation_summary"] == {"observed": 1, "imputed_supported": 1, "imputed_exploratory": 0}
    assert len(view["insights"]) >= 3
    assert len(view["external_links"]) == 2  # UCSC hg38 + Ensembl
    assert any("alphagenome_job1_scores.tsv" in a["url"] for a in view["artifacts"])
    assert "from alphagenome.models.v2 import" in view["python_snippet"]

    # Render the Jinja partial with Flask to confirm zero template errors
    with flask_app.test_request_context():
        html = render_template_string("{% include 'partials/_alphagenome_overview.html' %}", alphagenome_view=view)
    assert "AlphaGenome 2 · ALL_FOLDS" in html
    assert "AlphaGenome 2 Imputation Provenance" in html
    assert "Stacked Multi-Modality" in html
    assert "agv-scores-tornado" in html
    assert "UCSC (hg38)" in html
    assert "Python (v2)" in html

    # Backwards compatibility: legacy v1 payload renders cleanly too
    legacy_v1 = {
        "mode": "sequence",
        "organism": "HOMO_SAPIENS",
        "sequence_length": 16384,
        "tracks": {"RNA_SEQ": {"tracks": [{"track_index": 0, "name": "legacy_track", "max": 1.2, "binned_profile": [0.1, 1.2]}]}},
    }
    v1_view = build_alphagenome_view(legacy_v1)
    assert v1_view is not None and v1_view["model_family"] == "AlphaGenome 1"
    with flask_app.test_request_context():
        html_v1 = render_template_string("{% include 'partials/_alphagenome_overview.html' %}", alphagenome_view=v1_view)
    assert "AlphaGenome 1" in html_v1


def test_alphagenome_api_info_and_live_metadata_v2(flask_app, monkeypatch):  # noqa: F811
    admin = _client(flask_app, 1)
    _install_fake_alphagenome_sdk(monkeypatch)
    monkeypatch.setenv("ALPHAGENOME_API_KEY", "ag-v2-meta-key")
    monkeypatch.delenv("ALPHAGENOME_API_URL", raising=False)

    r_info = admin.get("/api/alphagenome/info")
    assert r_info.status_code == 200
    info = r_info.get_json()
    assert info["model_family"] == "AlphaGenome 2"
    assert info["default_api_version"] == "v2"
    assert "encode_cells" in info["supported_modes"]
    assert "ALL_FOLDS" in info["supported_model_versions"]

    r_meta = admin.get("/api/alphagenome/metadata?api_version=v2&live=1&organism=HOMO_SAPIENS&q=K562")
    assert r_meta.status_code == 200
    meta = r_meta.get_json()
    assert meta["api_version"] == "v2"
    assert meta["live_conditions"] and meta["live_conditions"][0]["curie"] == "EFO:0002067"
    assert meta["live_conditions"][0]["observed_count"] == 4
