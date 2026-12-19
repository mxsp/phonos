"""Tests for Pandora upgrades:
1. Project access scoping (admins & non-admins only see projects they have proper access to by default);
2. Admin custom model aliases (arbitrary names like Smart/Fast/Judge, resolution, retargeting, redaction);
3. Independent backpropagation judge model (separate from orchestrator & subagents, admin + per-chat);
4. Finish-to-beginning backpropagation judge, heavy-task feedback loop, convergence guard & Harness² contrast;
5. Token optimizations (compact schemas, lossless JSON pass, preserved IDs in stubs) & role-attributed token stats.
"""

from __future__ import annotations

import json
import os
import tempfile

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import (  # noqa: E402
    context_budget,
    db as agent_db,
    hindsight,
    lessons,
    llm_access,
    model_aliases,
    project_scope,
    routing,
    runner,
    settings as agent_settings,
    store,
    tools,
)


@pytest.fixture()
def env(monkeypatch, tmp_path, isolated_chat_warmup):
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
            "VALUES ('u1', 'max', 'pro', 100, 1, 100000000, 0)"
        )
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES ('u2', 'alice', 'free', 100, 0, 100000000, 0)"
        )
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES ('u3', 'bob', 'free', 100, 0, 100000000, 0)"
        )
        db.commit()
        ids = {
            r["username"]: r["id"]
            for r in db.execute("SELECT id, username FROM users").fetchall()
        }
        # Teams: personal teams + one shared lab team
        db.execute("INSERT INTO teams (name, slug, owner_id) VALUES ('Max Personal', 'user-1-personal', %s)", (ids["max"],))
        db.execute("INSERT INTO teams (name, slug, owner_id) VALUES ('Alice Personal', 'user-2-personal', %s)", (ids["alice"],))
        db.execute("INSERT INTO teams (name, slug, owner_id) VALUES ('Shared Lab', 'shared-lab', %s)", (ids["max"],))
        db.commit()
        teams = {r["slug"]: r["id"] for r in db.execute("SELECT id, slug FROM teams").fetchall()}
        db.execute("INSERT INTO team_members (team_id, user_id, role) VALUES (%s, %s, 'owner')", (teams["user-1-personal"], ids["max"]))
        db.execute("INSERT INTO team_members (team_id, user_id, role) VALUES (%s, %s, 'owner')", (teams["user-2-personal"], ids["alice"]))
        db.execute("INSERT INTO team_members (team_id, user_id, role) VALUES (%s, %s, 'owner')", (teams["shared-lab"], ids["max"]))
        db.execute("INSERT INTO team_members (team_id, user_id, role) VALUES (%s, %s, 'member')", (teams["shared-lab"], ids["alice"]))

        # Projects:
        # 1. max's personal project
        db.execute("INSERT INTO projects (name, team_id, is_private, is_archived) VALUES ('Max Own', %s, 1, 0)", (teams["user-1-personal"],))
        p_max = db.execute("SELECT MAX(id) AS i FROM projects").fetchone()["i"]
        db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, 'Project Manager')", (p_max, ids["max"]))
        # 2. alice's private personal project (max is NOT assigned!)
        db.execute("INSERT INTO projects (name, team_id, is_private, is_archived) VALUES ('Alice Secret', %s, 1, 0)", (teams["user-2-personal"],))
        p_alice = db.execute("SELECT MAX(id) AS i FROM projects").fetchone()["i"]
        db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, 'Project Manager')", (p_alice, ids["alice"]))
        # 3. shared lab project (accessible to max & alice via shared-lab, NOT bob)
        db.execute("INSERT INTO projects (name, team_id, is_private, is_archived) VALUES ('Shared Research', %s, 0, 0)", (teams["shared-lab"],))
        p_shared = db.execute("SELECT MAX(id) AS i FROM projects").fetchone()["i"]
        # 4. archived project of max
        db.execute("INSERT INTO projects (name, team_id, is_private, is_archived) VALUES ('Max Archived', %s, 1, 1)", (teams["user-1-personal"],))
        p_arch = db.execute("SELECT MAX(id) AS i FROM projects").fetchone()["i"]
        db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, 'Project Manager')", (p_arch, ids["max"]))
        db.commit()

    client = app.test_client()

    def login(username: str):
        with client.session_transaction() as sess:
            sess["user_id"] = ids[username]
            sess["username"] = username
            sess["is_admin"] = username == "max"
            sess["csrf_token"] = "tok"

    yield client, ids, {"max": p_max, "alice": p_alice, "shared": p_shared, "archived": p_arch}, login
    try:
        os.unlink(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 1. Project access scoping in Pandora
# ---------------------------------------------------------------------------
def test_pandora_project_list_hides_inaccessible_and_other_users_projects(env):
    client, ids, pids, login = env

    # Admin max only sees own + shared projects by default — NOT Alice's private project or archived ones.
    login("max")
    res = client.get("/api/agent/projects")
    assert res.status_code == 200
    got_ids = {p["id"] for p in res.get_json()["projects"]}
    assert got_ids == {pids["max"], pids["shared"]}
    assert pids["alice"] not in got_ids
    assert pids["archived"] not in got_ids

    # Explicit admin opt-in ?scope=all_lab still allows inspecting all active lab projects.
    all_res = client.get("/api/agent/projects?scope=all_lab")
    assert all_res.status_code == 200
    assert {p["id"] for p in all_res.get_json()["projects"]} == {pids["max"], pids["alice"], pids["shared"]}

    # Non-admin alice sees Alice Secret + Shared Research, NEVER Max Own.
    login("alice")
    alice_ids = {p["id"] for p in client.get("/api/agent/projects").get_json()["projects"]}
    assert alice_ids == {pids["alice"], pids["shared"]}
    assert pids["max"] not in alice_ids
    # Non-admin passing ?scope=all_lab is ignored.
    assert {p["id"] for p in client.get("/api/agent/projects?scope=all_lab").get_json()["projects"]} == {pids["alice"], pids["shared"]}

    # Non-admin bob sees NO projects at all.
    login("bob")
    assert client.get("/api/agent/projects").get_json()["projects"] == []

    # Direct project_scope.resolve blocks admin from unassigned private project unless explicit override.
    with app.app_context():
        db = get_db()
        max_user = {"id": ids["max"], "is_admin": True}
        with pytest.raises(project_scope.ScopeError):
            project_scope.resolve(db, max_user, pids["alice"])
        # Explicit admin override works when explicitly requested.
        assert project_scope.resolve(db, max_user, pids["alice"], allow_admin_override=True).project_id == pids["alice"]

        # Tool list_projects respects proper access for non-superadmin admin, and unlocks in superadmin mode.
        normal_ctx = tools.ToolContext(db=db, user_id=ids["max"], is_admin=True, superadmin=False)
        normal_ids = {p["id"] for p in tools.list_projects(normal_ctx, {})["projects"]}
        assert normal_ids == {pids["max"], pids["shared"]}
        sa_ctx = tools.ToolContext(db=db, user_id=ids["max"], is_admin=True, superadmin=True)
        sa_ids = {p["id"] for p in tools.list_projects(sa_ctx, {})["projects"]}
        assert pids["alice"] in sa_ids


# ---------------------------------------------------------------------------
# 2. Admin custom model aliases & 3. Independent Backprop Judge model
# ---------------------------------------------------------------------------
def test_custom_model_aliases_and_independent_judge_routing(env):
    client, ids, _pids, login = env
    login("max")
    hdr = {"X-CSRF-Token": "tok"}

    # Create a second endpoint profile so orchestrator, subagents, and judge can all use distinct endpoints/models.
    prof_res = client.post("/api/agent/profiles", headers=hdr, json={
        "label": "OpenCode Go", "base_url": "https://opencode.ai/zen/go/v1", "model": "deepseek-v4.1-flash",
    })
    assert prof_res.status_code in (200, 201), prof_res.get_json()
    prof_id = prof_res.get_json()["profile"]["id"]

    # Admin defines custom aliases: Smart, Fast, BioJudge (completely custom names).
    save_res = client.put("/api/agent/settings", headers=hdr, json={
        "model": "main-default-model",
        "model_aliases": [
            {"name": "Smart", "profile": prof_id, "model": "deepseek-v4.1-flash", "description": "Deep science"},
            {"name": "Fast", "profile": "default", "model": "fast-mini", "description": "Quick helper"},
            {"name": "BioJudge", "profile": "default", "model": "judge-pro", "description": "Independent backprop judge"},
        ],
        "orchestrator_profile": "alias",
        "orchestrator_model": "alias:smart",
        "subagent_profile": "alias",
        "subagent_model": "alias:fast",
        "hindsight_profile": "alias",
        "hindsight_model": "alias:biojudge",
        "hindsight_heavy_steps": 3,
        "hindsight_max_loops": 3,
    })
    assert save_res.status_code == 200, save_res.get_json()
    body = save_res.get_json()
    routes = body["routes"]
    assert routes["orchestrator"]["model"] == "deepseek-v4.1-flash"
    assert routes["orchestrator"]["alias_name"] == "Smart"
    assert routes["agents"]["default"]["model"] == "fast-mini"
    assert routes["agents"]["default"]["alias_name"] == "Fast"
    assert routes["judge"]["model"] == "judge-pro"
    assert routes["judge"]["alias_name"] == "BioJudge"
    assert body["settings"]["hindsight_heavy_steps"] == 3
    assert body["settings"]["hindsight_max_loops"] == 3

    # Create a chat selecting alias:smart, then set per-chat independent judge model distinct from orchestrator & subagents.
    chat_res = client.post("/api/agent/chats", headers=hdr, json={"provider": "alias", "model": "alias:smart"})
    assert chat_res.status_code == 201
    chat = chat_res.get_json()["chat"]
    assert chat["model"] == "alias:smart"

    pref_res = client.put(f"/api/agent/chats/{chat['id']}/prefs", headers=hdr, json={
        "sub_profile": "default", "sub_model": "sub-worker-x",
        "judge_profile": prof_id, "judge_model": "independent-judge-v2",
    })
    assert pref_res.status_code == 200
    prefs = pref_res.get_json()["prefs"]

    with app.app_context():
        db = get_db()
        s = agent_settings.read_settings(db)
        orch = routing.chat_route(db, s, chat, prefs)
        sub_s = routing.with_chat_agents(db, s, prefs)
        sub = routing.agent_default(db, sub_s, orch)
        judge = hindsight.route(db, s, orch, prefs=prefs)
        assert orch.model == "deepseek-v4.1-flash"
        assert sub.model == "sub-worker-x"
        assert judge is not None and judge.model == "independent-judge-v2" and judge.profile == prof_id
        # Disabling judge per-chat works cleanly
        assert hindsight.route(db, s, orch, prefs={**prefs, "judge_profile": "off"}) is None

    # Retargeting Smart alias automatically updates existing chats using alias:smart!
    retarget = client.put("/api/agent/settings", headers=hdr, json={
        "model_aliases": [
            {"name": "Smart", "profile": "default", "model": "upgraded-smart-v5"},
            {"name": "Fast", "profile": "default", "model": "fast-mini"},
            {"name": "BioJudge", "profile": "default", "model": "judge-pro"},
        ],
    })
    assert retarget.status_code == 200
    with app.app_context():
        db = get_db()
        s2 = agent_settings.read_settings(db)
        assert routing.chat_route(db, s2, chat, prefs).model == "upgraded-smart-v5"

    # Non-admin with show_provider=0 sees alias name without leaking raw endpoint/model.
    login("alice")
    cfg = client.get("/api/agent/config").get_json()
    aliases_seen = cfg["settings"]["model_aliases"]
    assert any(a["name"] == "Smart" and "model" not in a and "profile" not in a for a in aliases_seen)
    assert cfg["routes"]["judge"]["model"] == "BioJudge"


# ---------------------------------------------------------------------------
# 4. Finish-to-beginning backprop judge, heavy-task feedback loop & Harness2
# ---------------------------------------------------------------------------
def test_reverse_backprop_trace_and_parser():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "Compare WT vs T790M EGFR"},
        {"role": "assistant", "content": "Querying ChEMBL", "tool_calls": [
            {"id": "c1", "function": {"name": "chembl_activities", "arguments": '{"target": "EGFR"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "_name": "chembl_activities", "content": '{"ok": true, "ic50_nm": 12}'},
        {"role": "assistant", "content": "Running docking", "tool_calls": [
            {"id": "c2", "function": {"name": "run_model", "arguments": '{"model_id": "boltz2"}'}}]},
        {"role": "tool", "tool_call_id": "c2", "_name": "run_model", "content": '{"ok": false, "error": "GPU offline"}'},
    ]
    rev = hindsight.build_reverse_trace(messages, 2, plan=[{"step": "Query ChEMBL", "status": "done"}])
    # Step 2 must appear BEFORE Step 1 (finish -> beginning), and Step 0 plan at the end
    assert rev.index("[step 2]") < rev.index("[step 1]") < rev.index("[step 0]")
    assert "[ERROR]" in rev and "[OK]" in rev

    raw = json.dumps({
        "verdict": "revise",
        "score": 42,
        "root_cause_step": 1,
        "backprop_chain": [
            {"step": 2, "stage": "finish", "symptom": "Claimed docking passed", "root_cause": "Step 2 failed with GPU offline", "action": "Report failure honestly"},
            {"step": 1, "stage": "tool", "symptom": "Quoted WT IC50 as T790M", "root_cause": "Query lacked T790M filter", "action": "Re-query T790M"},
        ],
        "issues": ["Answer claims docking succeeded despite GPU offline error in step 2."],
        "confirmed": ["ChEMBL WT IC50 12 nM matches step 1."],
        "remediation_plan": ["Remove false docking claim", "Re-query ChEMBL for T790M"],
        "advice": "Fix step 1 filter and report step 2 failure.",
        "lesson": {
            "cue": "a tool returns ok false during a multi-step assay comparison",
            "lesson": "report failed tool steps explicitly instead of summarizing them as completed",
            "confidence": "medium",
        },
    })
    parsed = hindsight.parse_backprop(raw)
    assert parsed["verdict"] == "revise" and parsed["score"] == 42 and parsed["root_cause_step"] == 1
    assert len(parsed["backprop_chain"]) == 2 and len(parsed["remediation_plan"]) == 2
    rev_obj = hindsight.Review(
        verdict="revise", issues=parsed["issues"], advice=parsed["advice"],
        score=parsed["score"], root_cause_step=parsed["root_cause_step"],
        backprop_chain=parsed["backprop_chain"], remediation_plan=parsed["remediation_plan"],
        heavy=True, round_num=1, max_rounds=2,
    )
    note = hindsight.note_text(rev_obj)
    assert "Step 1" in note and "Backpropagation chain" in note and "Remediation plan" in note and "round 1/2" in note


def test_heavy_task_feedback_loop_and_harness2_contrast_lessons(env, monkeypatch):
    client, ids, _pids, login = env
    with app.app_context():
        db = get_db()
        # Verify task-relevant Harness2 lesson ranking + record_contrast
        lessons.record(db, cue="quoting pdb resolution values from memory",
                       lesson="always check pdb_entry before quoting resolution in angstroms",
                       confidence="medium")
        lessons.record_contrast(
            db,
            cue="a chembl bioactivity query mixes wild type and mutant assays",
            lesson="separate wild-type and mutant IC50 rows before comparing drugs",
            before_issues=["Mixed WT and T790M IC50"],
            fix_summary="Filtered mutant assay cleanly in round 2",
            confidence="low",  # should be promoted to medium by record_contrast
            model="judge-pro",
        )
        block = lessons.prompt_block(db, limit=1, query="Compare ChEMBL IC50 for EGFR mutant assay")
        assert "mutant IC50" in block

    # Admin Harness2 lesson endpoints work
    login("max")
    hdr = {"X-CSRF-Token": "tok"}
    ls_res = client.get("/api/agent/harness/lessons")
    assert ls_res.status_code == 200
    rows = ls_res.get_json()["lessons"]
    assert any(r["source"] == "harness2_contrast" and r["confidence"] == "medium" for r in rows)
    del_id = rows[0]["id"]
    assert client.delete(f"/api/agent/harness/lessons/{del_id}", headers=hdr).status_code == 200

    # Non-admin blocked from admin Harness2 endpoints
    login("alice")
    assert client.get("/api/agent/harness/lessons").status_code == 403


# ---------------------------------------------------------------------------
# 5. Token optimizations & role-attributed token statistics
# ---------------------------------------------------------------------------
def test_token_optimizations_and_role_stats(env):
    client, ids, _pids, login = env

    # Compact tool schemas trim whitespace without altering names/parameters
    raw_tools = [{
        "type": "function",
        "function": {
            "name": "demo_tool",
            "description": "Fetch   protein   data\n   from   UniProt.   ",
            "parameters": {
                "type": "object",
                "properties": {"accession": {"type": "string", "description": "  UniProt   ID  "}},
            },
        },
    }]
    compacted = context_budget.compact_tool_schemas(raw_tools)
    assert compacted[0]["function"]["description"] == "Fetch protein data from UniProt."
    assert compacted[0]["function"]["parameters"]["properties"]["accession"]["description"] == "UniProt ID"

    # Lossless JSON compaction fires before eliding, and elision preserves key scientific IDs
    pretty = json.dumps({
        "ok": True, "job_id": "J-99", "pmid": "12345", "summary": "Folded cleanly",
        "rows": [{"idx": i, "chain": "A", "score": 0.91} for i in range(20)],
    }, indent=2)
    msgs = [
        {"role": "tool", "_name": "run_model", "content": pretty},
        {"role": "tool", "_name": "other", "content": "small"},
    ]
    shrunk, elided = context_budget.compact_turn(msgs, len(pretty) - 200, keep_recent=1)
    assert elided == 0 and "\n  " not in shrunk[0]["content"]  # lossless pass succeeded!

    hard_shrunk, hard_elided = context_budget.compact_turn(msgs, 700, keep_recent=1)
    assert hard_elided == 1
    stub = json.loads(hard_shrunk[0]["content"])
    assert stub["summary"] == "Folded cleanly" and stub["keys"]["job_id"] == "J-99" and stub["keys"]["pmid"] == "12345"

    # store.trim_result uses compact JSON separators
    trimmed = store.trim_result({"ok": True, "summary": "done", "items": [1, 2, 3]})
    assert '": ' not in trimmed

    # Persisted role-attributed usage stats (orchestrator + subagents + backprop judge) + per-chat filter
    with app.app_context():
        db = get_db()
        chat = store.create_chat(db, ids["max"], title="EGFR Study", model="deepseek-v4.1-flash")
        m1 = store.add_message(
            db, chat["id"], "assistant", "Done.", model="deepseek-v4.1-flash",
            usage={
                "prompt_tokens": 2000, "completion_tokens": 500, "cache_read_tokens": 1000,
                "reasoning_tokens": 200, "cost": 0.002,
            },
        )
        store.update_message_usage(db, m1["id"], {
            "_subagents": [{"model": "fast-mini", "rounds": 2, "prompt_tokens": 800, "completion_tokens": 300, "cost": 0.0005}],
            "_judge": [{"model": "judge-pro", "prompt_tokens": 1200, "completion_tokens": 250, "cache_read_tokens": 400, "cost": 0.001}],
        })
        st = store.stats(db, ids["max"], days=30, chat_id=chat["id"])
        assert st["totals"]["input_tokens"] == 4000
        assert st["totals"]["output_tokens"] == 1050
        assert st["totals"]["total_tokens"] == 5050
        assert st["totals"]["cache_read"] == 1400
        assert st["totals"]["cache_hit_rate"] == 35.0
        assert st["totals"]["reasoning_tokens"] == 200
        assert st["by_role"]["orchestrator"]["total_tokens"] == 2500
        assert st["by_role"]["subagents"]["total_tokens"] == 1100
        assert st["by_role"]["judge"]["total_tokens"] == 1450
        assert len(st["by_model"]) == 3

    login("max")
    api_st = client.get(f"/api/agent/stats?days=30&chat_id={chat['id']}")
    assert api_st.status_code == 200
    assert api_st.get_json()["by_role"]["judge"]["total_tokens"] == 1450


def test_end_to_end_heavy_task_backprop_feedback_loop(env, monkeypatch):
    """End-to-end runner test: heavy task triggers Round 1 revise -> orchestrator fixes -> Round 2 ok -> Harness2 contrast."""
    client, ids, _pids, login = env
    login("max")
    hdr = {"X-CSRF-Token": "tok"}

    # Configure independent judge model + heavy_steps=1, max_loops=2 so 1 tool call triggers heavy feedback loop.
    assert client.put("/api/agent/settings", headers=hdr, json={
        "model": "orch-model",
        "hindsight_review": "on",
        "hindsight_model": "independent-judge",
        "hindsight_heavy_steps": 1,
        "hindsight_max_loops": 2,
        "background_runs": "off",
        "chat_summary": "off",
        "library_context": "off",
    }).status_code == 200

    chat = client.post("/api/agent/chats", headers=hdr, json={"model": "orch-model"}).get_json()["chat"]
    orch_turn = {"n": 0}
    judge_calls = []

    def fake_orch(**kwargs):
        orch_turn["n"] += 1
        if orch_turn["n"] == 1:
            # Step 1: run a real tool call (calculate)
            yield {
                "type": "done",
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "calculate", "arguments": '{"expression": "2 + 2"}'}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 60, "cache_read_tokens": 200},
            }
        elif orch_turn["n"] == 2:
            # Draft answer with a deliberate error (claims 5 instead of 4)
            txt = "Based on the calculation in step 1, the result is 5. " + ("x" * 260)
            yield {"type": "text", "text": txt}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 600, "completion_tokens": 80}}
        else:
            # Revised answer after receiving finish-to-beginning backpropagation feedback
            txt = "Corrected answer: per step 1 calculate(2 + 2), the exact result is 4. " + ("y" * 260)
            yield {"type": "text", "text": txt}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 750, "completion_tokens": 90}}

    def fake_judge(db, chosen, *, request, trace, answer, **kwargs):
        judge_calls.append({"model": chosen.model, "round": kwargs.get("round_num"), "heavy": kwargs.get("heavy"), "trace": trace})
        if len(judge_calls) == 1:
            return hindsight.Review(
                verdict="revise",
                issues=["Answer claims 5, but step 1 calculate returned 4."],
                advice="Replace 5 with 4.",
                model=chosen.model,
                usage={"prompt_tokens": 400, "completion_tokens": 100},
                confirmed=["Tool calculate ran in step 1."],
                lesson={
                    "cue": "a numeric answer contradicts the arithmetic tool output",
                    "lesson": "copy the exact numeric value returned by calculate into the final reply",
                    "confidence": "low",
                },
                audited=True,
                score=35,
                root_cause_step=1,
                backprop_chain=[{"step": 1, "stage": "finish", "symptom": "Wrong number 5", "root_cause": "Misquoted step 1 output 4", "action": "State 4"}],
                remediation_plan=["Correct the final number from 5 to 4"],
                heavy=bool(kwargs.get("heavy")),
                round_num=int(kwargs.get("round_num") or 1),
                max_rounds=int(kwargs.get("max_rounds") or 2),
            )
        return hindsight.Review(
            verdict="ok",
            issues=[],
            advice="",
            model=chosen.model,
            usage={"prompt_tokens": 450, "completion_tokens": 80},
            confirmed=["Step 1 calculate(2 + 2) = 4 matches final answer."],
            audited=True,
            score=98,
            heavy=bool(kwargs.get("heavy")),
            round_num=int(kwargs.get("round_num") or 2),
            max_rounds=int(kwargs.get("max_rounds") or 2),
        )

    monkeypatch.setattr(runner, "stream_completion", fake_orch)
    monkeypatch.setattr(hindsight, "review", fake_judge)
    monkeypatch.setattr(agent_settings, "provider", lambda db, profile_id=None: {"base_url": "http://mock", "api_key": "k"})

    raw_sse = client.post(
        f"/api/agent/chats/{chat['id']}/messages",
        headers=hdr,
        json={"message": "Compute 2 + 2 carefully."},
    ).get_data(as_text=True)
    events = []
    for line in raw_sse.splitlines():
        if line.startswith("data: "):
            try:
                events.append(json.loads(line[6:]))
            except ValueError:
                pass

    # Verify independent judge ran 2 rounds on the heavy task with reverse trace
    assert len(judge_calls) == 2
    assert all(c["model"] == "independent-judge" and c["heavy"] is True for c in judge_calls)
    assert "REVERSE EXECUTION CHAIN" in judge_calls[0]["trace"]

    # Verify done event carries role-attributed stats including judge tokens & feedback_rounds=2
    done_ev = [e for e in events if e.get("type") == "done"][-1]
    assert done_ev["stats"]["feedback_rounds"] == 2
    assert done_ev["stats"]["heavy_task"] is True
    assert done_ev["stats"]["by_role"]["judge"]["prompt_tokens"] == 850
    assert done_ev["stats"]["by_role"]["orchestrator"]["prompt_tokens"] == 1850

    # Verify Harness2 contrastive reflection recorded the verified fix in lessons!
    with app.app_context():
        db = get_db()
        all_ls = lessons.all_rows(db)
        assert any(r["source"] == "harness2_contrast" and r["confidence"] == "medium" for r in all_ls)
        # Verify judge usage was persisted to DB stats too!
        st = store.stats(db, ids["max"], days=30, chat_id=chat["id"])
        assert st["by_role"]["judge"]["input_tokens"] == 850
        assert st["by_role"]["judge"]["output_tokens"] == 180
        assert st["by_role"]["orchestrator"]["input_tokens"] == 1850


def test_normal_user_sees_only_aliases_end_to_end(env, monkeypatch):
    client, _ids, _pids, login = env
    login("max")
    hdr = {"X-CSRF-Token": "tok"}

    res = client.put("/api/agent/settings", headers=hdr, json={
        "model": "subq-savant-1.4-free",
        "orchestrator_profile": "",
        "orchestrator_model": "kimi-k3.1-pro",
        "subagent_profile": "",
        "subagent_model": "deepseek-v4.1-flash",
        "hindsight_profile": "",
        "hindsight_model": "deepseek-v4.1-flash",
        "user_models": [
            {"profile": "default", "model": "deepseek-v4.1-flash"},
            {"profile": "default", "model": "subq-savant-1.4-free"},
        ],
        "model_aliases": [
            {"name": "Prometheus", "profile": "default", "model": "kimi-k3.1-pro"},
            {"name": "Helios", "profile": "default", "model": "deepseek-v4.1-flash"},
        ],
    })
    assert res.status_code == 200, res.get_json()

    monkeypatch.setattr(agent_settings, "fetch_models_full", lambda db, **kw: {
        "models": [
            {"id": "kimi-k3.1-pro", "name": "Kimi K3.1 Pro"},
            {"id": "deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash"},
            {"id": "subq-savant-1.4-free", "name": "SubQ Savant"},
        ],
        "kind": "openai",
    })

    # Log in ONLY as normal user alice
    login("alice")
    cfg = client.get("/api/agent/config").get_json()
    setup_res = client.get("/api/agent/setup").get_json()
    models_res = client.get("/api/agent/models").get_json()

    assert cfg["settings"]["orchestrator_model"] == "alias:prometheus"
    assert cfg["settings"]["subagent_model"] == "alias:helios"
    assert cfg["settings"]["hindsight_model"] == "alias:helios"
    assert cfg["routes"]["orchestrator"]["model"] == "Prometheus"
    assert cfg["routes"]["orchestrator"]["alias_id"] == "prometheus"
    assert cfg["routes"]["agents"]["default"]["model"] == "Helios"
    assert cfg["routes"]["judge"]["model"] == "Helios"
    assert [a["name"] for a in cfg["settings"]["model_aliases"]] == ["Prometheus", "Helios"]
    assert [m["id"] for m in models_res["models"]] == ["subq-savant-1.4-free"]
    assert setup_res["setup"]["model"] == "Prometheus"
    assert setup_res["setup"]["agents"]["model"] == "Helios"

    for payload in (cfg, setup_res, models_res):
        blob = json.dumps(payload)
        assert "kimi-k3.1-pro" not in blob
        assert "deepseek-v4.1-flash" not in blob


def test_baller_mode_autodeploys_sandbox_and_browser_containers(env, monkeypatch):
    from phonos_app.helpers import browser_container, sandbox_container

    client, _ids, _pids, login = env
    login("max")
    hdr = {"X-CSRF-Token": "tok"}

    # Even with sandbox_deploy=on_demand, activating Baller mode forces background container deploy!
    assert client.put("/api/agent/settings", headers=hdr, json={
        "shell_enabled": True,
        "exec_backend": "sandbox",
        "sandbox_deploy": "on_demand",
        "web_enabled": True,
        "browser_enabled": True,
        "work_mode_default": "semi",
    }).status_code == 200

    sbx_calls = []
    br_calls = []
    monkeypatch.setattr(sandbox_container, "warm", lambda uid, **kw: sbx_calls.append((uid, kw)) or {"state": "deploying"})
    monkeypatch.setattr(browser_container, "warm", lambda **kw: br_calls.append(kw) or {"state": "deploying"})

    # Creating a semi chat with on_demand does NOT force deploy
    c_res = client.post("/api/agent/chats", headers=hdr, json={"work_mode": "semi"})
    assert c_res.status_code == 201
    chat_id = c_res.get_json()["chat"]["id"]
    assert sbx_calls == [] and br_calls == []

    # Activating Baller mode on the chat immediately auto-deploys sandbox (force=True) and browser!
    p_res = client.put(f"/api/agent/chats/{chat_id}/prefs", headers=hdr, json={"work_mode": "baller"})
    assert p_res.status_code == 200
    assert len(sbx_calls) == 1 and sbx_calls[0][1].get("force") is True
    assert len(br_calls) == 1 and br_calls[0].get("build") is True

    # Creating a new chat directly in Baller mode also auto-deploys both containers!
    sbx_calls.clear()
    br_calls.clear()
    c2 = client.post("/api/agent/chats", headers=hdr, json={"work_mode": "baller"})
    assert c2.status_code == 201
    assert len(sbx_calls) == 1 and sbx_calls[0][1].get("force") is True
    assert len(br_calls) == 1 and br_calls[0].get("build") is True


def test_list_chats_reports_multiple_concurrent_running_chats(env):
    from phonos_app.agent import bgruns

    client, ids, _pids, login = env
    login("max")
    hdr = {"X-CSRF-Token": "tok"}

    c1 = client.post("/api/agent/chats", headers=hdr, json={"title": "Chat A"}).get_json()["chat"]["id"]
    c2 = client.post("/api/agent/chats", headers=hdr, json={"title": "Chat B"}).get_json()["chat"]["id"]
    c3 = client.post("/api/agent/chats", headers=hdr, json={"title": "Chat C"}).get_json()["chat"]["id"]

    # Register two concurrent in-memory runs for the same user (Chat A and Chat B)
    r1 = bgruns.Run(c1, ids["max"], None)
    r2 = bgruns.Run(c2, ids["max"], None)
    with bgruns._LOCK:
        bgruns._RUNS[c1] = r1
        bgruns._RUNS[c2] = r2
    try:
        listed = client.get("/api/agent/chats").get_json()["chats"]
        by_id = {c["id"]: c for c in listed}
        assert by_id[c1]["running"] is True
        assert by_id[c2]["running"] is True
        assert by_id[c3]["running"] is False

        r1.finish("done")
        listed2 = client.get("/api/agent/chats").get_json()["chats"]
        by_id2 = {c["id"]: c for c in listed2}
        assert by_id2[c1]["running"] is False
        assert by_id2[c2]["running"] is True
    finally:
        with bgruns._LOCK:
            bgruns._RUNS.pop(c1, None)
            bgruns._RUNS.pop(c2, None)


