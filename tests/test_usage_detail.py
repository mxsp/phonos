"""Tests for the detailed usage statistics aggregation (helpers/usage_detail.py)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

from phonos_app.helpers import usage_detail as ud

NOW = datetime(2026, 12, 11, 12, 0, 0)


class _Db:
    """Minimal stand-in for the app's DB wrapper: %s placeholders, dict-like rows."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE users (id INTEGER PRIMARY KEY, storage_used INTEGER, storage_quota INTEGER);
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, project_id INTEGER, creator_id INTEGER,
                name TEXT, model TEXT, status TEXT, message TEXT, execution_time REAL,
                output_file_size INTEGER, created_at TEXT, updated_at TEXT
            );
            CREATE TABLE usage_analytics (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, project_id INTEGER, job_id INTEGER,
                event_type TEXT, credits_used INTEGER DEFAULT 0, storage_delta INTEGER DEFAULT 0,
                compute_time REAL, metadata TEXT, created_at TEXT
            );
            """
        )

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("%s", "?"), params)

    def job(self, model, status, ago_h, exec_time=None, out=0, message=None, project=1, user=1, wall=None):
        created = NOW - timedelta(hours=ago_h)
        updated = created + timedelta(seconds=wall if wall is not None else (exec_time or 0) + 2)
        fmt = "%Y-%m-%d %H:%M:%S"
        self.conn.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, message, execution_time,"
            " output_file_size, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (f"j{ago_h}-{model}", project, user, f"job {ago_h}", model, status, message, exec_time, out,
             created.strftime(fmt), updated.strftime(fmt)),
        )

    def event(self, etype, ago_h, delta=0, user=1):
        self.conn.execute(
            "INSERT INTO usage_analytics (user_id, event_type, storage_delta, created_at) VALUES (?,?,?,?)",
            (user, etype, delta, (NOW - timedelta(hours=ago_h)).strftime("%Y-%m-%d %H:%M:%S")),
        )


def _resolve(raw):
    raw = str(raw or "unknown")
    return raw, raw.upper()


@pytest.fixture()
def db():
    d = _Db()
    d.conn.execute("INSERT INTO projects VALUES (1, 'Alpha'), (2, 'Beta')")
    d.conn.execute("INSERT INTO users VALUES (1, 500, 1000)")
    # current window (last 7 days)
    d.job("m1", "completed", 1, exec_time=10, out=100)
    d.job("m1", "completed", 5, exec_time=30, out=300)
    d.job("m1", "failed", 6, exec_time=2, message="Boltz2 API request timed out")
    d.job("m2", "failed", 30, message="Error: Upstream NVIDIA cloud service error (HTTP 500)", project=2)
    d.job("m2", "completed", 50, exec_time=70, out=1000, project=2)
    d.job("m2", "queued", 0.5)            # fresh -> active
    d.job("m2", "running", 20)            # >6h old -> stalled
    d.job("m1", "completed", 2, exec_time=999, out=1, user=2)  # another user's job: excluded
    # previous 7-day window
    d.job("m1", "completed", 24 * 9, exec_time=20, out=50)
    d.job("m1", "failed", 24 * 10, message="boom")
    d.event("file_uploaded", 3, delta=2048)
    d.event("job_completed", 1)
    d.event("job_completed", 5)
    return d


def test_summary_counts_and_rates(db):
    out = ud.build_usage_detail(db, 1, 7, _resolve, now=NOW)
    s = out["summary"]
    assert s["jobs"] == 7
    assert s["completed"] == 3
    assert s["failed"] == 2
    assert s["active"] == 1 and s["stalled"] == 1
    assert s["success_rate"] == 60.0            # 3 / (3 + 2)
    assert s["compute_seconds"] == pytest.approx(10 + 30 + 2 + 70)
    assert s["output_bytes"] == 1400
    assert s["runtime"]["median"] == 30         # completed runtimes 10, 30, 70
    assert s["runtime"]["max"] == 70
    assert s["models_used"] == 2 and s["projects_used"] == 2


def test_previous_period_and_deltas(db):
    out = ud.build_usage_detail(db, 1, 7, _resolve, now=NOW)
    assert out["previous"]["jobs"] == 2
    assert out["previous"]["success_rate"] == 50.0
    assert out["deltas"]["jobs"] == 250.0       # 7 vs 2
    assert out["deltas"]["success_rate_pts"] == 10.0


def test_all_time_has_no_previous(db):
    out = ud.build_usage_detail(db, 1, 0, _resolve, now=NOW)
    assert out["previous"] is None and out["deltas"] is None
    assert out["summary"]["jobs"] == 9
    assert out["range"]["start"] is None


def test_invalid_days_falls_back_to_30(db):
    assert ud.build_usage_detail(db, 1, 12345, _resolve, now=NOW)["range"]["days"] == 30


def test_models_projects_and_timeline(db):
    out = ud.build_usage_detail(db, 1, 7, _resolve, now=NOW)
    names = {m["key"]: m for m in out["models"]}
    assert names["m1"]["jobs"] == 3 and names["m1"]["failed"] == 1
    assert names["m1"]["success_rate"] == pytest.approx(66.67, abs=0.01)
    assert names["m1"]["top_failure"] == "Timeout"
    assert {p["name"] for p in out["projects"]} == {"Alpha", "Beta"}
    assert len(out["jobs"]) == 7
    assert all(len(row) == 6 for row in out["jobs"])
    assert [r[0] for r in out["jobs"]] == sorted(r[0] for r in out["jobs"])  # ascending


def test_errors_and_histogram(db):
    out = ud.build_usage_detail(db, 1, 7, _resolve, now=NOW)
    cats = {c["label"]: c["count"] for c in out["errors"]["categories"]}
    assert cats == {"Timeout": 1, "Upstream service error": 1}
    assert out["errors"]["total"] == 2
    hist = {h["label"]: h["count"] for h in out["runtime_histogram"]}
    assert hist["10-30s"] == 1 and hist["30s-1m"] == 1 and hist["1-5m"] == 1


def test_events_storage_and_recent(db):
    out = ud.build_usage_detail(db, 1, 7, _resolve, now=NOW)
    assert out["summary"]["uploads"] == 1 and out["summary"]["upload_bytes"] == 2048
    assert {e["event_type"]: e["count"] for e in out["event_types"]} == {"file_uploaded": 1, "job_completed": 2}
    assert out["storage"] == {"used": 500.0, "quota": 1000.0}
    assert out["recent_jobs"][0]["created"] > out["recent_jobs"][-1]["created"]
    assert out["slowest_jobs"][0]["exec"] == 70


def test_empty_user():
    d = _Db()
    out = ud.build_usage_detail(d, 99, 30, _resolve, now=NOW)
    assert out["summary"]["jobs"] == 0 and out["summary"]["success_rate"] is None
    assert out["models"] == [] and out["jobs"] == [] and out["errors"]["categories"] == []


@pytest.mark.parametrize("msg,label", [
    ("Interrupted by a server restart: ...", "Server restart"),
    ("Boltz2 API request timed out", "Timeout"),
    ("Error: Boltz2 API error: 504 - ", "Timeout"),
    ("Error: Boltz2 API error: 429 - {\"status\":429}", "Rate limited"),
    ("Error: Boltz2 API error: 422 - {\"error\":\"Multiple validation errors\"}", "Invalid input"),
    ("Error: Upstream NVIDIA cloud service error (HTTP 500)", "Upstream service error"),
    ("", "No error message"),
    ("something weird happened", "Other"),
])
def test_error_category(msg, label):
    assert ud.error_category(msg)[1] == label


def test_normalize_error_groups_variants():
    a = ud.normalize_error('Error: Boltz2 API error: 422 - {"error":"x1"}')
    b = ud.normalize_error('Error: Boltz2 API error: 422 - {"error":"y2"}')
    assert a == b == "Boltz2 API error: 422"
    assert ud.normalize_error("job 3f2504e0-4f89-11d3-9a0c-0305e82c3301 failed").endswith("<id> failed")


def test_parse_ts_variants():
    assert ud._parse_ts("2026-12-11 08:00:01") == datetime(2026, 12, 11, 8, 0, 1)
    assert ud._parse_ts("2026-12-11T08:00:01.250Z") == datetime(2026, 12, 11, 8, 0, 1, 250000)
    assert ud._parse_ts(None) is None and ud._parse_ts("garbage") is None
