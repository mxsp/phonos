"""Tests for Pandora's improved system prompt, unified model execution, recipes, recommendations, and scoring."""
from __future__ import annotations

import json
import os
import tempfile

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import autonomy, harness, model_runs, subagents  # noqa: E402
from phonos_app.agent.tools import ToolContext, ToolError, execute_tool, packs_for_turn  # noqa: E402


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PHONOS_INPROCESS_JOBS", "1")
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db
    from phonos_app.helpers.custom_endpoint_runner import ensure_byom_schema
    from phonos_app.helpers.lab_accounts import set_lab_setting

    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        ensure_byom_schema(db)
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("padmin", "padmin", "free", 100, 1, 10_000_000, 0),
        )
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'padmin'").fetchone()["id"]
        db.execute("INSERT INTO projects (name, description, creator_id) VALUES (%s, %s, %s)", ("Campaign", "c", uid))
        db.commit()
        pid = db.execute("SELECT id FROM projects WHERE name = 'Campaign'").fetchone()["id"]
        db.execute(
            "INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, %s)",
            (pid, uid, "Project Manager"),
        )

        # Register a deployed local Model Library model (admet-ai) and a remote cloud custom BYOM model
        admet_schema = [
            {"name": "smiles", "label": "Molecules (SMILES)", "type": "textarea", "required": True},
            {"name": "include_physchem", "label": "Physicochemical descriptors", "type": "boolean", "required": False, "default": True},
        ]
        cur = db.execute(
            "INSERT INTO user_models (user_id, model_id, model_name, model_description, input_schema, "
            "output_format, worker_endpoint_url, endpoint_mode, is_active, is_public) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, 1) RETURNING id",
            (uid, "admetai123456789", "ADMET-AI (self-hosted)", "ADMET & toxicity predictor",
             json.dumps(admet_schema), "json", "http://127.0.0.1:8124/biology/swansonk14/admet-ai/predict", "direct_http"),
        )
        admet_uid = cur.fetchone()["id"]
        cur2 = db.execute(
            "INSERT INTO user_models (user_id, model_id, model_name, model_description, input_schema, "
            "output_format, worker_endpoint_url, endpoint_mode, is_active, is_public) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, 1) RETURNING id",
            (uid, "cloudbyom1234567", "External Cloud Scorer", "Remote cloud API",
             json.dumps([{"name": "sequence", "type": "sequence", "required": True}]),
             "json", "https://api.example-biotech.com/v1/predict", "direct_http"),
        )
        cloud_uid = cur2.fetchone()["id"]
        set_lab_setting(db, "model_custom_ids", json.dumps({"admet-ai": {"id": admet_uid}}))
        db.commit()

    from phonos_app.helpers import inprocess_runner, worker_runtime

    monkeypatch.setattr(worker_runtime, "collect_model_runtime_status", lambda models: {
        str(m.get("id")): {"worker_count": 0, "active_jobs": 0, "queue_depth": 0, "status": "offline",
                           "runtime_available": False, "nim_available": True} for m in models
    })
    monkeypatch.setattr(model_runs, "_nvidia_key_state", lambda ctx: True)
    monkeypatch.setattr(model_runs, "_alphagenome_key_state", lambda ctx: True)

    sent: list[dict] = []
    custom_sent: list[dict] = []
    monkeypatch.setattr(inprocess_runner, "has_live_worker", lambda *a, **k: False)
    monkeypatch.setattr(inprocess_runner, "dispatch", lambda app_, payload, r=None: sent.append(payload) or "in_process")
    import phonos_app.helpers.custom_endpoint_runner as cer

    monkeypatch.setattr(cer, "execute_custom_model_job_async", lambda **kw: custom_sent.append(kw))
    yield {"uid": uid, "pid": pid, "admet_uid": admet_uid, "cloud_uid": cloud_uid, "sent": sent, "custom_sent": custom_sent}
    try:
        os.unlink(path)
    except OSError:
        pass


def _ctx(uid: int) -> ToolContext:
    return ToolContext(db=get_db(), user_id=uid, is_admin=True, extras={"web_enabled": False})


def test_alphagenome_evo2_folddock_validation_and_submission(env, monkeypatch):
    uid, pid, sent = env["uid"], env["pid"], env["sent"]
    with app.app_context():
        ctx = _ctx(uid)

        # Missing AlphaGenome key cleanly marks alphagenome NOT READY
        monkeypatch.setattr(model_runs, "_alphagenome_key_state", lambda _c: False)
        with pytest.raises(ToolError, match="AlphaGenome API key"):
            execute_tool(ctx, "check_model_run", {
                "model_id": "alphagenome",
                "project_id": pid,
                "custom_params": {"prediction_mode": "variant", "variant_str": "chr22:36201698:A>C"},
            })

        # With key configured, coordinate modes (variant, gradients, encode_cells) work WITHOUT sequence!
        monkeypatch.setattr(model_runs, "_alphagenome_key_state", lambda _c: True)
        chk_var = execute_tool(ctx, "check_model_run", {
            "model_id": "alphagenome",
            "project_id": pid,
            "custom_params": {
                "prediction_mode": "variant",
                "variant_str": "chr22:36201698:A>C",
                "condition": "EFO:0002067",
            },
        })
        assert chk_var["ok"] is True
        assert chk_var["preview"]["input"]["mode"] == "variant"
        assert chk_var["preview"]["input"]["api_version"] == "v2"

        chk_grad = execute_tool(ctx, "check_model_run", {
            "model_id": "alphagenome",
            "project_id": pid,
            "custom_params": {"prediction_mode": "gradients", "gene_id": "ENSG00000141510", "condition": "EFO:0002067"},
        })
        assert chk_grad["ok"] is True and chk_grad["preview"]["input"]["mode"] == "gradients"

        # Sequence mode validates DNA (accepts ACGT, rejects protein letters)
        with pytest.raises(ToolError, match="Invalid DNA characters"):
            execute_tool(ctx, "check_model_run", {
                "model_id": "alphagenome",
                "project_id": pid,
                "sequence": "MKTVRQERLK",
                "custom_params": {"prediction_mode": "sequence"},
            })

        # Evo 2 validates DNA properly instead of protein
        chk_evo = execute_tool(ctx, "check_model_run", {
            "model_id": "evo2",
            "project_id": pid,
            "sequence": "ATGGCGTACGTTAGC",
            "custom_params": {"num_tokens": 64},
        })
        assert chk_evo["ok"] is True and chk_evo["preview"]["input"]["sequence_type"] == "dna"
        with pytest.raises(ToolError, match="Invalid DNA characters"):
            execute_tool(ctx, "check_model_run", {"model_id": "evo2", "project_id": pid, "sequence": "MKTVRQERLK"})

        # Fold+Dock (type-5) requires a live worker (no in-process runner); with a worker online it accepts protein + ligand_smiles
        with pytest.raises(ToolError, match="no live worker"):
            execute_tool(ctx, "check_model_run", {
                "model_id": "type-5",
                "project_id": pid,
                "sequence": "MKTAYIAKQRQISFVKSHFSRQ",
                "ligand_smiles": "CC(=O)Oc1ccccc1C(=O)O",
            })
        from phonos_app.helpers import worker_runtime

        monkeypatch.setattr(worker_runtime, "collect_model_runtime_status", lambda models: {
            str(m.get("id")): {"worker_count": 1 if m.get("id") == "type-5" else 0, "active_jobs": 0, "queue_depth": 0,
                               "status": "online" if m.get("id") == "type-5" else "offline",
                               "runtime_available": m.get("id") == "type-5", "nim_available": True} for m in models
        })
        chk_fd = execute_tool(ctx, "check_model_run", {
            "model_id": "type-5",
            "project_id": pid,
            "sequence": "MKTAYIAKQRQISFVKSHFSRQ",
            "ligand_smiles": "CC(=O)Oc1ccccc1C(=O)O",
        })
        assert chk_fd["ok"] is True and chk_fd["preview"]["ligand_smiles"] == "CC(=O)Oc1ccccc1C(=O)O"

        # Actual submission of AlphaGenome 2 variant job succeeds cleanly
        run_res = execute_tool(ctx, "run_model", {
            "model_id": "alphagenome",
            "project_id": pid,
            "custom_params": {"variant_str": "chr22:36201698:A>C", "condition": "EFO:0002067"},
        })
        assert run_res["ok"] is True and run_res["job"]["job_id"]
        assert sent and sent[-1]["model"] == "alphagenome"


def test_unified_run_model_and_run_models_for_deployed_library_and_autonomy(env):
    uid, pid = env["uid"], env["pid"]
    admet_uid, cloud_uid = env["admet_uid"], env["cloud_uid"]
    custom_sent = env["custom_sent"]

    with app.app_context():
        ctx = _ctx(uid)

        # check_model_run & run_model accept deployed Model Library id ('admet-ai') directly
        chk = execute_tool(ctx, "check_model_run", {
            "model_id": "admet-ai",
            "project_id": pid,
            "inputs": {"smiles": "CC(=O)Oc1ccccc1C(=O)O aspirin"},
        })
        assert chk["ok"] is True
        assert chk["preview"]["model"] == f"user-model-{admet_uid}"
        assert chk["preview"]["library_id"] == "admet-ai"

        # run_models fans out batches across deployed Model Library models directly!
        batch = execute_tool(ctx, "run_models", {
            "model_id": "admet-ai",
            "project_id": pid,
            "runs": [
                {"name": "Batch A", "inputs": {"smiles": "CC(=O)Oc1ccccc1C(=O)O"}},
                {"name": "Batch B", "inputs": {"smiles": "CN1C=NC2=C1C(=O)N(C(=O)N2C)C"}},
            ],
        })
        assert batch["ok"] is True and len(batch["job_ids"]) == 2
        assert len(custom_sent) == 2
        assert all(c["model_row"]["model_name"] == "ADMET-AI (self-hosted)" for c in custom_sent)

        # Undeployed Model Library model returns actionable deploy + fallback guidance
        with pytest.raises(ToolError) as caught:
            execute_tool(ctx, "check_model_run", {"model_id": "bioemu2", "project_id": pid, "sequence": "MKTAYIAK"})
        assert "Model Library" in str(caught.value)
        assert "deploy_library_model" in str(caught.value)

        # Autonomy smart mode: local self-hosted library model runs freely; remote cloud BYOM asks confirmation
        assert autonomy._cloud_reason(ctx, "admet-ai", {}) == ""
        cloud_msg = autonomy._cloud_reason(ctx, f"user-model-{cloud_uid}", {})
        assert cloud_msg != "" and "leave this server" in cloud_msg


def test_model_guide_recipes_and_multi_model_job_scores(env):
    uid, pid = env["uid"], env["pid"]
    with app.app_context():
        ctx = _ctx(uid)
        db = get_db()

        # model_guide returns curated playbook + actual fields schema for Model Library models
        g_lig = execute_tool(ctx, "model_guide", {"model_id": "ligandmpnn"})
        assert g_lig["ok"] is True
        assert g_lig["playbook"]["role"] == "ligand-aware sequence designer"
        assert g_lig["fields"] and any(f["name"] == "input_pdb" for f in g_lig["fields"])
        assert "ligand_aware_design" in g_lig["recipes"]

        g_admet = execute_tool(ctx, "model_guide", {"model_id": "admet-ai"})
        assert g_admet["readiness"]["ready"] is True
        assert "run_model" in g_admet["run_with"]

        # design_recipe marks deployed library stage ready & suggests ready fallbacks for undeployed stages
        rec = execute_tool(ctx, "design_recipe", {"recipe": "hit_to_lead_admet"})
        by_id = {s["id"]: s for s in rec["stages"]}
        assert by_id["admet"]["ready"] is True and by_id["admet"]["runnable_as"].startswith("user-model-")
        assert by_id["generate"]["ready"] is False and by_id["generate"]["use_instead"] == "genmol"

        # Every recipe model across all 15 recipes has a playbook
        assert len(model_runs.RECIPES) >= 15
        for rname in model_runs.RECIPES:
            r = execute_tool(ctx, "design_recipe", {"recipe": rname})
            for st in r["stages"]:
                if st.get("model"):
                    assert st["model"] in model_runs.PLAYBOOKS

        # Multi-model job_scores ranks ThermoMPNN ddG (lower/more negative is better) and AlphaGenome 2 scores
        db.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, message, created_at) "
            "VALUES (%s, %s, %s, %s, %s, 'completed', %s, CURRENT_TIMESTAMP)",
            ("j-thermo-1", pid, uid, "Mut A", "user-model-99", json.dumps({"mutations": [{"ddg": -0.4}, {"ddg": -1.8}]})),
        )
        db.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, message, created_at) "
            "VALUES (%s, %s, %s, %s, %s, 'completed', %s, CURRENT_TIMESTAMP)",
            ("j-thermo-2", pid, uid, "Mut B", "user-model-99", json.dumps({"mutations": [{"ddg": -0.2}, {"ddg": 0.5}]})),
        )
        db.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, policy, created_at) "
            "VALUES (%s, %s, %s, %s, %s, 'completed', %s, CURRENT_TIMESTAMP)",
            ("j-ag2", pid, uid, "AG2 Enhancers", "alphagenome", json.dumps({
                "alphagenome_output": {
                    "variant_scores": {"rows": [{"raw_score": 0.74}]},
                    "variant_effects": {"RNA_SEQ": {"max_abs_diff": 1.25}},
                    "gradients": {"enhancers_above_threshold": 4},
                }
            })),
        )
        db.commit()

        ranked = execute_tool(ctx, "job_scores", {"job_ids": ["j-thermo-2", "j-thermo-1"], "rank_by": "best_ddg"})
        assert ranked["rows"][0]["job_id"] == "j-thermo-1"
        assert ranked["rows"][0]["metrics"]["best_ddg"] == pytest.approx(-1.8)

        ag_scored = execute_tool(ctx, "job_scores", {"job_ids": ["j-ag2"]})
        m = ag_scored["rows"][0]["metrics"]
        assert m["top_raw_score"] == pytest.approx(0.74)
        assert m["max_track_delta"] == pytest.approx(1.25)
        assert m["enhancers_called"] == 4


def test_recommend_model_truthful_readiness_pack_hints_and_system_prompt(env, monkeypatch):
    uid = env["uid"]
    with app.app_context():
        ctx = _ctx(uid)

        # When NVIDIA key is missing, cloud models move to needs_setup while local deployed admet-ai stays ready!
        monkeypatch.setattr(model_runs, "_nvidia_key_state", lambda _c: False)
        rec_admet = execute_tool(ctx, "recommend_model", {"task": "ADMET toxicity molecule"})
        assert any(m.get("library_id") == "admet-ai" and m["ready_now"] for m in rec_admet["models"])
        assert all(m["ready_now"] is True for m in rec_admet["models"])
        assert rec_admet["needs_setup"]  # unkeyed cloud molecule generators reported honestly here
        assert any(r["recipe"] == "hit_to_lead_admet" for r in rec_admet["matching_recipes"])

        # Regulatory genomics query surfaces AlphaGenome 2 + enhancer/variant recipes
        rec_gen = execute_tool(ctx, "recommend_model", {"task": "regulatory enhancer variant splicing"})
        assert any(m["id"] == "alphagenome" for m in rec_gen["models"])
        assert any(r["recipe"] == "regulatory_enhancer_mapping" for r in rec_gen["matching_recipes"])

        # Expanded pack hints auto-load bio/chem/omics for model workflows
        packs = packs_for_turn("Run BioEmu-2 ensemble, P2Rank pockets, ThermoMPNN ddG and ADMET-AI on these SMILES")
        assert "bio" in packs and "chem" in packs

        # System prompt includes multi-model chaining guide, live ready library models, and AlphaGenome 2 key state
        prompt = harness.build(get_db(), {"id": uid, "username": "padmin", "is_admin": 1}, {}, None, mode="smart")
        assert "Choose the Best Available Model for Every Task" in prompt
        assert "Chain Complementary Models & Cross-Validate Orthogonally" in prompt
        assert "admet-ai ADMET-AI (self-hosted)" in prompt
        assert "AlphaGenome 2 key:" in prompt

        # Subagent roles actively know about recommend_model / model_guide / orthogonal cross-validation
        assert "recommend_model" in subagents.ROLES["analyst"][1]
        assert "recommend_model" in subagents.ROLES["reviewer"][1]
