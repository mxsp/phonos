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
    assert {"molecule_type": "protein", "chain_ids": ["A"], "sequence": "MKT"} in chains
    assert {"molecule_type": "dna", "chain_ids": ["B"], "sequence": "ACGT"} in chains
    assert {"molecule_type": "ligand", "chain_ids": ["L"], "smiles": "CCO"} in chains
    assert {"molecule_type": "ligand", "chain_ids": ["C"], "ccd_codes": ["HEM"]} in chains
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


def test_diffdock_warmup_uses_bundled_examples_and_retries(tmp_path, monkeypatch):
    server = load_server("diffdock")
    repo = tmp_path / "repo"
    examples = repo / "examples"
    examples.mkdir(parents=True)
    for name in ("6moa", "1a46"):
        (examples / f"{name}_protein_processed.pdb").write_text(f"ATOM {name}")
        (examples / f"{name}_ligand.sdf").write_text(f"LIG {name} M  END")
    (repo / "inference.py").write_text("")
    monkeypatch.setattr(server, "find_repo", lambda: str(repo))
    monkeypatch.setenv("DIFFDOCK_CACHE_DIR", str(tmp_path / "cache"))
    calls = []

    def fake_dock(protein, ligand, ligand_type, poses, steps, **kw):
        calls.append((protein, ligand, ligand_type, poses, steps))
        if len(calls) == 1:
            raise RuntimeError("No edges and no nodes")
        return ["pose"], [0.5]

    monkeypatch.setattr(server, "dock", fake_dock)
    server.load()
    assert len(calls) == 2
    assert calls[0][1].startswith("LIG 6moa") and calls[1][1].startswith("LIG 1a46")
    assert calls[0][2:] == ("sdf", 1, 20) and calls[1][2:] == ("sdf", 1, 20)
    assert (tmp_path / "cache" / ".diffdock_warmup_ok").is_file()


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


def test_evo2_reports_per_base_confidence_from_a_forward_pass():
    """The local Evo 2 API has no sampled_probs: one forward pass over prompt+generated supplies them."""
    torch = pytest.importorskip("torch")
    server = load_server("evo2")

    class Tok:
        code = {"A": 0, "C": 1, "G": 2, "T": 3}

        def tokenize(self, seq):
            return [self.code[ch] for ch in seq]

    class Net(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.w = torch.nn.Parameter(torch.zeros(1))

    class Fake:
        tokenizer = Tok()
        model = Net()

        def generate(self, **kwargs):
            return types.SimpleNamespace(sequences=["ATGCC"])

        def forward(self, ids):
            length = ids.shape[1]
            logits = torch.full((1, length, 8), -6.0)
            logits[0, torch.arange(length - 1), ids[0, 1:]] = 6.0
            return logits, None

    server.MODEL["model"] = Fake()
    out = server.infer({"sequence": "atg", "num_tokens": "2", "enable_sampled_probs": True})
    assert len(out["sampled_probs"]) == 2                     # only the two generated bases
    assert all(0.9 < p <= 1.0 for p in out["sampled_probs"])

    class NoForward(Fake):
        def forward(self, ids):
            raise RuntimeError("no forward here")

    server.MODEL["model"] = NoForward()
    out = server.infer({"sequence": "atg", "num_tokens": "2", "enable_sampled_probs": True})
    assert out["sampled_probs"] == [] and out["sequence"] == "ATGCC"   # a missing score never fails a job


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


def test_admet_ai_parses_smiles_and_validates_options(monkeypatch):
    server = load_server("admet-ai")
    monkeypatch.setattr(server, "_canonicalize", lambda smi: smi)

    spec = server.parse({
        "smiles": "# comment\nCC(=O)Oc1ccccc1C(=O)O aspirin\nc1ccccc1\n",
        "include_physchem": "true",
        "include_drugbank_percentiles": True,
        "atc_code": "Nervous System",
        "property_group": "Toxicity",
    })
    assert [(m["name"], m["smiles"]) for m in spec["molecules"]] == [
        ("aspirin", "CC(=O)Oc1ccccc1C(=O)O"),
        ("molecule_2", "c1ccccc1"),
    ]
    assert spec["atc_code"] == "nervous system"
    assert spec["property_group"] == "toxicity" and spec["group_filter"] == "Toxicity"

    # molecules list shape (e.g. piped from REINVENT4 / MolMIM) and ligand_file override
    piped = server.parse({"molecules": [{"smiles": "CCO", "name": "ethanol"}]})
    assert piped["molecules"][0]["name"] == "ethanol" and piped["molecules"][0]["smiles"] == "CCO"
    overridden = server.parse({"smiles": "CC(=O)O", "ligand_file": "c1ccccc1 benzene\n"})
    assert overridden["molecules"] == [{"name": "benzene", "smiles": "c1ccccc1", "canonical_smiles": "c1ccccc1"}]

    for bad in (
        {},
        {"smiles": "bad!smiles"},
        {"smiles": "C" * (server.MAX_SMILES_LEN + 1)},
        {"smiles": "CCO", "property_group": "bogus"},
        {"smiles": "CCO", "include_drugbank_percentiles": False, "atc_code": "nervous system"},
        {"smiles": "CCO", "atc_code": "bad; rm -rf /"},
        {"smiles_list": ["CCO"] * (server.MAX_MOLS + 1)},
    ):
        with pytest.raises(ValueError):
            server.parse(bad)


def test_admet_ai_formats_groups_summary_and_restores_model_state(monkeypatch):
    server = load_server("admet-ai")
    monkeypatch.setattr(server, "_canonicalize", lambda smi: smi)

    class FakeModel:
        def __init__(self):
            self.include_physchem = True
            self.drugbank = "REF"
            self.atc_code = None
            self.calls = []

        def predict(self, smiles):
            self.calls.append((list(smiles), self.include_physchem, self.drugbank, self.atc_code))
            rows = []
            for _ in smiles:
                row = {
                    "molecular_weight": 180.15899,
                    "QED": 0.55012,
                    "BBB_Martins": 0.91234,
                    "hERG": 0.04123,
                    "DILI": float("nan"),
                }
                if self.drugbank is not None:
                    row["molecular_weight_drugbank_approved_percentile"] = 22.56789
                    row["hERG_drugbank_approved_percentile"] = 12.34567
                rows.append(row)
            return rows

    fake = FakeModel()
    monkeypatch.setitem(server.STATE, "model", fake)
    monkeypatch.setitem(server.STATE, "version", "2.0.1")

    out = server.infer({"smiles": "CC(=O)Oc1ccccc1C(=O)O aspirin", "property_group": "toxicity"})
    assert out["model"] == "admet-ai" and out["count"] == 1
    mol = out["molecules"][0]
    assert mol["name"] == "aspirin" and mol["smiles"] == "CC(=O)Oc1ccccc1C(=O)O"
    assert mol["summary"]["molecular_weight"] == 180.159
    assert mol["summary"]["DILI"] is None  # NaN sanitized for JSON safety
    assert set(mol["groups"]) == {"Toxicity"}
    assert mol["predictions"] == {"hERG": 0.0412, "DILI": None}
    assert mol["drugbank_percentiles"] == {"hERG": 12.3457}

    # Disabling DrugBank percentiles skips percentile computation and restores model.drugbank afterwards.
    no_pct = server.infer({"smiles": "CCO", "include_drugbank_percentiles": False})
    assert "drugbank_percentiles" not in no_pct["molecules"][0]
    assert fake.calls[-1][2] is None and fake.drugbank == "REF" and fake.atc_code is None


def test_thermompnn_parses_inputs_and_residue_map():
    server = load_server("thermompnn")
    gapped_pdb = (
        "ATOM      1  CA  ALA A  10       0.000   0.000   0.000  1.00  0.00           C\n"
        "ATOM      2  CA  LYS A  11       3.800   0.000   0.000  1.00  0.00           C\n"
        "ATOM      3  CA  GLY A  13       7.600   0.000   0.000  1.00  0.00           C\n"
    )
    chain, idx_to_res, res_to_idx = server.extract_chain_residue_map(gapped_pdb)
    assert chain == "A"
    # Position 12 is missing (gap at seq_index 2), so residue 13 maps to seq_index 3.
    assert idx_to_res == {0: ("10", "A"), 1: ("11", "K"), 3: ("13", "G")}
    assert res_to_idx["13"] == (3, "G")

    spec = server.parse({"input_pdb": gapped_pdb, "mutations": "A:A10V, G13W", "top_k": "5", "exclude_cysteine": True})
    assert spec["chain"] == "A" and len(spec["mutations"]) == 2
    assert spec["top_k"] == 5 and spec["exclude_cysteine"] is True

    pos_spec = server.parse({"input_pdb": gapped_pdb, "positions": "10-11, 13"})
    assert pos_spec["positions"] == {"10", "11", "13"}

    for bad in (
        {},
        {"input_pdb": "not a pdb"},
        {"input_pdb": gapped_pdb, "chain": "A;rm"},
        {"input_pdb": gapped_pdb, "mutations": "BADMUT"},
        {"input_pdb": gapped_pdb, "chain": "B", "mutations": "A:A10V"},
        {"input_pdb": gapped_pdb, "positions": "20-10"},
        {"input_pdb": gapped_pdb, "top_k": 500},
    ):
        with pytest.raises(ValueError):
            server.parse(bad)


def test_thermompnn_scores_targeted_and_ssm_with_mutant_sequences(monkeypatch):
    server = load_server("thermompnn")
    gapped_pdb = (
        "ATOM      1  CA  ALA A  10       0.000   0.000   0.000  1.00  0.00           C\n"
        "ATOM      2  CA  LYS A  11       3.800   0.000   0.000  1.00  0.00           C\n"
        "ATOM      3  CA  GLY A  13       7.600   0.000   0.000  1.00  0.00           C\n"
    )

    def fake_parse(_path, chains):
        return [{"name": "test", "seq": "AK-G", "num_of_chains": 1}]

    def fake_model(_pdb, muts):
        scores = {("A", "C"): -2.5, ("A", "V"): -1.2, ("K", "E"): 0.8, ("G", "W"): -0.6}
        return [{"ddG": scores.get((m.wildtype, m.mutation), 0.5)} for m in muts], None

    monkeypatch.setitem(server.STATE, "alt_parse_pdb", fake_parse)
    monkeypatch.setitem(server.STATE, "model", fake_model)

    # Targeted mode
    out = server.infer({"input_pdb": gapped_pdb, "mutations": "A10V, K11E, G13W"})
    assert out["mode"] == "targeted" and out["num_mutations_scored"] == 3
    assert out["wildtype_sequence"] == "AKG"
    assert out["top_stabilizing"][0]["mutation"] == "A10V"
    assert out["top_stabilizing"][0]["ddg"] == -1.2
    assert out["top_stabilizing"][0]["sequence"] == "VKG"
    assert len(out["mutations"]) == 3

    # Wildtype mismatch is rejected clearly
    with pytest.raises(ValueError, match="Wildtype mismatch"):
        server.infer({"input_pdb": gapped_pdb, "mutations": "M10V"})

    # SSM mode with exclude_cysteine skips A10C (-2.5) in top picks and highlights A10V (-1.2)
    ssm = server.infer({"input_pdb": gapped_pdb, "exclude_cysteine": True, "top_k": 2})
    assert ssm["mode"] == "ssm" and ssm["num_mutations_scored"] == 3 * 19
    assert ssm["top_stabilizing"][0]["mutation"] == "A10V"
    assert len(ssm["per_position"]) == 3 and ssm["per_position"][0]["best_mutation"] == "A10V"
    assert "mutations" not in ssm


def test_amplify_parses_modes_and_validates_mutations():
    server = load_server("amplify")
    emb = server.parse({"sequence": ">demo\nMKTAY\n"})
    assert emb == {"mode": "embeddings", "sequences": ["MKTAY"], "mutations": [], "top_k": 10}

    batch = server.parse({"sequences": "MKT\n>hdr\nACDE\n", "mode": "score"})
    assert batch["mode"] == "score" and batch["sequences"] == ["MKT", "ACDE"]

    mut = server.parse({"sequence": "MKTAY", "mode": "mutate", "mutations": "M1V, K2R", "top_k": "5"})
    assert [(m["mutation"], m["position"]) for m in mut["mutations"]] == [("M1V", 1), ("K2R", 2)]
    assert mut["top_k"] == 5

    for bad in (
        {},
        {"sequence": "MK123"},
        {"sequence": "MKT", "mode": "invalid"},
        {"sequence": "MKT", "mode": "mutate", "mutations": "A1V"},  # wildtype mismatch
        {"sequence": "MKT", "mode": "mutate", "mutations": "M99V"},  # out of range
        {"sequence": "MKT", "mode": "mutate", "mutations": "BAD!"},
        {"sequences": ["MKT"] * (server.MAX_SEQS + 1)},
    ):
        with pytest.raises(ValueError):
            server.parse(bad)


def test_amplify_dispatches_embeddings_mutate_and_score(monkeypatch):
    server = load_server("amplify")
    monkeypatch.setitem(server.MODEL, "model", "stub_model")
    monkeypatch.setitem(server.MODEL, "tok", "stub_tok")
    monkeypatch.setattr(server, "_embed", lambda m, t, seqs: {"model": server.NAME, "mode": "embeddings", "dim": 2,
                                                              "embeddings": [{"length": len(s), "mean": [0.1, 0.2]} for s in seqs]})
    monkeypatch.setattr(server, "_mutate", lambda m, t, seq, muts, k: {
        "model": server.NAME, "mode": "mutate", "wildtype_sequence": seq,
        "top_suggestions": [{"rank": 1, "mutation": "M1V", "log_likelihood_ratio": 0.42, "sequence": "V" + seq[1:]}],
    })
    monkeypatch.setattr(server, "_score", lambda m, t, seqs: {
        "model": server.NAME, "mode": "score", "scores": [{"length": len(s), "pseudo_perplexity": 4.2} for s in seqs],
    })

    assert server.infer({"sequence": "MKT"})["dim"] == 2
    assert server.infer({"sequence": "MKT", "mode": "mutate"})["top_suggestions"][0]["sequence"] == "VKT"
    assert server.infer({"sequence": "MKT", "mode": "score"})["scores"][0]["pseudo_perplexity"] == 4.2


def test_reinvent4_parses_modes_seeds_and_csv(monkeypatch, tmp_path):
    server = load_server("reinvent4")
    base = server.parse({})
    assert base["mode"] == "de_novo" and base["num_molecules"] == 20 and base["seeds"] == []

    m2m = server.parse({"mode": "mol2mol", "smiles": "CC(=O)Oc1ccccc1C(=O)O aspirin\n",
                        "sample_strategy": "beamsearch", "num_molecules": "10", "seed": "7"})
    assert m2m["seeds"] == ["CC(=O)Oc1ccccc1C(=O)O"] and m2m["sample_strategy"] == "beamsearch" and m2m["seed"] == 7

    lib = server.parse({"mode": "libinvent", "smiles": "[*:0]c1ccc([*:1])cc1"})
    assert lib["seeds"] == ["[*:0]c1ccc([*:1])cc1"]
    lnk = server.parse({"mode": "linkinvent", "smiles": "Oc1cncc(*)c1|*c1ccoc1"})
    assert lnk["seeds"] == ["Oc1cncc(*)c1|*c1ccoc1"]

    for bad in (
        {"mode": "bogus"},
        {"mode": "mol2mol"},  # needs seed
        {"mode": "libinvent", "smiles": "c1ccccc1"},  # missing '*'
        {"mode": "linkinvent", "smiles": "Oc1cncc(*)c1"},  # missing '|'
        {"mode": "de_novo", "sample_strategy": "beamsearch"},  # beamsearch is mol2mol-only
        {"mode": "de_novo", "num_molecules": 999},
        {"mode": "de_novo", "temperature": 9.0},
    ):
        with pytest.raises(ValueError):
            server.parse(bad)

    csv_text = (
        "SMILES,SMILES_state,Input_SMILES,Tanimoto,NLL\n"
        "CC(=O)Oc1ccccc1C(=O)O,1,CCO,0.62,14.5\n"
        "INVALID_ROW,0,CCO,0.0,99.0\n"
        "c1ccccc1,1,CCO,0.41,10.2\n"
    )
    rows = server.parse_output_csv(csv_text)
    assert [r["smiles"] for r in rows] == ["c1ccccc1", "CC(=O)Oc1ccccc1C(=O)O"]  # invalid dropped, sorted by NLL
    assert rows[1]["tanimoto"] == 0.62 and rows[1]["input_smiles"] == "CCO"

    seen = {}

    def fake_run(cmd, **_):
        seen["cmd"] = cmd
        import json as _json
        cfg = _json.loads(Path(cmd[-1]).read_text())
        seen["cfg"] = cfg
        Path(cfg["parameters"]["output_file"]).write_text(csv_text)
        return completed()

    monkeypatch.setattr(server, "ensure_prior", lambda mode: str(tmp_path / f"{mode}.prior"))
    monkeypatch.setattr(server.subprocess, "run", fake_run)
    out = server.infer({"mode": "mol2mol", "smiles": "CCO", "num_molecules": 5, "seed": 11})
    assert out["count"] == 2 and out["smiles_list"] == ["c1ccccc1", "CC(=O)Oc1ccccc1C(=O)O"]
    assert seen["cfg"]["parameters"]["num_smiles"] == 5 and "-s" in seen["cmd"]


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
    fetched = []
    monkeypatch.setattr(server, "ensure_checkpoint", fetched.append)
    server.infer({"contigs": "50-60", "num_designs": 1})
    assert fetched == []  # an unconditioned run only needs the base checkpoint loaded at start-up
    out = server.infer({"contigs": "50-60", "num_designs": 2, "hotspot_res": ["A50"],
                        "diffusion_steps": 30, "noise_scale": 0.5, "input_pdb": PDB})
    assert fetched == ["Complex_base_ckpt.pt"]  # hotspots make RFdiffusion load the binder checkpoint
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
        {"molecule_type": "protein", "chain_ids": ["A"], "sequence": "MKT"},
        {"molecule_type": "ligand", "chain_ids": ["B"], "smiles": "CCO"}]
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
    path, extra, used = server.plan("MKT", str(tmp_path))
    assert path.endswith("query.fasta") and extra == ["--msa-mode", "single_sequence"] and used == "single_sequence"
    monkeypatch.setattr(server, "PUBLIC_MSA", True)
    assert server.plan("MKT", str(tmp_path))[1:] == (["--msa-mode", "mmseqs2_uniref_env"], "colabfold_server")


def test_alphafold2_msa_source_per_request(tmp_path, monkeypatch):
    # FyreFly Cloud starts the container without MSA env, so a job must be able to ask for the MSA itself
    # (tester-7's CD33 job 158 on :5041 ran single-sequence: mean pLDDT 37, pTM 0.28).
    server = load_server("alphafold2")
    monkeypatch.setattr(server, "MSA_URL", "")
    monkeypatch.setattr(server, "PUBLIC_MSA", False)
    assert server.msa_choice({}) == "" and server.msa_choice({"msa_mode": "auto"}) == ""
    assert server.msa_choice({"msa_mode": "colabfold"}) == "colabfold"
    assert server.msa_choice({"msa_source": "none"}) == "none"
    with pytest.raises(ValueError):
        server.msa_choice({"msa_mode": "jackhmmer"})
    assert server.plan("MKT", str(tmp_path), "colabfold")[1:] == (["--msa-mode", "mmseqs2_uniref_env"], "colabfold_server")
    monkeypatch.setattr(server, "PUBLIC_MSA", True)
    assert server.plan("MKT", str(tmp_path), "none")[1:] == (["--msa-mode", "single_sequence"], "single_sequence")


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
    path, extra, used = server.plan("MKT", str(tmp_path))
    assert seen["url"] == "http://127.0.0.1:8140/v1/msa" and extra == [] and used == "local_database"
    assert path.endswith("query.a3m") and open(path).read().startswith(">query")


def test_alphafold2_complex_uses_the_multimer_model(tmp_path, monkeypatch):
    # Phonos' AlphaFold2-Multimer card is pointed at this endpoint and sends {"sequences": [...]}.
    server = load_server("alphafold2")
    assert server.chains_of({"sequence": "mkt:ggg"}) == ["MKT", "GGG"]
    assert server.chains_of({"sequences": ["MKT", " ggg "]}) == ["MKT", "GGG"]
    assert server.chains_of({"sequences": "MKT\nGGG"}) == ["MKT", "GGG"]
    assert server.chains_of({"sequences": ["MKT"], "sequence": "ignored"}) == ["MKT"]
    for bad in ({}, {"sequences": []}, {"sequence": "MK-"}, {"sequences": ["MKT"] * 7},
                {"sequences": ["A" * 1000, "A" * 501]}):
        with pytest.raises(ValueError):
            server.chains_of(bad)

    seen = {}

    def fake_run(cmd, **_):
        seen["cmd"] = cmd
        seen["fasta"] = Path(cmd[1]).read_text()
        os.makedirs(cmd[2], exist_ok=True)
        Path(cmd[2], "query_unrelaxed_rank_001_model_1.pdb").write_text(PDB)
        return completed()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    monkeypatch.setattr(server, "MSA_URL", "")
    monkeypatch.setattr(server, "PUBLIC_MSA", False)
    assert server.infer({"sequence": "MKT"})["pdbs"] == [PDB]
    assert arg(seen["cmd"], "--model-type") == "alphafold2_ptm" and seen["fasta"] == ">query\nMKT\n"
    assert server.infer({"sequences": ["MKT", "GGG"]})["pdbs"] == [PDB]
    assert arg(seen["cmd"], "--model-type") == "alphafold2_multimer_v3" and seen["fasta"] == ">query\nMKT:GGG\n"

    # A local MSA database cannot pair chains: say so instead of silently predicting without it.
    monkeypatch.setattr(server, "MSA_URL", "http://127.0.0.1:8140")
    with pytest.raises(ValueError, match="local MSA database"):
        server.infer({"sequences": ["MKT", "GGG"]})


def test_rfdiffusion_downloads_checkpoints_atomically(tmp_path, monkeypatch):
    import io

    server = load_server("rfdiffusion")
    monkeypatch.setattr(server, "MODELS", str(tmp_path))
    monkeypatch.setattr(server, "MIN_CKPT_BYTES", 8)
    calls = []

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_open(url, timeout):
        calls.append(url)
        return Resp(b"x" * 16)

    monkeypatch.setattr(server.urllib.request, "urlopen", fake_open)
    path = server.ensure_checkpoint("Complex_base_ckpt.pt")
    assert path == str(tmp_path / "Complex_base_ckpt.pt") and Path(path).read_bytes() == b"x" * 16
    server.ensure_checkpoint("Complex_base_ckpt.pt")  # already in the cache volume
    assert len(calls) == 1 and "Complex_base_ckpt.pt" in calls[0]
    assert not (tmp_path / "Complex_base_ckpt.pt.part").exists()

    # An error page is never kept as a checkpoint.
    monkeypatch.setattr(server, "MIN_CKPT_BYTES", 100)
    with pytest.raises(RuntimeError, match="did not return a checkpoint"):
        server.ensure_checkpoint("Base_ckpt.pt")
    assert not (tmp_path / "Base_ckpt.pt").exists() and not (tmp_path / "Base_ckpt.pt.part").exists()


def test_ligandmpnn_validates_and_builds_the_run_command():
    server = load_server("ligandmpnn")
    spec = server.parse({"input_pdb": PDB, "chains_to_design": "A, B", "redesigned_residues": "A12 A13A", "seed": "7",
                         "num_seq_per_target": "3", "temperature": "0.2", "model_type": "protein_mpnn"})
    assert spec["chains"] == ["A", "B"] and spec["residues"] == ["A12", "A13A"] and spec["seed"] == 7
    cmd = server.build_command(spec, "/t/in.pdb", "/t/out")
    assert arg(cmd, "--model_type") == "protein_mpnn" and arg(cmd, "--number_of_batches") == "3"
    assert arg(cmd, "--batch_size") == "1" and arg(cmd, "--temperature") == "0.2" and arg(cmd, "--seed") == "7"
    assert arg(cmd, "--chains_to_design") == "A,B" and arg(cmd, "--redesigned_residues") == "A12 A13A"
    assert arg(cmd, "--checkpoint_protein_mpnn").endswith("proteinmpnn_v_48_020.pt")
    assert arg(cmd, "--pdb_path") == "/t/in.pdb" and arg(cmd, "--out_folder") == "/t/out"

    plain = server.build_command(server.parse({"input_pdb": PDB}), "/t/in.pdb", "/t/out")
    assert arg(plain, "--model_type") == "ligand_mpnn" and arg(plain, "--number_of_batches") == "4"
    assert arg(plain, "--checkpoint_ligand_mpnn").endswith("ligandmpnn_v_32_010_25.pt")
    assert "--seed" not in plain and "--chains_to_design" not in plain and "--redesigned_residues" not in plain
    # the ProteinMPNN request shape is accepted too
    assert server.parse({"input_pdb": PDB, "sampling_temp": [0.3]})["temperature"] == 0.3
    assert server.parse({"input_pdb": PDB, "pdb_path_chains": "A B"})["chains"] == ["A", "B"]

    for bad in ({}, {"input_pdb": "hello"}, {"input_pdb": PDB, "model_type": "evil"},
                {"input_pdb": PDB, "num_seq_per_target": 99}, {"input_pdb": PDB, "temperature": 9},
                {"input_pdb": PDB, "chains_to_design": "A;rm"}, {"input_pdb": PDB, "redesigned_residues": "A12; rm -rf /"},
                {"input_pdb": PDB, "seed": 0}):  # seed 0 would mean "random" upstream, so it is refused
        with pytest.raises(ValueError):
            server.parse(bad)


def test_ligandmpnn_runs_in_the_repo_and_reads_the_confidences(monkeypatch):
    server = load_server("ligandmpnn")
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cwd"] = kwargs.get("cwd")
        seqs = Path(arg(cmd, "--out_folder"), "seqs")
        seqs.mkdir(parents=True)
        (seqs / "input.fa").write_text(
            ">input, T=0.1, seed=1\nAAAA\n>input, id=1, overall_confidence=0.4, ligand_confidence=0.3, seq_rec=0.5\nACDE\n"
            ">input, id=2, overall_confidence=0.6, seq_rec=0.25\nACDF\n")
        return completed()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    monkeypatch.setattr(server, "ensure_checkpoint", lambda name: name)
    out = server.infer({"input_pdb": PDB, "num_seq_per_target": 2})
    assert out["scores"] == [0.4, 0.6] and out["mfasta"].startswith(">input") and out["model_type"] == "ligand_mpnn"
    assert seen["cwd"] == server.REPO  # run.py imports its helpers from the repository folder

    monkeypatch.setattr(server.subprocess, "run", lambda cmd, **k: completed(1, "Traceback: boom"))
    with pytest.raises(RuntimeError, match="boom"):
        server.infer({"input_pdb": PDB})


def test_ligandmpnn_downloads_checkpoints_atomically(tmp_path, monkeypatch):
    import io

    server = load_server("ligandmpnn")
    monkeypatch.setattr(server, "PARAMS", str(tmp_path))
    monkeypatch.setattr(server, "MIN_CKPT_BYTES", 8)
    calls = []

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_open(url, timeout):
        calls.append(url)
        return Resp(b"x" * 16)

    monkeypatch.setattr(server.urllib.request, "urlopen", fake_open)
    path = server.ensure_checkpoint("ligandmpnn_v_32_010_25.pt")
    assert path == str(tmp_path / "ligandmpnn_v_32_010_25.pt") and Path(path).read_bytes() == b"x" * 16
    server.ensure_checkpoint("ligandmpnn_v_32_010_25.pt")
    assert calls == ["https://files.ipd.uw.edu/pub/ligandmpnn/ligandmpnn_v_32_010_25.pt"]
    monkeypatch.setattr(server, "MIN_CKPT_BYTES", 100)
    with pytest.raises(RuntimeError, match="did not return a checkpoint"):
        server.ensure_checkpoint("solublempnn_v_48_020.pt")
    assert not list(tmp_path.glob("solublempnn*"))
    for flag, name in server.CHECKPOINTS.values():
        assert flag.startswith("--checkpoint_") and name.endswith(".pt")


def test_prostt5_validates_modes_and_formats_the_model_input():
    server = load_server("prostt5")
    assert server.parse({"sequence": "mkt"}) == ("aa2fold", "MKT", 1)
    assert server.parse({"mode": "fold2aa", "sequence": "dvvq", "num_sequences": "3"}) == ("fold2aa", "DVVQ", 3)
    assert server.tokens("MKUZ", "aa2fold") == "<AA2fold> M K X X"  # rare residues become X
    assert server.tokens("DVQ", "fold2aa") == "<fold2AA> d v q"  # 3Di states are lower case
    for bad in ({}, {"sequence": "MK-"}, {"mode": "weird", "sequence": "MKT"}, {"mode": "fold2aa", "sequence": "MKTB"},
                {"sequence": "A" * (server.MAX_LEN + 1)}, {"mode": "fold2aa", "sequence": "ACD", "num_sequences": 99}):
        with pytest.raises(ValueError):
            server.parse(bad)


def test_prostt5_answers_each_task_in_its_own_shape(monkeypatch):
    server = load_server("prostt5")
    server.MODEL.update(model="model", tok="tokenizer")
    asked = []

    def fake_generate(model, tok, seq, mode, count):
        asked.append((seq, mode, count))
        return ["DVVLQ"] if mode == "aa2fold" else ["mkt"] * count

    monkeypatch.setattr(server, "_generate", fake_generate)
    monkeypatch.setattr(server, "_embed", lambda model, tok, seq: {"length": len(seq), "mean": [0.1, 0.2]})
    assert server.infer({"sequence": "MKTAY"}) == {"mode": "aa2fold", "three_di": "dvvlq", "length": 5}
    assert server.infer({"mode": "fold2aa", "sequence": "dvvlq", "num_sequences": 2}) == {
        "mode": "fold2aa", "sequences": ["MKT", "MKT"]}
    assert asked == [("MKTAY", "aa2fold", 1), ("DVVLQ", "fold2aa", 2)]  # aa2fold never asks for more than one
    emb = server.infer({"mode": "embedding", "sequence": "MKT"})
    assert emb["dim"] == 2 and emb["embeddings"] == [{"length": 3, "mean": [0.1, 0.2]}]


def test_protgpt2_cleans_generations_and_validates_settings():
    server = load_server("protgpt2")
    assert server.residues("<|endoftext|>\nMGEAA\nKLM<|endoftext|><|endoftext|>") == "MGEAAKLM"
    out = server.collect(["<|endoftext|>\nMGEAA\nKL", "<|endoftext|><|endoftext|>", "<|endoftext|>\nACDE"])
    assert out["sequences"] == ["MGEAAKL", "ACDE"]  # an empty generation is dropped
    assert out["mfasta"] == ">protgpt2_1\nMGEAAKL\n>protgpt2_2\nACDE\n"
    with pytest.raises(RuntimeError):
        server.collect(["<|endoftext|>"])
    spec = server.parse({})
    assert (spec["count"], spec["max_tokens"], spec["top_k"], spec["repetition_penalty"]) == (1, 100, 950, 1.2)
    assert spec["seed"] is None and server.parse({"seed": 0})["seed"] == 0
    assert server.parse({"num_sequences": "4", "max_tokens": "50"})["count"] == 4
    for bad in ({"num_sequences": 11}, {"max_tokens": 5}, {"top_k": 0}, {"repetition_penalty": 5},
                {"temperature": "hot"}, {"seed": -1}):
        with pytest.raises(ValueError):
            server.parse(bad)


def test_cellgemma_prompt_follows_the_model_card(monkeypatch):
    server = load_server("cellgemma")
    monkeypatch.setitem(server.CACHE, "kg", {"MYC": "MYC\nMYC functional MAX", "DNMT1": "DNMT1\nDNMT1 functional UHRF1",
                                             "IFNG": "IFNG\nIFNG functional IFNGR1"})
    monkeypatch.setitem(server.CACHE, "controls", {})  # no sample cells: the user's profile is the gene universe
    monkeypatch.setitem(server.CACHE, "mean", {"tahoe": {}})
    spec = server.parse({"dataset": "tahoe", "drug_name": "Panobinostat", "smiles": "C C", "concentration": "0.5",
                         "control_expression": "GAPDH 5\nMYC 3\nACTB 0\nTP53 1"})
    assert spec["perturbations"][0]["concentration"] == "0.5 uM" and spec["perturbations"][0]["smiles"] == "CC"
    assert spec["temperature"] == 0.7  # model card sampling
    genes, ctrl = server.baseline_cell(spec)
    prompt, baseline = server.build_prompt(spec, genes, ctrl, {"ACTB": 2.0, "MYC": -3.5})
    assert prompt.startswith(server.PREAMBLE + "\n\nDrug name: Panobinostat\nDrug SMILES: CC\nConcentration: 0.5 uM\n\n")
    assert "Source: GAPDH MYC TP53\n\n" in prompt  # ranked, positive values only
    assert prompt.endswith("Mean Global prediction: GAPDH ACTB TP53\nTarget: ")  # max(0, ctrl + mean)
    assert baseline == [5.0, 0.0, 2.0, 1.0]
    assert server.wrap("x") == "<bos><|turn>user\nx<turn|>\n<|turn>model\n"
    # numbers become micromolar the way the official helper writes them; units are kept
    assert server._concentration(5) == "5.0 uM" and server._concentration("10 nM") == "10 nM"
    # genetic: "Gene knockdown:" + the kg sentence, combinations written out one after another
    knock = server.parse({"perturbation_type": "knockdown", "gene": "myc+dnmt1"})
    assert server.perturbation_text(knock["perturbations"][0]) == (
        "Gene knockdown: MYC\nMYC functional MAX\n\nGene knockdown: DNMT1\nDNMT1 functional UHRF1")
    # cytokine: the gene symbol followed by its sentence (the kg entry starts with the symbol)
    cyto = server.parse({"perturbation_type": "cytokine", "gene": "IFNG"})
    assert server.perturbation_text(cyto["perturbations"][0]) == "IFNG\nIFNG functional IFNGR1"
    clinical = server.parse({"perturbation_type": "clinical", "treatment": "Pembrolizumab"})
    assert server.perturbation_text(clinical["perturbations"][0]) == "Pembrolizumab"
    combo = server.parse({"perturbations": [
        {"perturbation_type": "drug", "drug_name": "A", "smiles": "CC", "concentration": 1},
        {"perturbation_type": "drug", "drug_name": "B", "smiles": "CO", "concentration": "2 uM"}]})
    assert "\n".join(server.perturbation_text(p) for p in combo["perturbations"]).count("Drug name:") == 2
    with pytest.raises(ValueError):  # unknown gene: no bare-symbol fallback
        server.perturbation_text(server.parse({"perturbation_type": "crispr", "gene": "ZZZ9"})["perturbations"][0])
    with pytest.raises(ValueError):
        server.parse({"dataset": "mars"})
    with pytest.raises(ValueError):
        server.perturbation_text(server.parse({"perturbation_type": "crispr", "gene": "not a gene!"})["perturbations"][0])
    with pytest.raises(ValueError):
        server.parse({"description": "x <|think|>", "perturbation_type": "other"})


def test_cellgemma_parses_genes_and_runs_the_decoder():
    torch = pytest.importorskip("torch")
    server = load_server("cellgemma")
    up, down = server.parse_genes("+CDKN1A -MYC +cdkn1a -FOO +GADD45A", known={"CDKN1A", "MYC", "GADD45A"})
    assert up == ["CDKN1A", "GADD45A"] and down == ["MYC"]
    rows = server.decoder_features(up, down)
    assert [g for g, _ in rows] == ["CDKN1A", "GADD45A", "MYC"]
    assert rows[2][1][:4] == [0.0, 0.0, 2.0, 1.0] and len(rows[0][1]) == 12 and rows[0][1][-1] == 1.0
    # a list cut off at the token budget: lengths floored at 550, as in the official Space
    assert server.decoder_features(up, down, truncated=True)[0][1][2:4] == [550.0, 550.0]
    # The model card's ExpressionDecoder: positive outputs pass through, negative ones are bounded so the
    # predicted expression (baseline + delta) never drops below zero.
    decoder = server._decoder_class()(12, [4]).eval()
    with torch.no_grad():
        for param in decoder.parameters():
            param.zero_()
        decoder.mlp[-1].bias.fill_(1.0)
    assert server.run_decoder(decoder, [rows[0][1]], [1.0])[0] == pytest.approx(1.0, abs=1e-4)
    with torch.no_grad():
        decoder.mlp[-1].bias.fill_(-100.0)
    residual = server.run_decoder(decoder, [rows[0][1]], [2.0])[0]
    assert -2.0 <= residual < 0
    out = server.gene_rows(["CDKN1A"], ["MYC"], ["CDKN1A", "MYC"], [1.0, 3.0], [1.5, 3.0], {"CDKN1A": 0.2, "MYC": -1.0})
    myc = next(r for r in out if r["gene"] == "MYC")
    assert myc["lfc"] == -1.0 and myc["mean_shift"] == 0.0 and myc["residual"] == -1.0 and myc["direction"] == "down"
    cdk = next(r for r in out if r["gene"] == "CDKN1A")
    assert cdk["predicted"] == 1.7 and cdk["mean_shift"] == 0.5 and cdk["control"] == cdk["baseline"] == 1.0


def test_bioemu2_parses_multichain_complexes_and_rejects_bad_inputs():
    server = load_server("bioemu2")
    spec = server.parse({
        "sequence": ">trpcage\nNLYIQWLKDGGPSSGRPPPS:MKTAY",
        "additional_chains": "protein:ACDEF\ndna:acgt\nrna:augu\n# comment\nGGGGG",
        "ligand_smiles": "CCO, CC(=O)O",
        "ligand_ccd": "atp; mg",
        "mode": "structure",
        "num_samples": "4",
        "num_steps": "30",
        "sampler": "edm_fk",
        "physicality_filter": "no_violations",
        "seed": "7",
    })
    assert spec["proteins"] == ["NLYIQWLKDGGPSSGRPPPS", "MKTAY", "ACDEF", "GGGGG"]
    assert spec["dna"] == ["ACGT"] and spec["rna"] == ["AUGU"]
    assert spec["ligand_smiles"] == ["CCO", "CC(=O)O"] and spec["ligand_ccd"] == ["ATP", "MG"]
    assert (spec["mode"], spec["num_samples"], spec["num_steps"], spec["sampler"]) == ("structure", 4, 30, "edm_fk")
    assert spec["physicality_filter"] == "no_violations" and spec["seed"] == 7

    # Homomer with single A3M is allowed; heteromer with single A3M is rejected.
    hom = server.parse({"sequence": "MKTAY:MKTAY", "a3m_file": ">q\nMKTAY\n"})
    assert hom["proteins"] == ["MKTAY", "MKTAY"] and hom["a3m_file"].startswith(">q")

    for bad in (
        "not a dict",
        {},
        {"sequence": "MK123"},
        {"additional_chains": "lipid:ACGT"},
        {"additional_chains": "dna:AUGC"},
        {"additional_chains": "rna:ACGT"},
        {"sequence": "MKT", "ligand_smiles": "bad!smiles"},
        {"sequence": "MKT", "ligand_ccd": "TOOLONGCODE"},
        {"sequence": "MKT", "mode": "md"},
        {"sequence": "MKT", "num_samples": 0},
        {"sequence": "MKT", "num_samples": 65},
        {"sequence": "MKT", "num_steps": 5},
        {"sequence": "MKT", "sampler": "euler"},
        {"sequence": "MKT", "physicality_filter": "strict"},
        {"sequence": "MKT", "a3m_file": "MKT\n"},
        {"sequence": "MKT:GGG", "a3m_file": ">q\nMKT\n"},
        {"sequence": "A" * (server.MAX_TOTAL_RESIDUES + 1)},
    ):
        with pytest.raises(ValueError):
            server.parse(bad)


def test_bioemu2_msa_defaults_local_and_supports_all_modes(monkeypatch):
    import types

    server = load_server("bioemu2")
    fake_bioemu2 = types.ModuleType("bioemu2")
    fake_bioemu2.MSA = lambda mapping: ("MSA", dict(mapping))
    monkeypatch.setitem(sys.modules, "bioemu2", fake_bioemu2)

    ent = types.SimpleNamespace(entity_type="protein", sequence="MKTAY", asym_ids=["A", "B"])
    system = types.SimpleNamespace(entities=[ent])

    # Default: privacy-preserving local single-sequence MSA (never contacts api.colabfold.com).
    monkeypatch.setattr(server, "MSA_URL", "")
    monkeypatch.setattr(server, "USE_MSA_SERVER", False)
    msa, mode = server.resolve_msa(system, "")
    assert mode == "single_sequence"
    assert msa == ("MSA", {"A": ">query_A\nMKTAY\n", "B": ">query_B\nMKTAY\n"})

    # Custom uploaded A3M overrides everything.
    msa, mode = server.resolve_msa(system, ">q\nMKTAY\n>h1\nMKTAV")
    assert mode == "custom_a3m" and msa[1]["A"].endswith("\n") and msa[1]["B"] == msa[1]["A"]

    # Local ColabFold DB URL caches per unique sequence.
    fetched = []
    monkeypatch.setattr(server, "MSA_URL", "http://host.docker.internal:8120")
    monkeypatch.setattr(server, "_fetch_local_a3m", lambda s: fetched.append(s) or f">db\n{s}\n")
    msa, mode = server.resolve_msa(system, "")
    assert mode == "local_msa_db" and fetched == ["MKTAY"] and msa[1]["A"] == ">db\nMKTAY\n"

    # Opt-in public ColabFold server returns msa=None (BioEmu2 handles remote lookup).
    monkeypatch.setattr(server, "MSA_URL", "")
    monkeypatch.setattr(server, "USE_MSA_SERVER", True)
    msa, mode = server.resolve_msa(system, "")
    assert mode == "colabfold_server" and msa is None

    # Nucleic-acid-only system needs no protein MSA.
    na_only = types.SimpleNamespace(entities=[types.SimpleNamespace(entity_type="dna", sequence="ACGT", asym_ids=["A"])])
    assert server.resolve_msa(na_only, "") == (None, "none")


def test_bioemu2_infer_filters_physicality_and_falls_back(monkeypatch):
    import types

    server = load_server("bioemu2")
    server.STATE["model"] = object()
    monkeypatch.setattr(server, "MSA_URL", "")
    monkeypatch.setattr(server, "USE_MSA_SERVER", False)

    class FakeTraj:
        def __init__(self, frames):
            self.frames = list(frames)
            self.n_atoms = 10
            self.n_residues = 5
            self.topology = types.SimpleNamespace(select=lambda _: [])

        def __len__(self):
            return len(self.frames)

        def __getitem__(self, idxs):
            return FakeTraj([self.frames[i] for i in idxs])

        def save_pdb(self, path):
            lines = []
            for idx, f in enumerate(self.frames, 1):
                lines.append(f"MODEL        {idx}\n{PDB}ENDMDL\n")
            Path(path).write_text("".join(lines), encoding="utf-8")

    seen = {}

    class FakeSystem:
        @staticmethod
        def from_description(**kwargs):
            seen["system_kwargs"] = kwargs
            ent = types.SimpleNamespace(entity_type="protein", sequence="NLYIQ", asym_ids=["A"])
            return types.SimpleNamespace(entities=[ent])

    class FakeSession:
        def __init__(self, system, model=None, mode=None, msa=None):
            seen["session"] = (mode, msa)

        def sample(self, num_samples=8, sampler=None, seed=None, progress=False):
            seen["sample"] = (num_samples, sampler, seed, progress)
            return FakeTraj(range(num_samples))

    phys_state = {"passed": [True, False, True], "reasons": [None, "clash", None], "checked": True}

    fake_bioemu2 = types.ModuleType("bioemu2")
    fake_bioemu2.System = FakeSystem
    fake_bioemu2.EmuSession = FakeSession
    fake_bioemu2.MSA = lambda m: ("MSA", m)
    fake_bioemu2.check_physicality = lambda traj, mode=None, system=None: types.SimpleNamespace(**phys_state)
    fake_sampling = types.ModuleType("bioemu2.sampling")
    fake_sampling.sampler_from_preset = lambda preset, mode=None, num_steps=None: (preset, mode, num_steps)
    fake_mdtraj = types.ModuleType("mdtraj")

    monkeypatch.setitem(sys.modules, "bioemu2", fake_bioemu2)
    monkeypatch.setitem(sys.modules, "bioemu2.sampling", fake_sampling)
    monkeypatch.setitem(sys.modules, "mdtraj", fake_mdtraj)

    out = server.infer({"sequence": "NLYIQ", "num_samples": 3, "num_steps": 25, "seed": 11})
    assert out["model"] == "bioemu2" and out["msa_mode"] == "single_sequence"
    assert out["num_samples"] == 3 and out["num_passed"] == 2 and out["all_frames_failed_physicality"] is False
    assert out["physicality"][1] == {"frame": 1, "status": "rejected", "reason": "clash"}
    assert out["ensemble_stats"]["num_frames"] == 2
    assert out["pdbs"][0].count("MODEL        ") == 2
    assert seen["sample"] == (3, ("edm", "equilibrium", 25), 11, False)

    # When every frame fails physicality, return all frames and set all_frames_failed_physicality=True.
    phys_state.update(passed=[False, False], reasons=["clash", "bond"], checked=True)
    fallback = server.infer({"sequence": "NLYIQ", "num_samples": 2})
    assert fallback["num_passed"] == 0 and fallback["all_frames_failed_physicality"] is True
    assert fallback["ensemble_stats"]["num_frames"] == 2 and fallback["pdbs"][0].count("MODEL        ") == 2


def test_phonos_server_set_progress_accepts_downloading_kwarg(monkeypatch):
    """Regression: alphafold3/server.py and alphagenome/server.py pass downloading=True/False to set_progress."""
    if "fastapi" not in sys.modules:
        fake_fa = types.ModuleType("fastapi")
        fake_fa.Body = lambda *a, **k: None
        fake_fa.FastAPI = type("FastAPI", (), {})
        fake_fa.HTTPException = RuntimeError
        fake_resp = types.ModuleType("fastapi.responses")
        fake_resp.JSONResponse = dict
        monkeypatch.setitem(sys.modules, "fastapi", fake_fa)
        monkeypatch.setitem(sys.modules, "fastapi.responses", fake_resp)
    spec = importlib.util.spec_from_file_location("real_phonos_server", MODELS / "common" / "phonos_server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.set_progress(phase="Downloading AlphaFold 3 parameters…", downloaded_bytes=50, total_bytes=100, percent=50.0, downloading=True)
    assert mod._PROGRESS["downloading"] is True and mod._PROGRESS["percent"] == 50.0
    mod.set_progress(phase="AlphaFold 3 weights ready", percent=100, downloading=False)
    assert mod._PROGRESS["downloading"] is False and mod._PROGRESS["percent"] == 100


def test_dockerfile_build_regression_guards():
    """Guards for container bughunt fixes across deploy/models/*/Dockerfile."""
    # LigandMPNN compiles ProDy from source -> must install build-essential and patch removed np.int/bool aliases
    lig = (MODELS / "ligandmpnn" / "Dockerfile").read_text()
    assert "build-essential" in lig and "/opt/LigandMPNN/openfold" in lig

    # ADMET-AI (torch>=2.8) and Boltz-2 (cuequivariance torch>=2.11) must upgrade cu124 -> cu126
    for mid in ("admet-ai", "boltz2"):
        txt = (MODELS / mid / "Dockerfile").read_text()
        assert "cu126" in txt and 'if [ "$CUDA_IDX" = "cu124" ]' in txt, mid

    # OpenFold3 upstream requires Python >= 3.12
    of3 = (MODELS / "openfold3" / "Dockerfile").read_text()
    assert "FROM python:3.12-slim" in of3

    # RFdiffusion must not point at dead data.dgl.ai and must pin e3nn/torch
    rfd = (MODELS / "rfdiffusion" / "Dockerfile").read_text()
    rfd_code = "\n".join(ln for ln in rfd.splitlines() if not ln.lstrip().startswith("#"))
    assert "data.dgl.ai" not in rfd_code
    assert "dglteam/label/th24_cu124" in rfd_code
    assert "e3nn==" in rfd_code and "TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD=1" in rfd_code
    assert "TORCH_CUDA" not in rfd_code  # cu124 DGL binary is not Blackwell-ready

    # AlphaFold 3 HMMER build applies patches -> must install `patch` and not swallow failures with `|| true`
    af3 = (MODELS / "alphafold3" / "Dockerfile").read_text()
    assert " patch " in af3 and "|| true" not in af3

    # Legacy checkpoints on PyTorch 2.6+ need TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD=1
    for mid in ("proteinmpnn", "omegafold", "ligandmpnn"):
        assert "TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD=1" in (MODELS / mid / "Dockerfile").read_text(), mid


def test_segmentnt_validates_input_and_options():
    server = load_server("segmentnt")
    assert server.clean(" acgu\nnn".replace("nn", "tt")) == "ACGTTT"
    for bad in ("", "AC GT 123", "ACGNT"):
        with pytest.raises(ValueError):
            server.clean(bad)
    with pytest.raises(ValueError, match="too long"):
        server.clean("A" * (server.MAX_LEN + 1))
    assert server.number({}, "threshold", 0.5, 0.01, 0.99) == 0.5
    assert server.number({"threshold": "0.25"}, "threshold", 0.5, 0.01, 0.99) == 0.25
    assert server.number({"min_length": "3"}, "min_length", 1, 1, 10000, int) == 3
    for body in ({"threshold": "abc"}, {"threshold": 1.5}, {"threshold": 0}):
        with pytest.raises(ValueError):
            server.number(body, "threshold", 0.5, 0.01, 0.99)
    assert server.flag({}, "include_tracks", True) is True
    assert server.flag({"include_tracks": "false"}, "include_tracks", True) is False


def test_segmentnt_pads_to_a_multiple_of_four_tokens():
    server = load_server("segmentnt")
    assert server.BLOCK == 24
    assert server.pad_to_block("A" * 24) == ("A" * 24, 0)
    padded, extra = server.pad_to_block("ACGT")
    assert (len(padded), extra) == (24, 20) and padded.startswith("ACGT")
    padded, extra = server.pad_to_block("C" * 25)
    assert (len(padded), extra) == (48, 23)


def test_segmentnt_calls_one_based_inclusive_segments():
    server = load_server("segmentnt")
    probs = [0.1, 0.9, 0.7, 0.2, 0.6, 0.6, 0.6]
    segs = server.call_segments(probs, 0.5)
    assert [(s["start"], s["end"], s["length"]) for s in segs] == [(2, 3, 2), (5, 7, 3)]  # a run that ends the input is kept
    assert segs[0]["score"] == 0.8 and segs[0]["max_score"] == 0.9
    assert [(s["start"], s["end"]) for s in server.call_segments(probs, 0.5, min_length=3)] == [(5, 7)]
    assert server.call_segments([0.1, 0.2], 0.5) == []
    assert [(s["start"], s["end"]) for s in server.call_segments([0.9], 0.5)] == [(1, 1)]


def test_segmentnt_result_drops_padding_and_can_skip_tracks():
    server = load_server("segmentnt")
    per_feature = [[0.0, 0.9, 0.9, 0.0, 0.9, 0.9], [0.0] * 6]  # six positions, two of them padding
    out = server.build_result("ACGT", per_feature, ["exon", "intron"], 2, 0.5, 1, True)
    assert out["length"] == 4 and out["padded_nt"] == 2 and out["tracks"]["exon"] == [0.0, 0.9, 0.9, 0.0]
    assert [(s["feature"], s["start"], s["end"]) for s in out["segments"]] == [("exon", 2, 3)]
    assert out["segment_count"] == 1
    assert "tracks" not in server.build_result("ACGT", per_feature, ["exon", "intron"], 2, 0.5, 1, False)
    with pytest.raises(RuntimeError, match="positions"):
        server.build_result("ACGT" * 3, per_feature, ["exon", "intron"], 0, 0.5, 1, True)


def test_segmentnt_reads_both_head_layouts():
    torch = pytest.importorskip("torch")
    server = load_server("segmentnt")
    two_class = torch.tensor([[[0.0, 4.0], [4.0, 0.0]]] * 3)  # (positions, features, absent/present)
    probs = server.to_probabilities(two_class, 2)
    assert len(probs) == 2 and len(probs[0]) == 3 and probs[0][0] > 0.9 and probs[1][0] < 0.1
    one_logit = torch.tensor([[4.0, -4.0]] * 3)  # (positions, features)
    probs = server.to_probabilities(one_logit, 2)
    assert probs[0][0] > 0.9 and probs[1][0] < 0.1
    with pytest.raises(RuntimeError):
        server.to_probabilities(one_logit, 3)
    with pytest.raises(RuntimeError):
        server.to_probabilities(torch.zeros(3), 1)
