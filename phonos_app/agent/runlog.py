"""Durable turn receipts. Never store tool arguments, model text or credentials here."""
from __future__ import annotations

from contextvars import ContextVar
import hashlib
import json
import re

from .db import as_dict, as_dicts, jsonable, load_json

current = ContextVar("pandora_run_id", default=None)
STATS = ("prompt_tokens", "completion_tokens", "context_pct", "tool_calls", "tool_errors",
         "retries", "cost", "duration_s", "steps", "step_limit", "resumed", "verification_warnings",
         "escalations", "escalations_blocked", "escalation_limit")


def bind_input(db, run_id, chat_id, message_id):
    """Called in the same transaction that consumes the queued input."""
    if run_id is not None:
        cur = db.execute("UPDATE phonos_agent_runs SET input_id=%s WHERE id=%s AND chat_id=%s "
                         "AND status='running' AND input_id=0", (message_id, run_id, chat_id))
        if cur.rowcount != 1:
            raise RuntimeError("The turn no longer owns this input")


def start(db, run_id, input_id, step, name, signature, guarded):
    """Reserve a write before dispatch. NULL keys let reads repeat freely."""
    if run_id is None:
        return None, None
    key = hashlib.sha256(f"{input_id}:{signature}".encode("utf-8", "replace")).hexdigest() if guarded else None
    cur = db.execute(
        "INSERT INTO phonos_agent_actions (run_id,input_id,step,tool,action_key,state) "
        "VALUES (%s,%s,%s,%s,%s,'running') ON CONFLICT(action_key) DO NOTHING",
        (run_id, input_id, step, name[:96], key))
    inserted = cur.rowcount
    action_id = cur.lastrowid if inserted else None
    db.commit()
    if inserted:
        return action_id, None
    previous = as_dict(db.execute("SELECT state,message_id FROM phonos_agent_actions WHERE action_key=%s",
                                  (key,)).fetchone()) or {}
    return None, previous


def finish(db, action_id, message_id, receipt):
    """Commit this together with the tool message. Unfinished actions remain visible on crash."""
    if action_id is None:
        return
    db.execute("UPDATE phonos_agent_actions SET state=%s,message_id=%s,duration_ms=%s,refs=%s,"
               "error_kind=%s,finished_at=CURRENT_TIMESTAMP WHERE id=%s AND state='running'",
               (receipt["state"], message_id, receipt["duration_ms"], json.dumps(receipt["refs"]),
                receipt["error_kind"], action_id))


def refs_for(result, events):
    refs = {}
    if type(result.get("exit_code")) is int:
        refs["exit_code"] = result["exit_code"]
    refs["artifacts"] = [{"uid": e["uid"], "version": e.get("version")} for e in events
                         if re.fullmatch(r"art_[a-zA-Z0-9_-]{1,80}", str(e.get("uid", "")))
                         and type(e.get("version")) is int][:24]
    return refs


def inspect(db, chat_id, user_id, selected=None):
    """Only public counters and typed references. Scope every request to the current chat owner."""
    rows = as_dicts(db.execute(
        "SELECT id,status,input_id,control,started_at,finished_at,stats FROM phonos_agent_runs "
        "WHERE chat_id=%s AND user_id=%s ORDER BY id DESC LIMIT 30", (chat_id, user_id)).fetchall())
    for item in rows:
        item["stats"] = {k: v for k, v in load_json(item.pop("stats"), {}).items()
                         if k in STATS and type(v) in (float, int, bool)}
    run = next((r for r in rows if r["id"] == selected), None) if selected else (rows[0] if rows else None)
    if not run:
        return {"runs": jsonable(rows), "run": None, "actions": []}
    actions = as_dicts(db.execute(
        "SELECT id,step,tool,state,message_id,duration_ms,refs,error_kind,started_at,finished_at,"
        "CASE WHEN action_key IS NULL THEN 0 ELSE 1 END AS guarded FROM phonos_agent_actions "
        "WHERE run_id=%s ORDER BY id DESC LIMIT 300", (run["id"],)).fetchall())
    for action in actions:
        action["refs"] = load_json(action["refs"], {})
        if action["state"] == "running" and run["status"] != "running":
            action["state"] = "unknown" if action["guarded"] else "interrupted"
    return jsonable({"runs": rows, "run": run, "actions": actions})


def boundary(db, run_id, step, totals, elapsed, context_pct):
    """Snapshot public counters without keeping a transaction open during a pause."""
    stats = {k: v for k, v in totals.items() if k in STATS and type(v) in (float, int, bool)}
    stats.update(steps=step, duration_s=round(elapsed, 1), context_pct=context_pct)
    db.execute("UPDATE phonos_agent_runs SET stats=%s WHERE id=%s AND status='running'",
               (json.dumps(stats), run_id))
    db.commit()


def control(db, run_id):
    row = db.execute("SELECT control FROM phonos_agent_runs WHERE id=%s AND status='running'", (run_id,)).fetchone()
    db.commit()
    return row["control"] if row else "stop"


def completion_warnings(text, receipts):
    """Conservative checks on explicit success claims, independent of the model reviewing itself."""
    warnings = []
    executions = [r for r in receipts if "exit_code" in r.get("refs", {})]
    if re.search(r"\b(?:tests?|checks?|test suite) (?:all )?passed\b", text, re.I):
        if not executions or executions[-1]["refs"]["exit_code"] != 0 or not executions[-1]["ok"]:
            warnings.append("No successful exit code confirms the claimed test result.")
    if re.search(r"\b(?:I (?:have )?(?:saved|created|updated|deleted|wrote)|successfully (?:saved|created|updated|deleted))\b", text, re.I):
        writes = [r for r in receipts if r.get("write")]
        if not writes or not writes[-1]["ok"]:
            warnings.append("The latest action receipts do not confirm the claimed change.")
    if re.search(r"\b(?:all (?:tasks|steps) (?:are )?(?:complete|done)|everything (?:is )?complete)\b", text, re.I):
        if receipts and not receipts[-1]["ok"]:
            warnings.append("The last tool failed. Review unfinished work.")
    return warnings
