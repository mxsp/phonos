"""Tests for independent parallel working trees (spawn_subgoals / worktree_status / merge_worktrees)."""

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
    db as agent_db,
    llm as agent_llm,
    settings as agent_settings,
    store,
    subagents,
    teams,
    tools,
    workspace,
)


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        agent_db.ensure_schema(db)
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES ('u_subg', 'subgoaluser', 'pro', 500, 1, 100000000, 0)"
        )
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'subgoaluser'").fetchone()["id"]
        user = {"id": uid, "username": "subgoaluser", "plan": "pro", "is_admin": True}
        chat = store.create_chat(db, uid, title="Subgoal Trees")
        agent_settings.save_settings(db, uid, {
            "base_url": "http://127.0.0.1:9999/v1",
            "model": "orch-model",
            "hindsight_review": "off",
            "helios_visualizer": "off",
        })
        yield db, user, chat
    try:
        os.unlink(path)
    except OSError:
        pass


def _ctx(db, user, chat):
    routes = {
        role: {"profile_id": None, "model": "lead-model", "label": "Main · lead-model"}
        for role in teams.LEAD_ROLES
    }
    return tools.ToolContext(
        db=db,
        user_id=user["id"],
        is_admin=True,
        chat_id=chat["id"],
        user=user,
        extras={
            "scope": None,
            "web_enabled": False,
            "lead_routes": routes,
            "sub_routes": {"default": {"profile_id": None, "model": "sub-model", "label": ""}},
            "sub_profile": None,
            "sub_model": "sub-model",
            "sub_fallback": None,
            "should_stop": lambda: False,
        },
    )


def _fake_stream_factory(files_by_marker: dict[str, dict[str, str]]):
    def fake_stream(*, model="", messages=None, session_id="", **kwargs):
        joined = " ".join(str(m.get("content") or "") for m in (messages or []))
        tool_msgs = [m for m in (messages or []) if m.get("role") == "tool"]
        if not session_id.startswith("phonos-lead-"):
            yield {"type": "text", "text": "ok"}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
            return
        marker = next((key for key in files_by_marker if key in joined), "")
        if not marker:
            yield {"type": "text", "text": "Lead finished."}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 20, "completion_tokens": 10}}
            return
        if not tool_msgs:
            calls = []
            for idx, (rel, content) in enumerate(files_by_marker[marker].items(), start=1):
                calls.append({
                    "id": f"w_{marker}_{idx}", "type": "function",
                    "function": {"name": "ws_write",
                                 "arguments": json.dumps({"path": rel, "content": content})},
                })
            yield {"type": "done", "tool_calls": calls,
                   "usage": {"prompt_tokens": 40, "completion_tokens": 20}}
            return
        yield {"type": "text", "text": f"Lead {marker} wrote its deliverables into its isolated worktree."}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 50, "completion_tokens": 20}}
    return fake_stream


def test_schema_registration_and_depth_isolation(env):
    db, _user, _chat = env
    assert agent_db.schema_version(db) == agent_db.SCHEMA_VERSION >= 12
    assert len(tools.TOOLS) == len(tools.TOOL_SPECS)
    for name in ("spawn_subgoals", "worktree_status", "merge_worktrees"):
        assert name in tools.TOOLS

    leaf_names = set(subagents.sub_tool_names(is_admin=True, project_scoped=True))
    for forbidden in ("spawn_subgoals", "worktree_status", "merge_worktrees"):
        assert forbidden not in leaf_names
        for role in teams.LEAD_ROLES:
            assert forbidden not in teams.lead_tool_names(role, is_admin=True, writable=True)


def test_spawn_subgoals_isolated_trees_and_deterministic_merge(env, monkeypatch):
    db, user, chat = env
    fake = _fake_stream_factory({
        "ALPHA_TASK": {
            "report.md": "alpha version\n",
            "same.txt": "identical\n",
            "nested/data.txt": "alpha-data\n",
        },
        "BETA_TASK": {
            "report.md": "beta version\n",
            "same.txt": "identical\n",
            "unique_beta.txt": "beta-only\n",
        },
    })
    monkeypatch.setattr(agent_llm, "stream_completion", fake)
    ctx = _ctx(db, user, chat)

    out = tools.execute_tool(ctx, "spawn_subgoals", {
        "goal": "Compare two approaches independently",
        "goal_id": "goal_compare",
        "subgoals": [
            {"title": "Alpha literature", "role": "literature_lead", "task": "ALPHA_TASK survey the field",
             "exit_criteria": "Write report.md"},
            {"title": "Beta analysis", "role": "analysis_lead", "task": "BETA_TASK run the analysis",
             "exit_criteria": "Write report.md"},
        ],
    })
    assert out["ok"] is True
    assert out["goal_id"] == "goal_compare"
    assert len(out["subgoals"]) == 2
    assert all(s["status"] == "done" for s in out["subgoals"])
    assert out["subgoals"][0]["status"] == "done"
    alpha, beta = out["subgoals"]
    assert alpha["staging_dir"] == "worktrees/goal_compare/sg1_alpha-literature"
    assert beta["staging_dir"] == "worktrees/goal_compare/sg2_beta-analysis"
    beta_key = beta["subgoal"]

    # Each tree contains only its own files (isolation).
    alpha_paths = {f["path"] for f in alpha["files"]}
    beta_paths = {f["path"] for f in beta["files"]}
    assert alpha_paths == {"nested/data.txt", "report.md", "same.txt"}
    assert beta_paths == {"report.md", "same.txt", "unique_beta.txt"}
    rows = db.execute(
        "SELECT * FROM phonos_agent_worktrees WHERE chat_id = %s AND goal_id = %s ORDER BY id",
        (chat["id"], "goal_compare"),
    ).fetchall()
    assert len(rows) == 2
    assert all(r["status"] == "done" for r in rows)
    assert rows[0]["lead_id"] and rows[0]["model"] == "lead-model"

    # Main workspace is untouched before an explicit merge.
    full_report, _rel = workspace.resolve(user["id"], "report.md")
    assert not os.path.exists(full_report)

    st = tools.execute_tool(ctx, "worktree_status", {"goal_id": "goal_compare"})
    assert st["count"] == 2
    assert st["goals"][0]["files"] == 6
    assert {s["subgoal"] for s in st["goals"][0]["subgoals"]} == {
        "sg1_alpha-literature", "sg2_beta-analysis",
    }

    # Merge: unique files copied, identical files deduped, conflicting report.md renamed deterministically.
    merged = tools.execute_tool(ctx, "merge_worktrees", {"goal_id": "goal_compare"})
    assert merged["ok"] is True
    assert merged["merged"] == 4
    assert merged["renamed"] == 1 and merged["conflicts"] == 1
    assert merged["deduped"] == 1
    conflict_rel = f"report.conflict-{beta_key}.md"

    def _read(rel):
        data, _clean = workspace.read_bytes(user["id"], rel)
        return data.decode("utf-8")

    assert _read("report.md") == "alpha version\n"
    assert _read(conflict_rel) == "beta version\n"
    assert _read("same.txt") == "identical\n"
    assert _read("nested/data.txt") == "alpha-data\n"
    assert _read("unique_beta.txt") == "beta-only\n"

    # merge_worktrees is idempotent: a second run dedupes every file and writes nothing.
    merged_again = tools.execute_tool(ctx, "merge_worktrees", {"goal_id": "goal_compare"})
    assert merged_again["merged"] == 0
    assert merged_again["renamed"] == 0
    assert merged_again["deduped"] == 6
    rows_after = db.execute(
        "SELECT merged_at FROM phonos_agent_worktrees WHERE chat_id = %s AND goal_id = %s",
        (chat["id"], "goal_compare"),
    ).fetchall()
    assert all(r["merged_at"] is not None for r in rows_after)


def test_spawn_subgoals_validation_selected_merge_and_auto_merge(env, monkeypatch):
    db, user, chat = env
    fake = _fake_stream_factory({
        "GAMMA_TASK": {"gamma.md": "gamma\n"},
        "DELTA_TASK": {"delta.md": "delta\n"},
    })
    monkeypatch.setattr(agent_llm, "stream_completion", fake)
    ctx = _ctx(db, user, chat)

    with pytest.raises(tools.ToolError):
        tools.execute_tool(ctx, "spawn_subgoals", {
            "goal": "Too small",
            "subgoals": [{"title": "Only one", "task": "GAMMA_TASK"}],
        })
    with pytest.raises(tools.ToolError):
        tools.execute_tool(ctx, "spawn_subgoals", {
            "goal": "Bad tier",
            "subgoals": [
                {"title": "A", "task": "GAMMA_TASK", "tier": "ultra"},
                {"title": "B", "task": "DELTA_TASK"},
            ],
        })
    with pytest.raises(tools.ToolError):
        tools.execute_tool(ctx, "spawn_subgoals", {
            "goal": "Bad goal id",
            "goal_id": "../escape",
            "subgoals": [
                {"title": "A", "task": "GAMMA_TASK"},
                {"title": "B", "task": "DELTA_TASK"},
            ],
        })

    out = tools.execute_tool(ctx, "spawn_subgoals", {
        "goal": "Auto merge two independent trees",
        "goal_id": "goal_auto",
        "merge": True,
        "subgoals": [
            {"title": "Gamma", "role": "literature_lead", "task": "GAMMA_TASK write gamma"},
            {"title": "Delta", "role": "analysis_lead", "task": "DELTA_TASK write delta"},
        ],
    })
    assert out["ok"] is True
    assert out["merge"]["merged"] == 2
    assert workspace.read_bytes(user["id"], "gamma.md")[0] == b"gamma\n"
    assert workspace.read_bytes(user["id"], "delta.md")[0] == b"delta\n"

    # Selected-worktree merge only touches the requested tree.
    out2 = tools.execute_tool(ctx, "spawn_subgoals", {
        "goal": "Selected merge",
        "goal_id": "goal_selected",
        "subgoals": [
            {"title": "Gamma", "role": "literature_lead", "task": "GAMMA_TASK write gamma"},
            {"title": "Delta", "role": "analysis_lead", "task": "DELTA_TASK write delta"},
        ],
    })
    gamma = next(s for s in out2["subgoals"] if s["subgoal"].startswith("sg1_"))
    sel = tools.execute_tool(ctx, "merge_worktrees", {
        "goal_id": "goal_selected", "worktree_ids": [gamma["subgoal"]],
    })
    assert sel["ok"] is True
    assert sel["merged"] == 0
    assert sel["deduped"] == 1  # gamma.md already in main with identical content
    rows = db.execute(
        "SELECT worktree_id, merged_at FROM phonos_agent_worktrees "
        "WHERE chat_id = %s AND goal_id = %s ORDER BY id",
        (chat["id"], "goal_selected"),
    ).fetchall()
    assert rows[0]["merged_at"] is not None
    assert rows[1]["merged_at"] is None
    with pytest.raises(tools.ToolError):
        tools.execute_tool(ctx, "merge_worktrees", {
            "goal_id": "goal_selected", "worktree_ids": ["no-such-tree"],
        })
