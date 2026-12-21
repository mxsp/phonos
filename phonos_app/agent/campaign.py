"""Long-horizon scientific campaign engine for Phonos Pandora.

Provides persistent, compaction-proof scientific state shared across turns,
Team Leads, and Leaf Subagents:

1. **Shared Scientific Blackboard** (``phonos_agent_blackboard``) — real-time
   findings, constraints, blockers, control calibrations, and cross-team handoffs.
2. **Candidate, Control & Dead-End Ledger** (``phonos_agent_ledger``) — typed
   DMTA scoreboard with metrics, job provenance, epistemic tiers (``L1..L5``),
   positive/negative calibration controls, rejected dead ends (so compaction never
   causes rediscovery loops), and deterministic multi-objective ``pareto_rank``.
3. **Branching Hypothesis Tree** (``phonos_agent_hypotheses``) — structured
   hypotheses with pre-registered kill criteria, confidence scores, compute spend,
   and branch pruning/pivoting.
4. **Campaign Lifecycle, Milestones & Park-and-Wake** (``phonos_agent_campaigns``)
   — compiles completed phases into verified Milestone Artifacts and lets long
   campaigns park cleanly while heavy bio-model jobs (up to ~60 min) finish, then
   wakes the chat automatically via ``msgqueue`` + ``router._kick``.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import threading
import time
from typing import Any

from . import artifacts, campaign_graph, lessons, msgqueue
from .db import as_dict, as_dicts, ensure_schema, independent_db, load_json
from .tools import ToolContext, ToolError, ToolSpec

EVIDENCE_TIERS = ("L1", "L2", "L3", "L4", "L5")
TIER_LABELS = {
    "L1": "Experimental wet-lab primary literature",
    "L2": "Curated database record / crystal structure",
    "L3": "Orthogonal multi-model consensus (with controls)",
    "L4": "Single bio-model prediction",
    "L5": "Mechanistic hypothesis / bridge inference",
}

BLACKBOARD_KINDS = ("finding", "constraint", "blocker", "handoff", "control", "decision", "alert")
BLACKBOARD_PRIORITIES = ("normal", "high", "critical")
_PRIO_RANK = {"normal": 0, "high": 1, "critical": 2}

LEDGER_KINDS = ("protein", "mutation", "ligand", "sequence", "variant", "guide", "control", "candidate", "experiment")
LEDGER_STATUSES = ("active", "control_pos", "control_neg", "pareto", "promoted", "rejected")

HYPOTHESIS_STATUSES = ("open", "exploring", "promising", "supported", "refuted", "pruned")
CAMPAIGN_STATUSES = ("active", "waiting_jobs", "parked", "completed", "paused", "failed")
WAKE_POLICIES = ("all_done", "any_done", "any_failed")

_TERMINAL_JOB_STATUSES = {"completed", "failed", "error", "cancelled", "canceled", "timeout"}
_FAILED_JOB_STATUSES = {"failed", "error", "cancelled", "canceled", "timeout"}

_WATCHER_LOCK = threading.Lock()
_WATCHER_THREAD: threading.Thread | None = None
_WATCHER_STOP = threading.Event()
_WATCHER_INTERVAL_S = 15.0


def scope_key_for(ctx: ToolContext) -> str:
    scope = (ctx.extras or {}).get("scope")
    pid = getattr(scope, "project_id", None) if scope is not None else None
    if pid is not None:
        return f"project:{int(pid)}"
    return f"user:{int(ctx.user_id)}"


def scope_key_from(scope, user_id: int | None) -> str:
    pid = getattr(scope, "project_id", None) if scope is not None else None
    if pid is not None:
        return f"project:{int(pid)}"
    return f"user:{int(user_id or 0)}"


def _require_writable(ctx: ToolContext) -> None:
    scope = (ctx.extras or {}).get("scope")
    if scope is not None and not getattr(scope, "writable", True):
        raise ToolError("This project is read-only for your role; cannot write scientific campaign state.",
                        kind="permission")


def _clean_str(val: Any, limit: int = 400) -> str:
    return " ".join(str(val or "").split())[:limit]


def _choice(val: Any, choices: tuple[str, ...], default: str, field: str) -> str:
    text = str(val or default).strip()
    for item in choices:
        if text.lower() == item.lower():
            return item
    raise ToolError(f"{field} must be one of: {', '.join(choices)}.", kind="invalid_args")


def _string_list(val: Any, *, limit: int = 30, item_limit: int = 160) -> list[str]:
    if val is None or val == "":
        return []
    if isinstance(val, str):
        raw = re.split(r"[,;\n]+", val)
    elif isinstance(val, (list, tuple, set)):
        raw = list(val)
    else:
        raw = [val]
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = _clean_str(item, item_limit)
        if s and s not in seen:
            seen.add(s)
            out.append(s)
        if len(out) >= limit:
            break
    return out


def _metrics_dict(val: Any) -> dict[str, Any]:
    if not isinstance(val, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in list(val.items())[:40]:
        key = re.sub(r"[^a-zA-Z0-9_.\-/]+", "_", str(k or "").strip())[:60]
        if not key:
            continue
        if isinstance(v, bool):
            out[key] = v
        elif isinstance(v, (int, float)) and math.isfinite(float(v)):
            out[key] = round(float(v), 5) if isinstance(v, float) else int(v)
        elif v not in (None, ""):
            try:
                num = float(str(v).strip())
                if math.isfinite(num):
                    out[key] = round(num, 5)
                    continue
            except (TypeError, ValueError):
                pass
            out[key] = _clean_str(v, 160)
    return out


# ---------------------------------------------------------------------------
# 1. Shared Scientific Blackboard
# ---------------------------------------------------------------------------
def _bb_out(row: dict | None) -> dict | None:
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "ref": f"B{row['id']}",
        "author_id": row.get("author_id") or "orchestrator",
        "author_role": row.get("author_role") or "orchestrator",
        "kind": row.get("kind") or "finding",
        "priority": row.get("priority") or "normal",
        "title": row.get("title") or "",
        "body": row.get("body") or "",
        "refs": load_json(row.get("refs"), []) or [],
        "chat_id": row.get("chat_id"),
        "created_at": str(row.get("created_at") or "")[:19],
    }


def blackboard_post(
    db,
    scope: str,
    *,
    chat_id: int | None = None,
    author_id: str = "orchestrator",
    author_role: str = "orchestrator",
    kind: str = "finding",
    priority: str = "normal",
    title: str,
    body: str = "",
    refs=None,
) -> dict:
    ensure_schema(db)
    kind = _choice(kind, BLACKBOARD_KINDS, "finding", "kind")
    priority = _choice(priority, BLACKBOARD_PRIORITIES, "normal", "priority")
    clean_title = _clean_str(title, 260)
    if not clean_title:
        raise ToolError("Blackboard entry requires a non-empty title.", kind="invalid_args")
    clean_body = str(body or "").strip()[:4000]
    clean_refs = _string_list(refs)
    cur = db.execute(
        "INSERT INTO phonos_agent_blackboard "
        "(scope_key, chat_id, author_id, author_role, kind, priority, title, body, refs) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (scope, chat_id, _clean_str(author_id, 60) or "orchestrator",
         _clean_str(author_role, 60) or "orchestrator", kind, priority,
         clean_title, clean_body, json.dumps(clean_refs, ensure_ascii=False)),
    )
    db.commit()
    row = db.execute("SELECT * FROM phonos_agent_blackboard WHERE id = %s", (cur.lastrowid,)).fetchone()
    out = _bb_out(as_dict(row)) or {}
    campaign_graph.mirror_blackboard(db, scope, out)
    return out


def blackboard_read(
    db,
    scope: str,
    *,
    since_id: int = 0,
    kind: str = "",
    min_priority: str = "",
    exclude_author: str = "",
    limit: int = 20,
) -> list[dict]:
    ensure_schema(db)
    sql = "SELECT * FROM phonos_agent_blackboard WHERE scope_key = %s"
    params: list[Any] = [scope]
    if since_id > 0:
        sql += " AND id > %s"
        params.append(int(since_id))
    if kind:
        sql += " AND kind = %s"
        params.append(_choice(kind, BLACKBOARD_KINDS, "finding", "kind"))
    if exclude_author:
        sql += " AND author_id != %s"
        params.append(str(exclude_author))
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 20), 100)))
    rows = [_bb_out(r) for r in as_dicts(db.execute(sql, tuple(params)).fetchall())]
    items = [r for r in rows if r is not None]
    if min_priority:
        floor = _PRIO_RANK.get(str(min_priority).strip().lower(), 0)
        items = [r for r in items if _PRIO_RANK.get(r["priority"], 0) >= floor]
    return list(reversed(items)) if since_id > 0 else items


# ---------------------------------------------------------------------------
# 2. Candidate, Control & Dead-End Ledger + Deterministic Pareto Ranking
# ---------------------------------------------------------------------------
def _ledger_out(row: dict | None) -> dict | None:
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "entry_key": row["entry_key"],
        "kind": row.get("kind") or "candidate",
        "name": row.get("name") or "",
        "identifier": row.get("identifier") or "",
        "parent_ref": row.get("parent_ref") or "",
        "generation": int(row.get("generation") or 1),
        "stage": row.get("stage") or "",
        "metrics": load_json(row.get("metrics"), {}) or {},
        "job_ids": load_json(row.get("job_ids"), []) or [],
        "evidence_tier": row.get("evidence_tier") or "L4",
        "status": row.get("status") or "active",
        "rejection_reason": row.get("rejection_reason") or "",
        "notes": row.get("notes") or "",
        "author": row.get("author") or "",
        "updated_at": str(row.get("updated_at") or "")[:19],
    }


def _next_ledger_key(db, scope: str) -> str:
    row = as_dict(db.execute(
        "SELECT COUNT(*) AS n FROM phonos_agent_ledger WHERE scope_key = %s", (scope,)
    ).fetchone())
    idx = int((row or {}).get("n") or 0) + 1
    for offset in range(100):
        candidate = f"C{idx + offset}"
        exists = db.execute(
            "SELECT 1 FROM phonos_agent_ledger WHERE scope_key = %s AND entry_key = %s",
            (scope, candidate),
        ).fetchone()
        if not exists:
            return candidate
    return f"C{idx}_{secrets.token_hex(2)}"


def ledger_upsert(
    db,
    scope: str,
    *,
    chat_id: int | None = None,
    entry_key: str = "",
    kind: str = "candidate",
    name: str = "",
    identifier: str = "",
    parent_ref: str = "",
    generation: int = 1,
    stage: str = "",
    metrics: dict | None = None,
    job_ids=None,
    evidence_tier: str = "L4",
    status: str = "active",
    rejection_reason: str = "",
    notes: str = "",
    author: str = "orchestrator",
) -> dict:
    ensure_schema(db)
    ekey = re.sub(r"[^a-zA-Z0-9_.\-]+", "_", str(entry_key or "").strip())[:48]
    existing = None
    if ekey:
        existing = _ledger_out(as_dict(db.execute(
            "SELECT * FROM phonos_agent_ledger WHERE scope_key = %s AND entry_key = %s",
            (scope, ekey),
        ).fetchone()))
    else:
        ekey = _next_ledger_key(db, scope)

    kind_val = _choice(kind or (existing["kind"] if existing else "candidate"), LEDGER_KINDS, "candidate", "kind")
    status_val = _choice(status or (existing["status"] if existing else "active"), LEDGER_STATUSES, "active", "status")
    tier_val = _choice(evidence_tier or (existing["evidence_tier"] if existing else "L4"),
                       EVIDENCE_TIERS, "L4", "evidence_tier")
    clean_name = _clean_str(name or (existing["name"] if existing else ekey), 220)
    clean_ident = _clean_str(identifier if identifier else (existing["identifier"] if existing else ""), 1200)
    clean_parent = _clean_str(parent_ref if parent_ref else (existing["parent_ref"] if existing else ""), 80)
    clean_stage = _clean_str(stage if stage else (existing["stage"] if existing else ""), 80)
    gen_val = max(1, int(generation or (existing["generation"] if existing else 1)))
    new_metrics = _metrics_dict(metrics)
    merged_metrics = {**(existing["metrics"] if existing else {}), **new_metrics}
    merged_jobs = list(dict.fromkeys((existing["job_ids"] if existing else []) + _string_list(job_ids, limit=30)))
    clean_rej = _clean_str(
        rejection_reason if rejection_reason else (existing["rejection_reason"] if existing else ""),
        400,
    )
    clean_notes = _clean_str(notes if notes else (existing["notes"] if existing else ""), 1200)
    clean_author = _clean_str(author or (existing["author"] if existing else "orchestrator"), 60)

    if existing:
        db.execute(
            "UPDATE phonos_agent_ledger SET kind = %s, name = %s, identifier = %s, parent_ref = %s, "
            "generation = %s, stage = %s, metrics = %s, job_ids = %s, evidence_tier = %s, status = %s, "
            "rejection_reason = %s, notes = %s, author = %s, updated_at = CURRENT_TIMESTAMP "
            "WHERE scope_key = %s AND entry_key = %s",
            (kind_val, clean_name, clean_ident, clean_parent, gen_val, clean_stage,
             json.dumps(merged_metrics, ensure_ascii=False), json.dumps(merged_jobs, ensure_ascii=False),
             tier_val, status_val, clean_rej, clean_notes, clean_author, scope, ekey),
        )
    else:
        db.execute(
            "INSERT INTO phonos_agent_ledger "
            "(scope_key, chat_id, entry_key, kind, name, identifier, parent_ref, generation, stage, "
            "metrics, job_ids, evidence_tier, status, rejection_reason, notes, author) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (scope, chat_id, ekey, kind_val, clean_name, clean_ident, clean_parent, gen_val, clean_stage,
             json.dumps(merged_metrics, ensure_ascii=False), json.dumps(merged_jobs, ensure_ascii=False),
             tier_val, status_val, clean_rej, clean_notes, clean_author),
        )
    db.commit()
    row = db.execute(
        "SELECT * FROM phonos_agent_ledger WHERE scope_key = %s AND entry_key = %s", (scope, ekey)
    ).fetchone()
    out = _ledger_out(as_dict(row)) or {}
    campaign_graph.mirror_ledger(db, scope, out)
    return out


def ledger_list(
    db,
    scope: str,
    *,
    kind: str = "",
    stage: str = "",
    status: str = "",
    include_rejected: bool = True,
    limit: int = 80,
) -> list[dict]:
    ensure_schema(db)
    sql = "SELECT * FROM phonos_agent_ledger WHERE scope_key = %s"
    params: list[Any] = [scope]
    if kind:
        sql += " AND kind = %s"
        params.append(_choice(kind, LEDGER_KINDS, "candidate", "kind"))
    if stage:
        sql += " AND LOWER(COALESCE(stage, '')) = %s"
        params.append(str(stage).strip().lower())
    if status:
        sql += " AND status = %s"
        params.append(_choice(status, LEDGER_STATUSES, "active", "status"))
    elif not include_rejected:
        sql += " AND status != 'rejected'"
    sql += " ORDER BY updated_at DESC, id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 80), 300)))
    return [r for r in (_ledger_out(row) for row in as_dicts(db.execute(sql, tuple(params)).fetchall())) if r]


def _numeric_metric(metrics: dict, key: str) -> float | None:
    val = (metrics or {}).get(key)
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def pareto_rank_entries(
    db,
    scope: str,
    *,
    objectives: list[dict],
    kind: str = "",
    stage: str = "",
    mark_pareto: bool = False,
) -> dict:
    """Deterministic multi-objective Pareto ranking + control calibration audit.

    ``objectives`` is a list of ``{"metric": str, "goal": "max"|"min",
    "min_threshold": float|None, "max_threshold": float|None}``.
    """
    if not isinstance(objectives, list) or not objectives:
        raise ToolError("objectives must be a non-empty list of {metric, goal} specs.", kind="invalid_args")
    parsed_obj: list[dict] = []
    for item in objectives[:8]:
        if not isinstance(item, dict) or not str(item.get("metric") or "").strip():
            raise ToolError("Each objective needs a 'metric' name.", kind="invalid_args")
        goal = str(item.get("goal") or "max").strip().lower()
        if goal not in ("max", "min"):
            raise ToolError(f"Objective goal for {item.get('metric')} must be 'max' or 'min'.", kind="invalid_args")
        parsed_obj.append({
            "metric": str(item["metric"]).strip(),
            "goal": goal,
            "min_threshold": item.get("min_threshold"),
            "max_threshold": item.get("max_threshold"),
        })

    all_rows = ledger_list(db, scope, kind=kind, stage=stage, include_rejected=True, limit=300)
    pos_controls = [r for r in all_rows if r["status"] == "control_pos"]
    neg_controls = [r for r in all_rows if r["status"] == "control_neg"]
    rejected = [r for r in all_rows if r["status"] == "rejected"]
    pool = [r for r in all_rows if r["status"] in ("active", "pareto", "promoted")]

    eligible: list[dict] = []
    filtered_out: list[dict] = []
    for cand in pool:
        vec: list[float] = []
        fail_reasons: list[str] = []
        for obj in parsed_obj:
            v = _numeric_metric(cand["metrics"], obj["metric"])
            if v is None:
                fail_reasons.append(f"missing {obj['metric']}")
                continue
            lo = obj.get("min_threshold")
            hi = obj.get("max_threshold")
            if lo is not None and v < float(lo):
                fail_reasons.append(f"{obj['metric']}={v} < {lo}")
            if hi is not None and v > float(hi):
                fail_reasons.append(f"{obj['metric']}={v} > {hi}")
            vec.append(v if obj["goal"] == "max" else -v)
        if fail_reasons:
            filtered_out.append({"entry_key": cand["entry_key"], "name": cand["name"], "reasons": fail_reasons})
        else:
            eligible.append({**cand, "_vec": vec})

    # Non-dominated Pareto front computation (O(N^2), N <= 300).
    pareto_front: list[dict] = []
    dominated: list[dict] = []
    for i, a in enumerate(eligible):
        dom_by: list[str] = []
        va = a["_vec"]
        for j, b in enumerate(eligible):
            if i == j:
                continue
            vb = b["_vec"]
            if all(vb[k] >= va[k] for k in range(len(va))) and any(vb[k] > va[k] for k in range(len(va))):
                dom_by.append(b["entry_key"])
        clean_row = {k: v for k, v in a.items() if k != "_vec"}
        clean_row["orthogonal_jobs"] = len(clean_row.get("job_ids") or [])
        clean_row["single_model_only"] = (
            clean_row["orthogonal_jobs"] <= 1 and clean_row.get("evidence_tier") not in ("L1", "L2", "L3")
        )
        if not dom_by:
            pareto_front.append(clean_row)
        else:
            clean_row["dominated_by"] = dom_by[:5]
            dominated.append(clean_row)

    # Sort Pareto front deterministically by first objective (best first).
    first = parsed_obj[0]
    pareto_front.sort(
        key=lambda r: _numeric_metric(r["metrics"], first["metric"]) or 0.0,
        reverse=(first["goal"] == "max"),
    )

    if mark_pareto and pareto_front:
        for row in pareto_front:
            if row["status"] == "active":
                db.execute(
                    "UPDATE phonos_agent_ledger SET status = 'pareto', updated_at = CURRENT_TIMESTAMP "
                    "WHERE scope_key = %s AND entry_key = %s",
                    (scope, row["entry_key"]),
                )
        db.commit()

    warnings: list[str] = []
    if not pos_controls:
        warnings.append("No positive control (`control_pos`) logged in ledger — scores lack an empirical ceiling reference.")
    if not neg_controls:
        warnings.append("No negative/decoy control (`control_neg`) logged in ledger — scores lack an empirical floor reference.")
    single_model_winners = [r["entry_key"] for r in pareto_front if r.get("single_model_only")]
    if single_model_winners:
        warnings.append(
            f"Pareto winner(s) {', '.join(single_model_winners[:6])} rely on <=1 job/single model: "
            "run orthogonal cross-validation before promoting to L3."
        )

    return {
        "ok": True,
        "objectives": parsed_obj,
        "pareto_front": pareto_front[:30],
        "dominated_count": len(dominated),
        "dominated_preview": dominated[:10],
        "filtered_out_count": len(filtered_out),
        "filtered_out": filtered_out[:15],
        "controls": {
            "positive": [{"entry_key": c["entry_key"], "name": c["name"], "metrics": c["metrics"]} for c in pos_controls[:8]],
            "negative": [{"entry_key": c["entry_key"], "name": c["name"], "metrics": c["metrics"]} for c in neg_controls[:8]],
        },
        "dead_ends_count": len(rejected),
        "calibration_warnings": warnings,
        "summary": (
            f"Pareto ranking over {len(eligible)} eligible candidate(s): {len(pareto_front)} non-dominated "
            f"winner(s), {len(dominated)} dominated, {len(filtered_out)} failed thresholds; "
            f"controls: {len(pos_controls)} pos / {len(neg_controls)} neg."
        ),
    }


# ---------------------------------------------------------------------------
# 3. Branching Hypothesis Tree
# ---------------------------------------------------------------------------
def _hyp_out(row: dict | None) -> dict | None:
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "node_key": row["node_key"],
        "parent_key": row.get("parent_key") or "",
        "title": row.get("title") or "",
        "hypothesis": row.get("hypothesis") or "",
        "kill_criterion": row.get("kill_criterion") or "",
        "status": row.get("status") or "open",
        "confidence": row.get("confidence"),
        "evidence_tier": row.get("evidence_tier") or "L5",
        "evidence_refs": load_json(row.get("evidence_refs"), []) or [],
        "compute_jobs": int(row.get("compute_jobs") or 0),
        "notes": row.get("notes") or "",
        "updated_at": str(row.get("updated_at") or "")[:19],
    }


def _next_hypothesis_key(db, scope: str, parent_key: str = "") -> str:
    if parent_key:
        rows = as_dicts(db.execute(
            "SELECT node_key FROM phonos_agent_hypotheses WHERE scope_key = %s AND parent_key = %s",
            (scope, parent_key),
        ).fetchall())
        idx = len(rows) + 1
        for off in range(100):
            cand = f"{parent_key}.{idx + off}"
            if not db.execute(
                "SELECT 1 FROM phonos_agent_hypotheses WHERE scope_key = %s AND node_key = %s",
                (scope, cand),
            ).fetchone():
                return cand
    rows = as_dicts(db.execute(
        "SELECT node_key FROM phonos_agent_hypotheses WHERE scope_key = %s AND COALESCE(parent_key, '') = ''",
        (scope,),
    ).fetchall())
    idx = len(rows) + 1
    for off in range(100):
        cand = f"H{idx + off}"
        if not db.execute(
            "SELECT 1 FROM phonos_agent_hypotheses WHERE scope_key = %s AND node_key = %s",
            (scope, cand),
        ).fetchone():
            return cand
    return f"H{idx}_{secrets.token_hex(2)}"


def _norm_conf(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ToolError("confidence must be a number in [0, 1].", kind="invalid_args") from exc
    if 1 < num <= 100:
        num /= 100.0
    if not (0.0 <= num <= 1.0):
        raise ToolError("confidence must be between 0 and 1.", kind="invalid_args")
    return round(num, 3)


def hypothesis_upsert(
    db,
    scope: str,
    *,
    chat_id: int | None = None,
    node_key: str = "",
    parent_key: str = "",
    title: str = "",
    hypothesis: str = "",
    kill_criterion: str = "",
    status: str = "",
    confidence=None,
    evidence_tier: str = "",
    evidence_refs=None,
    add_compute_jobs: int = 0,
    notes: str = "",
) -> dict:
    ensure_schema(db)
    nkey = re.sub(r"[^a-zA-Z0-9_.\-]+", "", str(node_key or "").strip())[:40]
    existing = None
    if nkey:
        existing = _hyp_out(as_dict(db.execute(
            "SELECT * FROM phonos_agent_hypotheses WHERE scope_key = %s AND node_key = %s",
            (scope, nkey),
        ).fetchone()))
    pkey = re.sub(r"[^a-zA-Z0-9_.\-]+", "", str(parent_key or "").strip())[:40]
    if not existing:
        if not nkey:
            nkey = _next_hypothesis_key(db, scope, pkey)
        clean_title = _clean_str(title, 260)
        if not clean_title:
            raise ToolError("A new hypothesis branch requires a title.", kind="invalid_args")
        status_val = _choice(status or "open", HYPOTHESIS_STATUSES, "open", "status")
        tier_val = _choice(evidence_tier or "L5", EVIDENCE_TIERS, "L5", "evidence_tier")
        conf_val = _norm_conf(confidence)
        refs_val = _string_list(evidence_refs)
        db.execute(
            "INSERT INTO phonos_agent_hypotheses "
            "(scope_key, chat_id, node_key, parent_key, title, hypothesis, kill_criterion, status, "
            "confidence, evidence_tier, evidence_refs, compute_jobs, notes) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (scope, chat_id, nkey, pkey or None, clean_title, str(hypothesis or "").strip()[:3000],
             _clean_str(kill_criterion, 400), status_val, conf_val, tier_val,
             json.dumps(refs_val, ensure_ascii=False), max(0, int(add_compute_jobs or 0)),
             str(notes or "").strip()[:2000]),
        )
    else:
        status_val = _choice(status or existing["status"], HYPOTHESIS_STATUSES, existing["status"], "status")
        tier_val = _choice(evidence_tier or existing["evidence_tier"], EVIDENCE_TIERS, existing["evidence_tier"], "evidence_tier")
        conf_val = _norm_conf(confidence) if confidence is not None else existing["confidence"]
        refs_val = list(dict.fromkeys(existing["evidence_refs"] + _string_list(evidence_refs)))[:30]
        jobs_val = existing["compute_jobs"] + max(0, int(add_compute_jobs or 0))
        notes_val = (existing["notes"] + "\n" + str(notes).strip()).strip()[:2000] if notes else existing["notes"]
        db.execute(
            "UPDATE phonos_agent_hypotheses SET title = %s, hypothesis = %s, kill_criterion = %s, "
            "status = %s, confidence = %s, evidence_tier = %s, evidence_refs = %s, compute_jobs = %s, "
            "notes = %s, updated_at = CURRENT_TIMESTAMP WHERE scope_key = %s AND node_key = %s",
            (_clean_str(title or existing["title"], 260),
             str(hypothesis or existing["hypothesis"]).strip()[:3000],
             _clean_str(kill_criterion or existing["kill_criterion"], 400),
             status_val, conf_val, tier_val, json.dumps(refs_val, ensure_ascii=False),
             jobs_val, notes_val, scope, nkey),
        )
    db.commit()
    row = db.execute(
        "SELECT * FROM phonos_agent_hypotheses WHERE scope_key = %s AND node_key = %s", (scope, nkey)
    ).fetchone()
    out = _hyp_out(as_dict(row)) or {}
    campaign_graph.mirror_hypothesis(db, scope, out)
    return out


def hypothesis_list(db, scope: str, *, include_closed: bool = True, limit: int = 80) -> list[dict]:
    ensure_schema(db)
    sql = "SELECT * FROM phonos_agent_hypotheses WHERE scope_key = %s"
    params: list[Any] = [scope]
    if not include_closed:
        sql += " AND status IN ('open', 'exploring', 'promising')"
    sql += " ORDER BY id ASC LIMIT %s"
    params.append(max(1, min(int(limit or 80), 200)))
    return [r for r in (_hyp_out(row) for row in as_dicts(db.execute(sql, tuple(params)).fetchall())) if r]


def render_hypothesis_tree(nodes: list[dict]) -> str:
    if not nodes:
        return "(No hypotheses recorded yet.)"
    by_parent: dict[str, list[dict]] = {}
    keys = {n["node_key"] for n in nodes}
    for n in nodes:
        pk = n.get("parent_key") or ""
        if pk and pk not in keys:
            pk = ""
        by_parent.setdefault(pk, []).append(n)
    lines: list[str] = []

    def walk(parent: str, depth: int) -> None:
        for n in by_parent.get(parent, []):
            indent = "  " * depth
            conf = f" conf={int(round(n['confidence'] * 100))}%" if n.get("confidence") is not None else ""
            jobs = f" jobs={n['compute_jobs']}" if n.get("compute_jobs") else ""
            kill = f" | kill: {n['kill_criterion']}" if n.get("kill_criterion") else ""
            lines.append(f"{indent}- [{n['node_key']} · {n['status']} · {n['evidence_tier']}{conf}{jobs}] {n['title']}{kill}")
            walk(n["node_key"], depth + 1)

    walk("", 0)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 4. Campaign Lifecycle, Phase Milestones & Event-Driven Park-and-Wake
# ---------------------------------------------------------------------------
def _camp_out(row: dict | None) -> dict | None:
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "campaign_id": row["campaign_id"],
        "chat_id": int(row["chat_id"]),
        "scope_key": row["scope_key"],
        "user_id": int(row["user_id"]),
        "title": row["title"],
        "goal": row.get("goal") or "",
        "playbook": row.get("playbook") or "",
        "phase": row.get("phase") or "discovery",
        "status": row.get("status") or "active",
        "wait_job_ids": load_json(row.get("wait_job_ids"), []) or [],
        "wake_policy": row.get("wake_policy") or "all_done",
        "wake_prompt": row.get("wake_prompt") or "",
        "milestones": load_json(row.get("milestones"), []) or [],
        "budget": load_json(row.get("budget"), {}) or {},
        "spent": load_json(row.get("spent"), {}) or {},
        "created_at": str(row.get("created_at") or "")[:19],
        "updated_at": str(row.get("updated_at") or "")[:19],
    }


def latest_campaign(db, chat_id: int) -> dict | None:
    ensure_schema(db)
    row = db.execute(
        "SELECT * FROM phonos_agent_campaigns WHERE chat_id = %s ORDER BY id DESC LIMIT 1",
        (int(chat_id),),
    ).fetchone()
    return _camp_out(as_dict(row))


def campaign_start(
    db,
    *,
    scope: str,
    chat_id: int,
    user_id: int,
    title: str,
    goal: str = "",
    playbook: str = "",
    phase: str = "discovery",
    budget: dict | None = None,
) -> dict:
    ensure_schema(db)
    cid = f"camp_{secrets.token_hex(4)}"
    clean_title = _clean_str(title, 220)
    if not clean_title:
        raise ToolError("Campaign requires a title.", kind="invalid_args")
    db.execute(
        "INSERT INTO phonos_agent_campaigns "
        "(campaign_id, chat_id, scope_key, user_id, title, goal, playbook, phase, status, "
        "wait_job_ids, wake_policy, wake_prompt, milestones, budget, spent) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'active', '[]', 'all_done', '', '[]', %s, '{}')",
        (cid, int(chat_id), scope, int(user_id), clean_title, str(goal or "").strip()[:3000],
         _clean_str(playbook, 80), _clean_str(phase or "discovery", 80),
         json.dumps(budget or {}, ensure_ascii=False)),
    )
    db.commit()
    return latest_campaign(db, chat_id) or {}


def _milestone_simulations(db, scope: str, simulation_ids: list[str] | None = None) -> list[dict]:
    """Stored simulation records (with provenance/metrics) for a milestone."""
    try:
        ensure_schema(db)
        rows = as_dicts(db.execute(
            "SELECT simulation_id, batch_id, engine, status, title, input_path, work_dir, manifest, validation, "
            "metrics, artifacts, error, finished_at, updated_at FROM phonos_agent_simulations "
            "WHERE scope_key = %s ORDER BY updated_at DESC, id DESC LIMIT 60",
            (scope,),
        ).fetchall())
    except Exception:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return []
    wanted = [str(s).strip() for s in (simulation_ids or []) if str(s).strip()]
    out: list[dict] = []
    for row in rows:
        sid = str(row.get("simulation_id") or "")
        if wanted and sid not in wanted:
            continue
        metrics = load_json(row.get("metrics"), {}) or {}
        manifest = load_json(row.get("manifest"), {}) or {}
        validation = load_json(row.get("validation"), {}) or {}
        arts = load_json(row.get("artifacts"), []) or []
        out.append({
            "simulation_id": sid,
            "batch_id": row.get("batch_id") or "",
            "engine": row.get("engine") or "",
            "status": row.get("status") or "",
            "title": row.get("title") or "",
            "input_path": row.get("input_path") or "",
            "work_dir": row.get("work_dir") or "",
            "manifest": manifest if isinstance(manifest, dict) else {},
            "validation": validation if isinstance(validation, dict) else {},
            "metrics": metrics if isinstance(metrics, dict) else {},
            "artifacts": arts if isinstance(arts, list) else [],
            "error": str(row.get("error") or "")[:240],
            "finished_at": str(row.get("finished_at") or "")[:19],
        })
        if len(out) >= (len(wanted) if wanted else 20):
            break
    if wanted:
        order = {sid: i for i, sid in enumerate(wanted)}
        out.sort(key=lambda r: order.get(r["simulation_id"], 999))
    return out


def _sim_metric_text(metrics: dict) -> str:
    keys = ("n_frames", "mean_rmsd_a", "final_rmsd_a", "tail_rmsd_std_a", "converged",
            "rmsf_mean_a", "radius_of_gyration_mean_a", "total_energy_eh", "scf_converged",
            "energy_ev", "steps", "final_potential_energy_kj_mol", "atoms")
    parts = []
    for key in keys:
        if key in metrics and metrics.get(key) is not None:
            val = metrics[key]
            if isinstance(val, float):
                val = round(val, 4)
            parts.append(f"{key}={val}")
    if not parts:
        parts = [f"{k}={v}" for k, v in list(metrics.items())[:5]
                 if isinstance(v, (str, int, float, bool))]
    return ", ".join(parts[:8])


def compile_milestone_markdown(
    db,
    *,
    scope: str,
    chat_id: int,
    phase_completed: str,
    next_phase: str = "",
    summary: str = "",
    key_decisions: list[str] | None = None,
    simulation_ids: list[str] | None = None,
) -> str:
    """Compile a compaction-proof Phase Milestone Markdown document from live DB state."""
    camp = latest_campaign(db, chat_id)
    hyps = hypothesis_list(db, scope, include_closed=True, limit=40)
    rows = ledger_list(db, scope, include_rejected=True, limit=120)
    bb = blackboard_read(db, scope, limit=15)
    sims = _milestone_simulations(db, scope, simulation_ids)
    winners = [r for r in rows if r["status"] in ("pareto", "promoted")]
    controls = [r for r in rows if r["status"] in ("control_pos", "control_neg")]
    dead_ends = [r for r in rows if r["status"] == "rejected"]
    lines = [
        f"# Phase Milestone: {phase_completed}",
        f"**Campaign:** {camp['title'] if camp else 'Project Campaign'}  |  **Next Phase:** {next_phase or 'Synthesis / Completion'}",
        "",
    ]
    if summary:
        lines += ["## Executive Summary", summary.strip(), ""]
    if key_decisions:
        lines += ["## Key Scientific Decisions"] + [f"- {d}" for d in key_decisions] + [""]
    lines += ["## Hypothesis Tree", render_hypothesis_tree(hyps), ""]
    if winners:
        lines += ["## Promoted / Pareto Candidates"]
        for w in winners[:15]:
            m_str = ", ".join(f"{k}={v}" for k, v in list(w["metrics"].items())[:6])
            jobs = ", ".join(w["job_ids"][:4])
            lines.append(f"- **{w['entry_key']}** ({w['name']}, {w['evidence_tier']}): {m_str}" + (f" [jobs: {jobs}]" if jobs else ""))
        lines.append("")
    if controls:
        lines += ["## Calibration Controls"]
        for c in controls[:8]:
            m_str = ", ".join(f"{k}={v}" for k, v in list(c["metrics"].items())[:6])
            lines.append(f"- **{c['entry_key']}** [{c['status']}] ({c['name']}): {m_str}")
        lines.append("")
    if dead_ends:
        lines += ["## Dead Ends & Rejected Approaches (Do Not Repeat)"]
        for d in dead_ends[:15]:
            lines.append(f"- **{d['entry_key']}** ({d['name']}): {d['rejection_reason'] or 'rejected'}")
        lines.append("")
    if bb:
        lines += ["## Key Blackboard Notes"]
        for item in bb[:10]:
            lines.append(f"- [{item['ref']} · {item['kind']}/{item['priority']} · {item['author_role']}] {item['title']}")
        lines.append("")
    if sims:
        lines += ["## Simulations & Provenance"]
        for sim in sims:
            metrics_txt = _sim_metric_text(sim.get("metrics") or {}) or "no metrics recorded"
            arts = ", ".join(
                f"{a.get('uid')} ({a.get('kind')})" if isinstance(a, dict) else str(a)
                for a in (sim.get("artifacts") or [])[:6]
            ) or "none"
            validation = sim.get("validation") or {}
            manifest = sim.get("manifest") if isinstance(sim.get("manifest"), dict) else {}
            provenance = manifest.get("provenance") if isinstance(manifest.get("provenance"), dict) else {}
            quality = validation.get("structure_quality") if isinstance(validation.get("structure_quality"), dict) else {}
            warns = list(validation.get("warnings") or [])
            sha = str(provenance.get("input_sha256") or (validation.get("provenance") or {}).get("input_sha256") or "")
            provenance_bits = [f"engine={sim.get('engine')}", f"status={sim.get('status')}"]
            if sim.get("batch_id"):
                provenance_bits.append(f"batch={sim.get('batch_id')}")
            if sim.get("input_path"):
                provenance_bits.append(f"input={sim.get('input_path')}")
            if sha:
                provenance_bits.append(f"sha256={sha[:16]}…")
            if quality:
                if "hydrogens_present" in quality:
                    provenance_bits.append(f"hydrogens={'yes' if quality.get('hydrogens_present') else 'no'}")
                if quality.get("clashes"):
                    provenance_bits.append(f"clashes={quality.get('clashes')}")
            lines.append(f"- **{sim.get('simulation_id')}** ({sim.get('title') or 'simulation'}): "
                         + "; ".join(provenance_bits))
            lines.append(f"  - Metrics: {metrics_txt}")
            lines.append(f"  - Artifacts: {arts}")
            lines.append(f"  - Validation warnings: {len(warns)}"
                         + (f" — {'; '.join(str(w) for w in warns[:3])}" if warns else ""))
            if sim.get("error"):
                lines.append(f"  - Error: {sim.get('error')}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _check_job_statuses(db, job_ids: list[str]) -> dict[str, dict]:
    """Read current statuses of Phonos jobs from ``jobs`` (never raises)."""
    out: dict[str, dict] = {}
    if not job_ids:
        return out
    try:
        placeholders = ", ".join(["%s"] * len(job_ids))
        rows = as_dicts(db.execute(
            f"SELECT job_id, model, status, message, updated_at FROM jobs "
            f"WHERE job_id IN ({placeholders})",
            tuple(job_ids),
        ).fetchall())
        for r in rows:
            jid = str(r.get("job_id") or "")
            if jid:
                status = str(r.get("status") or "unknown").strip().lower()
                out[jid] = {
                    "job_id": jid,
                    "model_type": r.get("model") or "",
                    "status": status,
                    "error": str(r.get("message") or "")[:240] if status in _FAILED_JOB_STATUSES else "",
                }
    except Exception:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    return out


def _wake_triggered(wait_job_ids: list[str], statuses: dict[str, dict], policy: str) -> tuple[bool, str]:
    if not wait_job_ids:
        return False, ""
    done = [jid for jid in wait_job_ids if (statuses.get(jid) or {}).get("status") in _TERMINAL_JOB_STATUSES]
    failed = [jid for jid in wait_job_ids if (statuses.get(jid) or {}).get("status") in _FAILED_JOB_STATUSES]
    if policy == "any_failed" and failed:
        return True, f"{len(failed)}/{len(wait_job_ids)} job(s) failed ({', '.join(failed[:4])})"
    if policy == "any_done" and done:
        return True, f"{len(done)}/{len(wait_job_ids)} job(s) finished ({', '.join(done[:4])})"
    if len(done) == len(wait_job_ids):
        return True, f"All {len(done)}/{len(wait_job_ids)} waited job(s) reached terminal state"
    return False, ""


def poll_parked_campaigns_once(flask_app, *, kick: bool | None = None) -> list[dict]:
    """Check every parked/waiting campaign once; wake those whose jobs satisfied wake_policy."""
    woken: list[dict] = []
    if flask_app is None:
        return woken
    should_kick = (not bool(flask_app.config.get("TESTING"))) if kick is None else bool(kick)
    with flask_app.app_context(), independent_db() as db:
        ensure_schema(db)
        rows = as_dicts(db.execute(
            "SELECT * FROM phonos_agent_campaigns WHERE status = 'waiting_jobs' ORDER BY updated_at ASC LIMIT 30"
        ).fetchall())
        for raw in rows:
            camp = _camp_out(raw)
            if not camp or not camp["wait_job_ids"]:
                continue
            statuses = _check_job_statuses(db, camp["wait_job_ids"])
            ready, reason = _wake_triggered(camp["wait_job_ids"], statuses, camp["wake_policy"])
            if not ready:
                continue
            # Claim atomically so two workers never wake the same campaign twice.
            cur = db.execute(
                "UPDATE phonos_agent_campaigns SET status = 'active', wait_job_ids = '[]', "
                "updated_at = CURRENT_TIMESTAMP WHERE id = %s AND status = 'waiting_jobs'",
                (camp["id"],),
            )
            db.commit()
            if (cur.rowcount or 0) < 1:
                continue
            lines = [
                f"[campaign wake: {camp['campaign_id']} — {camp['title']}]",
                f"Wake trigger: {reason}.",
                "Job outcomes:",
            ]
            for jid in camp["wait_job_ids"]:
                st = statuses.get(jid) or {"status": "unknown"}
                err = f" (error: {st['error']})" if st.get("error") else ""
                lines.append(f"- {jid} ({st.get('model_type') or 'model'}): {st.get('status')}{err}")
            if camp["wake_prompt"]:
                lines += ["", "Scheduled resume instructions:", camp["wake_prompt"]]
            lines.append("\nInspect outputs with job_scores/compare_jobs, update the candidate ledger, and continue the campaign.")
            wake_msg = "\n".join(lines)
            queued = msgqueue.add(
                db, camp["chat_id"], camp["user_id"], wake_msg,
                context={}, extras={"campaign_wake": camp["campaign_id"]}, priority=2,
            )
            woken.append({"campaign_id": camp["campaign_id"], "chat_id": camp["chat_id"],
                          "reason": reason, "queued": bool(queued)})
            if should_kick:
                try:
                    from . import router as agent_router
                    agent_router._kick(flask_app, camp["chat_id"])
                except Exception:  # noqa: BLE001 - queued message still persists if kick is unavailable
                    pass
    return woken


def ensure_wake_watcher(flask_app) -> None:
    """Start the lightweight background watcher lazily when a campaign parks on jobs."""
    global _WATCHER_THREAD
    if flask_app is None or flask_app.config.get("TESTING"):
        return
    with _WATCHER_LOCK:
        if _WATCHER_THREAD is not None and _WATCHER_THREAD.is_alive():
            return
        _WATCHER_STOP.clear()

        def _loop() -> None:
            while not _WATCHER_STOP.is_set():
                try:
                    poll_parked_campaigns_once(flask_app)
                except Exception:  # noqa: BLE001
                    pass
                _WATCHER_STOP.wait(_WATCHER_INTERVAL_S)

        _WATCHER_THREAD = threading.Thread(target=_loop, daemon=True, name="pandora-campaign-watcher")
        _WATCHER_THREAD.start()


# ---------------------------------------------------------------------------
# Prompt & Helios Digests (compaction-proof scientific state)
# ---------------------------------------------------------------------------
def campaign_digest(db, scope_key: str, chat_id: int | None = None, *, max_chars: int = 1600) -> str:
    """Compact scientific state block injected into the Session prompt so long turns never lose state."""
    if db is None or not scope_key:
        return ""
    try:
        ensure_schema(db)
        camp = latest_campaign(db, chat_id) if chat_id else None
        hyps = hypothesis_list(db, scope_key, include_closed=False, limit=12)
        rows = ledger_list(db, scope_key, include_rejected=True, limit=80)
        bb = blackboard_read(db, scope_key, min_priority="high", limit=6)
    except Exception:  # noqa: BLE001
        return ""

    if not camp and not hyps and not rows and not bb:
        return ""

    lines: list[str] = ["### Scientific campaign state (persisted — survives context compaction)"]
    if camp:
        w = f", waiting on {len(camp['wait_job_ids'])} job(s)" if camp["wait_job_ids"] else ""
        lines.append(
            f"- Campaign `{camp['campaign_id']}`: **{camp['title']}** "
            f"[phase={camp['phase']}, status={camp['status']}{w}"
            + (f", playbook={camp['playbook']}" if camp["playbook"] else "") + "]"
        )
        if camp["milestones"]:
            last_m = camp["milestones"][-1]
            lines.append(f"  Latest milestone: {last_m.get('phase')} (artifact `{last_m.get('artifact_uid')}`)")
    if hyps:
        hbits = [f"{h['node_key']}({h['status']},{h['evidence_tier']}): {h['title'][:60]}" for h in hyps[:6]]
        lines.append("- Active hypotheses: " + " | ".join(hbits))
    if rows:
        pareto = [r for r in rows if r["status"] in ("pareto", "promoted")]
        controls = [r for r in rows if r["status"] in ("control_pos", "control_neg")]
        dead = [r for r in rows if r["status"] == "rejected"]
        active = [r for r in rows if r["status"] == "active"]
        lines.append(
            f"- Candidate ledger: {len(pareto)} pareto/promoted, {len(active)} active, "
            f"{len(controls)} controls, {len(dead)} dead ends."
        )
        if pareto:
            top_bits = []
            for p in pareto[:4]:
                m = ", ".join(f"{k}={v}" for k, v in list(p["metrics"].items())[:3])
                top_bits.append(f"{p['entry_key']}({p['name'][:28]}: {m})")
            lines.append("  Top Pareto: " + "; ".join(top_bits))
        if dead:
            d_bits = [f"{d['entry_key']}({d['name'][:24]}: {d['rejection_reason'][:45] or 'rejected'})" for d in dead[:4]]
            lines.append("  Dead ends (do NOT repeat): " + "; ".join(d_bits))
    if bb:
        lines.append("- High-priority Blackboard alerts:")
        for b in bb[:4]:
            lines.append(f"  * [{b['ref']} {b['kind']}/{b['priority']}] {b['title'][:90]}")
    text = "\n".join(lines) + "\n"
    return text[:max_chars]


def snapshot_for_helios(db, scope_key: str, chat_id: int | None = None) -> dict:
    """Structured campaign/ledger/hypothesis/team snapshot for Helios Mission Control."""
    if db is None or not scope_key:
        return {}
    try:
        ensure_schema(db)
        camp = latest_campaign(db, chat_id) if chat_id else None
        hyps = hypothesis_list(db, scope_key, include_closed=True, limit=16)
        rows = ledger_list(db, scope_key, include_rejected=True, limit=40)
        bb = blackboard_read(db, scope_key, limit=10)
        leads = []
        if chat_id:
            lrows = as_dicts(db.execute(
                "SELECT lead_id, role, codename, status, jobs_used, max_jobs, steps_used, "
                "children_spawned, model, summary FROM phonos_agent_team_leads "
                "WHERE chat_id = %s ORDER BY id ASC LIMIT 12",
                (int(chat_id),),
            ).fetchall())
            leads = lrows
        return {
            "campaign": camp,
            "hypotheses": hyps[:12],
            "ledger_summary": {
                "total": len(rows),
                "pareto": [r for r in rows if r["status"] in ("pareto", "promoted")][:8],
                "controls": [r for r in rows if r["status"] in ("control_pos", "control_neg")][:6],
                "dead_ends": [r for r in rows if r["status"] == "rejected"][:6],
            },
            "blackboard": bb[:8],
            "team_leads": leads,
        }
    except Exception:  # noqa: BLE001
        return {}


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------
def tool_blackboard_post(ctx: ToolContext, args: dict) -> dict:
    _require_writable(ctx)
    scope = scope_key_for(ctx)
    author_id = str((ctx.extras or {}).get("lead_id") or "orchestrator")
    author_role = str((ctx.extras or {}).get("lead_role") or "orchestrator")
    item = blackboard_post(
        ctx.db, scope, chat_id=ctx.chat_id, author_id=author_id, author_role=author_role,
        kind=str(args.get("kind") or "finding"), priority=str(args.get("priority") or "normal"),
        title=str(args.get("title") or ""), body=str(args.get("body") or ""), refs=args.get("refs"),
    )
    return {"ok": True, "entry": item, "summary": f"Posted Blackboard {item['ref']} ({item['kind']}/{item['priority']}): {item['title']}"}


def tool_blackboard_read(ctx: ToolContext, args: dict) -> dict:
    scope = scope_key_for(ctx)
    items = blackboard_read(
        ctx.db, scope,
        since_id=int(args.get("since_id") or 0),
        kind=str(args.get("kind") or ""),
        min_priority=str(args.get("min_priority") or ""),
        limit=int(args.get("limit") or 20),
    )
    return {"ok": True, "entries": items, "count": len(items),
            "summary": f"{len(items)} Blackboard entry/entries in scope."}


def tool_ledger_record(ctx: ToolContext, args: dict) -> dict:
    _require_writable(ctx)
    scope = scope_key_for(ctx)
    author = str((ctx.extras or {}).get("lead_id") or "orchestrator")
    batch = args.get("items")
    records = batch if isinstance(batch, list) and batch else [args]
    saved: list[dict] = []
    for rec in records[:40]:
        if not isinstance(rec, dict):
            continue
        saved.append(ledger_upsert(
            ctx.db, scope, chat_id=ctx.chat_id,
            entry_key=str(rec.get("entry_key") or ""),
            kind=str(rec.get("kind") or args.get("kind") or "candidate"),
            name=str(rec.get("name") or ""),
            identifier=str(rec.get("identifier") or ""),
            parent_ref=str(rec.get("parent_ref") or ""),
            generation=int(rec.get("generation") or args.get("generation") or 1),
            stage=str(rec.get("stage") or args.get("stage") or ""),
            metrics=rec.get("metrics") if isinstance(rec.get("metrics"), dict) else None,
            job_ids=rec.get("job_ids"),
            evidence_tier=str(rec.get("evidence_tier") or args.get("evidence_tier") or "L4"),
            status=str(rec.get("status") or args.get("status") or "active"),
            rejection_reason=str(rec.get("rejection_reason") or ""),
            notes=str(rec.get("notes") or ""),
            author=author,
        ))
    if not saved:
        raise ToolError("Provide candidate fields or a non-empty 'items' list.", kind="invalid_args")
    keys = ", ".join(s["entry_key"] for s in saved[:8])
    return {"ok": True, "entries": saved, "count": len(saved),
            "summary": f"Recorded {len(saved)} ledger entry/entries ({keys})."}


def tool_ledger_query(ctx: ToolContext, args: dict) -> dict:
    scope = scope_key_for(ctx)
    items = ledger_list(
        ctx.db, scope,
        kind=str(args.get("kind") or ""),
        stage=str(args.get("stage") or ""),
        status=str(args.get("status") or ""),
        include_rejected=bool(args.get("include_rejected", True)),
        limit=int(args.get("limit") or 60),
    )
    return {"ok": True, "entries": items, "count": len(items),
            "summary": f"{len(items)} ledger entry/entries returned."}


def tool_pareto_rank(ctx: ToolContext, args: dict) -> dict:
    scope = scope_key_for(ctx)
    mark = bool(args.get("mark_pareto", False))
    if mark:
        _require_writable(ctx)
    return pareto_rank_entries(
        ctx.db, scope,
        objectives=args.get("objectives") or [],
        kind=str(args.get("kind") or ""),
        stage=str(args.get("stage") or ""),
        mark_pareto=mark,
    )


def tool_hypothesis_add(ctx: ToolContext, args: dict) -> dict:
    _require_writable(ctx)
    scope = scope_key_for(ctx)
    node = hypothesis_upsert(
        ctx.db, scope, chat_id=ctx.chat_id,
        node_key=str(args.get("node_key") or ""),
        parent_key=str(args.get("parent_key") or ""),
        title=str(args.get("title") or ""),
        hypothesis=str(args.get("hypothesis") or ""),
        kill_criterion=str(args.get("kill_criterion") or ""),
        status=str(args.get("status") or "open"),
        confidence=args.get("confidence"),
        evidence_tier=str(args.get("evidence_tier") or "L5"),
        evidence_refs=args.get("evidence_refs"),
        add_compute_jobs=int(args.get("compute_jobs") or 0),
        notes=str(args.get("notes") or ""),
    )
    return {"ok": True, "hypothesis": node,
            "summary": f"Recorded hypothesis {node['node_key']} ({node['status']}, {node['evidence_tier']}): {node['title']}"}


def tool_hypothesis_update(ctx: ToolContext, args: dict) -> dict:
    _require_writable(ctx)
    scope = scope_key_for(ctx)
    nkey = str(args.get("node_key") or "").strip()
    if not nkey:
        raise ToolError("node_key is required (e.g. H1, H1.1).", kind="invalid_args")
    existing = db_row = ctx.db.execute(
        "SELECT 1 FROM phonos_agent_hypotheses WHERE scope_key = %s AND node_key = %s",
        (scope, nkey),
    ).fetchone()
    if not existing:
        raise ToolError(f"Unknown hypothesis node_key '{nkey}'.", kind="not_found")
    _ = db_row
    node = hypothesis_upsert(
        ctx.db, scope, chat_id=ctx.chat_id,
        node_key=nkey,
        title=str(args.get("title") or ""),
        hypothesis=str(args.get("hypothesis") or ""),
        kill_criterion=str(args.get("kill_criterion") or ""),
        status=str(args.get("status") or ""),
        confidence=args.get("confidence"),
        evidence_tier=str(args.get("evidence_tier") or ""),
        evidence_refs=args.get("evidence_refs"),
        add_compute_jobs=int(args.get("add_compute_jobs") or 0),
        notes=str(args.get("notes") or ""),
    )
    return {"ok": True, "hypothesis": node,
            "summary": f"Updated hypothesis {node['node_key']} -> {node['status']} ({node['evidence_tier']})."}


def tool_hypothesis_tree(ctx: ToolContext, args: dict) -> dict:
    scope = scope_key_for(ctx)
    nodes = hypothesis_list(ctx.db, scope, include_closed=bool(args.get("include_closed", True)))
    return {
        "ok": True,
        "hypotheses": nodes,
        "tree": render_hypothesis_tree(nodes),
        "count": len(nodes),
        "summary": f"Hypothesis tree has {len(nodes)} branch(es).",
    }


def tool_campaign_start(ctx: ToolContext, args: dict) -> dict:
    _require_writable(ctx)
    if not ctx.chat_id:
        raise ToolError("Campaigns require an active chat.", kind="unavailable")
    scope = scope_key_for(ctx)
    camp = campaign_start(
        ctx.db, scope=scope, chat_id=ctx.chat_id, user_id=ctx.user_id,
        title=str(args.get("title") or ""),
        goal=str(args.get("goal") or ""),
        playbook=str(args.get("playbook") or ""),
        phase=str(args.get("phase") or "discovery"),
        budget=args.get("budget") if isinstance(args.get("budget"), dict) else None,
    )
    return {"ok": True, "campaign": camp,
            "summary": f"Started campaign {camp['campaign_id']}: {camp['title']} (phase={camp['phase']})."}


def tool_campaign_milestone(ctx: ToolContext, args: dict) -> dict:
    _require_writable(ctx)
    if not ctx.chat_id:
        raise ToolError("Campaign milestones require an active chat.", kind="unavailable")
    scope = scope_key_for(ctx)
    phase_completed = _clean_str(args.get("phase_completed") or args.get("phase") or "Phase Milestone", 100)
    next_phase = _clean_str(args.get("next_phase") or "", 100)
    summary = str(args.get("summary") or "").strip()
    decisions = _string_list(args.get("key_decisions"), limit=20, item_limit=240)
    sim_ids = _string_list(args.get("simulation_ids") or args.get("sim_ids"), limit=40, item_limit=80)
    sims = _milestone_simulations(ctx.db, scope, sim_ids or None)
    md = compile_milestone_markdown(
        ctx.db, scope=scope, chat_id=ctx.chat_id,
        phase_completed=phase_completed, next_phase=next_phase,
        summary=summary, key_decisions=decisions, simulation_ids=sim_ids or None,
    )
    project_id = getattr((ctx.extras or {}).get("scope"), "project_id", None)
    art = artifacts.create(
        ctx.db, user_id=ctx.user_id, chat_id=ctx.chat_id, project_id=project_id,
        kind="markdown", title=f"Milestone · {phase_completed}"[:120],
        content=md, note=f"Phase milestone ({phase_completed} -> {next_phase or 'done'})",
    )
    linked: list[dict] = []
    seen_uids: set[str] = set()
    for sim in sims:
        for a in sim.get("artifacts") or []:
            if not isinstance(a, dict):
                continue
            uid = str(a.get("uid") or "")
            if not uid or uid in seen_uids:
                continue
            seen_uids.add(uid)
            linked.append({"uid": uid, "kind": a.get("kind") or "", "title": a.get("title") or uid,
                           "simulation_id": sim.get("simulation_id")})
            if len(linked) >= 8:
                break
        if len(linked) >= 8:
            break
    sim_summary = [{
        "simulation_id": s["simulation_id"], "engine": s["engine"], "status": s["status"],
        "title": s["title"], "metrics": s["metrics"], "warnings": len(
            (s.get("validation") or {}).get("warnings") or []), "artifacts": s["artifacts"],
    } for s in sims]
    camp = latest_campaign(ctx.db, ctx.chat_id)
    if camp:
        milestones = list(camp["milestones"])
        milestones.append({"phase": phase_completed, "next_phase": next_phase, "artifact_uid": art["uid"],
                           "simulation_ids": [s["simulation_id"] for s in sims],
                           "linked_artifacts": [a["uid"] for a in linked]})
        new_status = "completed" if bool(args.get("complete_campaign")) else "active"
        ctx.db.execute(
            "UPDATE phonos_agent_campaigns SET phase = %s, status = %s, milestones = %s, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (next_phase or phase_completed, new_status, json.dumps(milestones, ensure_ascii=False), camp["id"]),
        )
        ctx.db.commit()
    event = artifacts.event_payload(art, action="created")
    event["artifact"] = {"uid": art["uid"], "kind": art["kind"], "title": art["title"],
                         "version": art["version"]}
    if linked:
        event["linked_artifacts"] = linked
    out = {
        "ok": True,
        "artifact_uid": art["uid"],
        "artifact": {"uid": art["uid"], "version": art["version"], "kind": art["kind"],
                     "title": art["title"], "filename": art["filename"], "size": art["size"]},
        "phase_completed": phase_completed,
        "next_phase": next_phase,
        "simulations": sim_summary,
        "simulation_ids": [s["simulation_id"] for s in sims],
        "linked_artifacts": linked,
        "_artifact_event": event,
        "summary": (f"Compiled verified Phase Milestone '{phase_completed}' -> artifact {art['uid']}"
                    + (f" (including {len(sim_summary)} simulation(s) with provenance)" if sim_summary else "")
                    + "."),
    }
    if linked:
        out["_artifact_events"] = [{
            "type": "artifact", "action": "linked", "display": "inline",
            "uid": a["uid"], "kind": a["kind"], "title": a["title"], "version": None,
            "simulation_id": a.get("simulation_id"),
        } for a in linked]
    return out


def tool_campaign_park(ctx: ToolContext, args: dict) -> dict:
    _require_writable(ctx)
    if not ctx.chat_id:
        raise ToolError("Parking a campaign requires an active chat.", kind="unavailable")
    scope = scope_key_for(ctx)
    wait_jobs = _string_list(args.get("wait_job_ids") or args.get("job_ids"), limit=30, item_limit=100)
    if not wait_jobs:
        raise ToolError("wait_job_ids must list at least one Phonos job_id to wait on.", kind="invalid_args")
    wake_policy = _choice(args.get("wake_policy") or "all_done", WAKE_POLICIES, "all_done", "wake_policy")
    wake_prompt = str(args.get("wake_prompt") or args.get("resume_instructions") or "").strip()[:2000]
    camp = latest_campaign(ctx.db, ctx.chat_id)
    if not camp:
        camp = campaign_start(
            ctx.db, scope=scope, chat_id=ctx.chat_id, user_id=ctx.user_id,
            title=_clean_str(args.get("title") or "Long-Horizon Scientific Campaign", 180),
        )
    ctx.db.execute(
        "UPDATE phonos_agent_campaigns SET status = 'waiting_jobs', wait_job_ids = %s, "
        "wake_policy = %s, wake_prompt = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
        (json.dumps(wait_jobs, ensure_ascii=False), wake_policy, wake_prompt, camp["id"]),
    )
    ctx.db.commit()
    try:
        from flask import current_app
        ensure_wake_watcher(current_app._get_current_object())
    except Exception:  # noqa: BLE001
        pass
    return {
        "ok": True,
        "campaign_id": camp["campaign_id"],
        "status": "waiting_jobs",
        "wait_job_ids": wait_jobs,
        "wake_policy": wake_policy,
        "summary": (
            f"Campaign {camp['campaign_id']} parked waiting on {len(wait_jobs)} job(s) ({wake_policy}). "
            "Pandora will wake automatically when jobs complete — you may report current status and end this turn cleanly."
        ),
    }


def tool_record_project_lesson(ctx: ToolContext, args: dict) -> dict:
    _require_writable(ctx)
    scope = scope_key_for(ctx)
    cue = str(args.get("cue") or "").strip()
    lesson = str(args.get("lesson") or "").strip()
    evidence = str(args.get("evidence") or "").strip()
    confidence = str(args.get("confidence") or "medium").strip().lower()
    saved = lessons.record(
        ctx.db, cue=cue, lesson=lesson, evidence=evidence,
        confidence=confidence, source="project_lesson", scope_key=scope,
    )
    if not saved:
        raise ToolError("Lesson rejected: cue (>=12 chars) and lesson (>=20 chars) are required.", kind="invalid_args")
    return {
        "ok": True,
        "lesson": saved,
        "summary": f"Saved project-scoped lesson in {scope} (confidence={saved.get('confidence')}).",
    }


CAMPAIGN_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="blackboard_post",
        description=(
            "Post a structured finding, constraint, blocker, control calibration, decision, or cross-team handoff "
            "to the project's Shared Scientific Blackboard so the Orchestrator and active Team Leads stay synchronized."
        ),
        parameters={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(BLACKBOARD_KINDS), "description": "Entry type."},
                "priority": {"type": "string", "enum": list(BLACKBOARD_PRIORITIES), "description": "Urgency (high/critical entries auto-inject to peer Team Leads)."},
                "title": {"type": "string", "description": "Short headline of the finding/constraint."},
                "body": {"type": "string", "description": "Detailed verified evidence, numbers, or handoff instructions."},
                "refs": {"type": "array", "items": {"type": "string"}, "description": "Grounded refs (job_id, PDB, UniProt, PMID, artifact_uid, C1, H1)."},
            },
            "required": ["title"],
        },
        handler=tool_blackboard_post,
        category="Journal",
        mutates=True,
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="blackboard_read",
        description="Read recent entries from the Shared Scientific Blackboard (findings, constraints, blockers, handoffs).",
        parameters={
            "type": "object",
            "properties": {
                "since_id": {"type": "integer", "description": "Only return entries newer than this id."},
                "kind": {"type": "string", "enum": list(BLACKBOARD_KINDS)},
                "min_priority": {"type": "string", "enum": list(BLACKBOARD_PRIORITIES)},
                "limit": {"type": "integer", "description": "Max rows (default 20)."},
            },
        },
        handler=tool_blackboard_read,
        category="Journal",
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="ledger_record",
        description=(
            "Record or update candidate designs, mutations, ligands, variants, positive/negative calibration controls "
            "(status='control_pos'|'control_neg'), or rejected dead ends (status='rejected' + rejection_reason) in the "
            "persistent Scientific Candidate Ledger so metrics and dead ends survive context compaction across long campaigns."
        ),
        parameters={
            "type": "object",
            "properties": {
                "entry_key": {"type": "string", "description": "Optional stable id (e.g. C1, CTRL_POS_1); auto-assigned if omitted."},
                "kind": {"type": "string", "enum": list(LEDGER_KINDS)},
                "name": {"type": "string", "description": "Human label (e.g. 'Binder_07', 'R248W', 'CoCrystal_Erlotinib')."},
                "identifier": {"type": "string", "description": "Sequence, SMILES, hg38 variant, or accession."},
                "parent_ref": {"type": "string", "description": "Parent candidate key (for DMTA lineage)."},
                "generation": {"type": "integer", "description": "DMTA round number (1, 2, 3...)."},
                "stage": {"type": "string", "description": "Pipeline stage (e.g. 'admet_triage', 'boltz2_cofold')."},
                "metrics": {"type": "object", "description": "Numeric metrics dict (e.g. {boltz_iptm: 0.84, of3_rmsd: 1.4, ddg: -1.1})."},
                "job_ids": {"type": "array", "items": {"type": "string"}, "description": "Phonos job IDs backing these metrics."},
                "evidence_tier": {"type": "string", "enum": list(EVIDENCE_TIERS), "description": "L1=wet-lab paper, L2=curated DB, L3=orthogonal multi-model, L4=single model, L5=hypothesis."},
                "status": {"type": "string", "enum": list(LEDGER_STATUSES)},
                "rejection_reason": {"type": "string", "description": "Why this candidate/approach failed (for dead-end registry)."},
                "notes": {"type": "string"},
                "items": {"type": "array", "items": {"type": "object"}, "description": "Optional batch list of candidate dicts (up to 40)."},
            },
        },
        handler=tool_ledger_record,
        category="Journal",
        mutates=True,
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="ledger_query",
        description="Query the persistent Scientific Candidate Ledger (active candidates, Pareto winners, controls, or dead ends).",
        parameters={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(LEDGER_KINDS)},
                "stage": {"type": "string"},
                "status": {"type": "string", "enum": list(LEDGER_STATUSES)},
                "include_rejected": {"type": "boolean"},
                "limit": {"type": "integer"},
            },
        },
        handler=tool_ledger_query,
        category="Journal",
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="pareto_rank",
        description=(
            "Deterministically compute the non-dominated Pareto frontier over candidates in the Scientific Ledger "
            "across multiple maximize/minimize objectives with optional hard thresholds, automatically checking for "
            "missing positive/negative calibration controls and single-model over-reliance."
        ),
        parameters={
            "type": "object",
            "properties": {
                "objectives": {
                    "type": "array",
                    "description": "List of {metric, goal: 'max'|'min', min_threshold?, max_threshold?}.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "metric": {"type": "string"},
                            "goal": {"type": "string", "enum": ["max", "min"]},
                            "min_threshold": {"type": "number"},
                            "max_threshold": {"type": "number"},
                        },
                        "required": ["metric", "goal"],
                    },
                },
                "kind": {"type": "string", "enum": list(LEDGER_KINDS)},
                "stage": {"type": "string"},
                "mark_pareto": {"type": "boolean", "description": "If true, mark non-dominated winners as status='pareto'."},
            },
            "required": ["objectives"],
        },
        handler=tool_pareto_rank,
        category="Journal",
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="hypothesis_add",
        description=(
            "Add a branch to the persistent Scientific Hypothesis Tree (H1, H1.1, H2...) with an explicit "
            "pre-registered kill_criterion (falsification rule), confidence (0-1), and evidence tier (L1..L5)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "node_key": {"type": "string", "description": "Optional key (e.g. H1, H1.2); auto-assigned if omitted."},
                "parent_key": {"type": "string", "description": "Parent hypothesis key for sub-hypotheses."},
                "title": {"type": "string"},
                "hypothesis": {"type": "string", "description": "Mechanistic or design hypothesis statement."},
                "kill_criterion": {"type": "string", "description": "Concrete quantitative falsification rule to prune this branch."},
                "status": {"type": "string", "enum": list(HYPOTHESIS_STATUSES)},
                "confidence": {"type": "number", "description": "Confidence 0..1."},
                "evidence_tier": {"type": "string", "enum": list(EVIDENCE_TIERS)},
                "evidence_refs": {"type": "array", "items": {"type": "string"}},
                "compute_jobs": {"type": "integer"},
                "notes": {"type": "string"},
            },
            "required": ["title"],
        },
        handler=tool_hypothesis_add,
        category="Journal",
        mutates=True,
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="hypothesis_update",
        description="Update a Hypothesis Tree branch's status (exploring/promising/supported/refuted/pruned), confidence, evidence tier, or compute job count.",
        parameters={
            "type": "object",
            "properties": {
                "node_key": {"type": "string"},
                "status": {"type": "string", "enum": list(HYPOTHESIS_STATUSES)},
                "confidence": {"type": "number"},
                "evidence_tier": {"type": "string", "enum": list(EVIDENCE_TIERS)},
                "evidence_refs": {"type": "array", "items": {"type": "string"}},
                "add_compute_jobs": {"type": "integer"},
                "kill_criterion": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["node_key"],
        },
        handler=tool_hypothesis_update,
        category="Journal",
        mutates=True,
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="hypothesis_tree",
        description="View the project's branching Hypothesis & Strategy Tree with confidence, evidence tiers, compute spend, and kill criteria.",
        parameters={
            "type": "object",
            "properties": {"include_closed": {"type": "boolean"}},
        },
        handler=tool_hypothesis_tree,
        category="Journal",
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="campaign_start",
        description="Initialize a persisted multi-stage Long-Horizon Scientific Campaign with goal, playbook, phase, and compute budget.",
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "goal": {"type": "string"},
                "playbook": {"type": "string", "description": "Optional playbook id."},
                "phase": {"type": "string", "description": "Starting phase name (e.g. 'Phase 1: Target Discovery')."},
                "budget": {"type": "object", "description": "Optional budget limits (e.g. {max_jobs: 24, max_leads: 4})."},
            },
            "required": ["title"],
        },
        handler=tool_campaign_start,
        category="Journal",
        mutates=True,
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="campaign_milestone",
        description=(
            "Compile the completed phase into a verified Phase Milestone Markdown Artifact (pinning Hypothesis Tree, "
            "Pareto winners, controls, dead ends, Blackboard decisions, and simulation runs with metrics/provenance "
            "and linked artifacts; pass simulation_ids to choose runs) and advance the campaign phase."
        ),
        parameters={
            "type": "object",
            "properties": {
                "phase_completed": {"type": "string"},
                "next_phase": {"type": "string"},
                "summary": {"type": "string"},
                "key_decisions": {"type": "array", "items": {"type": "string"}},
                "simulation_ids": {"type": "array", "items": {"type": "string"},
                                   "description": "Simulation ids to pin in the milestone provenance section "
                                                  "(defaults to the latest simulations in scope)."},
                "complete_campaign": {"type": "boolean"},
            },
            "required": ["phase_completed"],
        },
        handler=tool_campaign_milestone,
        category="Journal",
        mutates=True,
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="campaign_park",
        description=(
            "Park a long-horizon campaign cleanly while slow bio-model jobs (up to 60 min) execute in the background, "
            "instead of burning turn steps polling wait_for_job. Pandora automatically wakes this chat and resumes "
            "with your wake_prompt once the jobs satisfy wake_policy."
        ),
        parameters={
            "type": "object",
            "properties": {
                "wait_job_ids": {"type": "array", "items": {"type": "string"}, "description": "Job IDs to wait on."},
                "wake_policy": {"type": "string", "enum": list(WAKE_POLICIES), "description": "all_done (default), any_done, or any_failed."},
                "wake_prompt": {"type": "string", "description": "Exact instructions for what to execute when jobs complete."},
                "title": {"type": "string", "description": "Optional campaign title if none started yet."},
            },
            "required": ["wait_job_ids"],
        },
        handler=tool_campaign_park,
        category="Journal",
        mutates=True,
        tags=("pack:journal",),
    ),
    ToolSpec(
        name="record_project_lesson",
        description=(
            "Record a reusable project-specific scientific or compute-fleet lesson (e.g. cofactor retention rule, "
            "chain numbering offset, or model memory quirk) injected into future turns of THIS project only."
        ),
        parameters={
            "type": "object",
            "properties": {
                "cue": {"type": "string", "description": "Situation shape when this lesson applies (>=12 chars)."},
                "lesson": {"type": "string", "description": "Actionable scientific/technical guidance (>=20 chars)."},
                "evidence": {"type": "string", "description": "Job id, paper, or observation backing this lesson."},
                "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
            },
            "required": ["cue", "lesson"],
        },
        handler=tool_record_project_lesson,
        category="Journal",
        mutates=True,
        tags=("pack:journal",),
    ),
]
