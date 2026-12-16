"""The propose-only prompt edit: the checks between a model suggestion and a diff the owner may apply."""

import os

from phonos_app.agent import harness_edit as he

HARNESS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "phonos_app", "agent", "harness.py")


def _lines():
    with open(HARNESS, encoding="utf-8") as handle:
        return handle.read().splitlines()


def _addition(section, text, cues=("a lesson cue",)):
    return {"section": section, "text": text, "cues": list(cues)}


def test_sections_come_from_the_default_harness_only():
    found = he.sections(_lines())
    assert "How you work" in found and "Verify before you claim" in found
    # A heading of another constant (onboarding / page guide) must not become an editable section.
    assert "What you do" not in found
    for title, (start, end) in found.items():
        assert start < end, title


def test_wrap_uses_the_harness_continuation_style():
    lines = he.wrap("- " + "word " * 60)
    assert len(lines) > 1 and all(line.endswith(" \\") for line in lines[:-1])
    assert not lines[-1].endswith("\\")


def test_a_small_supported_addition_is_kept_and_lands_in_its_section():
    candidate, decisions, notes = he.apply_additions(_lines(), [
        _addition("Verify before you claim",
                  "Before saying a job finished, read its status with a tool first.")])
    assert decisions[0].kept and notes == ""
    text = "\n".join(candidate)
    assert "read its status with a tool first" in text
    start, end = he.sections(candidate)["Verify before you claim"]
    assert any("read its status" in line for line in candidate[start:end])


def test_suggestions_are_dropped_with_reasons_never_quietly_fixed():
    candidate, decisions, notes = he.apply_additions(_lines(), [
        _addition("Not a section", "Always do the thing that this invented section says."),
        _addition("How you work", "Never rely on x."),
        _addition("How you work", "y" * (he.MAX_ADDITION_CHARS + 10)),
        _addition("How you work", "Before saying a job finished, read its status with a tool and say which job."),
        _addition("How you work", "Before saying a job finished, read its status with a tool and say which job"),
    ])
    reasons = [decision.reason for decision in decisions]
    assert "no such section" in reasons[0]
    assert "too vague" in reasons[1]
    assert "longer than" in reasons[2]
    assert decisions[3].kept and "duplicate" in reasons[4]
    assert "\n".join(candidate).count("read its status with a tool") == 1
    assert notes == ""


def test_nothing_kept_is_keep_base():
    candidate, decisions, notes = he.apply_additions(_lines(), [])
    assert decisions == [] and candidate == _lines()
    assert notes.startswith("KEEP_BASE")


def test_the_length_cap_refuses_an_otherwise_valid_addition(monkeypatch):
    monkeypatch.setattr(he, "MAX_PROMPT_CHARS", 100)
    candidate, decisions, notes = he.apply_additions(_lines(), [
        _addition("How you work", "Before saying a job finished, read its status with a tool.")])
    assert not decisions[0].kept and "length cap" in decisions[0].reason
    assert candidate == _lines() and notes.startswith("KEEP_BASE")


def test_the_rendered_diff_is_a_unified_diff_of_the_source():
    candidate, _, _ = he.apply_additions(_lines(), [
        _addition("How you work", "Before saying a job finished, read its status with a tool.")])
    diff = he.render_diff(_lines(), candidate)
    assert diff.startswith("--- a/phonos_app/agent/harness.py")
    assert "+- Before saying a job finished" in diff
    assert all(line.endswith("\n") for line in diff.splitlines(keepends=True))
