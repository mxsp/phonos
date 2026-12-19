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


def test_evidence_ranking_counts_distinct_cues_and_prefers_shorter_rules():
    rows = [{"cue": "output clipped", "hits": 3, "confidence": "high"},
            {"cue": "missing timestamp", "hits": 1, "confidence": "low"}]
    proposals = [
        _addition("How you work", "Read the final lines of an unusually long tool response before using its output.", ["output clipped"]),
        _addition("How you work", "Check clipped output for missing values.", ["output clipped"]),
        _addition("How you work", "Include the measurement timestamp for clock comparisons.", ["missing timestamp"]),
        _addition("How you work", "Record all invisible measurements.", ["imaginary evidence"]),
    ]
    ranked = he.rank_variants(_lines(), proposals, rows)
    assert ranked[0]["indices"] == (1, 2)
    assert ranked[0]["score"] == 10
    assert ranked[-1]["indices"] == ()
    assert all(3 not in row["indices"] for row in ranked)
    assert he.rank_variants(_lines(), proposals, [])[0]["indices"] == ()


def test_failed_probe_even_with_apply_never_changes_prompt(tmp_path, monkeypatch):
    from scripts import propose_harness as ph

    target = tmp_path / "harness.py"
    original = "\n".join(_lines()) + "\n"
    target.write_text(original)
    monkeypatch.setattr(ph, "HARNESS_PATH", str(target))
    monkeypatch.setattr(ph, "find_db", lambda _: "example")
    monkeypatch.setattr(ph, "load_lessons", lambda *_: [{"cue": "clipped text", "hits": 2, "confidence": "high", "shown": 0, "lesson": "Check for missing output"}])
    monkeypatch.setattr(ph, "ask_model", lambda *_: [
        _addition("How you work", "Check clipped output for missing values.", ["clipped text"])])
    monkeypatch.setattr(ph, "run_probe", lambda candidate: 124)
    assert ph.main(["--propose", "--apply"]) == 124
    assert target.read_text() == original
    assert list(tmp_path.iterdir()) == [target]


def test_atomic_apply_keeps_backup_and_rejects_stale_candidate(tmp_path):
    import pytest
    from scripts import propose_harness as ph

    target = tmp_path / "harness.py"
    target.write_text("before")
    backup = ph.install_candidate(target, "before", "after")
    assert backup.read_text() == "before" and target.read_text() == "after"
    with pytest.raises(RuntimeError, match="changed"):
        ph.install_candidate(target, "before", "stale")
    assert target.read_text() == "after"
