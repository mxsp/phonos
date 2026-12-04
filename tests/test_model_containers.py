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


def test_boltz_build_command_and_affinity(tmp_path):
    server = load_server("boltz2")
    # Affinity flag on a ligand (NVIDIA shape) selects that ligand as the binder.
    spec = server.build_spec(
        {"polymers": [{"id": "A", "molecule_type": "protein", "sequence": "MK"}],
         "ligands": [{"id": "L", "smiles": "CCO", "predict_affinity": True}]}, str(tmp_path))
    assert spec["properties"] == [{"affinity": {"binder": "L"}}]
    # Flat form: top-level predict_affinity falls back to the first ligand.
    flat = server.build_spec({"sequence": "MK", "ligand_smiles": "CCO", "predict_affinity": True}, str(tmp_path))
    assert flat["properties"] == [{"affinity": {"binder": "L"}}]

    cmd = server.build_command({"recycling_steps": 5, "sampling_steps": 100, "diffusion_samples": 3,
                                "write_full_pae": True, "seed": 7}, "in.yaml", "out")
    assert arg(cmd, "--recycling_steps") == "5" and arg(cmd, "--sampling_steps") == "100"
    assert arg(cmd, "--diffusion_samples") == "3" and arg(cmd, "--seed") == "7"
    assert "--write_full_pae" in cmd and "--use_potentials" in cmd
    # Out-of-range values are refused, not clamped silently.
    for bad in ({"recycling_steps": 99}, {"diffusion_samples": 0}, {"sampling_steps": 5}):
        with pytest.raises(ValueError):
            server.build_command(bad, "in.yaml", "out")


def test_openfold3_accepts_nvidia_molecules_shape():
    server = load_server("openfold3")
    q = server.build_query({"inputs": [{"molecules": [
        {"type": "protein", "id": "A", "sequence": "mkt"},
        {"type": "dna", "id": "B", "sequence": "acgt"},
        {"type": "ligand", "id": "L", "smiles": "CCO"},
        {"type": "ligand", "id": "C", "ccd_codes": ["HEM"]}]}]})
    chains = q["queries"]["query"]["chains"]
    assert {"molecule_type": "protein", "chain_ids": "A", "sequence": "MKT"} in chains
    assert {"molecule_type": "dna", "chain_ids": "B", "sequence": "ACGT"} in chains
    assert {"molecule_type": "ligand", "chain_ids": "L", "smiles": "CCO"} in chains
    assert {"molecule_type": "ligand", "chain_ids": "C", "ccd_codes": "HEM"} in chains
    # A ligand-only query (no polymer) and bad molecule letters are refused.
    with pytest.raises(ValueError):
        server.build_query({"inputs": [{"molecules": [{"type": "ligand", "id": "L", "smiles": "CCO"}]}]})
    with pytest.raises(ValueError):
        server.build_query({"inputs": [{"molecules": [{"type": "protein", "id": "A", "sequence": "123"}]}]})


def test_diffdock_honors_no_final_step_noise(monkeypatch, tmp_path):
    server = load_server("diffdock")
    (tmp_path / "default_inference_args.yaml").write_text(
        "samples_per_complex: 10\ninference_steps: 20\nactual_steps: 19\nno_final_step_noise: true\n")
    server.STATE["repo"] = str(tmp_path)
    seen = {}

    def fake_run(cmd, **_):
        seen["config"] = Path(arg(cmd, "--config")).read_text()
        out = Path(arg(cmd, "--out_dir"), "complex_0")
        out.mkdir(parents=True)
        (out / "rank1_confidence0.5.sdf").write_text("pose")
        return completed()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    server.infer({"protein": PDB, "ligand": "CCO", "ligand_file_type": "txt",
                  "steps": 10, "no_final_step_noise": False})
    assert "no_final_step_noise: False" in seen["config"]
    # time_divisions below the step count is refused rather than silently ignored.
    with pytest.raises(ValueError):
        server.infer({"protein": PDB, "ligand": "CCO", "ligand_file_type": "txt",
                      "steps": 20, "time_divisions": 5})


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


@pytest.mark.parametrize("name", ["prott5", "dnabert2", "nucleotide-transformer"])
def test_sequence_embedding_servers_validate_input(name):
    server = load_server(name)
    with pytest.raises(ValueError):
        server.collect({})
    with pytest.raises(ValueError):
        server.collect({"sequence": "AC GT 123"})
    with pytest.raises(ValueError):
        server.collect({"sequences": ["ACGT"] * (server.MAX_SEQS + 1)})


def test_prott5_maps_rare_residues_and_spaces_tokens():
    server = load_server("prott5")
    assert server.collect({"sequence": " mk tu "}) == ["MKTU"]
    assert server.to_tokens("MKTUB") == "M K T X X"


def test_dna_servers_accept_rna_letters():
    for name in ("dnabert2", "nucleotide-transformer"):
        assert load_server(name).collect({"sequences": ["acgu", "NNAC"]}) == ["ACGT", "NNAC"]


def test_chemberta_splits_smiles_and_rejects_text():
    server = load_server("chemberta")
    assert server.collect({"smiles": "CCO\nc1ccccc1"}) == ["CCO", "c1ccccc1"]
    assert server.collect({"smiles_list": ["CC(=O)O"]}) == ["CC(=O)O"]
    with pytest.raises(ValueError):
        server.collect({"smiles": "hello world!"})
    with pytest.raises(ValueError):
        server.collect({})


def test_dnabert2_build_removes_triton():
    assert "pip uninstall -y triton" in (MODELS / "dnabert2" / "Dockerfile").read_text()


def test_omegafold_and_chai_validate_sequences():
    omega, chai = load_server("omegafold"), load_server("chai1")
    assert omega.clean(" mk t ") == "MKT"
    with pytest.raises(ValueError):
        omega.clean("MK1")
    with pytest.raises(ValueError):
        omega.clean("A" * (omega.MAX_LEN + 1))
    fasta = chai.build_fasta({"sequence": "mkt", "ligand_smiles": "CCO"})
    assert fasta == ">protein|name=A\nMKT\n>ligand|name=L\nCCO\n"
    with pytest.raises(ValueError):
        chai.build_fasta({"sequence": "MKT", "ligand_smiles": "bad smiles; rm"})


def test_rfdiffusion_refuses_contig_injection():
    server = load_server("rfdiffusion")
    base = server.parse({})
    assert (base["contigs"], base["num_designs"], base["input_pdb"]) == ("100-100", 1, "")
    spec = server.parse({"contigs": "A1-20/0 50-60", "num_designs": "2"})
    assert (spec["contigs"], spec["num_designs"]) == ("A1-20/0 50-60", 2)
    for bad in ({"contigs": "100]; rm -rf /"}, {"num_designs": 99}, {"num_designs": "x"}, {"input_pdb": "hello"}):
        with pytest.raises(ValueError):
            server.parse(bad)


def test_rfdiffusion_passes_binder_parameters(monkeypatch, tmp_path):
    server = load_server("rfdiffusion")
    spec = server.parse({"contigs": "A1-20/0 50-60", "num_designs": 3, "hotspot_res": "a50, A51",
                         "diffusion_steps": 30, "noise_scale": 0.5, "partial_T": 10,
                         "input_pdb": PDB})
    assert spec["hotspot_res"] == ["A50", "A51"]
    assert spec["num_designs"] == 3 and spec["diffusion_steps"] == 30
    assert spec["noise_scale"] == 0.5 and spec["partial_T"] == 10
    # num_designs now goes up to 8 (the card's cap), and partial_T must sit inside the schedule.
    assert server.parse({"num_designs": 8})["num_designs"] == 8
    for bad in ({"hotspot_res": ["A50", "bad!"]}, {"diffusion_steps": 20, "partial_T": 99},
                {"noise_scale": 9}):
        with pytest.raises(ValueError):
            server.parse(bad)

    seen = {}

    def fake_run(cmd, **_):
        seen["cmd"] = cmd
        prefix = next(p.split("=", 1)[1] for p in cmd if p.startswith("inference.output_prefix="))
        Path(prefix + "_0.pdb").write_text(PDB)  # {work}/design_0.pdb, matched by the real glob
        return completed()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    out = server.infer({"contigs": "50-60", "num_designs": 2, "hotspot_res": ["A50"],
                        "diffusion_steps": 30, "noise_scale": 0.5, "input_pdb": PDB})
    cmd = " ".join(seen["cmd"])
    assert "ppi.hotspot_res=[A50]" in cmd
    assert "diffuser.T=30" in cmd and "denoiser.noise_scale_ca=0.5" in cmd
    assert out["pdbs"] == [PDB]


def test_gnina_parses_request_and_poses():
    server = load_server("gnina")
    sdf = "mol\n\n\nM  END\n> <minimizedAffinity>\n-7.5\n\n> <CNNscore>\n0.91\n\n$$$$\nmol2\nM  END\n$$$$\n"
    blocks, scores = server.split_poses(sdf)
    assert len(blocks) == 2 and scores[0] == {"affinity": -7.5, "cnn_score": 0.91}
    assert scores[1] == {"affinity": None, "cnn_score": None}
    _, _, poses, box = server.parse({"protein": PDB, "ligand": "x\nM  END", "center": [1, 2, 3], "size": 20})
    assert poses == 5 and box == ([1.0, 2.0, 3.0], 20.0)
    with pytest.raises(ValueError):
        server.parse({"protein": PDB, "ligand": "CCO"})
    with pytest.raises(ValueError):
        server.parse({"protein": PDB, "ligand": "M  END", "center": [1, 2]})


def test_p2rank_parses_padded_csv():
    server = load_server("p2rank")
    csv_text = ("name,rank,score,probability,sas_points,surf_atoms,center_x,center_y,center_z,residue_ids,surf_atom_ids\n"
                "pocket1,1,10.5,0.8,50,30,1.5,2.5,3.5,A_1 A_2 A_3,1 2 3\n")
    pockets = server.parse_predictions(csv_text)
    assert pockets == [{"rank": 1, "score": 10.5, "probability": 0.8, "center": [1.5, 2.5, 3.5],
                        "residues": ["A_1", "A_2", "A_3"]}]


def test_foldseek_parses_and_ranks_hits():
    server = load_server("foldseek")
    m8 = "q\t1abc_A\t0.9\t100\t1e-20\t200\nq\t2xyz_B\t0.5\t80\t1e-5\t90\nbroken\nq\t3\tx\t1\t1\t1\n"
    hits = server.parse_hits(m8, 1)
    assert [h["target"] for h in hits] == ["1abc_A"]
    with pytest.raises(ValueError):
        server.infer({"structure": "nope"})


def test_openfold3_query_shape_and_validation():
    server = load_server("openfold3")
    q = server.build_query({"sequence": "mkt", "ligand_smiles": "CCO"})
    assert q["queries"]["query"]["chains"] == [
        {"molecule_type": "protein", "chain_ids": "A", "sequence": "MKT"},
        {"molecule_type": "ligand", "chain_ids": "B", "smiles": "CCO"}]
    with pytest.raises(ValueError):
        server.build_query({"sequence": "MKT", "ligand_smiles": "x y"})
    with pytest.raises(ValueError):
        server.build_query({})


def test_alphafold2_picks_msa_source(tmp_path, monkeypatch):
    server = load_server("alphafold2")
    assert server.clean(" mkt ") == "MKT"
    with pytest.raises(ValueError):
        server.clean("MK-")
    monkeypatch.setattr(server, "MSA_URL", "")
    monkeypatch.setattr(server, "PUBLIC_MSA", False)
    path, extra = server.plan("MKT", str(tmp_path))
    assert path.endswith("query.fasta") and extra == ["--msa-mode", "single_sequence"]
    monkeypatch.setattr(server, "PUBLIC_MSA", True)
    assert server.plan("MKT", str(tmp_path))[1] == ["--msa-mode", "mmseqs2_uniref_env"]


def test_alphafold2_uses_local_msa_service(tmp_path, monkeypatch):
    server = load_server("alphafold2")
    monkeypatch.setattr(server, "MSA_URL", "http://127.0.0.1:8140")
    seen = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"a3m": ">query\\nMKT\\n"}'

    def fake_open(req, timeout):
        seen["url"] = req.full_url
        return Resp()

    monkeypatch.setattr(server.urllib.request, "urlopen", fake_open)
    path, extra = server.plan("MKT", str(tmp_path))
    assert seen["url"] == "http://127.0.0.1:8140/v1/msa" and extra == []
    assert path.endswith("query.a3m") and open(path).read().startswith(">query")
