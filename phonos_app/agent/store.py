"""Chat storage and history shaping for Phonos Pandora."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from .db import as_dict, ensure_schema, jsonable, load_json

MAX_TOOL_CHARS = 24000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _title_from(prompt: str) -> str:
    line = " ".join((prompt or "").split())
    return (line[:77] + "…") if len(line) > 80 else (line or "New chat")


def _chat_out(row) -> dict:
    item = as_dict(row) or {}
    return {
        "id": item.get("id"),
        "title": item.get("title") or "New chat",
        "provider": item.get("provider"),
        "model": item.get("model"),
        "write_mode": bool(item.get("write_mode")),
        "project_id": item.get("project_id"),
        "project_name": item.get("project_name"),
        "created_at": jsonable(item.get("created_at")),
        "updated_at": jsonable(item.get("updated_at")),
        "last_message_at": jsonable(item.get("last_message_at")),
        "message_count": item.get("message_count"),
    }


def list_chats(db, user_id: int, limit: int = 100, project_id: int | None = None) -> list[dict]:
    ensure_schema(db)
    where = "c.user_id = %s AND c.deleted_at IS NULL"
    params: list = [user_id]
    if project_id:
        where += " AND c.project_id = %s"
        params.append(project_id)
    params.append(max(1, min(int(limit or 100), 200)))
    rows = db.execute(
        "SELECT c.id, c.title, c.provider, c.model, c.write_mode, c.created_at, "
        "c.updated_at, c.last_message_at, c.project_id, p.name AS project_name, "
        "(SELECT COUNT(*) FROM phonos_agent_messages m "
        " WHERE m.chat_id = c.id AND m.hidden_at IS NULL) AS message_count "
        "FROM phonos_agent_chats c LEFT JOIN projects p ON p.id = c.project_id WHERE " + where + " "
        "ORDER BY COALESCE(c.last_message_at, c.created_at) DESC LIMIT %s",
        tuple(params),
    ).fetchall()
    return [_chat_out(row) for row in rows]


def create_chat(db, user_id: int, *, title: str = "", model: str = "", provider: str = "",
                project_id: int | None = None) -> dict:
    ensure_schema(db)
    clean_title = " ".join(str(title or "").split())[:120] or "New chat"
    cursor = db.execute(
        "INSERT INTO phonos_agent_chats (user_id, title, provider, model, project_id, created_at, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        (user_id, clean_title, provider[:120], model[:160], project_id),
    )
    chat_id = cursor.lastrowid
    db.commit()
    return get_chat(db, user_id, chat_id)


def get_chat(db, user_id: int, chat_id: int, *, include_deleted: bool = False) -> dict | None:
    ensure_schema(db)
    row = db.execute(
        "SELECT c.id, c.user_id, c.title, c.provider, c.model, c.write_mode, c.created_at, c.updated_at, "
        "c.last_message_at, c.deleted_at, c.project_id, p.name AS project_name FROM phonos_agent_chats c "
        "LEFT JOIN projects p ON p.id = c.project_id "
        "WHERE c.id = %s AND c.user_id = %s" + ("" if include_deleted else " AND c.deleted_at IS NULL"),
        (chat_id, user_id),
    ).fetchone()
    item = as_dict(row)
    if not item:
        return None
    item = _chat_out(item)
    item["user_id"] = user_id
    return item


def update_chat(db, user_id: int, chat_id: int, *, title=None, model=None, provider=None, write_mode=None) -> dict | None:
    ensure_schema(db)
    chat = get_chat(db, user_id, chat_id)
    if not chat:
        return None
    updates = []
    params: list[Any] = []
    if title is not None:
        updates.append("title = %s")
        params.append(" ".join(str(title).split())[:120] or "New chat")
    if model is not None:
        updates.append("model = %s")
        params.append(str(model)[:160])
    if provider is not None:
        updates.append("provider = %s")
        params.append(str(provider)[:120])
    if write_mode is not None:
        updates.append("write_mode = %s")
        params.append(1 if write_mode else 0)
    if updates:
        updates.append("updated_at = CURRENT_TIMESTAMP")
        params.extend([chat_id, user_id])
        db.execute(
            "UPDATE phonos_agent_chats SET " + ", ".join(updates) +
            " WHERE id = %s AND user_id = %s",
            tuple(params),
        )
        db.commit()
    return get_chat(db, user_id, chat_id)


def soft_delete(db, user_id: int, chat_id: int) -> bool:
    ensure_schema(db)
    cursor = db.execute(
        "UPDATE phonos_agent_chats SET deleted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP "
        "WHERE id = %s AND user_id = %s AND deleted_at IS NULL",
        (chat_id, user_id),
    )
    db.commit()
    return bool(cursor.rowcount)


def touch(db, chat_id: int) -> None:
    db.execute(
        "UPDATE phonos_agent_chats SET last_message_at = CURRENT_TIMESTAMP, "
        "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
        (chat_id,),
    )
    db.commit()


def message_out(row) -> dict:
    item = as_dict(row) or {}
    return {
        "id": item.get("id"),
        "chat_id": item.get("chat_id"),
        "role": item.get("role"),
        "content": item.get("content") or "",
        "tool_calls": load_json(item.get("tool_calls"), []),
        "tool_call_id": item.get("tool_call_id"),
        "name": item.get("name"),
        "model": item.get("model"),
        "usage": load_json(item.get("usage"), {}),
        "interrupted": bool(item.get("interrupted")),
        "created_at": jsonable(item.get("created_at")),
    }


def messages_for(db, chat_id: int, *, include_hidden: bool = False) -> list[dict]:
    ensure_schema(db)
    sql = (
        "SELECT id, chat_id, role, content, tool_calls, tool_call_id, name, model, usage, "
        "interrupted, hidden_at, created_at FROM phonos_agent_messages WHERE chat_id = %s"
    )
    if not include_hidden:
        sql += " AND hidden_at IS NULL"
    sql += " ORDER BY id ASC"
    return [message_out(row) for row in db.execute(sql, (chat_id,)).fetchall()]


def last_user_message(db, chat_id: int) -> dict | None:
    """The chat's latest visible user message (the turn a resume continues), or ``None``."""
    row = db.execute(
        "SELECT * FROM phonos_agent_messages WHERE chat_id = %s AND role = 'user' AND hidden_at IS NULL "
        "ORDER BY id DESC LIMIT 1", (chat_id,)).fetchone()
    return as_dict(row) if row else None


def add_message(db, chat_id: int, role: str, content: str = "", **extra) -> dict:
    columns = ["chat_id", "role", "content", "tool_calls", "tool_call_id", "name",
               "model", "usage", "interrupted"]
    values = [
        chat_id,
        role,
        content or "",
        json.dumps(extra.get("tool_calls"), ensure_ascii=False) if extra.get("tool_calls") else None,
        extra.get("tool_call_id"),
        extra.get("name"),
        extra.get("model"),
        json.dumps(extra.get("usage"), ensure_ascii=False) if extra.get("usage") else None,
        1 if extra.get("interrupted") else 0,
    ]
    cursor = db.execute(
        "INSERT INTO phonos_agent_messages (" + ", ".join(columns) + ") VALUES (" +
        ", ".join(["%s"] * len(columns)) + ")",
        tuple(values),
    )
    message_id = cursor.lastrowid
    if extra.get("run_id") or extra.get("action_id"):
        from . import runlog
        if role == "user":
            runlog.bind_input(db, extra.get("run_id"), chat_id, message_id)
        elif role == "tool":
            runlog.finish(db, extra["action_id"], message_id, extra["receipt"])
    db.commit()
    row = db.execute(
        "SELECT id, chat_id, role, content, tool_calls, tool_call_id, name, model, usage, "
        "interrupted, created_at FROM phonos_agent_messages WHERE id = %s",
        (message_id,),
    ).fetchone()
    return message_out(row)


HISTORY_ROW_CAP = 400


def history(db, chat_id: int, limit: int = 24, *, turns: int | None = None) -> list[dict]:
    """Build the provider message list, starting on a user turn and keeping tool pairs intact.

    With ``turns`` the window is the last N *user turns* (all their assistant and
    tool rows, up to ``HISTORY_ROW_CAP`` rows); without it, the last ``limit`` rows.
    Counting turns matters for long tool loops: one turn with 15 tool steps used to
    push every earlier message (including its own summary) out of a 24-row window.
    The size is trimmed afterwards by ``context_budget.compact_history``.

    An assistant message keeps its ``tool_calls`` only when every call has a stored
    result; tool results whose call is not in the preceding assistant message are
    dropped.  Either leftover would make OpenAI-compatible and Anthropic APIs
    reject the whole request.
    """
    row_limit = max(4, min(int(limit or 24), 200))
    first_id = None
    if turns:
        marker = db.execute(
            "SELECT id FROM phonos_agent_messages WHERE chat_id = %s AND hidden_at IS NULL AND role = 'user' "
            "ORDER BY id DESC LIMIT 1 OFFSET %s",
            (chat_id, max(0, int(turns) - 1)),
        ).fetchone()
        first_id = (as_dict(marker) or {}).get("id") if marker else None
        row_limit = HISTORY_ROW_CAP
    if first_id is not None:
        rows = db.execute(
            "SELECT id, role, content, tool_calls, tool_call_id, name FROM phonos_agent_messages "
            "WHERE chat_id = %s AND hidden_at IS NULL AND id >= %s ORDER BY id DESC LIMIT %s",
            (chat_id, first_id, row_limit),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id, role, content, tool_calls, tool_call_id, name FROM phonos_agent_messages "
            "WHERE chat_id = %s AND hidden_at IS NULL ORDER BY id DESC LIMIT %s",
            (chat_id, row_limit),
        ).fetchall()
    items = [as_dict(row) or {} for row in reversed(rows)]
    start = next((index for index, item in enumerate(items) if item.get("role") == "user"), len(items))
    items = items[start:]
    result_ids = {
        str(item.get("tool_call_id"))
        for item in items
        if item.get("role") == "tool" and item.get("tool_call_id")
    }
    messages: list[dict] = []
    open_ids: set[str] = set()
    for item in items:
        role = item.get("role")
        content = item.get("content") or ""
        if role == "tool":
            call_id = str(item.get("tool_call_id") or "")
            if call_id not in open_ids:
                continue
            open_ids.discard(call_id)
            messages.append({
                "role": "tool",
                "tool_call_id": call_id,
                "_name": item.get("name") or "",
                "content": content,
            })
            continue
        open_ids = set()
        message: dict = {"role": role, "content": content}
        calls = load_json(item.get("tool_calls"), [])
        if role == "assistant" and calls:
            ids = {str(call.get("id")) for call in calls if isinstance(call, dict)}
            if ids and ids.issubset(result_ids):
                message["tool_calls"] = calls
                open_ids = ids
        if role == "assistant" and not content.strip() and not message.get("tool_calls"):
            continue  # an empty assistant turn is rejected by several providers
        messages.append(message)
    return messages


def _public_result(result):
    if isinstance(result, dict):
        return {key: value for key, value in result.items() if not str(key).startswith("_")}
    return result


def trim_result(result: dict) -> str:
    """Serialize a tool result bounded to ``MAX_TOOL_CHARS`` while keeping valid compact JSON."""
    result = _public_result(result)
    try:
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:  # noqa: BLE001
        return json.dumps({"ok": False, "error": "The tool result could not be serialised."}, separators=(",", ":"))
    if len(text) <= MAX_TOOL_CHARS:
        return text
    # Try shrinking large string/list fields first so key metadata (ok, summary, error, ids) stays intact.
    if isinstance(result, dict):
        # Preserve delegate_task / delegate_parallel subagent results as valid structured JSON
        if isinstance(result.get("results"), list) and any(
            isinstance(x, dict) and ("sub_id" in x or "codename" in x) for x in result["results"]
        ):
            compact_rows = []
            per_answer = max(800, (MAX_TOOL_CHARS - 5000) // max(1, len(result["results"])))
            for row in result["results"]:
                if not isinstance(row, dict):
                    continue
                compact_traces = []
                for tr in (row.get("tool_traces") or [])[:30]:
                    if isinstance(tr, dict):
                        compact_traces.append({
                            "tool_index": tr.get("tool_index"),
                            "name": tr.get("name"),
                            "ok": bool(tr.get("ok", True)),
                            "summary": str(tr.get("summary") or "")[:140],
                            "duration_s": tr.get("duration_s"),
                        })
                ans = str(row.get("answer") or "")
                if len(ans) > per_answer:
                    ans = ans[:per_answer] + f"\n… (truncated {len(ans) - per_answer} chars)"
                compact_row = {
                    "sub_id": row.get("sub_id"),
                    "codename": row.get("codename"),
                    "role": row.get("role"),
                    "task": str(row.get("task") or "")[:360],
                    "ok": bool(row.get("ok", True)),
                    "partial": bool(row.get("partial")),
                    "salvaged": bool(row.get("salvaged")),
                    "verification_report": row.get("verification_report") or {},
                    "error": str(row.get("error") or "")[:400],
                    "answer": ans,
                    "tools_used": list(row.get("tools_used") or [])[:40],
                    "tool_traces": compact_traces,
                    "steps": row.get("steps"),
                    "duration_s": row.get("duration_s"),
                    "model": row.get("model"),
                }
                if row.get("fallback"):
                    compact_row["fallback"] = row["fallback"]
                if row.get("artifact_uid"):
                    compact_row["artifact_uid"] = row["artifact_uid"]
                compact_rows.append(compact_row)
            shrunk_sub = {
                "ok": bool(result.get("ok", True)),
                "summary": str(result.get("summary") or "")[:1000],
                "results": compact_rows,
                "_truncated": True,
            }
            for k in ("artifacts", "error", "verification", "hint", "partial"):
                if result.get(k):
                    shrunk_sub[k] = result[k]
            try:
                cand = json.dumps(shrunk_sub, ensure_ascii=False, default=str)
                if len(cand) <= MAX_TOOL_CHARS:
                    return cand
                # Still over limit? Drop tool_traces summaries and keep tools_used, verification, hint + answers
                for r in shrunk_sub["results"]:
                    r.pop("tool_traces", None)
                    if len(r["answer"]) > 1200:
                        r["answer"] = r["answer"][:1200] + "\n… (truncated)"
                cand = json.dumps(shrunk_sub, ensure_ascii=False, default=str)
                if len(cand) <= MAX_TOOL_CHARS:
                    return cand
            except Exception:  # noqa: BLE001
                pass
        shrunk = {}
        for key, value in result.items():
            if key in ("ok", "summary", "error", "job_id", "file_id", "path", "model", "status", "count"):
                shrunk[key] = value
            elif key == "output" and isinstance(value, str) and len(value) > 4000:
                shrunk[key] = value[:1800] + "\n… (output truncated) …\n" + value[-2100:]
            elif isinstance(value, str) and len(value) > 4000:
                shrunk[key] = value[:4000] + f"\n… (truncated {len(value) - 4000} chars)"
            elif isinstance(value, list) and len(value) > 40:
                shrunk[key] = value[:40]
                shrunk[f"_{key}_truncated_from"] = len(value)
            else:
                shrunk[key] = value
        shrunk["_truncated"] = True
        try:
            candidate = json.dumps(shrunk, ensure_ascii=False, default=str)
            if len(candidate) <= MAX_TOOL_CHARS:
                return candidate
        except Exception:  # noqa: BLE001
            pass
        fallback = {
            "ok": bool(result.get("ok", True)),
            "summary": str(result.get("summary") or "")[:1000],
            "_truncated": True,
            "preview": text[: max(1000, MAX_TOOL_CHARS - 1600)],
        }
        if result.get("error"):
            fallback["error"] = str(result.get("error"))[:1000]
        return json.dumps(fallback, ensure_ascii=False, default=str)
    return json.dumps({"ok": True, "_truncated": True, "preview": text[: max(1000, MAX_TOOL_CHARS - 200)]},
                      ensure_ascii=False)


def preview(result: dict, limit: int = 6000) -> str:
    result = _public_result(result)
    try:
        text = json.dumps(result, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        return ""
    return text[:limit]


def rewind(db, user_id: int, chat_id: int, message_id: int) -> dict:
    ensure_schema(db)
    chat = get_chat(db, user_id, chat_id)
    if not chat:
        return {"ok": False, "error": "Chat not found."}
    row = db.execute(
        "SELECT id FROM phonos_agent_messages WHERE id = %s AND chat_id = %s",
        (message_id, chat_id),
    ).fetchone()
    if not row:
        return {"ok": False, "error": "Message not found."}
    cursor = db.execute(
        "UPDATE phonos_agent_messages SET hidden_at = CURRENT_TIMESTAMP "
        "WHERE chat_id = %s AND id >= %s AND hidden_at IS NULL",
        (chat_id, message_id),
    )
    db.execute(
        "UPDATE phonos_agent_chats SET updated_at = CURRENT_TIMESTAMP WHERE id = %s",
        (chat_id,),
    )
    try:
        db.execute(
            "UPDATE phonos_agent_chat_prefs SET summary = NULL, updated_at = CURRENT_TIMESTAMP WHERE chat_id = %s",
            (chat_id,),
        )
    except Exception:  # noqa: BLE001 - older schema without summary column
        pass
    db.commit()
    return {"ok": True, "hidden": cursor.rowcount or 0, "message_id": message_id}


def _number(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def update_message_usage(db, message_id: int, extra: dict) -> None:
    """Merge role/judge/subagent usage metadata into an existing assistant message's ``usage`` JSON."""
    if not message_id or not isinstance(extra, dict) or not extra:
        return
    ensure_schema(db)
    row = db.execute("SELECT usage FROM phonos_agent_messages WHERE id = %s", (int(message_id),)).fetchone()
    if not row:
        return
    current = load_json((as_dict(row) or {}).get("usage"), {})
    if not isinstance(current, dict):
        current = {}
    merged = {**current, **extra}
    db.execute(
        "UPDATE phonos_agent_messages SET usage = %s WHERE id = %s",
        (json.dumps(merged, ensure_ascii=False), int(message_id)),
    )
    db.commit()


def _extract_usage_counts(usage: dict) -> dict:
    if not isinstance(usage, dict):
        return {"prompt": 0, "completion": 0, "total": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0, "cost": 0.0}
    prompt = int(_number(usage.get("prompt_tokens") or usage.get("input_tokens")))
    completion = int(_number(usage.get("completion_tokens") or usage.get("output_tokens")))
    total = int(_number(usage.get("total_tokens"))) or (prompt + completion)
    prompt_details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    completion_details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    cache_read = int(_number(
        usage.get("cache_read_tokens")
        or prompt_details.get("cached_tokens")
        or usage.get("cache_read_input_tokens")
    ))
    cache_write = int(_number(
        usage.get("cache_write_tokens")
        or usage.get("cache_creation_input_tokens")
        or prompt_details.get("cache_creation_tokens")
    ))
    reasoning = int(_number(
        usage.get("reasoning_tokens")
        or completion_details.get("reasoning_tokens")
    ))
    cost = _number(usage.get("cost"))
    return {
        "prompt": prompt, "completion": completion, "total": total,
        "cache_read": cache_read, "cache_write": cache_write, "reasoning": reasoning, "cost": cost,
    }


def _blank_role_bucket() -> dict:
    return {
        "rounds": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
        "cache_read": 0, "cache_write": 0, "reasoning_tokens": 0, "cost": 0.0,
    }


def stats(db, user_id: int, days: int = 30, *, chat_id: int | None = None) -> dict:
    ensure_schema(db)
    days = 0 if int(days or 0) <= 0 else max(1, min(int(days), 3650))
    params: list[Any] = [user_id]
    where = "c.user_id = %s"
    if chat_id is not None:
        where += " AND c.id = %s"
        params.append(int(chat_id))
    if days:
        cutoff = _now() - timedelta(days=days)
        where += " AND m.created_at >= %s"
        params.append(cutoff)
    rows = db.execute(
        "SELECT m.model, m.usage, m.created_at, c.id AS chat_id, c.title AS chat_title, c.project_id "
        "FROM phonos_agent_messages m JOIN phonos_agent_chats c ON c.id = m.chat_id "
        "WHERE " + where + " AND m.role = 'assistant' AND m.hidden_at IS NULL ORDER BY m.created_at ASC",
        tuple(params),
    ).fetchall()
    totals = {
        "rounds": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
        "cache_read": 0, "cache_write": 0, "reasoning_tokens": 0, "cost": 0.0,
        "cache_hit_rate": 0.0, "avg_tokens_per_round": 0,
    }
    by_role = {
        "orchestrator": _blank_role_bucket(),
        "subagents": _blank_role_bucket(),
        "judge": _blank_role_bucket(),
        "helios": _blank_role_bucket(),
    }
    by_model: dict[str, dict] = {}
    by_day: dict[str, dict] = {}
    by_chat: dict[int, dict] = {}

    def _add(role_key: str, model_name: str, counts: dict, day: str, cid: int, ctitle: str, pid, rounds_inc: int = 1):
        if not (counts["prompt"] or counts["completion"] or counts["total"]):
            return
        totals["rounds"] += rounds_inc
        totals["input_tokens"] += counts["prompt"]
        totals["output_tokens"] += counts["completion"]
        totals["total_tokens"] += counts["total"]
        totals["cache_read"] += counts["cache_read"]
        totals["cache_write"] += counts["cache_write"]
        totals["reasoning_tokens"] += counts["reasoning"]
        totals["cost"] += counts["cost"]

        rb = by_role[role_key]
        rb["rounds"] += rounds_inc
        rb["input_tokens"] += counts["prompt"]
        rb["output_tokens"] += counts["completion"]
        rb["total_tokens"] += counts["total"]
        rb["cache_read"] += counts["cache_read"]
        rb["cache_write"] += counts["cache_write"]
        rb["reasoning_tokens"] += counts["reasoning"]
        rb["cost"] += counts["cost"]

        mkey = str(model_name or "unknown")
        me = by_model.setdefault(mkey, {
            "model": mkey, "rounds": 0, "input_tokens": 0, "output_tokens": 0,
            "total_tokens": 0, "cache_read": 0, "reasoning_tokens": 0, "cost": 0.0,
        })
        me["rounds"] += rounds_inc
        me["input_tokens"] += counts["prompt"]
        me["output_tokens"] += counts["completion"]
        me["total_tokens"] += counts["total"]
        me["cache_read"] += counts["cache_read"]
        me["reasoning_tokens"] += counts["reasoning"]
        me["cost"] += counts["cost"]

        de = by_day.setdefault(day, {
            "day": day, "tokens": 0, "input_tokens": 0, "output_tokens": 0,
            "cache_read": 0, "rounds": 0, "cost": 0.0,
        })
        de["tokens"] += counts["total"]
        de["input_tokens"] += counts["prompt"]
        de["output_tokens"] += counts["completion"]
        de["cache_read"] += counts["cache_read"]
        de["rounds"] += rounds_inc
        de["cost"] += counts["cost"]

        ce = by_chat.setdefault(cid, {
            "chat_id": cid, "title": ctitle, "project_id": pid,
            "tokens": 0, "input_tokens": 0, "output_tokens": 0,
            "cache_read": 0, "rounds": 0, "cost": 0.0,
        })
        ce["tokens"] += counts["total"]
        ce["input_tokens"] += counts["prompt"]
        ce["output_tokens"] += counts["completion"]
        ce["cache_read"] += counts["cache_read"]
        ce["rounds"] += rounds_inc
        ce["cost"] += counts["cost"]

    for row in rows:
        item = as_dict(row) or {}
        usage = load_json(item.get("usage"), {})
        if not isinstance(usage, dict):
            usage = {}
        created = item.get("created_at")
        day = created.date().isoformat() if hasattr(created, "date") else str(created)[:10]
        cid = int(item.get("chat_id") or 0)
        ctitle = str(item.get("chat_title") or "")
        pid = item.get("project_id")
        model = str(item.get("model") or "unknown")
        _add("orchestrator", model, _extract_usage_counts(usage), day, cid, ctitle, pid, rounds_inc=1)
        # Fold persisted subagent & backprop judge usage into totals, role breakdown, and model table.
        for sub_item in (usage.get("_subagents") if isinstance(usage.get("_subagents"), list) else []):
            if isinstance(sub_item, dict):
                _add("subagents", str(sub_item.get("model") or model),
                     _extract_usage_counts(sub_item), day, cid, ctitle, pid,
                     rounds_inc=max(1, int(_number(sub_item.get("rounds") or 1))))
        for judge_item in (usage.get("_judge") if isinstance(usage.get("_judge"), list) else []):
            if isinstance(judge_item, dict):
                _add("judge", str(judge_item.get("model") or model),
                     _extract_usage_counts(judge_item), day, cid, ctitle, pid, rounds_inc=1)
        for helios_item in (usage.get("_helios") if isinstance(usage.get("_helios"), list) else []):
            if isinstance(helios_item, dict):
                _add("helios", str(helios_item.get("model") or model),
                     _extract_usage_counts(helios_item), day, cid, ctitle, pid, rounds_inc=1)

    if totals["input_tokens"] > 0:
        totals["cache_hit_rate"] = round((totals["cache_read"] / totals["input_tokens"]) * 100.0, 1)
    if totals["rounds"] > 0:
        totals["avg_tokens_per_round"] = int(round(totals["total_tokens"] / totals["rounds"]))
    totals["cost"] = round(totals["cost"], 6)
    for rb in by_role.values():
        rb["cost"] = round(rb["cost"], 6)
    for me in by_model.values():
        me["cost"] = round(me["cost"], 6)
    for de in by_day.values():
        de["cost"] = round(de["cost"], 6)
    for ce in by_chat.values():
        ce["cost"] = round(ce["cost"], 6)
    return {
        "days": days or "all",
        "chat_id": chat_id,
        "totals": totals,
        "by_role": by_role,
        "by_model": sorted(by_model.values(), key=lambda item: item["total_tokens"], reverse=True),
        "by_day": sorted(by_day.values(), key=lambda item: item["day"]),
        "top_chats": sorted(by_chat.values(), key=lambda item: item["tokens"], reverse=True)[:12],
    }


def auto_title(chat: dict, prompt: str) -> str:
    title = chat.get("title") or ""
    if title and title not in ("New chat", "Untitled"):
        return title
    return _title_from(prompt)


# ---------------------------------------------------------------------------
# per-chat preferences (cowork): permission mode, thinking effort, endpoint
# profile, the latest plan.  Kept in their own table so the chat table stays
# as it was.
# ---------------------------------------------------------------------------
PREF_KEYS = (
    "permission", "effort", "profile", "plan", "transcript", "checkpoint",
    "tools_loaded", "agent_graph", "privilege_level", "superadmin", "tour_mode", "work_mode",
    "sub_profile", "sub_model", "judge_profile", "judge_model", "frontier_calls",
    "helios", "helios_profile", "helios_model", "helios_artifact_uid", "evolve_level",
)


def get_prefs(db, chat_id: int) -> dict:
    ensure_schema(db)
    row = db.execute(
        "SELECT prefs FROM phonos_agent_chat_prefs WHERE chat_id = %s", (chat_id,)
    ).fetchone()
    data = load_json((as_dict(row) or {}).get("prefs"), {}) if row else {}
    return data if isinstance(data, dict) else {}


def set_prefs(db, user_id: int, chat_id: int, updates: dict) -> dict:
    ensure_schema(db)
    current = get_prefs(db, chat_id)
    for key, value in (updates or {}).items():
        if key not in PREF_KEYS:
            continue
        if value is None or value == "":
            current.pop(key, None)
        else:
            current[key] = value
    text = json.dumps(current, ensure_ascii=False)
    existing = db.execute(
        "SELECT chat_id FROM phonos_agent_chat_prefs WHERE chat_id = %s", (chat_id,)
    ).fetchone()
    if existing:
        db.execute(
            "UPDATE phonos_agent_chat_prefs SET prefs = %s, updated_at = CURRENT_TIMESTAMP WHERE chat_id = %s",
            (text, chat_id),
        )
    else:
        db.execute(
            "INSERT INTO phonos_agent_chat_prefs (chat_id, user_id, prefs, updated_at) "
            "VALUES (%s, %s, %s, CURRENT_TIMESTAMP)",
            (chat_id, user_id, text),
        )
    db.commit()
    return current
