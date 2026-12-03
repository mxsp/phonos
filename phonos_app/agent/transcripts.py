"""``.mxt`` — Phonos Copilot transcripts saved inside the project.

After every turn of a project chat the conversation is written to
``<project folder>/chat/<title>-<chat id>.mxt`` and registered as a project
file, so it appears in the project's Files next to the data it talks about,
can be downloaded, shared with the project and opened again in Copilot.

Format (UTF-8 JSON)::

    {
      "format": "phonos-copilot-transcript",
      "version": 1,
      "chat_id": 12, "project_id": 3, "project": "Kinase screen",
      "title": "…", "model": "…", "endpoint": "default",
      "created_at": "…", "updated_at": "…", "exported_by": "alice",
      "plan": [...],
      "messages": [
        {"role": "user" | "assistant" | "tool", "content": "…",
         "tool_calls": [...], "tool_call_id": "…", "name": "…",
         "model": "…", "created_at": "…"}
      ]
    }

The database stays the source of truth; the file is a faithful export that is
rewritten after each turn.  Opening a ``.mxt`` from the Files tab resumes the
chat when it belongs to the user, or imports a copy otherwise.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

from . import project_scope, store
from .db import as_dict, as_dicts, jsonable, load_json

FORMAT = "phonos-copilot-transcript"
EXTENSION = ".mxt"
MAX_BYTES = 8 * 1024 * 1024


def _slug(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(text or "chat")).strip("-").lower()
    return (slug or "chat")[:48]


def filename(chat: dict) -> str:
    return f"{_slug(chat.get('title'))}-{chat['id']}{EXTENSION}"


def build(db, chat: dict, scope, username: str = "") -> dict:
    rows = as_dicts(db.execute(
        "SELECT role, content, tool_calls, tool_call_id, name, model, created_at FROM phonos_agent_messages "
        "WHERE chat_id = %s AND hidden_at IS NULL ORDER BY id", (chat["id"],)
    ).fetchall())
    messages = []
    for row in rows:
        item = {"role": row.get("role"), "content": row.get("content") or ""}
        calls = load_json(row.get("tool_calls"), None)
        if calls:
            item["tool_calls"] = calls
        for key in ("tool_call_id", "name", "model"):
            if row.get(key):
                item[key] = row[key]
        item["created_at"] = jsonable(row.get("created_at"))
        messages.append(item)
    prefs = store.get_prefs(db, chat["id"])
    return {
        "format": FORMAT,
        "version": 1,
        "chat_id": chat["id"],
        "project_id": scope.project_id,
        "project": scope.name,
        "title": chat.get("title"),
        "model": chat.get("model"),
        "endpoint": prefs.get("profile") or "default",
        "created_at": jsonable(chat.get("created_at")),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "exported_by": username,
        "plan": prefs.get("plan") or [],
        "messages": messages,
    }


def save(db, chat: dict, scope, username: str = "") -> dict | None:
    """Write the transcript into ``<project>/chat/`` and register it. Returns file info."""
    if not scope.writable:
        return None
    folder = os.path.join(scope.project_path, project_scope.CHAT_DIR)
    os.makedirs(folder, exist_ok=True)
    prefs = store.get_prefs(db, chat["id"])
    previous = (prefs.get("transcript") or {}).get("path") if isinstance(prefs.get("transcript"), dict) else None
    path = previous if previous and os.path.dirname(previous) == folder else os.path.join(folder, filename(chat))
    data = json.dumps(build(db, chat, scope, username), ensure_ascii=False, indent=1).encode("utf-8")
    if len(data) > MAX_BYTES:
        data = data[:0] + json.dumps({"format": FORMAT, "version": 1, "chat_id": chat["id"],
                                      "project_id": scope.project_id, "title": chat.get("title"),
                                      "truncated": True, "messages": []}).encode()
    tmp = path + ".tmp"
    with open(tmp, "wb") as handle:
        handle.write(data)
    os.replace(tmp, path)
    file_id = project_scope.register_file(db, scope, path, notes="Phonos Copilot chat transcript (.mxt)")
    info = {"path": path, "file_id": file_id, "name": os.path.basename(path)}
    store.set_prefs(db, scope.user_id, chat["id"], {"transcript": info})
    return info


def load_file(path: str) -> dict:
    if os.path.getsize(path) > MAX_BYTES:
        raise ValueError("The transcript is larger than 8 MB.")
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError("This file is not a Phonos Copilot transcript.")
    return data


def import_copy(db, user: dict, data: dict, project_id: int) -> dict:
    """Create a new chat for ``user`` from a transcript (e.g. one shared in the project)."""
    chat = store.create_chat(db, user["id"], title=(str(data.get("title") or "Imported chat"))[:110],
                             model=str(data.get("model") or ""), project_id=project_id)
    for message in data.get("messages") or []:
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant", "tool"):
            continue
        extra = {}
        for key in ("tool_calls", "tool_call_id", "name", "model"):
            if message.get(key):
                extra[key] = message[key]
        store.add_message(db, chat["id"], message["role"], str(message.get("content") or "")[:200000], **extra)
    db.commit()
    return chat


def file_row(db, file_id: int) -> dict | None:
    return as_dict(db.execute("SELECT id, project_id, name, path FROM files WHERE id = %s", (file_id,)).fetchone())
