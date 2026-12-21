"""Phase 5 — Pandora Intelligence engine: persistent project memory, summaries,
cross-experiment comparisons, statistical analysis assistant, chart generation,
data-quality & contradiction detection, reproducibility checks, research reports,
and unified activity/approval history.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from datetime import datetime, timezone
from uuid import uuid4

from production.encryption_util import decrypt, encrypt
from . import research, workbenches

MEMORY_KINDS = (
    "finding",
    "claim",
    "protocol_note",
    "constraint",
    "preference",
    "entity_fact",
    "decision",
)
MEMORY_STATUSES = ("active", "verified", "disputed", "superseded", "archived")
CLAIM_STANCES = ("supports", "refutes", "inconclusive")

_FORMULA_ERRORS = {"#DIV/0!", "#CYCLE!", "#REF!", "#ERROR!", "#VALUE!", "#N/A"}
_POS_TERMS = {"increase", "increased", "increases", "upregulated", "elevated", "higher", "activates", "activated", "enhanced", "positive", "improved", "binds", "effective"}
_NEG_TERMS = {"decrease", "decreased", "decreases", "downregulated", "reduced", "lower", "inhibits", "inhibited", "suppressed", "negative", "impaired", "fails", "ineffective", "no effect"}
_STOPWORDS = {"the", "and", "for", "with", "that", "this", "from", "were", "have", "has", "been", "into", "than", "over", "under", "after", "before", "between", "within", "using", "across", "project", "sample", "samples", "experiment", "experiments", "result", "results", "data", "analysis"}


class IntelligenceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def access(db, user_id: int, project_id: int, *, write: bool = False) -> bool:
    try:
        return research.access(db, user_id, project_id, write=write)
    except research.ResearchError as exc:
        raise IntelligenceError(str(exc), exc.status) from exc


def _seal(value, key: str) -> bytes:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > 2 * 1024 * 1024:
        raise IntelligenceError("Payload exceeds the 2 MiB limit.", 413)
    data = encrypt(raw, aad=key.encode())
    if not data:
        raise IntelligenceError("Could not protect intelligence record.", 500)
    return data


def _open(value, key: str):
    raw = decrypt(bytes(value), aad=key.encode())
    if not raw:
        raise IntelligenceError("Unable to read encrypted intelligence record.", 500)
    return json.loads(raw)


def _text(data, key, limit, required=False):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise IntelligenceError(f"Invalid {key}. Use up to {limit} characters.")
    return value.strip()


def _valid_project_refs(db, project_id: int) -> tuple[set[str], dict[str, int]]:
    valid = {item["ref"] for item in research.resources(db, project_id)}
    revs: dict[str, int] = {}
    for item in research.records(db, project_id):
        key = f"{item['kind']}:{item['id']}"
        valid.add(key)
        revs[key] = item["revision"]
    for item in workbenches.list_records(db, project_id):
        key = f"workbench:{item['id']}"
        valid.add(key)
        revs[key] = item["revision"]
    return valid, revs


# ---------------------------------------------------------------------------
# 1. Persistent Project-Level Scientific Memory & Evidence-Linked Claims
# ---------------------------------------------------------------------------
_MEM_FIELDS = """SELECT m.id, m.memory_id, m.revision, m.kind, m.status, m.created_at, m.details, u.username
                 FROM pandora_memory m LEFT JOIN users u ON u.id=m.author_id
                 WHERE m.project_id=%s"""


def _mem_summary(row) -> dict:
    return dict(
        _open(row["details"], row["id"]),
        id=row["memory_id"],
        revision=row["revision"],
        kind=row["kind"],
        status=row["status"],
        author=row["username"],
        saved=str(row["created_at"]),
    )


def list_memory(
    db,
    project_id: int,
    *,
    kind: str | None = None,
    status: str | None = None,
    query: str = "",
) -> list[dict]:
    params: list = [project_id]
    extra = ""
    if kind:
        if kind not in MEMORY_KINDS:
            raise IntelligenceError("Unknown memory kind.")
        extra += " AND m.kind=%s"
        params.append(kind)
    if status:
        if status not in MEMORY_STATUSES:
            raise IntelligenceError("Unknown memory status.")
        extra += " AND m.status=%s"
        params.append(status)
    rows = db.execute(
        _MEM_FIELDS
        + extra
        + """
        AND NOT EXISTS (
            SELECT 1 FROM pandora_memory newer
            WHERE newer.project_id=m.project_id
              AND newer.memory_id=m.memory_id
              AND newer.revision>m.revision
        )
        ORDER BY m.created_at DESC, m.id""",
        tuple(params),
    ).fetchall()
    items = [_mem_summary(r) for r in rows]
    q = str(query or "").strip().casefold()
    if q:
        items = [
            it
            for it in items
            if q
            in " ".join(
                [
                    it["id"],
                    it.get("title", ""),
                    it.get("content", ""),
                    it.get("claim", ""),
                    it.get("stance", ""),
                    " ".join(it.get("tags", [])),
                    " ".join(it.get("links", [])),
                ]
            ).casefold()
        ]
    return items


def memory_history(db, project_id: int, memory_id: str) -> list[dict]:
    rows = db.execute(
        _MEM_FIELDS + " AND m.memory_id=%s ORDER BY m.revision DESC",
        (project_id, memory_id),
    ).fetchall()
    if not rows:
        raise IntelligenceError("Memory entry not found.", 404)
    return [_mem_summary(r) for r in rows]


def save_memory(
    db,
    user_id: int,
    project_id: int,
    data: dict,
    memory_id: str | None = None,
) -> dict:
    """Append an encrypted revision to pandora_memory without committing."""
    access(db, user_id, project_id, write=True)
    if not isinstance(data, dict):
        raise IntelligenceError("Expected a JSON memory record.")
    kind = _text(data, "kind", 24, True)
    if kind not in MEMORY_KINDS:
        raise IntelligenceError(f"Unknown memory kind. Choose from {', '.join(MEMORY_KINDS)}.")
    status = data.get("status", "active")
    if status not in MEMORY_STATUSES:
        raise IntelligenceError("Invalid memory status.")

    revision = 1
    if memory_id is not None:
        previous = memory_history(db, project_id, memory_id)[0]
        if previous["kind"] != kind:
            raise IntelligenceError("Memory kind is immutable across revisions.")
        if data.get("revision") != previous["revision"]:
            raise IntelligenceError("Another change was saved. Refresh before editing.", 409)
        revision = previous["revision"] + 1
    else:
        memory_id = uuid4().hex

    title = _text(data, "title", 180, True)
    content = _text(data, "content", 6000)
    claim = _text(data, "claim", 500)
    stance = data.get("stance") or ("supports" if kind == "claim" else "")
    if stance and stance not in CLAIM_STANCES:
        raise IntelligenceError("Stance must be supports, refutes, or inconclusive.")

    confidence = data.get("confidence")
    if confidence is not None and confidence != "":
        try:
            confidence = float(confidence)
        except (TypeError, ValueError) as exc:
            raise IntelligenceError("Confidence must be a number between 0 and 1.") from exc
        if not (0.0 <= confidence <= 1.0):
            raise IntelligenceError("Confidence must be between 0 and 1.")
    else:
        confidence = None

    raw_tags = data.get("tags", [])
    if not isinstance(raw_tags, list) or len(raw_tags) > 25 or not all(isinstance(t, str) for t in raw_tags):
        raise IntelligenceError("Provide up to 25 short tags.")
    tags = list(dict.fromkeys(t.strip()[:48] for t in raw_tags if t.strip()))

    links = data.get("links", [])
    if not isinstance(links, list) or len(links) > 100 or not all(isinstance(k, str) for k in links):
        raise IntelligenceError("Use up to 100 project references.")
    links = list(dict.fromkeys(links))
    linked_revisions: dict[str, int] = {}
    if links:
        valid, revs = _valid_project_refs(db, project_id)
        if not set(links) <= valid:
            raise IntelligenceError("Unknown or unavailable reference in this project.")
        for ref in links:
            if ref in revs:
                linked_revisions[ref] = revs[ref]

    details = {
        "title": title,
        "content": content,
        "claim": claim or (title if kind == "claim" else ""),
        "stance": stance,
        "confidence": confidence,
        "tags": tags,
        "links": links,
        "linked_revisions": linked_revisions,
    }
    key = uuid4().hex
    res = db.execute(
        """INSERT INTO pandora_memory
           (id, project_id, memory_id, revision, kind, status, author_id, details)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT(project_id, memory_id, revision) DO NOTHING RETURNING id""",
        (key, project_id, memory_id, revision, kind, status, user_id, _seal(details, key)),
    ).fetchone()
    if not res:
        raise IntelligenceError("Another change was saved. Refresh before editing.", 409)
    saved = memory_history(db, project_id, memory_id)[0]
    record_activity(
        db,
        project_id,
        category="claim" if kind == "claim" else "memory",
        action="memory_save",
        status="saved",
        actor_id=user_id,
        details={"memory_id": memory_id, "revision": revision, "kind": kind, "title": title},
    )
    return saved


# ---------------------------------------------------------------------------
# 2. Unified Activity and Approval History
# ---------------------------------------------------------------------------
def record_activity(
    db,
    project_id: int,
    *,
    category: str,
    action: str,
    status: str = "recorded",
    actor_id: int | None = None,
    details: dict | None = None,
) -> str:
    """Append an encrypted activity/approval event without committing."""
    key = uuid4().hex
    payload = details if isinstance(details, dict) else {}
    db.execute(
        """INSERT INTO pandora_activity
           (id, project_id, category, action, status, actor_id, details)
           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
        (
            key,
            project_id,
            str(category)[:32],
            str(action)[:64],
            str(status)[:32],
            actor_id,
            _seal(payload, key),
        ),
    )
    return key


def unified_activity_history(
    db,
    project_id: int,
    *,
    category: str | None = None,
    limit: int = 80,
) -> list[dict]:
    """Merge pandora_activity, research_records, workbench_records, and pandora_memory into one audit stream."""
    cap = max(1, min(int(limit or 80), 250))
    events: list[dict] = []

    if not category or category in ("memory", "claim", "approval", "intelligence", "workbench", "registry"):
        act_rows = db.execute(
            """SELECT a.id, a.category, a.action, a.status, a.created_at, a.details, u.username
               FROM pandora_activity a LEFT JOIN users u ON u.id=a.actor_id
               WHERE a.project_id=%s
               ORDER BY a.created_at DESC LIMIT %s""",
            (project_id, cap),
        ).fetchall()
        for r in act_rows:
            if category and r["category"] != category:
                continue
            d = _open(r["details"], r["id"])
            events.append(
                {
                    "id": r["id"],
                    "category": r["category"],
                    "action": r["action"],
                    "status": r["status"],
                    "actor": r["username"] or "Pandora",
                    "timestamp": str(r["created_at"]),
                    "title": d.get("title") or d.get("tool") or r["action"],
                    "details": d,
                }
            )

    if not category or category == "registry":
        reg_rows = db.execute(
            """SELECT r.id, r.record_id, r.kind, r.revision, r.created_at, r.details, u.username
               FROM research_records r LEFT JOIN users u ON u.id=r.author_id
               WHERE r.project_id=%s ORDER BY r.created_at DESC LIMIT %s""",
            (project_id, cap),
        ).fetchall()
        for r in reg_rows:
            d = research._open(r["details"], r["id"])
            events.append(
                {
                    "id": "reg:" + r["id"],
                    "category": "registry",
                    "action": f"{r['kind']}_rev_{r['revision']}",
                    "status": d.get("state", "saved"),
                    "actor": r["username"] or "Unknown",
                    "timestamp": str(r["created_at"]),
                    "title": f"{d.get('title', r['record_id'])} (rev {r['revision']})",
                    "details": {"record_id": r["record_id"], "kind": r["kind"], "revision": r["revision"]},
                }
            )

    if not category or category == "workbench":
        wb_rows = db.execute(
            """SELECT w.id, w.record_id, w.workbench, w.revision, w.created_at, w.details, u.username
               FROM workbench_records w LEFT JOIN users u ON u.id=w.author_id
               WHERE w.project_id=%s ORDER BY w.created_at DESC LIMIT %s""",
            (project_id, cap),
        ).fetchall()
        for r in wb_rows:
            d = workbenches._open(r["details"], r["id"])
            events.append(
                {
                    "id": "wb:" + r["id"],
                    "category": "workbench",
                    "action": f"{r['workbench']}_rev_{r['revision']}",
                    "status": d.get("state", "Draft"),
                    "actor": r["username"] or "Unknown",
                    "timestamp": str(r["created_at"]),
                    "title": f"{d.get('title', r['record_id'])} · {r['workbench']} (rev {r['revision']})",
                    "details": {"record_id": r["record_id"], "workbench": r["workbench"], "revision": r["revision"]},
                }
            )

    events.sort(key=lambda e: e["timestamp"], reverse=True)
    return events[:cap]


# ---------------------------------------------------------------------------
# 3. Tabular Extraction & Statistical Analysis Assistant
# ---------------------------------------------------------------------------
def _parse_float(val) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(val) else None
    s = str(val).strip()
    if not s or s.startswith("=") or "_" in s:
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _extract_table(db, project_id: int, record_id: str) -> tuple[str, list[str], list[dict]]:
    """Load rows as list[dict] from either a saved research analysis or a workbench record."""
    try:
        item = research.history(db, project_id, record_id)[0]
        if item["kind"] == "analysis":
            book = research.worksheet(db, project_id, record_id)
            raw = book.get("raw") or []
            width = len(raw[0]) if raw else 0
            cols = [
                (book["columns"][i] if i < len(book.get("columns", [])) and book["columns"][i] else f"Col {i + 1}")
                for i in range(width)
            ]
            rows = [{cols[i]: row[i] for i in range(width)} for row in raw if any(str(c).strip() for c in row)]
            return item["title"], cols, rows
    except research.ResearchError:
        pass

    try:
        wb_item = workbenches.history(db, project_id, record_id)[0]
        payload = workbenches.get_payload(db, project_id, record_id)
        for key in ("rows", "proteins", "peaks", "compounds", "variants", "features", "rois", "gates"):
            candidate = payload.get(key)
            if isinstance(candidate, list) and candidate and isinstance(candidate[0], dict):
                cols = list(dict.fromkeys(k for row in candidate for k in row.keys()))
                return wb_item["title"], cols, candidate
        raise IntelligenceError("This workbench record does not contain tabular rows.")
    except workbenches.WorkbenchError as exc:
        raise IntelligenceError("Record not found in saved analyses or workbenches.", 404) from exc


def _resolve_col(columns: list[str], spec) -> str:
    if isinstance(spec, int) and 1 <= spec <= len(columns):
        return columns[spec - 1]
    if isinstance(spec, str):
        if spec in columns:
            return spec
        if spec.isdigit() and 1 <= int(spec) <= len(columns):
            return columns[int(spec) - 1]
        lower = spec.strip().casefold()
        for c in columns:
            if c.casefold() == lower:
                return c
    raise IntelligenceError(f"Column '{spec}' not found. Available columns: {', '.join(columns[:20])}.")


def _descriptive(values: list[float]) -> dict:
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": None, "median": None, "sd": None, "min": None, "max": None, "ci95": None}
    mean = statistics.mean(values)
    med = statistics.median(values)
    sd = statistics.stdev(values) if n > 1 else None
    ordered = sorted(values)
    q1 = ordered[int(0.25 * (n - 1))]
    q3 = ordered[int(0.75 * (n - 1))]
    ci95 = None
    if n > 1 and sd is not None:
        try:
            from scipy import stats as sp_stats
            t_crit = float(sp_stats.t.ppf(0.975, df=n - 1))
        except Exception:
            t_crit = 1.96
        margin = t_crit * (sd / math.sqrt(n))
        ci95 = [round(mean - margin, 6), round(mean + margin, 6)]
    return {
        "n": n,
        "mean": round(mean, 6),
        "median": round(med, 6),
        "sd": round(sd, 6) if sd is not None else None,
        "iqr": round(q3 - q1, 6),
        "min": round(ordered[0], 6),
        "max": round(ordered[-1], 6),
        "ci95": ci95,
    }


def _welch_and_cohen(a: list[float], b: list[float]) -> dict:
    if len(a) < 2 or len(b) < 2:
        raise IntelligenceError("At least 2 numeric values per group are required for comparison.")
    mean_a, mean_b = statistics.mean(a), statistics.mean(b)
    var_a, var_b = statistics.variance(a), statistics.variance(b)
    pooled_sd = math.sqrt(((len(a) - 1) * var_a + (len(b) - 1) * var_b) / (len(a) + len(b) - 2))
    cohens_d = (mean_b - mean_a) / pooled_sd if pooled_sd > 0 else 0.0
    try:
        from scipy import stats as sp_stats
        res = sp_stats.ttest_ind(a, b, equal_var=False)
        t_stat = float(res.statistic) if math.isfinite(res.statistic) else 0.0
        p_val = float(res.pvalue) if math.isfinite(res.pvalue) else 1.0
    except Exception:
        se = math.sqrt(var_a / len(a) + var_b / len(b))
        t_stat = (mean_a - mean_b) / se if se > 0 else 0.0
        p_val = math.erfc(abs(t_stat) / math.sqrt(2))
    return {
        "group_a_n": len(a),
        "group_b_n": len(b),
        "group_a_mean": round(mean_a, 6),
        "group_b_mean": round(mean_b, 6),
        "mean_diff": round(mean_b - mean_a, 6),
        "pct_change": round(((mean_b - mean_a) / abs(mean_a)) * 100.0, 2) if abs(mean_a) > 1e-12 else None,
        "t_statistic": round(t_stat, 6),
        "p_value": round(p_val, 8),
        "cohens_d": round(cohens_d, 4),
        "significant_0_05": bool(p_val < 0.05),
    }


def statistical_assistant(
    db,
    project_id: int,
    *,
    record_id: str,
    test_type: str = "descriptive",
    column=None,
    group_column=None,
    second_column=None,
    second_record_id: str | None = None,
) -> dict:
    title, columns, rows = _extract_table(db, project_id, record_id)
    if column is None or str(column).strip().lower() in ("", "auto"):
        col_name = next((c for c in columns if any(_parse_float(r.get(c)) is not None for r in rows)), columns[0] if columns else "1")
    else:
        col_name = _resolve_col(columns, column)
    test_key = str(test_type or "descriptive").lower().strip()

    if test_key == "descriptive":
        vals = [v for r in rows if (v := _parse_float(r.get(col_name))) is not None]
        stats = _descriptive(vals)
        normality = None
        if 3 <= len(vals) <= 5000:
            try:
                from scipy import stats as sp_stats
                w_stat, p_val = sp_stats.shapiro(vals)
                normality = {"test": "Shapiro-Wilk", "W": round(float(w_stat), 5), "p_value": round(float(p_val), 6), "normal_at_0_05": bool(p_val >= 0.05)}
            except Exception:
                pass
        interp = f"Column '{col_name}' in '{title}' has n={stats['n']}, mean={stats['mean']}, median={stats['median']}, SD={stats['sd']}."
        if normality:
            interp += f" Shapiro-Wilk p={normality['p_value']} ({'consistent with normality' if normality['normal_at_0_05'] else 'skewed/non-normal; consider nonparametric tests'})."
        return {"test": "descriptive", "title": title, "column": col_name, "statistics": stats, "normality": normality, "interpretation": interp}

    if test_key in ("ttest", "mannwhitney", "anova"):
        groups: dict[str, list[float]] = {}
        if second_record_id:
            t2, c2, r2 = _extract_table(db, project_id, second_record_id)
            col2 = _resolve_col(c2, second_column or col_name)
            groups[title] = [v for r in rows if (v := _parse_float(r.get(col_name))) is not None]
            groups[t2] = [v for r in r2 if (v := _parse_float(r.get(col2))) is not None]
        elif group_column is not None:
            gcol = _resolve_col(columns, group_column)
            for r in rows:
                v = _parse_float(r.get(col_name))
                g = str(r.get(gcol, "")).strip()
                if v is not None and g:
                    groups.setdefault(g, []).append(v)
        elif second_column is not None:
            col2 = _resolve_col(columns, second_column)
            groups[col_name] = [v for r in rows if (v := _parse_float(r.get(col_name))) is not None]
            groups[col2] = [v for r in rows if (v := _parse_float(r.get(col2))) is not None]
        else:
            raise IntelligenceError("Provide group_column, second_column, or second_record_id for group comparison.")

        names = list(groups.keys())
        if len(names) < 2:
            raise IntelligenceError("Need at least two non-empty groups.")

        if test_key == "ttest":
            res = _welch_and_cohen(groups[names[0]], groups[names[1]])
            res["groups"] = names[:2]
            interp = (
                f"Welch's t-test comparing {names[0]} (mean={res['group_a_mean']}) vs {names[1]} "
                f"(mean={res['group_b_mean']}): t={res['t_statistic']}, p={res['p_value']}, Cohen's d={res['cohens_d']} "
                f"({'statistically significant at alpha=0.05' if res['significant_0_05'] else 'not statistically significant at alpha=0.05'})."
            )
            return {"test": "ttest", "title": title, "column": col_name, "result": res, "interpretation": interp}

        if test_key == "mannwhitney":
            a, b = groups[names[0]], groups[names[1]]
            if not a or not b:
                raise IntelligenceError("Both groups must have numeric values.")
            from scipy import stats as sp_stats
            u_stat, p_val = sp_stats.mannwhitneyu(a, b, alternative="two-sided")
            res = {
                "groups": names[:2],
                "u_statistic": round(float(u_stat), 6),
                "p_value": round(float(p_val), 8),
                "median_a": round(statistics.median(a), 6),
                "median_b": round(statistics.median(b), 6),
                "significant_0_05": bool(p_val < 0.05),
            }
            interp = f"Mann-Whitney U test ({names[0]} vs {names[1]}): U={res['u_statistic']}, p={res['p_value']}."
            return {"test": "mannwhitney", "title": title, "column": col_name, "result": res, "interpretation": interp}

        # one-way ANOVA
        series = [groups[k] for k in names if len(groups[k]) >= 2]
        if len(series) < 2:
            raise IntelligenceError("ANOVA requires at least 2 groups with >= 2 values each.")
        from scipy import stats as sp_stats
        f_stat, p_val = sp_stats.f_oneway(*series)
        all_vals = [v for s in series for v in s]
        grand = statistics.mean(all_vals)
        ss_between = sum(len(s) * (statistics.mean(s) - grand) ** 2 for s in series)
        ss_total = sum((v - grand) ** 2 for v in all_vals)
        eta_sq = ss_between / ss_total if ss_total > 0 else 0.0
        res = {
            "groups": {k: _descriptive(groups[k]) for k in names},
            "f_statistic": round(float(f_stat), 6) if math.isfinite(f_stat) else 0.0,
            "p_value": round(float(p_val), 8) if math.isfinite(p_val) else 1.0,
            "eta_squared": round(eta_sq, 4),
            "significant_0_05": bool(p_val < 0.05),
        }
        interp = f"One-way ANOVA across {len(series)} groups: F={res['f_statistic']}, p={res['p_value']}, eta^2={res['eta_squared']}."
        return {"test": "anova", "title": title, "column": col_name, "result": res, "interpretation": interp}

    if test_key == "correlation":
        if second_column is None:
            raise IntelligenceError("Provide second_column for correlation analysis.")
        col2 = _resolve_col(columns, second_column)
        pairs = []
        for r in rows:
            x, y = _parse_float(r.get(col_name)), _parse_float(r.get(col2))
            if x is not None and y is not None:
                pairs.append((x, y))
        if len(pairs) < 3:
            raise IntelligenceError("Need at least 3 paired numeric rows for correlation.")
        xs = [p[0] for p in pairs]
        ys = [p[1] for p in pairs]
        from scipy import stats as sp_stats
        pr, pp = sp_stats.pearsonr(xs, ys)
        sr, sp = sp_stats.spearmanr(xs, ys)
        lr = sp_stats.linregress(xs, ys)
        res = {
            "n": len(pairs),
            "pearson_r": round(float(pr), 6),
            "pearson_p": round(float(pp), 8),
            "spearman_rho": round(float(sr), 6),
            "spearman_p": round(float(sp), 8),
            "slope": round(float(lr.slope), 6),
            "intercept": round(float(lr.intercept), 6),
            "r_squared": round(float(lr.rvalue ** 2), 6),
        }
        interp = f"Correlation between '{col_name}' and '{col2}' (n={len(pairs)}): Pearson r={res['pearson_r']} (p={res['pearson_p']}), R^2={res['r_squared']}."
        return {"test": "correlation", "title": title, "columns": [col_name, col2], "result": res, "interpretation": interp}

    raise IntelligenceError("Unsupported test_type. Choose descriptive, ttest, mannwhitney, anova, or correlation.")


# ---------------------------------------------------------------------------
# 4. Automatic Experiment Summaries & Cross-Experiment Comparison
# ---------------------------------------------------------------------------
def summarize_experiments(db, project_id: int, experiment_id: str | None = None) -> dict:
    all_records = research.records(db, project_id)
    wb_records = workbenches.list_records(db, project_id)
    memories = list_memory(db, project_id)
    by_ref = {f"{r['kind']}:{r['id']}": r for r in all_records}
    experiments = [r for r in all_records if r["kind"] == "experiment" and (not experiment_id or r["id"] == experiment_id)]
    if experiment_id and not experiments:
        raise IntelligenceError("Experiment not found.", 404)

    summaries = []
    for exp in experiments:
        exp_ref = f"experiment:{exp['id']}"
        linked_samples = [by_ref[ref] for ref in exp.get("links", []) if ref.startswith("sample:") and ref in by_ref]
        linked_analyses = [r for r in all_records if r["kind"] == "analysis" and exp_ref in r.get("links", [])]
        linked_wb = [w for w in wb_records if exp_ref in w.get("links", [])]
        linked_mem = [m for m in memories if exp_ref in m.get("links", [])]
        summaries.append(
            {
                "id": exp["id"],
                "title": exp["title"],
                "state": exp["state"],
                "revision": exp["revision"],
                "objective": exp.get("label", ""),
                "author": exp.get("author"),
                "saved": exp.get("saved"),
                "sample_count": len(linked_samples),
                "samples": [{"id": s["id"], "title": s["title"], "state": s["state"]} for s in linked_samples[:10]],
                "analysis_count": len(linked_analyses),
                "analyses": [{"id": a["id"], "title": a["title"], "rows": a.get("rows", 0)} for a in linked_analyses[:10]],
                "workbench_count": len(linked_wb),
                "workbenches": [{"id": w["id"], "workbench": w["workbench"], "title": w["title"]} for w in linked_wb[:10]],
                "memory_count": len(linked_mem),
                "summary_text": (
                    f"{exp['title']} ({exp['state']}, rev {exp['revision']}): "
                    f"{len(linked_samples)} sample(s), {len(linked_analyses)} saved analysis snapshot(s), "
                    f"{len(linked_wb)} workbench record(s), {len(linked_mem)} memory/claim entry(ies)."
                ),
            }
        )
    return {"count": len(summaries), "experiments": summaries}


def compare_experiments(db, project_id: int, record_ids: list[str], column=1) -> dict:
    if not isinstance(record_ids, list) or len(record_ids) < 2:
        raise IntelligenceError("Provide at least two experiment or analysis IDs to compare.")
    all_records = {r["id"]: r for r in research.records(db, project_id)}
    items = [all_records[rid] for rid in record_ids if rid in all_records]
    if len(items) < 2:
        raise IntelligenceError("At least two matching project records are required.", 404)

    link_sets = [set(it.get("links", [])) for it in items]
    shared_links = sorted(set.intersection(*link_sets)) if link_sets else []
    comparison = {
        "records": [
            {
                "id": it["id"],
                "kind": it["kind"],
                "title": it["title"],
                "state": it["state"],
                "revision": it["revision"],
                "link_count": len(it.get("links", [])),
            }
            for it in items
        ],
        "shared_links": shared_links,
        "unique_links": {
            it["id"]: sorted(set(it.get("links", [])) - set(shared_links))
            for it in items
        },
        "numeric_comparison": None,
    }

    # If the compared records are analyses (or have linked analyses), compare numeric columns
    analysis_ids = []
    for it in items[:2]:
        if it["kind"] == "analysis":
            analysis_ids.append(it["id"])
        else:
            exp_ref = f"experiment:{it['id']}"
            linked = [r["id"] for r in all_records.values() if r["kind"] == "analysis" and exp_ref in r.get("links", [])]
            if linked:
                analysis_ids.append(linked[0])
    if len(analysis_ids) == 2:
        try:
            comparison["numeric_comparison"] = statistical_assistant(
                db, project_id, record_id=analysis_ids[0], second_record_id=analysis_ids[1], test_type="ttest", column=column
            )
        except IntelligenceError:
            comparison["numeric_comparison"] = None
    return comparison


# ---------------------------------------------------------------------------
# 5. Automatic Chart and Figure Generation
# ---------------------------------------------------------------------------
def generate_chart_spec(
    db,
    project_id: int,
    *,
    record_id: str,
    chart_type: str = "line",
    x_column=1,
    y_column=2,
    title: str | None = None,
) -> dict:
    rec_title, columns, rows = _extract_table(db, project_id, record_id)
    if not columns:
        raise IntelligenceError("No columns found to plot.")
    x_col = _resolve_col(columns, x_column)
    y_col = _resolve_col(columns, y_column if len(columns) >= 2 else 1)

    pts = []
    for i, r in enumerate(rows[:500]):
        yv = _parse_float(r.get(y_col))
        if yv is None:
            continue
        xv = _parse_float(r.get(x_col))
        pts.append((xv if xv is not None else float(i + 1), yv, str(r.get(x_col, i + 1))[:24]))
    if not pts:
        raise IntelligenceError(f"Column '{y_col}' has no numeric values to plot.")

    kind = str(chart_type or "line").lower()
    if kind not in ("line", "scatter", "bar", "histogram"):
        kind = "line"

    chart_title = (title or f"{rec_title}: {y_col} vs {x_col}")[:140]
    # Build crisp self-contained dark-theme SVG figure
    w, h, pad = 640, 320, 48
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    xspan = (xmax - xmin) or 1.0
    yspan = (ymax - ymin) or 1.0
    sx = lambda x: pad + ((x - xmin) / xspan) * (w - 2 * pad)
    sy = lambda y: h - pad - ((y - ymin) / yspan) * (h - 2 * pad)

    svg_parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" style="background:#141416;border-radius:12px;font-family:-apple-system,Inter,sans-serif">',
        f'<text x="{pad}" y="26" fill="#F5F5F7" font-size="13" font-weight="600">{chart_title.replace("<", "&lt;")}</text>',
        f'<line x1="{pad}" y1="{h - pad}" x2="{w - pad}" y2="{h - pad}" stroke="rgba(255,255,255,0.22)"/>',
        f'<line x1="{pad}" y1="{pad}" x2="{pad}" y2="{h - pad}" stroke="rgba(255,255,255,0.22)"/>',
    ]
    if kind == "line":
        poly = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y, _ in pts)
        svg_parts.append(f'<polyline fill="none" stroke="#0A84FF" stroke-width="2" points="{poly}"/>')
    elif kind == "bar":
        bar_w = max(2.0, (w - 2 * pad) / max(1, len(pts)) * 0.72)
        for idx, (_, y, _) in enumerate(pts):
            bx = pad + (idx + 0.14) * ((w - 2 * pad) / max(1, len(pts)))
            by = sy(y)
            svg_parts.append(f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(1.0, h - pad - by):.1f}" fill="#0A84FF" rx="2"/>')
    if kind in ("line", "scatter"):
        for x, y, _ in pts[:200]:
            svg_parts.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="3" fill="#409CFF"/>')
    svg_parts.append(f'<text x="{w / 2:.0f}" y="{h - 12}" text-anchor="middle" fill="#AEAEB2" font-size="11">{x_col.replace("<", "&lt;")}</text>')
    svg_parts.append("</svg>")

    return {
        "title": chart_title,
        "chart_type": kind,
        "x_column": x_col,
        "y_column": y_col,
        "point_count": len(pts),
        "spec": {
            "type": "bar" if kind == "bar" else "scatter",
            "labels": [p[2] for p in pts],
            "datasets": [{"label": y_col, "data": [{"x": p[0], "y": p[1]} for p in pts], "showLine": kind == "line"}],
        },
        "svg": "".join(svg_parts),
    }


# ---------------------------------------------------------------------------
# 6. Data-Quality & Inconsistency Detection
# ---------------------------------------------------------------------------
def audit_data_quality(db, project_id: int, record_id: str | None = None) -> dict:
    all_records = research.records(db, project_id)
    wb_records = workbenches.list_records(db, project_id)
    latest_revs = {f"{r['kind']}:{r['id']}": r["revision"] for r in all_records}
    latest_revs.update({f"workbench:{w['id']}": w["revision"] for w in wb_records})

    issues: list[dict] = []
    targets = [r for r in all_records if r["kind"] == "analysis" and (not record_id or r["id"] == record_id)]

    for item in targets:
        book = research.worksheet(db, project_id, item["id"])
        raw = book.get("raw") or []
        cols = book.get("columns") or []
        width = len(raw[0]) if raw else 0

        # Stale provenance revisions
        for ref, saved_rev in (item.get("linked_revisions") or {}).items():
            current_rev = latest_revs.get(ref)
            if current_rev and current_rev > saved_rev:
                issues.append({
                    "severity": "high",
                    "code": "stale_revision",
                    "record_id": item["id"],
                    "title": item["title"],
                    "message": f"Linked {ref} was updated to rev {current_rev} after this snapshot (rev {saved_rev}).",
                })
        if not item.get("links"):
            issues.append({
                "severity": "low",
                "code": "unlinked_analysis",
                "record_id": item["id"],
                "title": item["title"],
                "message": "Saved analysis is not linked to any sample, experiment, or file.",
            })

        # Duplicate rows & formula errors
        seen_rows = set()
        dup_count = 0
        err_count = 0
        for row in raw:
            if not any(str(c).strip() for c in row):
                continue
            key = tuple(str(c).strip() for c in row)
            if key in seen_rows:
                dup_count += 1
            seen_rows.add(key)
            for cell in row:
                if str(cell).strip() in _FORMULA_ERRORS:
                    err_count += 1
        if err_count:
            issues.append({
                "severity": "high",
                "code": "formula_errors",
                "record_id": item["id"],
                "title": item["title"],
                "message": f"{err_count} spreadsheet formula error cell(s) detected.",
            })
        if dup_count:
            issues.append({
                "severity": "medium",
                "code": "duplicate_rows",
                "record_id": item["id"],
                "title": item["title"],
                "message": f"{dup_count} duplicate data row(s) detected.",
            })

        # Per-column missingness, type inconsistency & IQR outliers
        for c in range(width):
            col_label = cols[c] if c < len(cols) and cols[c] else f"Col {c + 1}"
            nums, blanks, texts = [], 0, 0
            for row in raw:
                cell = str(row[c]).strip()
                if not cell:
                    blanks += 1
                elif cell.startswith("="):
                    continue
                else:
                    v = _parse_float(cell)
                    if v is not None:
                        nums.append(v)
                    else:
                        texts += 1
            if nums and texts:
                issues.append({
                    "severity": "medium",
                    "code": "mixed_types",
                    "record_id": item["id"],
                    "title": item["title"],
                    "message": f"Column '{col_label}' mixes {len(nums)} numeric and {texts} non-numeric entries.",
                })
            if len(nums) >= 6:
                s = sorted(nums)
                q1 = s[int(0.25 * (len(s) - 1))]
                q3 = s[int(0.75 * (len(s) - 1))]
                iqr = q3 - q1
                if iqr > 0:
                    outliers = [v for v in nums if v < q1 - 1.5 * iqr or v > q3 + 1.5 * iqr]
                    if outliers:
                        issues.append({
                            "severity": "low",
                            "code": "outliers",
                            "record_id": item["id"],
                            "title": item["title"],
                            "message": f"Column '{col_label}' has {len(outliers)} IQR outlier value(s).",
                        })

    # Check workbench records for stale links or missing calibration
    for wb in wb_records:
        if record_id and wb["id"] != record_id:
            continue
        for ref, saved_rev in (wb.get("linked_revisions") or {}).items():
            cur = latest_revs.get(ref)
            if cur and cur > saved_rev:
                issues.append({
                    "severity": "high",
                    "code": "stale_revision",
                    "record_id": wb["id"],
                    "title": wb["title"],
                    "message": f"Workbench record references superseded {ref} (rev {saved_rev} vs current rev {cur}).",
                })

    deductions = sum(20 if i["severity"] == "high" else (10 if i["severity"] == "medium" else 4) for i in issues)
    score = max(0, 100 - deductions)
    return {
        "audited_analyses": len(targets),
        "audited_workbenches": len(wb_records),
        "quality_score": score,
        "issue_count": len(issues),
        "issues": issues[:60],
    }


# ---------------------------------------------------------------------------
# 7. Contradiction Detection Across Project Findings
# ---------------------------------------------------------------------------
def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9_-]{3,}", str(text or "").lower()) if t not in _STOPWORDS}


def _polarity(text: str) -> int:
    toks = _tokens(text)
    pos = len(toks & _POS_TERMS)
    neg = len(toks & _NEG_TERMS)
    if pos > neg:
        return 1
    if neg > pos:
        return -1
    return 0


def detect_contradictions(db, project_id: int) -> dict:
    memories = list_memory(db, project_id)
    all_records = research.records(db, project_id)
    latest_revs = {f"{r['kind']}:{r['id']}": r["revision"] for r in all_records}
    contradictions: list[dict] = []

    # 1) Direct claim stance conflicts in pandora_memory
    by_claim: dict[str, list[dict]] = {}
    for m in memories:
        if m["kind"] == "claim" and m.get("status") != "archived":
            key = re.sub(r"\s+", " ", (m.get("claim") or m["title"]).strip().lower())
            by_claim.setdefault(key, []).append(m)
    for key, grp in by_claim.items():
        stances = {g.get("stance") for g in grp}
        if "supports" in stances and "refutes" in stances:
            contradictions.append({
                "type": "direct_claim_conflict",
                "severity": "high",
                "claim": grp[0].get("claim") or grp[0]["title"],
                "records": [{"id": g["id"], "stance": g.get("stance"), "title": g["title"], "links": g.get("links", [])} for g in grp],
                "explanation": "Project contains both supporting and refuting evidence for the same claim.",
            })

    # 2) Directional polarity conflicts across active findings/claims sharing >= 2 domain tokens
    active_findings = [m for m in memories if m["kind"] in ("finding", "claim") and m.get("status") != "archived"]
    for i in range(len(active_findings)):
        a = active_findings[i]
        text_a = f"{a.get('title', '')} {a.get('claim', '')} {a.get('content', '')}"
        pol_a = _polarity(text_a)
        if pol_a == 0:
            continue
        tok_a = _tokens(text_a) - _POS_TERMS - _NEG_TERMS
        for j in range(i + 1, len(active_findings)):
            b = active_findings[j]
            text_b = f"{b.get('title', '')} {b.get('claim', '')} {b.get('content', '')}"
            pol_b = _polarity(text_b)
            if pol_b == 0 or pol_a == pol_b:
                continue
            shared = sorted(tok_a & (_tokens(text_b) - _POS_TERMS - _NEG_TERMS))
            if len(shared) >= 2:
                contradictions.append({
                    "type": "directional_conflict",
                    "severity": "medium",
                    "shared_terms": shared[:8],
                    "records": [
                        {"id": a["id"], "title": a["title"], "polarity": "positive" if pol_a > 0 else "negative"},
                        {"id": b["id"], "title": b["title"], "polarity": "positive" if pol_b > 0 else "negative"},
                    ],
                    "explanation": f"Opposite directional conclusions found over shared terms ({', '.join(shared[:5])}).",
                })

    # 3) Check evidence log in agent_evidence if available
    try:
        from ..agent import journal
        for g in journal.claims(db, f"project:{project_id}", limit=100):
            if g.get("supports") and g.get("refutes"):
                contradictions.append({
                    "type": "evidence_log_conflict",
                    "severity": "high",
                    "claim": g["claim"],
                    "supports": g["supports"],
                    "refutes": g["refutes"],
                    "explanation": f"Pandora evidence log has {g['supports']} supporting and {g['refutes']} refuting citations.",
                })
    except Exception:
        pass

    # 4) Stale evidence anchored to outdated record revisions
    for m in active_findings:
        for ref, rev in (m.get("linked_revisions") or {}).items():
            cur = latest_revs.get(ref)
            if cur and cur > rev:
                contradictions.append({
                    "type": "stale_evidence_link",
                    "severity": "medium",
                    "record_id": m["id"],
                    "title": m["title"],
                    "explanation": f"Finding '{m['title']}' cites {ref} at rev {rev}, which has since moved to rev {cur}.",
                })

    return {"contradiction_count": len(contradictions), "contradictions": contradictions[:40]}


# ---------------------------------------------------------------------------
# 8. Reproducibility Checks
# ---------------------------------------------------------------------------
def check_reproducibility(db, project_id: int) -> dict:
    all_records = research.records(db, project_id)
    wb_records = workbenches.list_records(db, project_id)
    qa = audit_data_quality(db, project_id)
    latest_revs = {f"{r['kind']}:{r['id']}": r["revision"] for r in all_records}

    checks = []
    experiments = [r for r in all_records if r["kind"] == "experiment"]
    analyses = [r for r in all_records if r["kind"] == "analysis"]

    def _add(name: str, passed: bool, detail: str, weight: int):
        checks.append({"check": name, "passed": passed, "detail": detail, "weight": weight})

    # 1. Sample provenance linked to experiments
    exp_with_samples = sum(1 for e in experiments if any(l.startswith("sample:") for l in e.get("links", [])))
    _add(
        "Sample provenance",
        (not experiments) or exp_with_samples == len(experiments),
        f"{exp_with_samples}/{len(experiments)} experiments linked to registered samples." if experiments else "No experiments registered yet.",
        20,
    )
    # 2. Notes / method documentation
    documented = sum(1 for r in (*experiments, *analyses) if len((r.get("notes") or "").strip()) >= 12)
    total_docs = len(experiments) + len(analyses)
    _add(
        "Method & parameter documentation",
        total_docs == 0 or documented == total_docs,
        f"{documented}/{total_docs} experiments and analyses include parameter/method notes." if total_docs else "No analyses or experiments yet.",
        20,
    )
    # 3. Provenance currency (zero stale revisions)
    stale = [i for i in qa["issues"] if i["code"] == "stale_revision"]
    _add(
        "Revision currency",
        len(stale) == 0,
        "All saved analyses and workbenches match current source revisions." if not stale else f"{len(stale)} snapshot(s) reference superseded source revisions.",
        20,
    )
    # 4. Data & formula integrity
    formula_errs = [i for i in qa["issues"] if i["code"] == "formula_errors"]
    _add(
        "Worksheet formula integrity",
        len(formula_errs) == 0,
        "No spreadsheet formula errors detected." if not formula_errs else f"{len(formula_errs)} analysis sheet(s) contain formula errors.",
        15,
    )
    # 5. Adequate sample size (n >= 3 rows)
    small_sheets = [a["title"] for a in analyses if (a.get("rows") or 0) < 3]
    _add(
        "Replicate sample size (n >= 3)",
        len(small_sheets) == 0,
        "All saved analysis tables contain at least 3 rows." if not small_sheets else f"Tables with fewer than 3 rows: {', '.join(small_sheets[:5])}.",
        15,
    )
    # 6. Workbench calibration / metadata
    uncalibrated = [
        w["title"]
        for w in wb_records
        if w["workbench"] in ("microscopy", "pathology", "genomics")
        and not (w.get("metrics") or {}).get("has_calibration")
    ]
    _add(
        "Workbench calibration & reference metadata",
        len(uncalibrated) == 0,
        "All spatial/genomic workbench records specify calibration or reference metadata."
        if not uncalibrated
        else f"Missing calibration/reference metadata on: {', '.join(uncalibrated[:5])}.",
        10,
    )

    score = sum(c["weight"] for c in checks if c["passed"])
    return {
        "reproducibility_score": score,
        "passed": sum(1 for c in checks if c["passed"]),
        "total": len(checks),
        "checks": checks,
        "latest_record_count": len(latest_revs),
    }


# ---------------------------------------------------------------------------
# 9. Research Report Generation
# ---------------------------------------------------------------------------
def build_intelligence_report(db, project_id: int, *, title: str | None = None) -> dict:
    proj = db.execute("SELECT name, description FROM projects WHERE id=%s", (project_id,)).fetchone()
    proj_name = proj["name"] if proj else f"Project {project_id}"
    report_title = (title or f"{proj_name} — Scientific Intelligence Report").strip()[:160]

    exp_summary = summarize_experiments(db, project_id)
    memories = list_memory(db, project_id)
    wb_records = workbenches.list_records(db, project_id)
    qa = audit_data_quality(db, project_id)
    contra = detect_contradictions(db, project_id)
    repro = check_reproducibility(db, project_id)

    today = datetime.now(timezone.utc).date().isoformat()
    lines = [
        f"# {report_title}",
        "",
        f"_Generated {today} by Phonos Pandora Intelligence · Project: **{proj_name}**_",
        "",
        "## Executive Overview",
        "",
        f"- **Experiments**: {exp_summary['count']}",
        f"- **Workbench records**: {len(wb_records)}",
        f"- **Persistent memory & claims**: {len(memories)}",
        f"- **Data quality score**: {qa['quality_score']}/100 ({qa['issue_count']} issue(s))",
        f"- **Reproducibility score**: {repro['reproducibility_score']}/100 ({repro['passed']}/{repro['total']} checks passed)",
        f"- **Contradictions flagged**: {contra['contradiction_count']}",
        "",
    ]

    if exp_summary["experiments"]:
        lines += ["## Experiment Summaries", ""]
        for e in exp_summary["experiments"]:
            lines.append(f"- **{e['title']}** (`experiment:{e['id'][:8]}`, rev {e['revision']}, {e['state']}) — {e['summary_text']}")
        lines.append("")

    claims = [m for m in memories if m["kind"] == "claim"]
    if claims:
        lines += ["## Evidence-Linked Scientific Claims", ""]
        for c in claims:
            conf = f" · confidence {c['confidence']:.2f}" if c.get("confidence") is not None else ""
            refs = f" · refs: {', '.join(c['links'])}" if c.get("links") else ""
            lines.append(f"- **[{c.get('stance', 'supports').upper()}]** {c.get('claim') or c['title']}{conf}{refs}")
        lines.append("")

    notes = [m for m in memories if m["kind"] != "claim"]
    if notes:
        lines += ["## Project Scientific Memory", ""]
        for m in notes[:25]:
            lines.append(f"- **({m['kind']}) {m['title']}** (rev {m['revision']}, {m['status']}): {m.get('content', '')[:300]}")
        lines.append("")

    if wb_records:
        lines += ["## Biological Workbench Findings", ""]
        for w in wb_records[:25]:
            lines.append(f"- **{w['title']}** (`{w['workbench']}`, rev {w['revision']}, {w['state']}) — `{json.dumps(w.get('metrics', {}))}`")
        lines.append("")

    if contra["contradictions"]:
        lines += ["## Detected Contradictions & Conflicts", ""]
        for c in contra["contradictions"]:
            lines.append(f"- **[{c['severity'].upper()}] {c['type']}**: {c['explanation']}")
        lines.append("")

    lines += ["## Reproducibility & Data Quality Audit", ""]
    for chk in repro["checks"]:
        mark = "PASS" if chk["passed"] else "ACTION NEEDED"
        lines.append(f"- **[{mark}] {chk['check']}**: {chk['detail']}")
    for iss in qa["issues"][:15]:
        lines.append(f"- **[{iss['severity'].upper()}] {iss['title']}**: {iss['message']}")
    lines.append("")

    markdown = "\n".join(lines).rstrip() + "\n"
    return {
        "title": report_title,
        "markdown": markdown,
        "metrics": {
            "experiments": exp_summary["count"],
            "workbenches": len(wb_records),
            "memories": len(memories),
            "quality_score": qa["quality_score"],
            "reproducibility_score": repro["reproducibility_score"],
            "contradictions": contra["contradiction_count"],
        },
    }
