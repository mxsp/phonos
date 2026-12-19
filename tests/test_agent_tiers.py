"""Tests for the two-tier model policy (Helios economy / Prometheus frontier)."""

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
    db as agent_db,
    llm as agent_llm,
    routing,
    runner,
    settings as agent_settings,
    store,
    teams,
    tiers,
)

ALIASES = [
    {"id": "prometheus", "name": "Prometheus", "profile": "default", "model": "kimi-k3.1-pro"},
    {"id": "helios", "name": "Helios", "profile": "default", "model": "deepseek-v4.1-flash"},
]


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
            "VALUES ('u_tier', 'tieruser', 'pro', 500, 1, 100000000, 0)"
        )
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'tieruser'").fetchone()["id"]
        user = {"id": uid, "username": "tieruser", "plan": "pro", "is_admin": True}
        chat = store.create_chat(db, uid, title="Tier Policy")
        yield db, user, chat
    try:
        os.unlink(path)
    except OSError:
        pass


def _save_tier_settings(db, uid, **extra):
    payload = {
        "base_url": "http://127.0.0.1:9999/v1",
        "model": "kimi-k3.1-pro",
        "orchestrator_model": "kimi-k3.1-pro",
        "model_aliases": ALIASES,
        "tier_policy": "on",
        "tier_frontier_calls": "2",
        "hindsight_review": "off",
        "helios_visualizer": "off",
    }
    payload.update(extra)
    agent_settings.save_settings(db, uid, payload)
    return agent_settings.read_settings(db)


def _orch(model="kimi-k3.1-pro"):
    return routing.Route(profile="default", model=model, source="chat", label=f"Main · {model}")


def test_resolve_plan_from_aliases_budget_cap_and_settings(env):
    db, user, _chat = env
    settings = _save_tier_settings(db, user["id"], tier_frontier_calls="2")
    assert settings["tier_policy"] == "on"
    assert settings["tier_frontier_calls"] == "2"

    plan = tiers.resolve_plan(db, settings, _orch())
    assert plan.enabled is True
    assert plan.economy.model == "deepseek-v4.1-flash"
    assert plan.economy.alias_id == "helios"
    assert plan.frontier is not None and plan.frontier.model == "kimi-k3.1-pro"
    assert plan.frontier.alias_id == "prometheus"
    assert plan.budget.limit == 2

    # Frontier calls are metered and hard-capped.
    first = plan.spend_frontier("first", "modeling_lead")
    second = plan.spend_frontier("second", "analysis_lead")
    third = plan.spend_frontier("third", "literature_lead")
    assert first is not None and first.model == "kimi-k3.1-pro"
    assert second is not None and second.model == "kimi-k3.1-pro"
    assert third is None
    snap = plan.budget.snapshot()
    assert snap["used"] == 2 and snap["remaining"] == 0 and snap["blocked"] == 1

    # Per-chat budget override and zero-budget setting.
    limited = tiers.resolve_plan(db, settings, _orch(), prefs={"frontier_calls": 1})
    assert limited.budget.limit == 1
    assert limited.spend_frontier("ok") is not None
    assert limited.spend_frontier("blocked") is None

    settings_zero = _save_tier_settings(db, user["id"], tier_frontier_calls="0")
    plan_zero = tiers.resolve_plan(db, settings_zero, _orch())
    assert plan_zero.budget.limit == 0 and plan_zero.spend_frontier("nope") is None

    # Invalid bounds rejected by settings validation.
    with pytest.raises(agent_settings.SettingsError):
        agent_settings.save_settings(db, user["id"], {"tier_frontier_calls": 21})

    # Policy off disables tier overrides.
    settings_off = _save_tier_settings(db, user["id"], tier_policy="off")
    plan_off = tiers.resolve_plan(db, settings_off, _orch())
    assert plan_off.enabled is False and plan_off.spend_frontier("x") is None

    # No Helios alias -> degrade to existing routing untouched.
    settings_no_alias = _save_tier_settings(
        db, user["id"],
        model_aliases=[{"id": "prometheus", "name": "Prometheus", "profile": "default", "model": "kimi-k3.1-pro"}],
    )
    plan_none = tiers.resolve_plan(db, settings_no_alias, _orch())
    assert plan_none.enabled is False and "no Helios" in plan_none.source

    # Restore aliases for any later use.
    _save_tier_settings(db, user["id"])


def test_role_defaults_and_admin_pins(env):
    db, user, _chat = env
    settings = _save_tier_settings(db, user["id"], subagent_roles={
        "reviewer": {"profile": "default", "model": "pinned-reviewer-model"},
        "modeling_lead": {"profile": "default", "model": "pinned-lead-model"},
    })
    plan = tiers.resolve_plan(db, settings, _orch())
    assert plan.enabled

    subs = tiers.subagent_routes(db, settings, _orch(), plan)
    assert subs["default"].model == "deepseek-v4.1-flash"
    assert subs["researcher"].model == "deepseek-v4.1-flash"
    assert subs["analyst"].model == "deepseek-v4.1-flash"
    assert subs["reviewer"].model == "pinned-reviewer-model"

    leads = tiers.lead_routes(db, settings, _orch(), plan)
    for role in ("literature_lead", "analysis_lead", "genomics_lead", "red_team_lead"):
        assert leads[role].model == "deepseek-v4.1-flash", role
    assert leads["modeling_lead"].model == "pinned-lead-model"

    # Turning the policy off restores the previous role resolution (leads inherit orchestrator).
    settings_off = _save_tier_settings(db, user["id"], tier_policy="off", subagent_roles={})
    plan_off = tiers.resolve_plan(db, settings_off, _orch())
    leads_off = tiers.lead_routes(db, settings_off, _orch(), plan_off)
    assert plan_off.enabled is False
    assert leads_off["literature_lead"].model == "kimi-k3.1-pro"


def test_run_many_leads_prometheus_budget_and_helios_fallback(env, monkeypatch):
    db, user, chat = env
    settings = _save_tier_settings(db, user["id"], tier_frontier_calls="1")
    plan = tiers.resolve_plan(db, settings, _orch())

    calls: list[str] = []
    lock = threading.Lock()

    def fake_stream(*, model="", session_id="", messages=None, **kwargs):
        with lock:
            calls.append(model)
        yield {"type": "text", "text": "Lead finished with a grounded report."}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 20, "completion_tokens": 10}}

    monkeypatch.setattr(agent_llm, "stream_completion", fake_stream)

    specs = [
        {"role": "literature_lead", "task": "TASK_A", "tier": "prometheus"},
        {"role": "analysis_lead", "task": "TASK_B", "tier": "prometheus"},
    ]
    results: list[dict] = []
    for event in teams.run_many_leads(
        app=app, user=user, specs=specs, lead_routes={},
        sub_routes={}, sub_profile=None, sub_model="helios-fallback",
        fallback=None, web_enabled=False, reasoning_effort=None,
        should_stop=lambda: False, scope=None, chat_id=chat["id"],
        tier_plan=plan,
    ):
        if event.get("type") == "_results":
            results = event["results"]

    assert len(results) == 2
    assert results[0]["model_tier"] == "prometheus"
    models = sorted(str(r.get("model") or "") for r in results)
    assert models == ["deepseek-v4.1-flash", "kimi-k3.1-pro"]
    by_model = {r["model"]: r for r in results}
    assert by_model["kimi-k3.1-pro"]["model_tier"] == "prometheus"
    assert by_model["deepseek-v4.1-flash"]["model_tier"] == "helios"
    assert plan.budget.used == 1
    assert sorted(calls) == ["deepseek-v4.1-flash", "kimi-k3.1-pro"]


def test_runner_stream_uses_helios_for_workers_and_prometheus_for_orchestrator(env, monkeypatch):
    db, user, chat = env
    _save_tier_settings(db, user["id"], tier_frontier_calls="1")

    records: list[dict] = []

    def fake_stream(*, model="", messages=None, session_id="", **kwargs):
        joined = " ".join(str(m.get("content") or "") for m in (messages or []))
        records.append({"session_id": session_id, "model": model, "text": joined})
        tool_msgs = [m for m in (messages or []) if m.get("role") == "tool"]

        if session_id.startswith("phonos-agent-"):
            if not tool_msgs:
                yield {"type": "done", "tool_calls": [{
                    "id": "orch_1", "type": "function",
                    "function": {"name": "spawn_team_parallel", "arguments": json.dumps({
                        "leads": [
                            {"role": "literature_lead", "task": "TASK_HELIOS: survey prior art"},
                            {"role": "analysis_lead", "task": "TASK_PROMETHEUS: prove the hard lemma",
                             "tier": "prometheus"},
                        ],
                    })},
                }], "usage": {"prompt_tokens": 100, "completion_tokens": 30}}
                return
            yield {"type": "text", "text": "Parallel team campaign complete."}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 120, "completion_tokens": 20}}
            return

        if session_id.startswith("phonos-lead-"):
            if "TASK_HELIOS" in joined:
                if not tool_msgs:
                    yield {"type": "done", "tool_calls": [{
                        "id": "lead_1", "type": "function",
                        "function": {"name": "delegate_task", "arguments": json.dumps({
                            "role": "researcher", "task": "SUB_CHECK: compute 6 * 7",
                        })},
                    }], "usage": {"prompt_tokens": 60, "completion_tokens": 20}}
                    return
                yield {"type": "text", "text": "Helios lead synthesized the subagent result."}
                yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 80, "completion_tokens": 20}}
                return
            yield {"type": "text", "text": "Prometheus lead delivered the lemma proof."}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 70, "completion_tokens": 25}}
            return

        if session_id.startswith("phonos-sub-"):
            yield {"type": "text", "text": "Subagent confirmed 6 * 7 = 42."}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 30, "completion_tokens": 10}}
            return

        yield {"type": "text", "text": "ok"}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

    monkeypatch.setattr(agent_llm, "stream_completion", fake_stream)
    monkeypatch.setattr(runner, "stream_completion", fake_stream)

    events = list(runner.run_stream(
        db=db, user=user, chat=chat, prompt="Research the target with two leads.",
        context={}, cancel_event=threading.Event(), app=app,
    ))

    agent_records = [r for r in records if r["session_id"].startswith("phonos-agent-")]
    assert agent_records and {r["model"] for r in agent_records} == {"kimi-k3.1-pro"}

    helios_leads = [r for r in records if r["session_id"].startswith("phonos-lead-") and "TASK_HELIOS" in r["text"]]
    promo_leads = [r for r in records if r["session_id"].startswith("phonos-lead-") and "TASK_PROMETHEUS" in r["text"]]
    assert helios_leads and {r["model"] for r in helios_leads} == {"deepseek-v4.1-flash"}
    assert promo_leads and {r["model"] for r in promo_leads} == {"kimi-k3.1-pro"}

    sub_records = [r for r in records if r["session_id"].startswith("phonos-sub-")]
    assert sub_records and {r["model"] for r in sub_records} == {"deepseek-v4.1-flash"}

    done = [e for e in events if e.get("type") == "done"][-1]
    tier_stats = done["stats"]["tiers"]
    assert tier_stats["enabled"] is True
    assert tier_stats["helios"]["model"] == "deepseek-v4.1-flash"
    assert tier_stats["prometheus"]["model"] == "kimi-k3.1-pro"
    assert tier_stats["frontier_budget"]["limit"] == 1
    assert tier_stats["frontier_budget"]["used"] == 1

    # Worker events carry model_tier, while keeping hierarchy depth in `tier`.
    starts = [e for e in events if e.get("type") == "subagent_start"]
    lead_starts = [e for e in starts if e.get("is_team_lead")]
    assert lead_starts and all(e.get("tier") == 1 for e in lead_starts)
    assert {e.get("model_tier") for e in lead_starts} == {"helios", "prometheus"}
    leaf_starts = [e for e in starts if e.get("parent_sub_id")]
    assert leaf_starts and leaf_starts[0].get("model_tier") in (None, "helios")


def test_literal_routes_alias_priority_and_escalation_limit(env):
    db, user, _ = env
    settings = _save_tier_settings(db, user["id"], tier_helios="default|Prometheus",
                                   tier_prometheus="default|premium", tier_frontier_calls=1,
                                   tier_helios_fallbacks=[{"model": "backup"}, {"model": "premium"}])
    plan = tiers.resolve_plan(db, settings, _orch(), prefs={"frontier_calls": 20})
    assert plan.economy.model == "Prometheus"
    assert [r.model for r in plan.economy.fallbacks] == ["backup"]
    assert plan.frontier.model == "premium"
    assert plan.budget.limit == 1
    assert plan.warnings
    assert not tiers.resolve_plan(db, dict(settings, tier_helios="@off"), _orch()).enabled
    assert not tiers.resolve_plan(db, dict(settings, tier_helios="alias:gone"), _orch()).enabled
    assert tiers.resolve_plan(db, dict(settings, tier_helios=""), _orch()).economy.alias_id == "helios"
    with pytest.raises(agent_settings.SettingsError):
        agent_settings.save_settings(db, user["id"], {"tier_helios": "alias:gone"})


def test_tier_budget_concurrent_reservations():
    from concurrent.futures import ThreadPoolExecutor
    budget = tiers.TierBudget(3)
    with ThreadPoolExecutor(12) as pool:
        assert sum(pool.map(budget.consume, range(75))) == 3
    assert budget.snapshot()["blocked"] == 72


def test_helios_never_retries_on_prometheus_through_inherited_chain(env):
    db, user, _ = env
    settings = _save_tier_settings(db, user["id"], tier_frontier_calls=0)
    plan = tiers.resolve_plan(db, settings, _orch())
    fallback = {**plan.frontier.call(), "fallbacks": [{"model": "backup"}]}
    chain = routing.chain_dicts(db, settings, plan.economy.call(), fallback)
    assert [r["model"] for r in chain] == ["backup"]
