"""Tools of the project knowledge bridge (``knowledge_bridge.py``): recall what the project knows, keep conclusions."""

from __future__ import annotations

from . import knowledge_bridge as kb
from .platform_tools import _graph_scope, _scope_project
from .tools import ToolContext, ToolError, ToolSpec, _schema


def project_recall(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args)
    action = str(args.get("action") or "recall").strip().lower()
    if action == "health":
        data = kb.health(ctx.db, scope)
        return {"ok": True, "summary": f"{data['total']} recorded conclusion(s): {data['superseded']} superseded, "
                f"{data['unsourced']} without a source, {len(data['stale'])} not confirmed for 120+ days, "
                f"{len(data['open_questions'])} open question(s).", **data}
    query = str(args.get("query") or "").strip()[:500]
    keys = args.get("keys") if isinstance(args.get("keys"), list) else []
    if not query and not keys:
        raise ToolError("Give a query (names, identifiers, a question) or keys of graph nodes.")
    data = kb.recall(ctx.db, scope, user_id=ctx.user_id, project_id=_scope_project(ctx), query=query, keys=keys,
                     include_superseded=bool(args.get("include_superseded")), limit=args.get("limit") or 6)
    return {"ok": True, **data}


def project_remember(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args, write=True)
    try:
        data = kb.remember(ctx.db, scope, user_id=ctx.user_id, chat_id=ctx.chat_id, kind=args.get("kind") or "fact",
                           statement=args.get("statement") or "", about_keys=args.get("about") or [],
                           refs=args.get("refs") or [], confidence=args.get("confidence"),
                           supersedes=str(args.get("supersedes") or ""), detail=str(args.get("detail") or ""))
    except kb.KnowledgeError as exc:
        raise ToolError(str(exc)) from exc
    return {"ok": True, **data, "graph_changed": True}


KNOWLEDGE_SPECS = [
    ToolSpec(
        "project_recall",
        "What this project already knows, in one call: the graph entities matching `query` or `keys` with their "
        "recorded facts, decisions, results, hypotheses, findings and strongest links, plus journal entries, "
        "evidence, notes, paper-library passages and earlier questions from other chats. Use it before searching "
        "outside. action='health' lists stale, unsourced and superseded conclusions and open questions.",
        _schema({"query": {"type": "string", "description": "Names, identifiers or a question."},
                 "keys": {"type": "array", "items": {"type": "string"},
                          "description": "Graph keys to look up directly, e.g. protein:P00533, job:ab12."},
                 "action": {"type": "string", "enum": ["recall", "health"]},
                 "include_superseded": {"type": "boolean"},
                 "limit": {"type": "integer", "description": "Entities to return (1-12, default 6)."},
                 "project_id": {"type": "integer", "description": "Only outside a project chat."}}, []),
        project_recall, "Knowledge"),
    ToolSpec(
        "project_remember",
        "Keep a durable conclusion of this project so later turns and other chats build on it: kind fact "
        "(verified, with refs), decision, result (with refs), question (open gap) or correction (replaces the key "
        "in supersedes). Links it to the `about` graph entities and its sources, and files it in the journal or "
        "evidence log. Restating a known conclusion confirms it instead of duplicating it. Only for conclusions "
        "that will still matter later, not for chat steps.",
        _schema({"kind": {"type": "string", "enum": list(kb.KINDS)},
                 "statement": {"type": "string", "description": "One full, specific sentence."},
                 "about": {"type": "array", "items": {"type": "string"},
                           "description": "Graph keys it concerns, e.g. protein:P00533, compound:CID2244, job:ab12."},
                 "refs": {"type": "array", "items": {"type": "string"},
                          "description": "Sources from tool results: PMID:…, DOI:…, job:…, P12:3, accessions."},
                 "confidence": {"type": "number", "description": "0-1."},
                 "supersedes": {"type": "string", "description": "Key of an earlier conclusion this replaces."},
                 "detail": {"type": "string", "description": "Optional context, numbers, caveats."},
                 "project_id": {"type": "integer", "description": "Only outside a project chat."}},
                ["kind", "statement"]),
        project_remember, "Knowledge", mutates=True),
]
