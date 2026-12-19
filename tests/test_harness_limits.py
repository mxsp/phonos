"""Editable harness limits (agent/limits.py): validation, settings round trip, time awareness."""
from __future__ import annotations

import os
import tempfile

import pytest

os.environ["ENABLE_COPILOT"] = "true"

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.agent import harness, harness_edit, lessons, limits, subagents  # noqa: E402
from phonos_app.agent import settings as agent_settings  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_limits():
    limits.refresh({})
    yield
    limits.refresh({})


@pytest.fixture()
def db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    with app.app_context():
        init_db()
        yield get_db()
    try:
        os.unlink(path)
    except OSError:
        pass


def test_parse_falls_back_per_key_and_clean_keeps_only_changes():
    parsed = limits.parse('{"sub_timeout_s": 3600, "lead_timeout_s": "nope", "unknown": 1, "sub_max_steps": 999999}')
    assert parsed["sub_timeout_s"] == 3600
    assert parsed["lead_timeout_s"] == limits.DEFAULTS["lead_timeout_s"]
    assert parsed["sub_max_steps"] == limits.DEFAULTS["sub_max_steps"]
    assert "unknown" not in parsed
    assert limits.clean({"sub_timeout_s": "7,200", "sub_max_steps": limits.DEFAULTS["sub_max_steps"]}) == {
        "sub_timeout_s": 7200}
    with pytest.raises(limits.LimitError, match="between"):
        limits.clean({"sub_timeout_s": 5})
    with pytest.raises(limits.LimitError, match="whole number"):
        limits.clean({"lead_timeout_s": "soon"})


def test_defaults_are_more_generous_than_the_old_constants():
    assert limits.DEFAULTS["sub_timeout_s"] > subagents.SUB_TIMEOUT_S
    assert limits.DEFAULTS["harness_prompt_chars"] > 32_000
    assert limits.DEFAULTS["sub_llm_timeout_s"] > 180
    assert agent_settings.MAX_STEPS_LIMIT >= 200


def test_settings_round_trip_and_harness_prompt_cap(db):
    saved = agent_settings.save_settings(db, 1, {"harness_limits": {"sub_timeout_s": 5400, "harness_prompt_chars": 5000}})
    assert saved["harness_limits"]["sub_timeout_s"] == 5400
    assert limits.get("sub_timeout_s") == 5400
    # Another worker re-reads the row and gets the same snapshot.
    limits.refresh({})
    assert agent_settings.read_settings(db)["harness_limits"]["sub_timeout_s"] == 5400
    assert limits.get("sub_timeout_s") == 5400
    with pytest.raises(agent_settings.SettingsError, match="limit is 5,000"):
        agent_settings.save_settings(db, 1, {"harness_prompt": "x" * 5001})
    agent_settings.save_settings(db, 1, {"harness_prompt": "## How you work\n" + "y" * 4000})
    with pytest.raises(agent_settings.SettingsError, match="between"):
        agent_settings.save_settings(db, 1, {"harness_limits": {"lead_timeout_s": 1}})
    # Back to defaults: the row is emptied, not filled with default values.
    agent_settings.save_settings(db, 1, {"harness_limits": {}})
    assert agent_settings.read_settings(db)["harness_limits"] == limits.DEFAULTS


def test_clock_notes_once_per_threshold_and_wrap_up_reserve():
    clock = limits.Clock(1000, started=0.0)
    now = {"t": 100.0}
    real = limits.time.monotonic
    limits.time.monotonic = lambda: now["t"]
    try:
        assert clock.note() == "" and not clock.wrap_up_due()
        now["t"] = 520.0
        assert "Half the time" in clock.note() and clock.note() == ""
        now["t"] = 800.0
        note = clock.note()
        assert "Converge now" in note and "~3m20s left" in note and clock.note() == ""
        now["t"] = 905.0  # 95 s left; reserve is max(90, 10 %) = 100 s
        assert clock.wrap_up_due() and not clock.expired()
        now["t"] = 1030.0
        assert clock.expired() and not clock.hard_expired()
        now["t"] = 1061.0
        assert clock.hard_expired()
    finally:
        limits.time.monotonic = real
    assert limits.Clock(0).note() == "" and not limits.Clock(0).wrap_up_due()


def test_subagent_prompt_and_session_carry_the_time_budget():
    limits.refresh({"sub_timeout_s": 2400, "lead_timeout_s": 3600, "turn_time_budget_s": 1200})
    system = subagents._system("general", {"username": "u"}, budget_s=limits.get("sub_timeout_s"))
    assert "Time budget: you have 40m00s" in system and "[harness] clock" in system
    block = harness.time_block()
    assert "subagent 40m00s" in block and "Team Lead 1h00m" in block and "this turn 20m00s" in block


def test_subagent_wraps_up_instead_of_timing_out(monkeypatch):
    """A helper whose budget is nearly used gets a tool-free last step and returns a clean answer."""
    seen: list[dict] = []

    def fake_stream(**kwargs):
        seen.append({"tool_choice": kwargs.get("tool_choice"), "last": kwargs["messages"][-1]["content"],
                     "timeout_s": kwargs.get("timeout_s")})
        yield {"type": "text", "text": "Synthesis: partial but honest."}
        yield {"type": "done", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    import phonos_app.agent.llm as llm
    monkeypatch.setattr(llm, "stream_completion", fake_stream)
    monkeypatch.setattr(limits.Clock, "wrap_up_due", lambda self: True)  # budget nearly used (Clock is tested above)
    events: list[dict] = []
    with app.app_context():
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
        init_db()
        agent_settings.save_settings(get_db(), 1, {"harness_limits": {
            "sub_timeout_s": 60, "wrap_up_reserve_s": 1800, "sub_llm_timeout_s": 444}})
        result = subagents.run_one(app=app, user={"id": 1, "username": "u", "is_admin": True}, task="Check X",
                                   role="general", context_text="", profile_id=None, model="test-model",
                                   web_enabled=False, reasoning_effort=None, emit=events.append,
                                   should_stop=lambda: False, sub_id="sub-1")
        os.unlink(path)
    assert seen and seen[0]["tool_choice"] == "none"
    assert "time budget is nearly used" in seen[0]["last"]
    assert seen[0]["timeout_s"] == 444
    assert result["answer"].startswith("Synthesis") and result["error"] == ""


def test_lessons_and_proposer_follow_the_limits(monkeypatch):
    limits.refresh({"lessons_in_prompt": 0})
    assert lessons.prompt_block(object()) == ""
    limits.refresh({"edit_addition_chars": 50})
    assert harness_edit.cap("MAX_ADDITION_CHARS") == 50
    monkeypatch.setattr(harness_edit, "MAX_ADDITION_CHARS", 77)  # a patched module value still wins
    assert harness_edit.cap("MAX_ADDITION_CHARS") == 77
