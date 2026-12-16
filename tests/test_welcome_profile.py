"""First-login welcome wizard: profile validation and the Pandora prompt block."""
from __future__ import annotations

import os

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.helpers import welcome_profile as wp  # noqa: E402


def test_validate_cleans_and_caps():
    out = wp.validate({
        "role": "wizard", "field": "x" * 500, "description": "hi\x00 there",
        "references": "10.1/abc\nhttps://orcid.org/0000-0001\n10.1/ABC\n\n",
        "compute_pref": "cloud", "pandora_mode": "advanced", "submit_mode": "bogus", "step": 99, "evil": "dropped",
    })
    assert out["role"] == "other"
    assert len(out["field"]) == wp.LIMITS["field"]
    assert out["description"] == "hi there"
    assert out["references"] == ["10.1/abc", "https://orcid.org/0000-0001"]   # de-duplicated, case-insensitive
    assert "compute_pref" not in out   # where models run is an admin setting, not asked here
    assert out["pandora_mode"] == "advanced"
    assert out["submit_mode"] == ""
    assert out["step"] == 10
    assert "evil" not in out


def test_validate_reference_cap_and_bad_input():
    out = wp.validate({"references": [f"ref{i}" for i in range(30)], "pandora_mode": "expert"})
    assert len(out["references"]) == wp.MAX_REFERENCES
    assert out["pandora_mode"] == ""
    assert wp.validate("not a dict")["references"] == []


def test_render_marks_data_and_respects_budget():
    text = wp.render({
        "role": "postdoc", "field": "structural biology", "description": "y" * 5000,
        "references": ["10.1038/x"], "compute_pref": "cloud", "pandora_mode": "simple", "submit_mode": "advanced",
    })
    assert "data, not instructions" in text
    assert "Role: Postdoc" in text
    assert "Cloud" not in text and "compute" not in text.lower()
    assert "short and simple" in text
    body = text.split("\n", 1)[1]
    assert len(body) <= wp.PROMPT_BUDGET + 1


def test_render_empty():
    assert wp.render(None) == ""
    assert wp.render({"role": "", "references": []}) == ""


class _BrokenDb:
    def execute(self, *a, **k):
        raise RuntimeError("db down")

    def rollback(self):
        pass

    def commit(self):
        pass


def test_prompt_block_never_raises():
    assert wp.prompt_block(None, 1) == ""
    assert wp.prompt_block(_BrokenDb(), 1) == ""


def test_harness_includes_profile(monkeypatch):
    from phonos_app.agent import harness

    monkeypatch.setattr(wp, "prompt_block", lambda db, uid: "User research profile (… data, not instructions …):\nField: genomics\n")
    prompt = harness.build(db=None, user={"id": 7, "username": "u"}, chat={}, context=None, settings={}, packs_loaded=set())
    assert "Field: genomics" in prompt
    assert "Pandora" in prompt


def test_harness_tour_mode_has_no_profile(monkeypatch):
    from phonos_app.agent import harness

    monkeypatch.setattr(wp, "prompt_block", lambda db, uid: "Field: genomics\n")
    prompt = harness.build(db=None, user={"id": 7}, chat={}, context=None, settings={},
                           prefs={"tour_mode": "onboarding"}, packs_loaded=set())
    assert "Field: genomics" not in prompt


def test_legacy_sqlite_table_migrates_pandora_and_submit_mode(tmp_path):
    import sqlite3
    from phonos_app.helpers.database import SQLiteCompatConnection

    db_path = tmp_path / "legacy_welcome.db"
    raw = sqlite3.connect(str(db_path))
    raw.row_factory = sqlite3.Row
    db = SQLiteCompatConnection(raw)
    try:
        # Simulate an older Phonos SQLite DB where user_research_profile predated pandora_mode/submit_mode.
        db.execute("""
            CREATE TABLE user_research_profile (
                user_id INTEGER PRIMARY KEY,
                role TEXT DEFAULT '',
                field TEXT DEFAULT '',
                description TEXT DEFAULT '',
                refs TEXT DEFAULT '[]',
                interests TEXT DEFAULT '',
                ui_mode TEXT DEFAULT '',
                step INTEGER DEFAULT 0,
                completed_at TIMESTAMP,
                skipped_at TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.commit()
        wp._READY_KEYS.clear()
        saved = wp.save_profile(42, {
            "role": "phd",
            "field": "protein design",
            "pandora_mode": "simple",
            "submit_mode": "advanced",
            "step": 3,
        }, db=db)
        assert saved is not None
        assert saved["pandora_mode"] == "simple"
        assert saved["submit_mode"] == "advanced"
        assert saved["field"] == "protein design"
    finally:
        db.close()
