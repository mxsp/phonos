"""Comprehensive tests for Pandora's Long-Horizon Scientific Teams & Verification Harness:

1. Schema migration 10 & tool catalog integrity + strict depth-2 privilege boundaries;
2. Shared Scientific Blackboard, Candidate/Control/Dead-End Ledger, deterministic Pareto ranking;
3. Branching Hypothesis Tree, Phase Milestones, and Event-Driven Park & Wake campaigns;
4. Dynamic Scientific Playbooks & project-scoped Harness² lessons;
5. Deterministic Scientific Verifier (provenance IDs, SMILES, mutation WT index, job_logs status, overclaims);
6. Claim-level contrastive composer (shared IDs & numeric divergence detection);
7. Red-Team model-family-diverse routing;
8. End-to-end 3-tier execution: Orchestrator -> Tier-1 Team Lead -> Tier-2 Leaf Subagent,
   staging workspace jail + promote_team_files, resumable message_team_lead, approval & job-quota guards,
   3-tier Session Agent Graph edges, and Team-aware Helios Mission Control;
9. End-to-end deterministic verifier auto-correction in runner.run_stream.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import (  # noqa: E402
    autonomy,
    campaign,
    cowork_tools,
    db as agent_db,
    harness,
    helios,
    lessons,
    msgqueue,
    playbooks,
    project_scope,
    routing,
    runner,
    session_graph,
    settings as agent_settings,
    store,
    subagents,
    teams,
    tools,
    verifier,
)


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    agent_db._READY.clear()

    from phonos_app.helpers import paths

    def _proj_path(project_id, *_a, **_k):
        p = tmp_path / f"proj_{project_id}"
        (p / "copilot").mkdir(parents=True, exist_ok=True)
        return str(p)

    monkeypatch.setattr(paths, "get_safe_project_path", _proj_path)
    monkeypatch.setattr(tools, "get_safe_project_path", _proj_path)

    with app.app_context():
        init_db()
        db = get_db()
        agent_db.ensure_schema(db)
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES ('u_sci', 'scientist', 'pro', 500, 1, 100000000, 0)"
        )
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'scientist'").fetchone()["id"]
        db.execute("INSERT INTO teams (name, slug, owner_id) VALUES ('Lab', 'lab-sci', %s)", (uid,))
        db.commit()
        tid = db.execute("SELECT id FROM teams WHERE slug = 'lab-sci'").fetchone()["id"]
        db.execute("INSERT INTO team_members (team_id, user_id, role) VALUES (%s, %s, 'owner')", (tid, uid))
        db.execute("INSERT INTO projects (name, team_id, is_private, is_archived) VALUES ('KRAS Binder', %s, 0, 0)", (tid,))
        pid = db.execute("SELECT MAX(id) AS i FROM projects").fetchone()["i"]
        db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, 'Project Manager')", (pid, uid))
        db.commit()
        user = {"id": uid, "username": "scientist", "plan": "pro", "is_admin": True}
        chat = store.create_chat(db, uid, title="KRAS Campaign", project_id=pid)
        scope = project_scope.resolve(db, user, pid)
        yield db, user, chat, scope, pid
    try:
        os.unlink(path)
    except OSError:
        pass


def test_schema_migration_tool_uniqueness_and_depth_isolation(env):
    db, _user, _chat, _scope, _pid = env
    assert agent_db.schema_version(db) == agent_db.SCHEMA_VERSION == 12
    assert len(tools.TOOLS) == len(tools.TOOL_SPECS), "duplicate tool names registered"

    # Tier 2 leaf subagents must NEVER see Team Lead spawners or campaign mutators
    leaf_names = set(subagents.sub_tool_names(is_admin=True, project_scoped=True))
    for forbidden in ("spawn_team_lead", "spawn_team_parallel", "message_team_lead",
                      "promote_team_files", "blackboard_post", "ledger_record",
                      "hypothesis_add", "campaign_start", "campaign_park", "run_python", "run_model"):
        assert forbidden not in leaf_names

    # Tier 1 Team Leads CAN delegate to Tier-2 leaves and use Blackboard/Ledger,
    # but NEVER spawn other Team Leads (depth cap = 2) or touch shell/destructive tools
    for role in teams.LEAD_ROLES:
        lead_names = set(teams.lead_tool_names(role, is_admin=True, project_scoped=True, writable=True))
        assert "delegate_task" in lead_names
        assert "delegate_parallel" in lead_names
        assert "blackboard_post" in lead_names
        assert "ledger_record" in lead_names
        assert "pareto_rank" in lead_names
        assert "verify_claims" in lead_names
        for blocked in ("spawn_team_lead", "spawn_team_parallel", "message_team_lead",
                        "run_command", "phonos_cli", "ws_delete", "graph_delete", "deploy_library_model"):
            assert blocked not in lead_names

    # Both workers and admins get sandboxed Python in writable contexts.
    # modeling_lead gets run_models; literature_lead gets library_add
    for admin in (True, False):
        names = set(teams.lead_tool_names("analysis_lead", is_admin=admin, writable=True))
        assert {"run_python", "python_session"} <= names
        assert not {"run_command", "phonos_cli"} & names
        readonly = set(teams.lead_tool_names("analysis_lead", is_admin=admin, writable=False))
        assert not {"run_python", "python_session"} & readonly
    assert "run_python" not in teams.lead_tool_names("literature_lead", is_admin=True, writable=True)
    assert "run_models" in teams.lead_tool_names("modeling_lead", writable=True)
    assert "library_add" in teams.lead_tool_names("literature_lead", writable=True)
    # Read-only project removes write/compute tools from Team Leads
    ro_names = set(teams.lead_tool_names("modeling_lead", writable=False))
    assert "run_models" not in ro_names
    assert "ws_write" not in ro_names


def test_blackboard_ledger_pareto_hypotheses_milestones_and_park_wake(env):
    db, user, chat, scope, pid = env
    skey = f"project:{pid}"

    # 1. Blackboard
    b1 = campaign.blackboard_post(
        db, skey, chat_id=chat["id"], author_id="lead_lit_1", author_role="literature_lead",
        kind="constraint", priority="high", title="Retain Mg2+ and GDP in Switch-II pocket",
        body="Crystal PDB:6OIM shows GDP+Mg2+ stabilizes Switch-II.", refs=["PDB:6OIM"],
    )
    assert b1["ref"].startswith("B")
    items = campaign.blackboard_read(db, skey, min_priority="high")
    assert len(items) == 1 and items[0]["title"].startswith("Retain Mg2+")

    # 2. Candidate Ledger + Controls + Dead Ends + Deterministic Pareto Rank
    campaign.ledger_upsert(
        db, skey, chat_id=chat["id"], entry_key="CTRL_POS", kind="protein", name="Native RAF-RBD",
        metrics={"boltz_iptm": 0.89, "of3_rmsd": 1.1, "ddg": -1.0}, job_ids=["job_ctrl1", "job_ctrl2"],
        evidence_tier="L2", status="control_pos",
    )
    campaign.ledger_upsert(
        db, skey, chat_id=chat["id"], entry_key="CTRL_NEG", kind="protein", name="Scrambled Control",
        metrics={"boltz_iptm": 0.22, "of3_rmsd": 9.4, "ddg": 2.5}, job_ids=["job_ctrl3"],
        evidence_tier="L4", status="control_neg",
    )
    campaign.ledger_upsert(
        db, skey, chat_id=chat["id"], entry_key="C1", kind="protein", name="Binder_Alpha",
        metrics={"boltz_iptm": 0.86, "of3_rmsd": 1.3, "ddg": -1.4}, job_ids=["job_b1", "job_o1"],
        evidence_tier="L3", status="active",
    )
    campaign.ledger_upsert(
        db, skey, chat_id=chat["id"], entry_key="C2", kind="protein", name="Binder_Beta",
        metrics={"boltz_iptm": 0.80, "of3_rmsd": 1.8, "ddg": -2.4}, job_ids=["job_b2", "job_o2"],
        evidence_tier="L3", status="active",
    )
    # C3 is strictly dominated by C1 on all 3 objectives
    campaign.ledger_upsert(
        db, skey, chat_id=chat["id"], entry_key="C3", kind="protein", name="Binder_Dominated",
        metrics={"boltz_iptm": 0.78, "of3_rmsd": 2.1, "ddg": -0.5}, job_ids=["job_b3"],
        evidence_tier="L4", status="active",
    )
    # Dead end
    campaign.ledger_upsert(
        db, skey, chat_id=chat["id"], entry_key="C4", kind="protein", name="Binder_Clash",
        metrics={"boltz_iptm": 0.31}, status="rejected", rejection_reason="Steric clash with Tyr64",
    )

    pr = campaign.pareto_rank_entries(
        db, skey,
        objectives=[
            {"metric": "boltz_iptm", "goal": "max", "min_threshold": 0.75},
            {"metric": "of3_rmsd", "goal": "min", "max_threshold": 2.5},
            {"metric": "ddg", "goal": "min"},
        ],
        mark_pareto=True,
    )
    front_keys = [r["entry_key"] for r in pr["pareto_front"]]
    assert front_keys == ["C1", "C2"]
    assert pr["dominated_count"] == 1
    assert pr["dead_ends_count"] == 1
    assert len(pr["controls"]["positive"]) == 1
    assert len(pr["controls"]["negative"]) == 1
    assert not pr["calibration_warnings"]

    # 3. Branching Hypothesis Tree
    h1 = campaign.hypothesis_upsert(
        db, skey, chat_id=chat["id"], title="Switch-II allosteric binder",
        kill_criterion="Boltz-2 ipTM < 0.70 across 2 rounds", status="exploring", confidence=0.65,
    )
    h11 = campaign.hypothesis_upsert(
        db, skey, chat_id=chat["id"], parent_key=h1["node_key"], title="Helical bundle engaging Tyr64",
        status="promising", confidence=0.82, evidence_tier="L3", add_compute_jobs=4,
    )
    assert h1["node_key"] == "H1" and h11["node_key"] == "H1.1"
    tree_txt = campaign.render_hypothesis_tree(campaign.hypothesis_list(db, skey))
    assert "H1 · exploring" in tree_txt and "  - [H1.1 · promising" in tree_txt

    # 4. Campaign Start + Milestone + Prompt Digest
    camp = campaign.campaign_start(
        db, scope=skey, chat_id=chat["id"], user_id=user["id"],
        title="KRAS G12D De Novo Binder", playbook="protein_binder_design", phase="Phase 1",
    )
    assert camp["campaign_id"].startswith("camp_")
    ctx = tools.ToolContext(db=db, user_id=user["id"], is_admin=True, chat_id=chat["id"],
                            user=user, extras={"scope": scope})
    ms = campaign.tool_campaign_milestone(ctx, {
        "phase_completed": "Phase 1: Backbone & Triage",
        "next_phase": "Phase 2: Orthogonal Validation",
        "summary": "2 Pareto binders advanced above controls.",
        "key_decisions": ["Retained Mg2+ and GDP", "Dropped C4 due to Tyr64 clash"],
    })
    assert ms["ok"] and ms["artifact_uid"].startswith("art_")
    digest = campaign.campaign_digest(db, skey, chat["id"])
    assert "KRAS G12D De Novo Binder" in digest
    assert "Binder_Clash" in digest and "Steric clash with Tyr64" in digest

    # 5. Event-Driven Park & Wake
    db.execute(
        "INSERT INTO jobs (job_id, project_id, creator_id, model, status) VALUES (%s, %s, %s, %s, %s)",
        ("job_slow_boltz_1", pid, user["id"], "boltz2", "running"),
    )
    db.commit()
    park_res = campaign.tool_campaign_park(ctx, {
        "wait_job_ids": ["job_slow_boltz_1"],
        "wake_policy": "all_done",
        "wake_prompt": "Score Boltz-2 outputs and run pareto_rank.",
    })
    assert park_res["status"] == "waiting_jobs"
    # While job is still running, poller must NOT wake it
    assert campaign.poll_parked_campaigns_once(app) == []
    assert not msgqueue.pending(db, chat["id"])
    # Once job finishes, poller wakes it atomically and queues resume message
    db.execute("UPDATE jobs SET status = 'completed' WHERE job_id = 'job_slow_boltz_1'")
    db.commit()
    woken = campaign.poll_parked_campaigns_once(app)
    assert len(woken) == 1 and woken[0]["campaign_id"] == camp["campaign_id"]
    assert msgqueue.pending(db, chat["id"])
    next_msg = msgqueue.pop_next(db, chat["id"])
    assert "job_slow_boltz_1" in next_msg["prompt"]
    assert "Score Boltz-2 outputs" in next_msg["prompt"]


def test_playbooks_and_project_scoped_lessons(env):
    db, _user, _chat, _scope, pid = env
    assert len(playbooks.PLAYBOOKS) >= 5
    pb = playbooks.get_playbook("protein_binder_design")
    assert pb is not None and "red_team_lead" in pb.team_roster
    assert "control_pos" in pb.render_markdown()
    matched = playbooks.match_playbooks("Design a non-coding VUS variant scoring campaign with AlphaGenome 2")
    assert matched and matched[0].id == "regulatory_genomics_vus"

    # Project-scoped lesson shows ONLY in that project, not in another project
    skey_a = f"project:{pid}"
    skey_b = f"project:{pid + 999}"
    lessons.record(
        db,
        cue="Running LigandMPNN or Boltz-2 on KRAS Switch-II structures",
        lesson="Always retain both GDP and Mg2+ cofactor chains or pocket geometry collapses.",
        confidence="high",
        scope_key=skey_a,
    )
    blk_a = lessons.prompt_block(db, query="Boltz-2 KRAS", project_scope=skey_a)
    blk_b = lessons.prompt_block(db, query="Boltz-2 KRAS", project_scope=skey_b)
    assert "[project]" in blk_a and "Mg2+" in blk_a
    assert "Mg2+" not in blk_b


def test_deterministic_scientific_verifier_and_contrastive_compose(env):
    db, user, _chat, _scope, pid = env
    # Seed a failed job in DB to test job reconciliation
    db.execute(
        "INSERT INTO jobs (job_id, project_id, creator_id, model, status, message) "
        "VALUES ('job_fail_42', %s, %s, 'boltz2', 'failed', 'OOM')",
        (pid, user["id"]),
    )
    db.commit()

    # Grounded protein sequence: M T E Y K L V V V G A G G V G K S A L T I Q L I Q (pos 12 is G!)
    seq = "MTEYKLVVVGAGGVGKSALTIQLIQNHFVDEYDPTIEDSYRKQVVIDGETCLLDILDTAGQEEYSAMRDQYMRTGEGFLCVFAINNTKSFEDIHQYREQIKR"
    corpus = json.dumps({
        "accession": "P01116",
        "pdb_id": "6OIM",
        "pmid": "31666701",
        "sequence": seq,
        "job_id": "job_fail_42",
    })

    # Clean grounded answer passes
    good = verifier.audit_answer(
        "UniProt: P01116 (PDB: 6OIM, PMID:31666701) harbors KRAS G12D; note job_fail_42 failed with OOM.",
        corpus=corpus, db=db,
    )
    assert good.ok
    assert "G12D" in good.verified_mutations
    assert any("6OIM" in x for x in good.verified_ids)

    # Fabricated PMID, wrong WT residue (R12D when pos 12 is G), false job success, and wet-lab overclaim
    bad = verifier.audit_answer(
        "PMID:99988877 proves binding of KRAS R12D! Also job_fail_42 completed successfully with ipTM=0.92. "
        "SMILES: C1(((invalid_smiles",
        corpus=corpus, db=db, used_models_only=True,
    )
    assert not bad.ok
    assert any("99988877" in x for x in bad.critical_issues)
    assert any("job_fail_42" in x for x in bad.critical_issues)
    assert any("R12D" in w for w in bad.warnings)
    assert any("Epistemic caution" in w for w in bad.warnings)

    # Contrastive compose detects numeric divergence on the same metric
    comp = cowork_tools.compose([
        {"codename": "LeadA", "role": "modeling_lead", "ok": True, "steps": 3, "tools_used": ["job_scores"],
         "task": "Evaluate KRAS binder C1 affinity",
         "answer": "For PDB 6OIM binder C1, Boltz-2 gave ipTM=0.88 and IC50=12 nM across the interface with clear hydrogen bonds " + ("x" * 160)},
        {"codename": "LeadB", "role": "red_team_lead", "ok": True, "steps": 3, "tools_used": ["job_scores"],
         "task": "Evaluate KRAS binder C1 affinity",
         "answer": "For PDB 6OIM binder C1, orthogonal check gave ipTM=0.41 and IC50=12 nM across the interface with weak contacts " + ("y" * 160)},
    ])
    assert comp.get("numeric_divergences")
    assert comp["numeric_divergences"][0]["metric"] == "iptm"
    assert any("Numeric divergence on iptm" in f for f in comp["flags"])


def test_red_team_diverse_routing(env):
    db, _user, _chat, _scope, _pid = env
    settings = {
        "model": "gpt-orch-frontier",
        "hindsight_model": "claude-judge-independent",
        "subagent_roles": {},
    }
    orch = routing.Route(profile="default", model="gpt-orch-frontier", source="chat", label="Main · gpt-orch-frontier")
    rt_red = routing.team_lead_route(db, settings, "red_team_lead", orch)
    rt_mod = routing.team_lead_route(db, settings, "modeling_lead", orch)
    assert rt_red.model == "claude-judge-independent"
    assert "diverse" in rt_red.source
    assert rt_mod.model == "gpt-orch-frontier"


def test_end_to_end_3tier_hierarchy_staging_jail_resume_and_graph(env, monkeypatch):
    db, user, chat, scope, pid = env
    agent_settings.save_settings(db, user["id"], {
        "base_url": "http://127.0.0.1:9999/v1",
        "model": "orch-model",
        "hindsight_review": "off",
        "helios_visualizer": "off",
    })

    # Verify workspace staging jail rejects traversal and scopes relative paths
    jailed = teams._jail_workspace_args("ws_write", {"path": "analysis/report.md", "content": "hi"}, "teams/lead_123")
    assert jailed["path"] == "teams/lead_123/analysis/report.md"
    with pytest.raises(tools.ToolError):
        teams._jail_workspace_args("ws_write", {"path": "../../escape.txt"}, "teams/lead_123")

    # Mock stream_completion to drive a full 3-tier execution:
    # 1. Orchestrator -> spawn_team_lead(literature_lead)
    # 2. Tier-1 Literature Lead -> ws_write (jailed!) + blackboard_post + delegate_task(researcher Tier-2!)
    # 3. Tier-2 Leaf Subagent -> calculate (read-only) -> returns verified number
    # 4. Tier-1 Literature Lead -> returns structured synthesis
    # 5. Orchestrator -> message_team_lead(lead_id) to verify persistence & resume -> final answer!
    captured_lead_id = {"id": ""}
    call_log: list[str] = []

    def fake_stream(*, db=None, model="", messages=None, session_id="", **kwargs):
        call_log.append(session_id)
        if session_id.startswith("phonos-sub-"):
            # Tier-2 Leaf Subagent
            tool_msgs = [m for m in messages if m.get("role") == "tool"]
            if not tool_msgs:
                yield {"type": "done", "tool_calls": [{
                    "id": "leaf_c1", "type": "function",
                    "function": {"name": "calculate", "arguments": json.dumps({"expression": "21 * 2"})},
                }], "usage": {"prompt_tokens": 50, "completion_tokens": 20}}
                return
            yield {"type": "text", "text": "Tier-2 verified calculation result = 42 (from calculate tool). " + ("Evidence verified. " * 12)}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 60, "completion_tokens": 30}}
            return

        if session_id.startswith("phonos-lead-"):
            lid = session_id[len("phonos-lead-"):]
            captured_lead_id["id"] = lid
            # Detect whether this is initial spawn vs resumed follow-up
            user_msgs = [m for m in messages if m.get("role") == "user"]
            if any("Follow-up directive" in str(m.get("content") or "") for m in user_msgs):
                yield {"type": "text", "text": "Resumed Lead confirmed prior value 42 and finalized staging memo."}
                yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 40, "completion_tokens": 20}}
                return
            tool_msgs = [m for m in messages if m.get("role") == "tool"]
            if not tool_msgs:
                yield {"type": "done", "tool_calls": [
                    {"id": "l_t1", "type": "function",
                     "function": {"name": "ws_write", "arguments": json.dumps({"path": "memo.md", "content": "Verified value: 42\n"})}},
                    {"id": "l_t2", "type": "function",
                     "function": {"name": "blackboard_post", "arguments": json.dumps({
                         "kind": "finding", "priority": "high", "title": "Leaf confirmed 42", "body": "Confirmed via Tier-2."})}},
                    {"id": "l_t3", "type": "function",
                     "function": {"name": "delegate_task", "arguments": json.dumps({
                         "role": "researcher", "task": "Compute 21 * 2 using calculate"})}},
                ], "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
                return
            yield {"type": "text", "text": "Literature Lead synthesis: Tier-2 researcher confirmed 42 and wrote memo.md in staging. " + ("Grounded. " * 15)}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 110, "completion_tokens": 40}}
            return

        # Tier-0 Orchestrator
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        if len(tool_msgs) == 0:
            yield {"type": "done", "tool_calls": [{
                "id": "pi_c1", "type": "function",
                "function": {"name": "spawn_team_lead", "arguments": json.dumps({
                    "role": "literature_lead", "task": "Investigate KRAS constant via Tier-2 subagent and save memo.md",
                    "exit_criteria": "Verified value written to staging and posted to Blackboard",
                })},
            }], "usage": {"prompt_tokens": 200, "completion_tokens": 40}}
            return
        if len(tool_msgs) == 1:
            lid = captured_lead_id["id"]
            yield {"type": "done", "tool_calls": [
                {"id": "pi_c2", "type": "function",
                 "function": {"name": "message_team_lead", "arguments": json.dumps({
                     "lead_id": lid, "message": "Confirm your memo and finalize."})}},
                {"id": "pi_c3", "type": "function",
                 "function": {"name": "promote_team_files", "arguments": json.dumps({
                     "lead_id": lid, "source_path": "memo.md", "dest_path": "final_memo.md"})}},
            ], "usage": {"prompt_tokens": 220, "completion_tokens": 40}}
            return
        yield {"type": "text", "text": "Campaign complete: Literature Lead and Tier-2 Researcher verified 42 and promoted final_memo.md."}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 240, "completion_tokens": 30}}

    from phonos_app.agent import llm as agent_llm
    monkeypatch.setattr(agent_llm, "stream_completion", fake_stream)
    monkeypatch.setattr(runner, "stream_completion", fake_stream)

    events = list(runner.run_stream(
        db=db, user=user, chat=chat, prompt="Run a hierarchical team investigation",
        context={}, cancel_event=threading.Event(), app=app,
    ))

    # Verify Tier-1 and Tier-2 streaming events occurred
    starts = [e for e in events if e.get("type") == "subagent_start"]
    t1_starts = [e for e in starts if e.get("is_team_lead") and e.get("tier") == 1]
    t2_starts = [e for e in starts if e.get("parent_sub_id") and e.get("tier") == 2]
    assert len(t1_starts) == 2  # initial spawn + resumed via message_team_lead
    assert len(t2_starts) == 1
    assert t2_starts[0]["parent_sub_id"] == captured_lead_id["id"]

    # Verify 3-tier Session Agent Graph hierarchy: tool -> Team Lead -> Tier-2 Leaf Subagent
    g = session_graph.get_graph(db, chat)
    nodes_by_key = {n["node_key"]: n for n in g["nodes"]}
    lead_key = f"subagent:{captured_lead_id['id']}"
    leaf_key = f"subagent:{t2_starts[0]['sub_id']}"
    assert lead_key in nodes_by_key and nodes_by_key[lead_key]["data"].get("is_team_lead") is True
    assert leaf_key in nodes_by_key and nodes_by_key[leaf_key]["parent_key"] == lead_key

    # Verify Team Lead persisted in DB + Blackboard entry + promoted workspace file!
    saved_leads = teams.list_leads(db, chat["id"])
    assert len(saved_leads) == 1
    assert saved_leads[0]["lead_id"] == captured_lead_id["id"]
    assert saved_leads[0]["children_spawned"] == 1
    assert saved_leads[0]["status"] == "idle"
    assert campaign.blackboard_read(db, f"project:{pid}")[0]["title"] == "Leaf confirmed 42"

    # Verify promoted file exists in main workspace (copied from teams/<lead_id>/memo.md)
    from phonos_app.agent import workspace
    raw_bytes, _ = workspace.read_bytes(scope, "final_memo.md")
    assert b"42" in raw_bytes

    # Verify Team-aware Helios Mission Control snapshot & fallback HTML
    snap = campaign.snapshot_for_helios(db, f"project:{pid}", chat["id"])
    assert len(snap["team_leads"]) == 1
    dig = helios.build_session_digest(
        chat_title="KRAS Campaign", request="Run team", answer="Verified 42.",
        campaign_snapshot=snap, verifier_report={"ok": True, "summary": "All IDs verified."},
    )
    _title, html_doc = helios.render_fallback_html(dig)
    assert "Hierarchical Scientific Team" in html_doc
    assert "Deterministic Scientific Audit" in html_doc


def test_team_lead_respects_approval_gate_and_job_quota(env, monkeypatch):
    db, user, chat, scope, _pid = env
    agent_settings.save_settings(db, user["id"], {
        "base_url": "http://127.0.0.1:9999/v1",
        "model": "lead-model",
    })

    # In 'ask' mode, Team Lead calling run_python must be blocked cleanly (needs_orchestrator_approval)
    # and NOT execute the sandbox!
    seen_tool_results: list[dict] = []

    def fake_stream(*, messages=None, **kwargs):
        tmsgs = [m for m in messages if m.get("role") == "tool"]
        if not tmsgs:
            yield {"type": "done", "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "run_python", "arguments": json.dumps({"code": "print(123)"})},
            }], "usage": {"prompt_tokens": 20, "completion_tokens": 10}}
            return
        seen_tool_results.append(json.loads(tmsgs[-1]["content"]))
        yield {"type": "text", "text": "Escalated run_python parameters to PI for user approval."}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 30, "completion_tokens": 15}}

    from phonos_app.agent import llm as agent_llm
    monkeypatch.setattr(agent_llm, "stream_completion", fake_stream)

    ev_list: list[dict] = []
    res = teams.run_lead(
        app=app, user=user, role="analysis_lead", task="Run python calculation",
        profile_id=None, model="lead-model", emit=ev_list.append,
        should_stop=lambda: False, scope=scope, chat_id=chat["id"],
        free=autonomy.Autonomy(level="ask", work_mode="semi"),
    )
    assert res["ok"]
    assert seen_tool_results and seen_tool_results[0].get("needs_orchestrator_approval") is True


def test_runner_deterministic_verifier_catches_fabricated_pmid_without_llm_judge(env, monkeypatch):
    db, user, chat, scope, _pid = env
    agent_settings.save_settings(db, user["id"], {
        "base_url": "http://127.0.0.1:9999/v1",
        "model": "orch-model",
        "hindsight_review": "off",
        "helios_visualizer": "off",
    })

    turn_num = {"n": 0}

    def fake_stream(*, messages=None, **kwargs):
        turn_num["n"] += 1
        if turn_num["n"] == 1:
            # First draft fabricates a PMID absent from request/tool results (>=280 chars so worth_reviewing)
            yield {"type": "text", "text": "According to PMID:99911122, KRAS G12D binds with picomolar affinity. " + ("Details. " * 40)}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 50, "completion_tokens": 40}}
            return
        # Second draft after deterministic verifier note removes the fabricated PMID
        assert any("Deterministic scientific audit" in str(m.get("content") or "") for m in messages)
        yield {"type": "text", "text": "No experimental PMID was retrieved in this turn; I can search PubMed first if you want grounded citations."}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 80, "completion_tokens": 30}}

    from phonos_app.agent import llm as agent_llm
    monkeypatch.setattr(agent_llm, "stream_completion", fake_stream)
    monkeypatch.setattr(runner, "stream_completion", fake_stream)

    events = list(runner.run_stream(
        db=db, user=user, chat=chat, prompt="Tell me about KRAS",
        context={}, cancel_event=threading.Event(), app=app,
    ))
    v_events = [e for e in events if e.get("type") == "verifier"]
    assert v_events and v_events[0]["ok"] is False
    assert any("PMID:99911122" in x for x in v_events[0]["ungrounded_ids"])
    assert turn_num["n"] == 2
