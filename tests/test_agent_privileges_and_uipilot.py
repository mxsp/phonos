"""Tests for Copilot privilege levels (L1-L3 + Superadmin), UI Pilot tools, and harness prompts."""

from __future__ import annotations

import os
import sys
import threading
import time

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from phonos_app.agent import autonomy, harness, runner, settings as agent_settings, tools, ui_pilot_tools  # noqa: E402


class _DummyDB:
    def commit(self):
        pass

    def rollback(self):
        pass

    def execute(self, *args, **kwargs):
        class _Cur:
            def fetchone(self):
                return None

            def fetchall(self):
                return []

        return _Cur()


def test_privilege_levels_defined():
    from phonos_app.agent import store

    assert agent_settings.PRIVILEGE_LEVELS == ("smart", "ask", "auto", "ui_pilot")
    assert "privilege_level" in store.PREF_KEYS
    assert "superadmin" in store.PREF_KEYS


def test_ui_tools_are_offered_at_every_level_but_clicks_ask():
    spec = tools.TOOLS["ui_inspect"]
    assert spec.ui_pilot_only is True
    for level in agent_settings.PRIVILEGE_LEVELS:
        assert tools.tool_available(spec, privilege_level=level, is_admin=False)
        ctx = tools.ToolContext(db=_DummyDB(), user_id=7, privilege_level=level)
        asks = bool(autonomy.approval_reason(autonomy.Autonomy(level), tools.TOOLS["ui_click"], {"text": "x"}, ctx))
        assert asks is (level != "ui_pilot")
        assert not autonomy.approval_reason(autonomy.Autonomy(level), spec, {}, ctx)

    ctx_none = tools.ToolContext(db=_DummyDB(), user_id=7, is_admin=True, privilege_level="nonsense")
    with pytest.raises(tools.ToolError, match="Level 3"):
        tools.execute_tool(ctx_none, "ui_inspect", {})


def test_superadmin_tools_strictly_require_admin_and_checkbox():
    spec = tools.TOOLS["superadmin_container_action"]
    assert spec.admin_only is True
    assert spec.superadmin_only is True

    # Non-admin with superadmin=True must STILL be blocked
    assert not tools.tool_available(spec, is_admin=False, superadmin=True)
    # Admin without superadmin checkbox must be blocked
    assert not tools.tool_available(spec, is_admin=True, superadmin=False)
    # Admin WITH superadmin checkbox is allowed
    assert tools.tool_available(spec, is_admin=True, superadmin=True)

    ctx_non_admin = tools.ToolContext(db=_DummyDB(), user_id=2, is_admin=False, superadmin=True)
    with pytest.raises(tools.ToolError, match="administrators only"):
        tools.execute_tool(ctx_non_admin, "superadmin_container_action", {"container": "x", "action": "restart"})

    ctx_admin_no_sa = tools.ToolContext(db=_DummyDB(), user_id=1, is_admin=True, superadmin=False)
    with pytest.raises(tools.ToolError, match="Superadmin"):
        tools.execute_tool(ctx_admin_no_sa, "superadmin_container_action", {"container": "x", "action": "restart"})


def test_ui_pilot_roundtrip_and_destructive_guard():
    ctx = tools.ToolContext(
        db=_DummyDB(),
        user_id=99,
        is_admin=False,
        privilege_level="ui_pilot",
        extras={"current_call_id": "call_test_1"},
    )

    def _browser_reply():
        time.sleep(0.05)
        ui_pilot_tools.put_result(99, "call_test_1", {
            "ok": True,
            "summary": "Inspected dashboard (2 visible controls).",
            "data": {"view": "dashboard", "controls": [{"label": "Projects", "selector": "[data-view='projects']"}]},
        })

    t = threading.Thread(target=_browser_reply, daemon=True)
    t.start()
    res = tools.execute_tool(ctx, "ui_inspect", {"scope": "all"})
    t.join(timeout=2)
    assert res["ok"] is True
    assert "dashboard" in res["summary"]
    assert res["data"]["view"] == "dashboard"

    # Destructive click must be rejected for non-superadmin
    with pytest.raises(tools.ToolError, match="destructive"):
        tools.execute_tool(ctx, "ui_click", {"text": "Delete Project"})


def test_harness_privilege_prompt_injection():
    r1 = harness.privilege_rule(privilege_level="ask", superadmin=False, is_admin=False)
    assert "Level 1 — Ask everything" in r1
    assert "Superadmin" not in r1

    r2 = harness.privilege_rule(privilege_level="auto", superadmin=False, is_admin=False)
    assert "Level 2 — Auto-run" in r2

    r3 = harness.privilege_rule(privilege_level="ui_pilot", superadmin=False, is_admin=False)
    assert "Level 3 — UI Pilot" in r3
    assert "ui_inspect" in r3 and "ui_highlight" in r3

    rsa = harness.privilege_rule(privilege_level="ui_pilot", superadmin=True, is_admin=True)
    assert "Superadmin mode is ENABLED" in rsa
    assert "superadmin_container_action" in rsa

    # Non-admin with superadmin=True must NEVER get superadmin instructions
    r_fake = harness.privilege_rule(privilege_level="ui_pilot", superadmin=True, is_admin=False)
    assert "Superadmin mode is ENABLED" not in r_fake

    # Full Level 3 playbook is injected into rules_block only when privilege_level == "ui_pilot"
    rb_l2 = harness.rules_block(web_enabled=True, shell_ready=False, mode="auto", privilege_level="auto")
    assert "Level 3 — UI Pilot Playbook" not in rb_l2
    rb_l3 = harness.rules_block(web_enabled=True, shell_ready=False, mode="auto", privilege_level="ui_pilot")
    assert "Level 3 — UI Pilot Playbook" in rb_l3
    assert "ui_tour" in rb_l3 and "ui_fill_form" in rb_l3 and "ui_wait_for" in rb_l3


def test_new_l3_tools_registered_and_validated():
    for name in ("ui_inspect", "ui_navigate", "ui_highlight", "ui_tour", "ui_annotate", "ui_clear_annotations",
                 "ui_click", "ui_input", "ui_fill_form", "ui_wait_for", "ui_scroll", "ui_toast"):
        assert name in tools.TOOLS
        assert tools.TOOLS[name].ui_pilot_only is True

    ctx = tools.ToolContext(db=_DummyDB(), user_id=55, is_admin=False, privilege_level="ui_pilot")
    with pytest.raises(tools.ToolError, match="non-empty list"):
        tools.execute_tool(ctx, "ui_tour", {"steps": []})
    with pytest.raises(tools.ToolError, match="non-empty list"):
        tools.execute_tool(ctx, "ui_annotate", {"annotations": []})
    with pytest.raises(tools.ToolError, match="non-empty list"):
        tools.execute_tool(ctx, "ui_fill_form", {"fields": []})
    with pytest.raises(tools.ToolError, match="selector"):
        tools.execute_tool(ctx, "ui_wait_for", {})
    with pytest.raises(tools.ToolError, match="message"):
        tools.execute_tool(ctx, "ui_toast", {})


def test_onboarding_mode_restricts_toolset_and_uses_onboarding_harness():
    from phonos_app.agent import store, ui_prefs

    assert "tour_mode" in store.PREF_KEYS
    assert ui_prefs.normalize({"onboarding_seen": True}).get("onboarding_seen") is True

    # Onboarding mode exposes ONLY visual guidance tools (no clicks, inputs, jobs, or superadmin)
    specs = tools.available_specs(is_admin=True, privilege_level="ask", superadmin=True, onboarding_mode=True)
    names = {s.name for s in specs}
    assert "ui_annotate" in names
    assert "ui_highlight" in names
    assert "ui_navigate" in names
    assert "ui_inspect" in names
    assert "ui_click" not in names
    assert "ui_input" not in names
    assert "ui_fill_form" not in names
    assert "superadmin_container_action" not in names

    # Executing a blocked tool in onboarding_mode raises permission error
    ctx_onb = tools.ToolContext(db=_DummyDB(), user_id=1, is_admin=True, privilege_level="ui_pilot", onboarding_mode=True)
    with pytest.raises(tools.ToolError, match="disabled during the interactive onboarding tour"):
        tools.execute_tool(ctx_onb, "ui_click", {"text": "Submit"})

    # Harness switches to ONBOARDING_HARNESS when tour_mode == "onboarding"
    prompt = harness.build(
        _DummyDB(), {"id": 1, "username": "max", "is_admin": False}, {"id": 1}, None,
        settings={}, prefs={"tour_mode": "onboarding"}, tools=[],
    )
    assert "Interactive Onboarding Guide Mode" in prompt
    assert "ui_annotate" in prompt


def test_guide_mode_is_a_tour_with_its_own_harness():
    from phonos_app.agent import autonomy

    assert autonomy.tour_mode({"tour_mode": "Guide"}) == "guide"
    assert autonomy.tour_mode({"tour_mode": "bogus"}) == ""
    assert autonomy.is_tour({"tour_mode": "guide"}) and autonomy.is_tour({"tour_mode": "onboarding"})
    assert not autonomy.is_tour({"tour_mode": ""}) and not autonomy.is_tour(None)

    # Guide mode shares the visual-only toolset: it cannot click, type or run anything.
    names = {s.name for s in tools.available_specs(is_admin=True, privilege_level="ui_pilot", onboarding_mode=True)}
    assert {"ui_navigate", "ui_inspect", "ui_highlight", "see_page"} <= names
    assert "ui_click" not in names

    prompt = harness.build(
        _DummyDB(), {"id": 1, "username": "max", "is_admin": False}, {"id": 1}, None,
        settings={}, prefs={"tour_mode": "guide"}, tools=[],
    )
    assert "Page Guide" in prompt
    assert "Interactive Onboarding Guide Mode" not in prompt
    assert "Full Copilot" in prompt


def test_work_modes_prompt_injection_and_store_key():
    from phonos_app.agent import store

    assert agent_settings.WORK_MODES == ("interactive", "semi", "baller")
    assert "work_mode" in store.PREF_KEYS

    w_int = harness.work_mode_rule("interactive")
    assert "Interactive (Step-by-Step)" in w_int
    assert "ask the operator" in w_int

    w_semi = harness.work_mode_rule("semi")
    assert "Semi-Coworking" in w_semi
    assert "important decision points" in w_semi

    w_baller = harness.work_mode_rule("baller")
    assert "Baller Mode" in w_baller
    assert "verifiably achieved" in w_baller
    assert "Zero early stopping" in w_baller
    assert "8 concurrent specialist subagents" in w_baller and "32 steps per block" in w_baller
    assert "Adversarial Critic" in w_baller

    p_baller = harness.build(
        _DummyDB(), {"id": 1, "username": "max", "is_admin": True}, {"id": 1}, None,
        settings={}, prefs={"work_mode": "baller"}, tools=[],
    )
    assert "Baller Mode" in p_baller


def test_runner_privilege_resolution():
    assert runner.resolve_privilege_level({}, {}) == "smart"
    assert runner.resolve_privilege_level({}, {"privilege_level": "ui_pilot"}) == "ui_pilot"
    assert runner.resolve_privilege_level({}, {}, {"write_mode": True}) == "auto"
    assert runner.resolve_superadmin({"is_admin": False}, {"superadmin": True}) is False
    assert runner.resolve_superadmin({"is_admin": True}, {"superadmin": True}) is True
