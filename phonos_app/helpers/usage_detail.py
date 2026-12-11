"""Detailed per-user usage statistics for the dashboard Usage view.

Everything here is computed in plain Python from a few simple queries
(``jobs``, ``usage_analytics``, ``users``) so it behaves identically on the
SQLite and PostgreSQL back ends (no dialect-specific date or JSON functions).

Timestamps are stored as naive UTC (``CURRENT_TIMESTAMP``); they are sent to the
browser as epoch seconds so the client can bucket by hour/day in local time.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional

ALLOWED_DAYS = (7, 30, 90, 365, 0)  # 0 = all time
MAX_JOB_ROWS = 20000
MAX_EVENT_ROWS = 20000
RECENT_JOBS = 40
SLOWEST_JOBS = 8
TOP_ERROR_MESSAGES = 12
STALLED_AFTER = timedelta(hours=6)

STATUS_ORDER = ["completed", "failed", "cancelled", "active", "stalled", "other"]
_ACTIVE_STATUSES = {"queued", "submitted", "pending", "running", "processing", "started", "booting"}

RUNTIME_BUCKETS = [
    ("<10s", 10),
    ("10-30s", 30),
    ("30s-1m", 60),
    ("1-5m", 300),
    ("5-15m", 900),
    ("15-60m", 3600),
    (">1h", float("inf")),
]

# (key, label, regex) - first match wins. Order matters.
_ERROR_RULES: list[tuple[str, str, re.Pattern]] = [
    ("restart", "Server restart", re.compile(r"interrupted by a server restart|server restart", re.I)),
    ("timeout", "Timeout", re.compile(r"timed? ?out|timeout|deadline exceeded|\b504\b", re.I)),
    ("rate_limit", "Rate limited", re.compile(r"\b429\b|too many requests|rate.?limit|quota", re.I)),
    ("auth", "Auth / API key", re.compile(r"\b40[13]\b|unauthori[sz]ed|forbidden|api[ _-]?key|invalid token|credential", re.I)),
    ("validation", "Invalid input", re.compile(r"\b42[02]\b|\b400\b|validation|invalid|malformed|failed to parse|unsupported|missing required", re.I)),
    ("upstream", "Upstream service error", re.compile(r"upstream|\b50[0-3]\b|internal ?server ?error|bad gateway|service unavailable|nvidia", re.I)),
    ("resources", "Out of memory / GPU", re.compile(r"out of memory|\boom\b|cuda|gpu|memory", re.I)),
    ("connection", "Connection / network", re.compile(r"connection|unreachable|refused|dns|network|ssl", re.I)),
    ("cancelled", "Cancelled", re.compile(r"cancel", re.I)),
]
_ERROR_FALLBACK = ("other", "Other")


def _parse_ts(value: Any) -> Optional[datetime]:
    """Parse a DB timestamp (datetime or ISO-ish string) into a naive UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    text = str(value).strip().replace("T", " ")
    if text.endswith("Z"):
        text = text[:-1]
    # Drop a trailing UTC offset such as +00:00 / +0100 (treat as already-UTC naive).
    text = re.sub(r"[+-]\d{2}:?\d{2}$", "", text)
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _epoch(dt: Optional[datetime]) -> Optional[int]:
    if dt is None:
        return None
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def _num(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        f = float(value)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _status_class(status: Any, created: Optional[datetime], now: datetime) -> str:
    s = str(status or "").strip().lower()
    if s == "completed":
        return "completed"
    if s == "failed":
        return "failed"
    if s in ("cancelled", "canceled"):
        return "cancelled"
    if s in _ACTIVE_STATUSES:
        if created is not None and now - created > STALLED_AFTER:
            return "stalled"
        return "active"
    return "other"


def error_category(message: Any) -> tuple[str, str]:
    text = str(message or "")
    if not text.strip():
        return ("unknown", "No error message")
    for key, label, rx in _ERROR_RULES:
        if rx.search(text):
            return (key, label)
    return _ERROR_FALLBACK


_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_HEX_RE = re.compile(r"\b[0-9a-f]{16,}\b", re.I)


def normalize_error(message: Any, limit: int = 160) -> str:
    """Collapse a raw error message so equal failures group together."""
    text = str(message or "").strip()
    if not text:
        return "(no message)"
    text = re.sub(r"^error:\s*", "", text, flags=re.I)
    # Keep only the first line / the part before an embedded JSON or traceback body.
    text = text.split("\n", 1)[0]
    text = re.split(r"\s+-\s+[{\[]|:\s*[{\[]", text, maxsplit=1)[0]
    text = _UUID_RE.sub("<id>", text)
    text = _HEX_RE.sub("<id>", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text or "(no message)"


def _percentile(sorted_values: list[float], pct: float) -> Optional[float]:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    k = (len(sorted_values) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = k - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def _runtime_stats(values: Iterable[float]) -> dict:
    vals = sorted(v for v in values if v is not None and v >= 0)
    if not vals:
        return {"count": 0, "total": 0.0, "avg": None, "median": None, "p95": None, "min": None, "max": None}
    total = float(sum(vals))
    return {
        "count": len(vals),
        "total": round(total, 3),
        "avg": round(total / len(vals), 3),
        "median": round(_percentile(vals, 50), 3),
        "p95": round(_percentile(vals, 95), 3),
        "min": round(vals[0], 3),
        "max": round(vals[-1], 3),
    }


def _rate(completed: int, failed: int) -> Optional[float]:
    finished = completed + failed
    if finished <= 0:
        return None
    return round(completed / finished * 100.0, 2)


def _summarize(jobs: list[dict]) -> dict:
    """Headline numbers for a list of normalized job dicts."""
    counts = Counter(j["status"] for j in jobs)
    completed = counts.get("completed", 0)
    failed = counts.get("failed", 0)
    run_all = [j["exec"] for j in jobs if j["exec"] is not None]
    run_ok = [j["exec"] for j in jobs if j["status"] == "completed" and j["exec"] is not None]
    rt = _runtime_stats(run_ok)
    turnaround = []
    overhead = []
    for j in jobs:
        if j["status"] in ("completed", "failed") and j["created"] and j["updated"]:
            wall = (j["updated"] - j["created"]).total_seconds()
            if wall >= 0:
                turnaround.append(wall)
                if j["exec"] is not None:
                    overhead.append(max(0.0, wall - j["exec"]))
    days_active = {j["created"].date().isoformat() for j in jobs if j["created"]}
    return {
        "jobs": len(jobs),
        "completed": completed,
        "failed": failed,
        "cancelled": counts.get("cancelled", 0),
        "active": counts.get("active", 0),
        "stalled": counts.get("stalled", 0),
        "other": counts.get("other", 0),
        "success_rate": _rate(completed, failed),
        "compute_seconds": round(float(sum(run_all)), 3) if run_all else 0.0,
        "runtime": rt,
        "avg_turnaround": round(sum(turnaround) / len(turnaround), 3) if turnaround else None,
        "avg_overhead": round(sum(overhead) / len(overhead), 3) if overhead else None,
        "output_bytes": int(sum(j["out"] for j in jobs)),
        "active_days": len(days_active),
        "models_used": len({j["model"] for j in jobs}),
        "projects_used": len({j["project_id"] for j in jobs if j["project_id"] is not None}),
    }


def _normalize_job(row: Any, now: datetime, resolve_model: Callable[[str], tuple[str, str]]) -> dict:
    created = _parse_ts(row["created_at"])
    updated = _parse_ts(row["updated_at"]) if "updated_at" in _keys(row) else None
    model_key, model_name = resolve_model(row["model"] if "model" in _keys(row) else None)
    out = _num(row["output_file_size"]) if "output_file_size" in _keys(row) else None
    exec_time = _num(row["execution_time"])
    return {
        "id": row["id"] if "id" in _keys(row) else None,
        "job_id": row["job_id"] if "job_id" in _keys(row) else None,
        "name": (row["name"] if "name" in _keys(row) else None) or "",
        "model": model_key,
        "model_name": model_name,
        "status": _status_class(row["status"], created, now),
        "raw_status": str(row["status"] or ""),
        "message": (row["message"] if "message" in _keys(row) else None) or "",
        "exec": exec_time if (exec_time is not None and exec_time >= 0) else None,
        "out": int(out) if (out is not None and out > 0) else 0,
        "project_id": row["project_id"] if "project_id" in _keys(row) else None,
        "project_name": (row["project_name"] if "project_name" in _keys(row) else None) or "",
        "created": created,
        "updated": updated,
    }


def _keys(row: Any):
    try:
        return row.keys()
    except AttributeError:
        return ()


def _delta(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    """Percent change cur vs prev (None when it can't be expressed)."""
    if cur is None or prev is None:
        return None
    if prev == 0:
        return None if cur == 0 else 100.0
    return round((cur - prev) / abs(prev) * 100.0, 1)


def build_usage_detail(
    db: Any,
    user_id: int,
    days: int,
    resolve_model: Callable[[str], tuple[str, str]],
    now: Optional[datetime] = None,
) -> dict:
    """Assemble the full detailed-usage payload for ``user_id``."""
    now = now or datetime.utcnow()
    days = days if days in ALLOWED_DAYS else 30
    fmt = "%Y-%m-%d %H:%M:%S"
    start = None if days == 0 else now - timedelta(days=days)
    prev_start = None if days == 0 else now - timedelta(days=days * 2)

    def _q(sql: str, params: tuple) -> list:
        return list(db.execute(sql, params).fetchall() or [])

    # ---- jobs in window ---------------------------------------------------
    job_sql = (
        "SELECT j.id, j.job_id, j.name, j.model, j.status, j.message, j.execution_time, "
        "j.output_file_size, j.project_id, j.created_at, j.updated_at, p.name AS project_name "
        "FROM jobs j LEFT JOIN projects p ON p.id = j.project_id "
        "WHERE j.creator_id = %s"
    )
    params: list[Any] = [user_id]
    if start is not None:
        job_sql += " AND j.created_at >= %s"
        params.append(start.strftime(fmt))
    job_sql += " ORDER BY j.created_at DESC, j.id DESC LIMIT %s"
    params.append(MAX_JOB_ROWS + 1)
    rows = _q(job_sql, tuple(params))
    truncated = len(rows) > MAX_JOB_ROWS
    rows = rows[:MAX_JOB_ROWS]
    jobs = [_normalize_job(r, now, resolve_model) for r in rows]
    jobs.sort(key=lambda j: (j["created"] or datetime.min, j["id"] or 0))  # ascending

    # ---- previous period (for deltas) ------------------------------------
    previous = None
    if start is not None:
        prev_rows = _q(
            "SELECT status, model, execution_time, output_file_size, project_id, created_at, updated_at "
            "FROM jobs WHERE creator_id = %s AND created_at >= %s AND created_at < %s LIMIT %s",
            (user_id, prev_start.strftime(fmt), start.strftime(fmt), MAX_JOB_ROWS),
        )
        prev_jobs = [_normalize_job(r, now, resolve_model) for r in prev_rows]
        previous = _summarize(prev_jobs)

    summary = _summarize(jobs)

    # ---- usage_analytics events ------------------------------------------
    ev_sql = "SELECT event_type, storage_delta, compute_time, created_at FROM usage_analytics WHERE user_id = %s"
    ev_params: list[Any] = [user_id]
    if start is not None:
        ev_sql += " AND created_at >= %s"
        ev_params.append(start.strftime(fmt))
    ev_sql += " ORDER BY created_at DESC LIMIT %s"
    ev_params.append(MAX_EVENT_ROWS)
    try:
        ev_rows = _q(ev_sql, tuple(ev_params))
    except Exception:  # noqa: BLE001 - table may be missing in minimal schemas
        ev_rows = []
    ev_counter: Counter = Counter()
    ev_storage: defaultdict = defaultdict(int)
    uploads: list[list[int]] = []
    upload_bytes = 0
    for r in ev_rows:
        et = str(r["event_type"] or "unknown")
        ev_counter[et] += 1
        delta = int(_num(r["storage_delta"]) or 0)
        ev_storage[et] += delta
        if et == "file_uploaded":
            ts = _epoch(_parse_ts(r["created_at"]))
            if ts is not None:
                uploads.append([ts, max(delta, 0)])
                upload_bytes += max(delta, 0)
    event_types = [
        {"event_type": k, "count": v, "storage_delta": ev_storage[k]}
        for k, v in ev_counter.most_common()
    ]
    summary["events"] = sum(ev_counter.values())
    summary["uploads"] = len(uploads)
    summary["upload_bytes"] = upload_bytes
    if previous is not None:
        try:
            pe = _q(
                "SELECT COUNT(*) AS n FROM usage_analytics WHERE user_id = %s AND created_at >= %s AND created_at < %s",
                (user_id, prev_start.strftime(fmt), start.strftime(fmt)),
            )
            previous["events"] = int(pe[0]["n"]) if pe else 0
        except Exception:  # noqa: BLE001
            previous["events"] = None

    # ---- storage ----------------------------------------------------------
    storage = {"used": None, "quota": None}
    try:
        u = _q("SELECT storage_used, storage_quota FROM users WHERE id = %s", (user_id,))
        if u:
            storage = {"used": _num(u[0]["storage_used"]), "quota": _num(u[0]["storage_quota"])}
    except Exception:  # noqa: BLE001
        pass

    # ---- per model --------------------------------------------------------
    by_model_jobs: defaultdict = defaultdict(list)
    for j in jobs:
        by_model_jobs[j["model"]].append(j)
    models: list[dict] = []
    for key, mj in by_model_jobs.items():
        s = _summarize(mj)
        fail_cats = Counter(error_category(j["message"])[1] for j in mj if j["status"] == "failed")
        last = max((j["created"] for j in mj if j["created"]), default=None)
        first = min((j["created"] for j in mj if j["created"]), default=None)
        models.append({
            "key": key,
            "name": mj[0]["model_name"],
            "jobs": s["jobs"],
            "completed": s["completed"],
            "failed": s["failed"],
            "cancelled": s["cancelled"],
            "active": s["active"] + s["stalled"],
            "success_rate": s["success_rate"],
            "compute_seconds": s["compute_seconds"],
            "runtime": s["runtime"],
            "output_bytes": s["output_bytes"],
            "avg_output_bytes": int(s["output_bytes"] / s["completed"]) if s["completed"] else 0,
            "avg_turnaround": s["avg_turnaround"],
            "first_used": _epoch(first),
            "last_used": _epoch(last),
            "top_failure": fail_cats.most_common(1)[0][0] if fail_cats else None,
            "projects": len({j["project_id"] for j in mj if j["project_id"] is not None}),
        })
    models.sort(key=lambda m: (m["jobs"], m["compute_seconds"]), reverse=True)
    model_index = {m["key"]: i for i, m in enumerate(models)}

    # ---- per project ------------------------------------------------------
    by_project_jobs: defaultdict = defaultdict(list)
    for j in jobs:
        by_project_jobs[j["project_id"]].append(j)
    projects: list[dict] = []
    for pid, pj in by_project_jobs.items():
        s = _summarize(pj)
        last = max((j["created"] for j in pj if j["created"]), default=None)
        projects.append({
            "id": pid,
            "name": next((j["project_name"] for j in pj if j["project_name"]), None) or ("Project #%s" % pid if pid is not None else "No project"),
            "jobs": s["jobs"],
            "completed": s["completed"],
            "failed": s["failed"],
            "success_rate": s["success_rate"],
            "compute_seconds": s["compute_seconds"],
            "output_bytes": s["output_bytes"],
            "models": s["models_used"],
            "last_activity": _epoch(last),
        })
    projects.sort(key=lambda p: (p["jobs"], p["compute_seconds"]), reverse=True)
    project_index = {p["id"]: i for i, p in enumerate(projects)}

    # ---- failures ---------------------------------------------------------
    failed_jobs = [j for j in jobs if j["status"] == "failed"]
    cat_counter: Counter = Counter()
    cat_models: defaultdict = defaultdict(Counter)
    cat_labels: dict[str, str] = {}
    msg_counter: Counter = Counter()
    msg_models: defaultdict = defaultdict(Counter)
    msg_last: dict[str, datetime] = {}
    msg_cat: dict[str, str] = {}
    for j in failed_jobs:
        ck, cl = error_category(j["message"])
        cat_counter[ck] += 1
        cat_labels[ck] = cl
        cat_models[ck][j["model_name"]] += 1
        nm = normalize_error(j["message"])
        msg_counter[nm] += 1
        msg_models[nm][j["model_name"]] += 1
        msg_cat[nm] = cl
        if j["created"] and (nm not in msg_last or j["created"] > msg_last[nm]):
            msg_last[nm] = j["created"]
    errors = {
        "total": len(failed_jobs),
        "categories": [
            {
                "key": k,
                "label": cat_labels[k],
                "count": c,
                "models": [{"name": n, "count": cnt} for n, cnt in cat_models[k].most_common(4)],
            }
            for k, c in cat_counter.most_common()
        ],
        "top_messages": [
            {
                "message": m,
                "category": msg_cat[m],
                "count": c,
                "models": [n for n, _ in msg_models[m].most_common(3)],
                "last_seen": _epoch(msg_last.get(m)),
            }
            for m, c in msg_counter.most_common(TOP_ERROR_MESSAGES)
        ],
    }

    # ---- runtime histogram (completed jobs) -------------------------------
    hist = [0] * len(RUNTIME_BUCKETS)
    for j in jobs:
        if j["status"] == "completed" and j["exec"] is not None:
            for i, (_, upper) in enumerate(RUNTIME_BUCKETS):
                if j["exec"] < upper:
                    hist[i] += 1
                    break
    runtime_histogram = [{"label": lbl, "count": hist[i]} for i, (lbl, _) in enumerate(RUNTIME_BUCKETS)]

    # ---- compact timeline rows for client-side bucketing ------------------
    status_index = {s: i for i, s in enumerate(STATUS_ORDER)}
    timeline = []
    for j in jobs:
        ts = _epoch(j["created"])
        if ts is None:
            continue
        timeline.append([
            ts,
            status_index.get(j["status"], status_index["other"]),
            model_index.get(j["model"], -1),
            round(j["exec"], 2) if j["exec"] is not None else None,
            j["out"],
            project_index.get(j["project_id"], -1),
        ])

    def _job_card(j: dict) -> dict:
        return {
            "job_id": j["job_id"],
            "name": j["name"],
            "model": j["model"],
            "model_name": j["model_name"],
            "status": j["status"],
            "exec": round(j["exec"], 2) if j["exec"] is not None else None,
            "out": j["out"],
            "project": j["project_name"],
            "created": _epoch(j["created"]),
            "message": (str(j["message"]).strip()[:240] if j["status"] in ("failed", "cancelled") else ""),
        }

    recent = [_job_card(j) for j in sorted(jobs, key=lambda x: (x["created"] or datetime.min, x["id"] or 0), reverse=True)[:RECENT_JOBS]]
    slowest = [
        _job_card(j)
        for j in sorted((j for j in jobs if j["exec"] is not None), key=lambda x: x["exec"], reverse=True)[:SLOWEST_JOBS]
    ]

    deltas = None
    if previous is not None:
        deltas = {
            "jobs": _delta(summary["jobs"], previous["jobs"]),
            "success_rate_pts": (
                round(summary["success_rate"] - previous["success_rate"], 1)
                if summary["success_rate"] is not None and previous["success_rate"] is not None
                else None
            ),
            "compute_seconds": _delta(summary["compute_seconds"], previous["compute_seconds"]),
            "avg_runtime": _delta(summary["runtime"]["avg"], previous["runtime"]["avg"]),
            "output_bytes": _delta(summary["output_bytes"], previous["output_bytes"]),
            "events": _delta(summary["events"], previous.get("events")),
            "failed": _delta(summary["failed"], previous["failed"]),
        }

    return {
        "status": "success",
        "generated_at": _epoch(now),
        "range": {
            "days": days,
            "start": _epoch(start),
            "end": _epoch(now),
            "prev_start": _epoch(prev_start),
        },
        "truncated": truncated,
        "summary": summary,
        "previous": previous,
        "deltas": deltas,
        "statuses": STATUS_ORDER,
        "models": models,
        "projects": projects,
        "errors": errors,
        "runtime_histogram": runtime_histogram,
        "event_types": event_types,
        "storage": storage,
        "uploads": uploads[:5000],
        "jobs": timeline,
        "recent_jobs": recent,
        "slowest_jobs": slowest,
    }
