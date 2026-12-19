"""Static checks for the Chai-1 / AlphaFold2 (ColabFold) recipes and the ``phonos-model`` helper (no Docker, no GPU).

They guard what broke the cloud deploys on 2026-12-18: floating dependencies (an unpinned chai_lab, ColabFold HEAD,
jax[cuda12]) and a stack that was only imported on the first request of a paid GPU.
"""
import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest

MODELS = Path(__file__).resolve().parents[1] / "deploy" / "models"


def _text(rel):
    return (MODELS / rel).read_text(encoding="utf-8")


def test_chai1_recipe_is_pinned_and_import_checked():
    df = _text("chai1/Dockerfile")
    assert re.search(r"^ARG CHAI_LAB_VERSION=\d+\.\d+\.\d+$", df, re.M), "chai_lab must be pinned"
    assert 'pip install "chai_lab==${CHAI_LAB_VERSION}"' in df
    assert re.search(r"^ARG CHAI_TORCH_VERSION=\d+\.\d+\.\d+$", df, re.M)
    # a --no-deps swap to the latest torch lost libcufile.so.0 (2026-12-18); the cuda branch must install WITH deps
    cuda_branch = df.split('[ "$TORCH_CUDA" != "cu124" ]', 1)[1].split("else", 1)[0]
    assert "--no-deps" not in cuda_branch
    assert "import torch, chai_lab" in df.split("RUN pip install", 1)[1].split("WORKDIR", 1)[0]


def test_alphafold2_recipe_is_pinned_and_import_checked():
    df = _text("alphafold2/Dockerfile")
    assert re.search(r"^ARG COLABFOLD_REF=[0-9a-f]{40}$", df, re.M), "ColabFold must be pinned to a commit"
    assert re.search(r"^ARG JAX_VERSION=\d+\.\d+\.\d+$", df, re.M)
    assert "ColabFold@${COLABFOLD_REF}" in df and "jax[cuda12]==${JAX_VERSION}" in df
    assert "from alphafold.relax import amber_minimize, cleanup" in df  # the openmm extra, checked at build time


def test_compose_services_match_the_recipes():
    yaml = pytest.importorskip("yaml")
    svc = yaml.safe_load(_text("docker-compose.yml"))["services"]
    assert {"chai1", "chai1-gpu", "alphafold2", "alphafold2-gpu"} <= set(svc)
    for name, s in svc.items():
        assert (MODELS / s["build"]["dockerfile"]).is_file(), name
        assert all(p.startswith("127.0.0.1:") for p in s["ports"]), "models have no authentication: loopback only"
    assert svc["chai1-gpu"]["build"]["args"]["DEVICE"] == "cuda"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_phonos_model_script_parses_and_reads_ports_from_the_readme():
    script = MODELS / "phonos-model"
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0
    body = script.read_text(encoding="utf-8")
    readme = _text("README.md")
    ports = {}
    for mid in ("chai1", "alphafold2"):
        # the same lookup the script does: the model's row in the README catalog table
        m = re.search(rf"^\| `{mid}` \|[^|]*\|\s*`(\d+)`", readme, re.M)
        assert m, mid
        ports[mid] = int(m.group(1))
    assert ports == {"chai1": 8112, "alphafold2": 8108}
    assert "default_port()" in body and "--gpus all" in body and "--restart no" in body
    # the torch wheel rule must stay the same as model_deploy.torch_cuda_for (Blackwell = compute capability >= 10)
    assert "1[0-9].*|[2-9][0-9].*) TORCH_CUDA=cu128" in body


def test_smoke_test_reads_plddt_from_ca_bfactors():
    spec = importlib.util.spec_from_file_location("smoke_test", MODELS / "smoke_test.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pdb = "\n".join(
        f"ATOM  {i:5d}  {name:<3} ALA A{i:4d}    {0.0:8.3f}{0.0:8.3f}{0.0:8.3f}  1.00{b:6.2f}           C"
        for i, (name, b) in enumerate([("N", 10.0), ("CA", 90.0), ("C", 10.0), ("CA", 70.0)], 1))
    assert mod.mean_plddt(pdb) == pytest.approx(80.0)
    assert mod.mean_plddt("") is None
    assert len(mod.UBIQUITIN) == 76


def test_smoke_test_backbone_check_accepts_a_chain_and_rejects_garbage():
    spec = importlib.util.spec_from_file_location("smoke_test", MODELS / "smoke_test.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def pdb(coords):
        return "\n".join(f"ATOM  {i:5d}  CA  GLY A{i:4d}    {x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00           C"
                         for i, (x, y, z) in enumerate(coords, 1))

    chain = mod.ca_chain(pdb([(3.8 * i, 0.0, 0.0) for i in range(60)]))
    steps = mod.ca_steps(chain)
    assert len(chain) == 60 and all(abs(s - 3.8) < 1e-6 for s in steps)
    scattered = mod.ca_steps(mod.ca_chain(pdb([(10.0 * i, 0.0, 0.0) for i in range(60)])))
    assert max(scattered) > 4.3  # disconnected residues are what the quality gate must reject
    assert mod.PATHS["rfdiffusion"] == "/biology/ipd/rfdiffusion/generate"


def test_rfdiffusion_image_carries_dgls_runtime_dependencies():
    # 2026-12-18: the first request failed with "No module named 'pandas'" from dgl/data/movielens.py (DGL is unpacked
    # from its conda package without dependencies), after a paid H100 had built the image.
    text = (MODELS / "rfdiffusion" / "Dockerfile").read_text()
    install = text.split("torchdata", 1)[1].split("&&", 1)[0] if "torchdata" in text else ""
    assert "pandas" in install and "pyyaml" in install
    assert 'import pandas, yaml' in text  # the build fails if one is missing


def test_esmfold_gets_enough_host_ram_on_a_gpu_to_load():
    # 2026-12-18: the GPU default (half of min_ram_gb, plus 25 %) was 10 GB and ESMFold was OOM-killed while loading.
    from phonos_app.helpers import model_catalog, resource_guard

    model = next(m for m in model_catalog.CATALOG if m["id"] == "esmfold") if hasattr(model_catalog, "CATALOG") else None
    if model is None:  # the list has another name in this checkout: find the first list of dicts that holds esmfold
        model = next(m for v in vars(model_catalog).values() if isinstance(v, list) for m in v
                     if isinstance(m, dict) and m.get("id") == "esmfold")
    plan = resource_guard.plan_memory(model, 200 * resource_guard.GIB, gpu=True)
    assert plan["limit"] >= 24 * resource_guard.GIB


def test_rfdiffusion_unconditional_design_does_not_depend_on_site_packages_examples():
    # 2026-12-18: the first real request failed with FileNotFoundError .../site-packages/examples/input_pdbs/1qys.pdb:
    # RFdiffusion's unconditional fallback is relative to the installed package, and pip does not install examples/.
    server = (MODELS / "rfdiffusion" / "server.py").read_text()
    assert 'inference.input_pdb={REPO}/examples/input_pdbs/1qys.pdb' in server
    assert "REPO = " in server and "/opt/RFdiffusion" in server
    assert "test -f /opt/RFdiffusion/examples/input_pdbs/1qys.pdb" in (MODELS / "rfdiffusion" / "Dockerfile").read_text()
