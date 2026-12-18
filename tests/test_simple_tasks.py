"""Simple-mode task list (static/js/simple_tasks.js) against the real model registry.

The data module is pure JavaScript, so it is run in node. Every task must name models that exist, send only
parameters the model really has, and keep its Quality presets inside each field's allowed range.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "static" / "js" / "simple_tasks.js"

PDB = "\n".join([
    "ATOM      1  N   MET A   1      11.104  13.207   9.447  1.00 20.00           N",
    "ATOM      2  CA  MET A   1      12.560  13.207   9.447  1.00 20.00           C",
    "ATOM      3  CA  LYS A   2      15.000  13.207   9.447  1.00 20.00           C",
    "ATOM      4  CA  LEU A   3      18.000  13.207   9.447  1.00 20.00           C",
    "ATOM      5  CA  GLY A   5      21.000  13.207   9.447  1.00 20.00           C",
    "ATOM      6  CA  ALA B  10      25.000  13.207   9.447  1.00 20.00           C",
])

SEQ = "MKTVRQERLKSIVRILERSKEPVSGAQLAEELSVSRQVIVQDIAYLRSLGYNIVATPRGYVLAGG"
SMI = "CC(=O)OC1=CC=CC=C1C(=O)O"


def node_json(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    code = "const S=require(%s);\n%s" % (json.dumps(str(MODULE)), script)
    r = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.fixture(scope="module")
def registry():
    import sys

    sys.path.insert(0, str(ROOT))
    from production.config import Config

    return {m["id"]: m for m in Config.SUPPORTED_MODELS}


def fields_of(model):
    return {f["name"]: f for f in model.get("custom_fields", [])}


def test_every_task_model_exists_and_the_first_one_is_active(registry):
    tasks = node_json("console.log(JSON.stringify(S.TASKS.map(t=>({id:t.id,models:t.models}))))")
    assert len(tasks) >= 9
    for t in tasks:
        assert t["models"], t["id"]
        for mid in t["models"]:
            assert mid in registry, f"{t['id']}: unknown model {mid}"
        assert registry[t["models"][0]].get("is_active") is not False, f"{t['id']}: default model {t['models'][0]} is inactive"


def test_task_ids_are_unique_and_labels_present():
    tasks = node_json("console.log(JSON.stringify(S.TASKS.map(t=>({id:t.id,label:t.label,description:t.description}))))")
    ids = [t["id"] for t in tasks]
    assert len(ids) == len(set(ids))
    assert all(t["label"] and t["description"] for t in tasks)


def test_quality_presets_stay_inside_each_fields_range(registry):
    q = node_json("console.log(JSON.stringify(S.QUALITY))")
    assert q, "no presets"
    for mid, levels in q.items():
        fields = fields_of(registry[mid])
        assert set(levels) == {"fast", "standard", "high"}, mid
        for level, params in levels.items():
            for name, value in params.items():
                assert name in fields, f"{mid}.{name} is not a field of the model"
                f = fields[name]
                if f.get("min") is not None:
                    assert value >= f["min"], f"{mid}.{name}={value} below min {f['min']} ({level})"
                if f.get("max") is not None:
                    assert value <= f["max"], f"{mid}.{name}={value} above max {f['max']} ({level})"


def test_standard_quality_equals_the_models_own_defaults(registry):
    """Standard must not silently change what Advanced would run by default."""
    q = node_json("console.log(JSON.stringify(S.QUALITY))")
    for mid, levels in q.items():
        fields = fields_of(registry[mid])
        for name, value in levels["standard"].items():
            assert fields[name].get("default") == value, f"{mid}.{name}: standard={value}, default={fields[name].get('default')}"


BUILDS = [
    ("fold", "type-9", {"sequence": SEQ}),
    ("fold", "openfold3", {"sequence": ">p\n" + SEQ}),
    ("bind", "type-9", {"sequence": SEQ, "smiles": SMI, "affinity": True}),
    ("bind", "openfold3", {"sequence": SEQ, "smiles": SMI}),
    ("dock", "diffdock", {"protein": "12", "ligand": SMI}),
    ("binder", "type-12", {"target": "7", "length": 80, "designs": 2, "hotspots": "a30, A33"}),
    ("mpnn", "proteinmpnn", {"structure": "9", "count": 4}),
    ("molecules", "molmim", {"smiles": SMI, "count": 10, "goal": "qed"}),
    ("molecules", "genmol", {"smiles": SMI, "count": 10, "goal": "logp"}),
    ("dna", "evo2", {"prompt": "ATGGCGTAC", "length": 200, "creativity": "high"}),
    ("variant", "alphagenome", {"variant": "22:36201698:A>C", "organism": "HOMO_SAPIENS", "tissue": "UBERON:0002107"}),
]


@pytest.mark.parametrize("task,model_id,values", BUILDS, ids=[f"{t}-{m}" for t, m, _ in BUILDS])
def test_payload_uses_only_real_parameters_and_valid_values(registry, task, model_id, values):
    model = registry[model_id]
    script = """
const model = %s;
const t = S.byId(%s);
const ctx = {defaults: S.defaultsOf(model), quality: 'high', structureText: %s};
console.log(JSON.stringify(S.buildJob(t, model, %s, ctx)));
""" % (json.dumps({"id": model_id, "custom_fields": [
        {"name": n, "default": f.get("default")} for n, f in fields_of(model).items() if f.get("default") is not None]}),
        json.dumps(task), json.dumps(PDB), json.dumps(values))
    out = node_json(script)
    assert "error" not in out, out
    job = out["job"]
    assert job["input_type"] in ("sequence", "file", "pdb")
    fields = fields_of(model)
    for name, value in job["custom_params"].items():
        if name in ("smiles_input_source", "ligand_smiles"):
            continue  # transport keys the existing Simple/Advanced submit paths also send
        assert name in fields, f"{model_id}: custom param {name!r} is not a field of the model"
        f = fields[name]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if f.get("min") is not None:
                assert value >= f["min"], f"{name}={value} < min {f['min']}"
            if f.get("max") is not None:
                assert value <= f["max"], f"{name}={value} > max {f['max']}"
        if f.get("type") == "select" and f.get("options") and isinstance(value, str):
            allowed = {o["value"] if isinstance(o, dict) else o for o in f["options"]}
            assert value in allowed, f"{name}={value!r} not in {sorted(allowed)}"
    if job["input_type"] == "sequence":
        assert "sequence" in job
    else:
        assert job["file_id"] == {"dock": "12", "binder": "7", "mpnn": "9"}[task]


def test_binder_contigs_keep_the_target_chain_and_add_a_new_one():
    out = node_json("console.log(JSON.stringify(S.targetContigs(%s, 80, '')))" % json.dumps(PDB))
    # chain A has residues 1,2,3 and 5: a gap at 4 gives two fixed segments
    assert out == {"contigs": "A1-3/A5-5/0 80-80", "chain": "A"}
    out = node_json("console.log(JSON.stringify(S.targetContigs(%s, 60, 'b')))" % json.dumps(PDB))
    assert out["contigs"] == "B10-10/0 60-60"
    bad = node_json("console.log(JSON.stringify(S.targetContigs(%s, 60, 'Z')))" % json.dumps(PDB))
    assert "Chain Z" in bad["error"]
    assert "error" in node_json("console.log(JSON.stringify(S.targetContigs('', 60, '')))")


def test_validation_gives_plain_sentences():
    script = """
const model = {id:'type-9', custom_fields:[]};
const t = S.byId('fold');
const out = {
  empty: S.validate(t, model, {sequence: ''}),
  junk: S.validate(t, model, {sequence: 'MK1?!'}),
  short: S.validate(t, model, {sequence: 'MKT'}),
  ok: S.validate(t, model, {sequence: '>x\\nMKTVRQERLKSIVRILERSK'}),
  badSmiles: S.validate(S.byId('bind'), model, {sequence: 'MKTVRQERLKSIVRI', smiles: 'not a smiles'}),
  badVariant: S.validate(S.byId('variant'), {id:'alphagenome'}, {variant: 'chr22:abc'}),
  okVariant: S.validate(S.byId('variant'), {id:'alphagenome'}, {variant: 'chr22:36201698:A>C'}),
  badDna: S.validate(S.byId('dna'), {id:'evo2'}, {prompt: 'ATGZ', length: 10}),
  tooLong: S.validate(S.byId('dna'), {id:'evo2'}, {prompt: 'ATGCATGC', length: 5000}),
};
console.log(JSON.stringify(out));
"""
    out = node_json(script)
    assert "Protein sequence" in out["empty"]
    assert "amino acids" in out["junk"]
    assert "too short" in out["short"]
    assert out["ok"] == ""
    assert "SMILES" in out["badSmiles"]
    assert "chromosome:position" in out["badVariant"]
    assert out["okVariant"] == ""
    assert "DNA" in out["badDna"]
    assert "at most 1200" in out["tooLong"]


def test_affinity_checkbox_only_exists_for_boltz2():
    out = node_json("""console.log(JSON.stringify({
      boltz: S.fieldsFor(S.byId('bind'), 'type-9').map(f=>f.name),
      of3: S.fieldsFor(S.byId('bind'), 'openfold3').map(f=>f.name)}))""")
    assert "affinity" in out["boltz"] and "affinity" not in out["of3"]


def test_fallback_resolution_skips_retired_and_inactive():
    out = node_json("""
const t = S.byId('fold');
const r1 = S.resolveModel(t, [{id:'type-9', is_active:false},{id:'openfold3', is_active:true}]);
const r2 = S.resolveModel(t, [{id:'type-9', is_active:true, ui_state:'retired'}]);
const r3 = S.resolveModel(t, [{id:'type-9', is_active:true}]);
console.log(JSON.stringify([r1.model && r1.model.id, r1.fallback, r2.model, r3.model.id, r3.fallback]));""")
    assert out == ["openfold3", True, None, "type-9", False]


def test_wizard_uses_the_task_list():
    app = (ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")
    assert "get SIMPLE_MODE_CATEGORIES()" in app
    assert "renderSimpleTaskForm" in app and "buildSimpleTaskJob" in app
    for name in ("dashboard.html", "analytics.html"):
        html = (ROOT / "templates" / name).read_text(encoding="utf-8")
        assert html.index("simple_tasks.js") < html.index("js/app.js"), f"{name}: simple_tasks.js must load before app.js"


def test_field_filters_cover_existing_tasks_and_allow_shared_models():
    data = node_json("""
    console.log(JSON.stringify({
        missing: S.TASKS.filter(t => !S.jobFields(t.id).length).map(t => t.id),
        shared: S.jobFields(null, 'type-9'),
        custom: S.jobFields(null, 'user-42'),
        genetics: S.jobFields('variant'),
    }));
    """)
    assert data == {"missing": [], "shared": ["Folding", "Small molecules"], "custom": [], "genetics": ["Genetics"]}
