"""Messages typed while an answer is still running.

A Pandora turn can take minutes (and keeps running when the page is closed, see ``bgruns``).  A message sent in
that time used to be refused ("An answer is already running in this chat").  It is queued here instead and the
run that finishes starts the next one, so nothing the user typed is lost and nothing runs twice at once.

The queue lives in the database so any worker process can add to it and the process that finishes the running
turn can take from it.  Order: ``priority`` first (a message sent with "send now" jumps ahead), then arrival.
"""

from __future__ import annotations

import json

from .db import as_dict, as_dicts, ensure_schema

MAX_QUEUED = 10


def _item(row: dict | None) -> dict | None:
    if not row:
        return None
    return {
        "id": row["id"], "chat_id": row["chat_id"], "user_id": row["user_id"], "prompt": row["prompt"],
        "context": _load(row.get("context")), "extras": _load(row.get("extras")),
        "priority": int(row.get("priority") or 0), "created_at": str(row.get("created_at") or "")[:19],
    }


def _load(value) -> dict:
    try:
        data = json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def add(db, chat_id: int, user_id: int, prompt: str, context: dict | None = None, extras: dict | None = None,
        *, priority: int = 0) -> dict | None:
    """Queue a message; ``None`` when the chat already has ``MAX_QUEUED`` waiting."""
    ensure_schema(db)
    row = as_dict(db.execute("SELECT COUNT(*) AS n FROM phonos_agent_queue WHERE chat_id = %s", (chat_id,)).fetchone())
    if int((row or {}).get("n") or 0) >= MAX_QUEUED:
        return None
    cursor = db.execute(
        "INSERT INTO phonos_agent_queue (chat_id, user_id, prompt, context, extras, priority) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (chat_id, user_id, prompt, json.dumps(context or {}, ensure_ascii=False, default=str),
         json.dumps(extras or {}, ensure_ascii=False, default=str), int(priority)),
    )
    db.commit()
    return get(db, chat_id, cursor.lastrowid)


def get(db, chat_id: int, item_id: int) -> dict | None:
    return _item(as_dict(db.execute("SELECT * FROM phonos_agent_queue WHERE id = %s AND chat_id = %s",
                                    (item_id, chat_id)).fetchone()))


def listing(db, chat_id: int, *, user_id: int | None = None) -> list[dict]:
    """The waiting messages in the order they will run (the prompt is shortened for display)."""
    ensure_schema(db)
    rows = as_dicts(db.execute(
        "SELECT * FROM phonos_agent_queue WHERE chat_id = %s ORDER BY priority DESC, id ASC", (chat_id,)).fetchall())
    out = []
    for position, row in enumerate(rows, 1):
        item = _item(row)
        if user_id is not None and item["user_id"] != user_id:
            continue
        out.append({"id": item["id"], "position": position, "text": item["prompt"][:400],
                    "priority": item["priority"], "created_at": item["created_at"]})
    return out


def pending(db, chat_id: int) -> bool:
    """Whether anything waits for this chat (a cheap check that takes no lock and never creates tables:
    nothing can be queued before ``add`` created the table)."""
    try:
        return db.execute("SELECT 1 FROM phonos_agent_queue WHERE chat_id = %s LIMIT 1", (chat_id,)).fetchone() is not None
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        # A missing table means nothing was ever queued. Any other failure (a locked database under load) must not
        # be read as "empty": the caller then claims the chat and ``pop_next`` decides.
        text = str(exc).lower()
        return not ("no such table" in text or "does not exist" in text or "undefined table" in text)


def peek_next(db, chat_id: int) -> dict | None:
    """Read the head without dropping work before the worker starts."""
    ensure_schema(db)
    return _item(as_dict(db.execute(
        "SELECT * FROM phonos_agent_queue WHERE chat_id = %s ORDER BY priority DESC, id ASC LIMIT 1",
        (chat_id,)).fetchone()))


def take(db, chat_id: int, user_id: int, item_id: int) -> bool:
    """Caller commits this delete together with the corresponding user message."""
    cursor = db.execute("DELETE FROM phonos_agent_queue WHERE id = %s AND chat_id = %s AND user_id = %s",
                        (item_id, chat_id, user_id))
    return cursor.rowcount == 1


def pop_next(db, chat_id: int) -> dict | None:
    item = peek_next(db, chat_id)
    if not item:
        return None
    won = take(db, chat_id, item["user_id"], item["id"])
    db.commit()
    return item if won else None


def remove(db, chat_id: int, user_id: int, item_id: int) -> bool:
    ensure_schema(db)
    cursor = db.execute("DELETE FROM phonos_agent_queue WHERE id = %s AND chat_id = %s AND user_id = %s",
                        (item_id, chat_id, user_id))
    db.commit()
    return (cursor.rowcount or 0) > 0


def prioritise(db, chat_id: int, user_id: int, item_id: int) -> bool:
    ensure_schema(db)
    top = as_dict(db.execute("SELECT COALESCE(MAX(priority), 0) AS p FROM phonos_agent_queue WHERE chat_id = %s",
                             (chat_id,)).fetchone())
    cursor = db.execute("UPDATE phonos_agent_queue SET priority = %s WHERE id = %s AND chat_id = %s AND user_id = %s",
                        (int((top or {}).get("p") or 0) + 1, item_id, chat_id, user_id))
    db.commit()
    return (cursor.rowcount or 0) > 0


def clear(db, chat_id: int, user_id: int) -> int:
    ensure_schema(db)
    cursor = db.execute("DELETE FROM phonos_agent_queue WHERE chat_id = %s AND user_id = %s", (chat_id, user_id))
    db.commit()
    return cursor.rowcount or 0
