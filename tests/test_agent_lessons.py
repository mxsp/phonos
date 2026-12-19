"""Harness lessons: the harness2-style cue/lesson ledger written by the hindsight reviewer.

The ledger is tested against an in-memory SQLite database with the app's placeholder wrapper, so these tests
never swap the application's database (a global, and a source of cross-test flakiness).
"""

import sqlite3

import pytest

from phonos_app.agent import lessons
from phonos_app.helpers.database import SQLiteCompatConnection

_SCHEMA = """
CREATE TABLE phonos_agent_lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_key TEXT NOT NULL,
    cue_key TEXT NOT NULL,
    cue TEXT NOT NULL,
    lesson TEXT NOT NULL,
    evidence TEXT,
    confidence TEXT NOT NULL DEFAULT 'low',
    hits INTEGER NOT NULL DEFAULT 1,
    history TEXT, conflicts INTEGER DEFAULT 0,
    shown INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    model TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(scope_key, cue_key)
)
"""


@pytest.fixture
def db(monkeypatch):
    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    raw.execute(_SCHEMA)
    conn = SQLiteCompatConnection(raw)
    monkeypatch.setattr(lessons, "ensure_schema", lambda *a, **k: None)
    monkeypatch.setattr(lessons, "as_dict", lambda row: dict(row) if row is not None else None)
    monkeypatch.setattr(lessons, "as_dicts", lambda rows: [dict(row) for row in (rows or [])])
    yield conn
    raw.close()


def test_a_lesson_seen_once_stays_out_of_the_prompt_until_it_repeats(db):
    lessons.record(db, cue="a pLDDT or confidence value is quoted from the answer",
                   lesson="Quote the score exactly as the tool printed it and say which model produced it.",
                   evidence="answer said 92, result said 72")
    assert lessons.prompt_block(db) == ""  # one sighting is weak evidence
    lessons.record(db, cue="a pLDDT or confidence value is quoted from the answer",
                   lesson="Quote the score exactly as the tool printed it and say which model produced it.",
                   evidence="answer said 88, result said 81")
    block = lessons.prompt_block(db)
    assert "Quote the score exactly" in block and "earlier turns" in block


def test_the_ledger_dedupes_by_cue_and_keeps_the_strongest_confidence(db):
    first = lessons.record(db, cue="A number in the answer has no supporting step anywhere",
                           lesson="Name the step that supports a number or mark it as unverified.",
                           confidence="low")
    again = lessons.record(db, cue="a number in the answer has no supporting step, anywhere",
                           lesson="Name the step that supports a number or mark it as unverified.",
                           confidence="medium")
    assert first["hits"] == 1 and again["hits"] == 2
    rows = lessons.all_rows(db)
    assert len(rows) == 1 and rows[0]["confidence"] == "medium"


def test_unusable_lessons_are_dropped_not_clipped(db):
    assert lessons.record(db, cue="short", lesson="x" * 100) is None
    assert lessons.record(db, cue="a long enough cue for a recurring failure", lesson="too short") is None
    assert lessons.all_rows(db) == []


def test_a_high_confidence_lesson_is_shown_at_once_and_nothing_overrides_rules(db):
    lessons.record(db, cue="a model run is reported as finished before it was waited on",
                   lesson="Wait for the job, then read its status, before saying it finished.",
                   confidence="high")
    block = lessons.prompt_block(db)
    assert "Wait for the job" in block
    assert "not rules" in block and "override the Rules" in block


def test_housekeeping_expires_stale_lessons_and_caps_the_table(db, monkeypatch):
    monkeypatch.setattr(lessons, "MAX_ROWS", 2)
    for index in range(4):
        lessons.record(db, cue=f"recurring failure number {index} with a long enough cue",
                       lesson="Do the thing that avoids this failure next time.",
                       confidence="high")
    assert len(lessons.all_rows(db)) == 2
    db.execute("UPDATE phonos_agent_lessons SET updated_at = '2000-01-01 00:00:00'")
    removed = lessons.compact(db)
    assert removed and lessons.all_rows(db) == []


def test_clear_removes_one_or_all(db):
    lessons.record(db, cue="first recurring failure cue here", lesson="First reusable lesson text here.",
                   confidence="high")
    lessons.record(db, cue="second recurring failure cue here", lesson="Second reusable lesson text here.",
                   confidence="high")
    rows = lessons.all_rows(db)
    assert lessons.clear(db, rows[0]["id"]) == 1
    assert len(lessons.all_rows(db)) == 1
    assert lessons.clear(db) == 1
    assert lessons.all_rows(db) == []


def test_verified_contrast_replaces_old_advice_and_keeps_evidence(db):
    cue = "When summarizing a numerical calculation"
    lessons.record(db, cue=cue, lesson="Use the old unverified suggestion.")
    verified = "Check the computed output before reporting it."
    lessons.record_contrast(db, cue=cue, lesson=verified, fix_summary="Confirmed with a second calculation")
    lessons.record(db, cue=cue, lesson="Some later unverified advice.", evidence="new issue")
    row, = lessons.all_rows(db)
    assert row["lesson"] == verified
    assert "Confirmed with a second calculation" in row["evidence"]

    assert row["conflicts"] == 1
    assert not lessons.undo(db, row["id"], "stale")
    assert lessons.undo(db, row["id"], verified)
    assert lessons.all_rows(db)[0]["lesson"] == "Use the old unverified suggestion."
