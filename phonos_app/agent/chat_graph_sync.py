"""Chats in the project's knowledge graph.

Every chat has its own Agent Graph (``session_graph``: prompts, model steps, tool calls, …).  This
module puts the part that matters to the project into the project graph:

* ``chat:<id>`` (Chat) – one node per chat, with its size (questions, tool calls, subagents),
* ``question:<chat>_<message>`` (Question) – one node per question that touched something, linked to
  the jobs, files, structures, notebooks, artifacts and databases it used or produced.

The keys of those things are the ones the rest of the graph uses, so a question hangs on the same
``job:…`` or ``file:…`` node the importer created.  Model steps and single tool calls stay in the
chat's own graph; the Chat node opens it.

Only chats whose transcript is already a file in the project are mirrored (``prefs.transcript``): what
the members can read anyway.  The source is ``chat``, so it can be hidden or switched off per graph.
"""

from __future__ import annotations

import re

from . import graph
from .db import as_dict, as_dicts, ensure_schema, load_json

SOURCE = "chat"
MAX_LINKS_PER_QUESTION = 40
_PRODUCED = {"wrote_file", "created_artifact", "submitted_job", "saved_note"}
_LABELS = {"job": "Job", "file": "File", "structure": "Structure", "notebook": "Notebook", "artifact": "Artifact",
           "database": "Database"}


def project_key(target: str) -> str:
    """The project graph's key for an entity node of a chat graph ("" = stays in the chat)."""
    kind, _, ref = target.partition(":")
    if kind == "db":
        return f"database:{graph._kg_slug(ref, 60)}"
    if kind != "artifact":
        return ""
    sort, _, ref = ref.partition(":")
    if sort == "file" and ref.isdigit():
        return f"file:{ref}"
    if sort == "job" and ref and not ref.endswith(":") and "tool:" not in ref:   # drafts are named after their tool call
        return f"job:{ref}"
    if sort == "pdb" and ref:
        return f"structure:{ref.upper()}"
    if sort == "nb" and ref:
        return f"notebook:{graph._kg_slug(ref, 80)}"
    if sort == "doc" and ref:
        return f"artifact:{graph._kg_slug(ref, 80)}"
    return ""   # workspace files, notes and plans belong to the chat


def _links(db, chat_id: int) -> list[dict]:
    return as_dicts(db.execute(
        "SELECT t.turn_index, e.relation, e.target_key, o.label FROM phonos_agent_session_graph_edges e "
        "JOIN phonos_agent_session_graph_nodes t ON t.chat_id = e.chat_id AND t.node_key = e.source_key "
        "JOIN phonos_agent_session_graph_nodes o ON o.chat_id = e.chat_id AND o.node_key = e.target_key "
        "WHERE e.chat_id = %s AND t.kind = 'tool' AND o.kind IN ('artifact', 'database') ORDER BY e.id",
        (chat_id,)).fetchall())


def sync_chat(db, chat: dict, *, turn: int | None = None) -> dict | None:
    """Write one project chat into its project's graph; ``turn`` limits the links to that question."""
    project_id = chat.get("project_id")
    if not project_id:
        return None
    ensure_schema(db)
    chat_id = int(chat["id"])
    scope = graph.scope_key(project_id=int(project_id), user_id=0)
    chat_key = f"chat:{chat_id}"
    counts = {r["kind"]: int(r["n"]) for r in as_dicts(db.execute(
        "SELECT kind, COUNT(*) AS n FROM phonos_agent_session_graph_nodes WHERE chat_id = %s GROUP BY kind",
        (chat_id,)).fetchall())}
    questions: dict[int, dict] = {}
    for row in as_dicts(db.execute(
            "SELECT node_key, label, turn_index FROM phonos_agent_session_graph_nodes "
            "WHERE chat_id = %s AND kind = 'input' ORDER BY turn_index", (chat_id,)).fetchall()):
        ref = re.sub(r"[^A-Za-z0-9]", "", row["node_key"].partition(":")[2])
        questions[int(row["turn_index"] or 0)] = {"key": f"question:{chat_id}_{ref}", "name": row["label"]}
    if not questions:
        return None

    nodes = [{"key": chat_key, "label": "Chat", "name": chat.get("title") or f"Chat {chat_id}",
              "props": {"chat_id": chat_id, "questions": counts.get("input", 0), "tool_calls": counts.get("tool", 0),
                        "subagents": counts.get("subagent", 0), "model": chat.get("model") or ""}}]
    edges = [{"src": f"project:{int(project_id)}", "dst": chat_key, "rel": "HAS_CHAT"}]
    linked: dict[int, set] = {}
    others: dict[str, dict] = {}
    for row in _links(db, chat_id):
        index = int(row["turn_index"] or 0)
        key = project_key(str(row["target_key"] or ""))
        if not key or index not in questions or (turn is not None and index != turn) or not graph._KEY_RE.match(key):
            continue
        seen = linked.setdefault(index, set())
        if key in seen or len(seen) >= MAX_LINKS_PER_QUESTION:
            continue
        seen.add(key)
        sort = key.split(":", 1)[0]
        others.setdefault(key, {"key": key, "label": _LABELS[sort], "name": str(row["label"] or "")})
        edges.append({"src": questions[index]["key"], "dst": key,
                      "rel": "PRODUCED" if row["relation"] in _PRODUCED else ("QUERIED" if sort == "database" else "USED"),
                      "evidence": chat_key})
    for index in linked:
        item = questions[index]
        nodes.append({"key": item["key"], "label": "Question", "name": item["name"],
                      "props": {"chat_id": chat_id, "turn": index}})
        edges.append({"src": chat_key, "dst": item["key"], "rel": "ASKED"})
    # A thing the graph already knows keeps its own name, type and properties.
    known = graph.existing_keys(db, scope, list(others))
    nodes += [node for key, node in others.items() if key not in known]

    if turn is None:
        _drop_stale(db, scope, chat_id, {questions[i]["key"] for i in linked})
    totals = {"nodes_created": 0, "nodes_updated": 0, "edges_created": 0, "edges_updated": 0,
              "skipped_nodes": 0, "skipped_edges": 0}
    step = graph.MAX_UPSERT // 2
    for start in range(0, max(len(nodes), len(edges)), step):
        out = graph.upsert(db, scope, nodes[start:start + step], edges[start:start + step], source=SOURCE, chat_id=chat_id)
        for name in totals:
            totals[name] += int(out.get(name) or 0)
    return {"chat_key": chat_key, "questions": len(linked), **totals}


def _drop_stale(db, scope: str, chat_id: int, keep: set) -> None:
    rows = db.execute("SELECT node_key FROM phonos_agent_graph_nodes WHERE scope_key = %s AND label = 'Question' "
                      "AND chat_id = %s", (scope, chat_id)).fetchall()
    stale = [key for key in (as_dict(r)["node_key"] for r in rows) if key not in keep]
    for start in range(0, len(stale), graph.MAX_UPSERT):
        graph.delete_nodes(db, scope, stale[start:start + graph.MAX_UPSERT])


def remove_chat(db, chat: dict) -> None:
    """Take a deleted chat and its questions out of the project graph (what it touched stays)."""
    if not chat.get("project_id"):
        return
    ensure_schema(db)
    scope = graph.scope_key(project_id=int(chat["project_id"]), user_id=0)
    _drop_stale(db, scope, int(chat["id"]), set())
    graph.delete_nodes(db, scope, [f"chat:{int(chat['id'])}"])


def sync_project(db, project_id: int, *, limit: int = 1000) -> dict:
    """Every shared chat of a project (used by Auto-Map and the project import)."""
    from . import session_graph, store

    ensure_schema(db)
    rows = as_dicts(db.execute(
        "SELECT c.id, c.user_id, c.title, c.model, c.project_id, p.prefs FROM phonos_agent_chats c "
        "JOIN phonos_agent_chat_prefs p ON p.chat_id = c.id "
        "WHERE c.project_id = %s AND c.deleted_at IS NULL ORDER BY c.updated_at DESC LIMIT %s",
        (int(project_id), limit)).fetchall())
    done = 0
    for row in rows:
        prefs = load_json(row.pop("prefs"), {}) or {}
        if not prefs.get("transcript"):
            continue   # not shared with the project's members
        has = db.execute("SELECT 1 FROM phonos_agent_session_graph_nodes WHERE chat_id = %s AND kind = 'input' LIMIT 1",
                         (row["id"],)).fetchone()
        if not has:   # a chat from before the Agent Graph existed
            session_graph.backfill_from_history(db, row, store.messages_for(db, row["id"]), prefs)
        if sync_chat(db, row):
            done += 1
    return {"chats": done}
