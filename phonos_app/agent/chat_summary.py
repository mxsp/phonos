"""Running summaries of long chats.

A turn sends the model the last N user turns of the chat.  Earlier turns used to
fall away entirely; now, when turns leave that window, they are condensed into
a running summary (``phonos_agent_chat_prefs.summary``) that the system prompt
carries, so a chat that runs for days keeps its thread.

The summary is written by the chat's model when it is reachable (one short call,
only when turns actually left the window) and otherwise by a deterministic digest
of the user's requests, the answers and the tools used.
"""

from __future__ import annotations

import json
from typing import Callable

from .db import as_dict, as_dicts, ensure_schema, load_json

MAX_SUMMARY = 3500
MAX_DIGEST = 14000

SUMMARY_SYSTEM = (
    "You maintain the running summary of a long research chat between a scientist and Phonos Copilot. "
    "Merge the earlier summary with the new excerpt into one summary of at most 350 words. Keep: the goal and "
    "questions, decisions and their reasons, results with numbers, ids, accessions, file and artifact names, "
    "papers and citation handles (P12:3), open questions and agreed next steps. Drop pleasantries and tool "
    "mechanics. Write plain bullet points under the headings Goal, Established, Decisions, Open. Never invent "
    "anything that is not in the text."
)


def load(db, chat_id: int) -> dict:
    ensure_schema(db)
    try:
        row = as_dict(db.execute("SELECT summary FROM phonos_agent_chat_prefs WHERE chat_id = %s",
                                 (chat_id,)).fetchone())
    except Exception:  # noqa: BLE001 - column missing on a very old schema
        db.rollback()
        return {}
    data = load_json((row or {}).get("summary"), {}) if row else {}
    return data if isinstance(data, dict) else {}


def save(db, chat_id: int, user_id: int, text: str, upto: int, *, how: str) -> dict:
    data = {"text": text.strip()[:MAX_SUMMARY], "upto": int(upto), "how": how}
    payload = json.dumps(data, ensure_ascii=False)
    updated = db.execute("UPDATE phonos_agent_chat_prefs SET summary = %s WHERE chat_id = %s", (payload, chat_id))
    if not getattr(updated, "rowcount", 0):
        db.execute("INSERT INTO phonos_agent_chat_prefs (chat_id, user_id, prefs, summary) VALUES (%s, %s, %s, %s)",
                   (chat_id, user_id, "{}", payload))
    db.commit()
    return data


def window_start(db, chat_id: int, turns: int) -> int | None:
    """Id of the first user message inside the history window (None: everything fits)."""
    row = db.execute(
        "SELECT id FROM phonos_agent_messages WHERE chat_id = %s AND hidden_at IS NULL AND role = 'user' "
        "ORDER BY id DESC LIMIT 1 OFFSET %s", (chat_id, max(0, int(turns) - 1))).fetchone()
    return (as_dict(row) or {}).get("id") if row else None


def pending(db, chat_id: int, start_id: int, upto: int) -> list[dict]:
    return as_dicts(db.execute(
        "SELECT id, role, content, name FROM phonos_agent_messages WHERE chat_id = %s AND hidden_at IS NULL "
        "AND id > %s AND id < %s ORDER BY id LIMIT 600", (chat_id, int(upto or 0), start_id)).fetchall())


def digest(rows: list[dict], limit: int = MAX_DIGEST) -> str:
    """A compact transcript: user requests, Copilot's answers and one line per tool result."""
    lines: list[str] = []
    for row in rows:
        role, content = row.get("role"), str(row.get("content") or "").strip()
        if role == "user" and content:
            lines.append("User: " + content[:1200])
        elif role == "assistant" and content:
            lines.append("Copilot: " + content[:1500])
        elif role == "tool":
            summary = ""
            data = load_json(content, None)
            if isinstance(data, dict):
                summary = str(data.get("summary") or data.get("error") or "")
            lines.append(f"  [{row.get('name') or 'tool'}] {summary[:220]}".rstrip())
    text = "\n".join(lines)
    return text if len(text) <= limit else "…\n" + text[-limit:]


def fallback_summary(previous: str, excerpt: str) -> str:
    """Without a model: keep the earlier summary and the newest requests and answers that fit."""
    keep = [line for line in excerpt.splitlines() if line.startswith(("User:", "Copilot:"))]
    lines = [line[:400] for line in keep]
    text = (previous.strip() + "\n" if previous.strip() else "") + "\n".join(lines)
    return text if len(text) <= MAX_SUMMARY else "…" + text[-(MAX_SUMMARY - 1):]


def update(db, chat_id: int, user_id: int, turns: int, *, complete: Callable[[str, str], str | None] | None = None) -> dict | None:
    """Fold the turns that left the history window into the summary; returns it (None: no summary)."""
    start = window_start(db, chat_id, turns)
    current = load(db, chat_id)
    if start is None:
        return current or None
    rows = pending(db, chat_id, start, int(current.get("upto") or 0))
    if not rows:
        return current or None
    excerpt = digest(rows)
    previous = str(current.get("text") or "")
    text, how = None, "digest"
    if complete is not None:
        try:
            text = complete(SUMMARY_SYSTEM, f"Earlier summary:\n{previous or '(none)'}\n\nNew excerpt:\n{excerpt}")
        except Exception:  # noqa: BLE001 - fall back to the digest
            text = None
        if text and text.strip():
            how = "model"
    if not text or not text.strip():
        text = fallback_summary(previous, excerpt)
    return save(db, chat_id, user_id, text, max(int(r["id"]) for r in rows), how=how)


def prompt_block(summary: dict | None) -> str:
    if not summary or not str(summary.get("text") or "").strip():
        return ""
    return ("Earlier in this chat (summary of turns no longer shown in full):\n"
            + str(summary["text"]).strip() + "\n")
