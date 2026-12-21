"""Pandora tools for artifacts, the knowledge graph, workflows and platform access.

* Artifacts: ``create_artifact`` / ``update_artifact`` / ``list_artifacts`` /
  ``read_artifact`` keep versioned outputs next to the chat (``artifacts.py``).
* Graph: ``graph_upsert`` / ``graph_query`` / ``graph_import_project`` /
  ``graph_delete`` work on the project's knowledge graph; ``graph_cypher``
  reads an optional Neo4j database (``graph.py``).
* Workflows: ``workflow_status`` aggregates pipelines, flows and job progress
  for a project in one call.
* Platform: ``platform_status`` reports which connections work (LLM endpoint,
  Docker/shell, model containers, graph backend, provider keys); admins also
  get ``list_containers`` and ``container_logs`` (read-only).

Secrets never pass through these tools: key status is reported as present /
absent with its source, never the value.  Setting keys stays a UI action.
"""

from __future__ import annotations

from . import boundary
from . import artifacts, graph, graph_policy
from .tools import (
    ToolContext,
    ToolError,
    ToolSpec,
    _access,
    _all,
    _int,
    _project_id,
    _require_project,
    _schema,
    _text,
)


def _scope_project(ctx: ToolContext) -> int | None:
    scope = (ctx.extras or {}).get("scope")
    return getattr(scope, "project_id", None) if scope is not None else None


# ---------------------------------------------------------------------------
# artifacts
# ---------------------------------------------------------------------------
def _art(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except artifacts.ArtifactError as exc:
        raise ToolError(str(exc)) from exc


def create_artifact(ctx: ToolContext, args: dict) -> dict:
    project_id = _scope_project(ctx) or _int(args.get("project_id"), default=None)
    if project_id is not None and _scope_project(ctx) is None:
        _require_project(ctx, project_id)
    item = _art(artifacts.create, ctx.db, user_id=ctx.user_id, chat_id=ctx.chat_id, project_id=project_id,
                kind=args.get("kind"), title=args.get("title"), content=args.get("content"),
                language=_text(args.get("language"), 40), note=_text(args.get("note"), 300))
    warnings = artifacts.validate(item["kind"], item.get("content") or "")
    return {
        "ok": True,
        "summary": f"Created artifact \"{item['title']}\" ({item['kind_label']}, v1, {item['size']} bytes).",
        "artifact": {k: item.get(k) for k in ("uid", "version", "kind", "title", "filename", "size")},
        "warnings": warnings,
        "_artifact_event": artifacts.event_payload(item, action="created", display=args.get("display")),
    }


def update_artifact(ctx: ToolContext, args: dict) -> dict:
    uid = _text(args.get("uid"), 40)
    if not uid:
        raise ToolError('Parameter "uid" is required.')
    item = _art(artifacts.update, ctx.db, user_id=ctx.user_id, uid=uid, project_id=boundary.artifact_project(ctx),
                content=args.get("content") if args.get("content") is not None else None,
                title=args.get("title"), note=_text(args.get("note"), 300),
                find=args.get("find"), replace=args.get("replace"))
    warnings = artifacts.validate(item["kind"], item.get("content") or "")
    return {
        "ok": True,
        "summary": f"Updated artifact \"{item['title']}\" to v{item['version']}.",
        "artifact": {k: item.get(k) for k in ("uid", "version", "kind", "title", "filename", "size")},
        "warnings": warnings,
        "_artifact_event": artifacts.event_payload(item, action="updated", display=args.get("display")),
    }


def show_artifact(ctx: ToolContext, args: dict) -> dict:
    """Open an artifact in the side frame next to the chat."""
    uid = _text(args.get("uid"), 40)
    if not uid:
        raise ToolError('Parameter "uid" is required.')
    item = artifacts.get(ctx.db, ctx.user_id, uid, _int(args.get("version"), default=None),
                         project_id=boundary.artifact_project(ctx))
    if not item:
        raise ToolError(f"No artifact with uid {uid}. Use list_artifacts to find it.")
    return {
        "ok": True,
        "summary": f"Showing \"{item['title']}\" (v{item['version']}) in the side frame.",
        "artifact": {k: item.get(k) for k in ("uid", "version", "kind", "title")},
        "_artifact_event": artifacts.show_payload(item),
    }


def list_artifacts_tool(ctx: ToolContext, args: dict) -> dict:
    if args.get("all_chats"):
        items = artifacts.list_for_user(ctx.db, ctx.user_id, project_id=_scope_project(ctx))
    elif ctx.chat_id:
        items = artifacts.list_for_chat(ctx.db, ctx.user_id, ctx.chat_id)
    else:
        items = artifacts.list_for_user(ctx.db, ctx.user_id, project_id=_scope_project(ctx))
    rows = [{k: i.get(k) for k in ("uid", "version", "kind", "title", "size", "created_at")} for i in items]
    return {"ok": True, "summary": f"{len(rows)} artifact(s).", "artifacts": rows}


def read_artifact(ctx: ToolContext, args: dict) -> dict:
    uid = _text(args.get("uid"), 40)
    if not uid:
        raise ToolError('Parameter "uid" is required.')
    item = artifacts.get(ctx.db, ctx.user_id, uid, _int(args.get("version"), default=None),
                         project_id=boundary.artifact_project(ctx))
    if not item:
        raise ToolError("Artifact not found.")
    content = str(item.get("content") or "")
    limit = max(500, min(_int(args.get("max_chars"), default=20000) or 20000, 60000))
    return {
        "ok": True,
        "summary": f"\"{item['title']}\" v{item['version']} ({item['kind_label']}).",
        "uid": uid, "version": item["version"], "kind": item["kind"], "title": item["title"],
        "content": content[:limit], "truncated": len(content) > limit,
        "versions": [v.get("version") for v in item.get("versions") or []],
    }


# ---------------------------------------------------------------------------
# graph
# ---------------------------------------------------------------------------
def _graph_scope(ctx: ToolContext, args: dict, *, write: bool = False) -> str:
    scope = (ctx.extras or {}).get("scope")
    if scope is not None:
        if write and not getattr(scope, "writable", False):
            raise ToolError("This project is read-only for you; the graph cannot be changed.")
        return graph.scope_key(project_id=scope.project_id, user_id=ctx.user_id)
    pid = _int(args.get("project_id"), default=None)
    if pid is not None:
        _require_project(ctx, pid)
        return graph.scope_key(project_id=pid, user_id=ctx.user_id)
    return graph.scope_key(project_id=None, user_id=ctx.user_id)


def _g(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except graph.GraphError as exc:
        raise ToolError(str(exc)) from exc


def graph_upsert(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args, write=True)
    nodes = args.get("nodes") or []
    edges = args.get("edges") or []
    if not nodes and not edges:
        raise ToolError("Pass nodes and/or edges.")
    result = _g(graph.upsert, ctx.db, scope, nodes, edges, chat_id=ctx.chat_id)
    summary = (f"Graph updated: {result['nodes_created']} new / {result['nodes_updated']} updated nodes, "
               f"{result['edges_created']} new / {result['edges_updated']} updated edges.")
    summary += _skipped_note(ctx, scope, result)
    return {"ok": True, "summary": summary, "scope": scope, **result,
            "graph_changed": bool(result["nodes_created"] or result["nodes_updated"] or result["edges_created"]
                                  or result["edges_updated"])}


def graph_merge(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args, write=True)
    drop = args.get("merge") or []
    if isinstance(drop, str):
        drop = [d.strip() for d in drop.split(",") if d.strip()]
    if not args.get("keep") or not drop:
        raise ToolError("Pass keep (the node to keep) and merge (the duplicate keys).")
    result = _g(graph.merge, ctx.db, scope, str(args["keep"]), [str(d) for d in drop][:50])
    return {"ok": True, "summary": f"Merged {len(result['merged'])} node(s) into {result['kept']} "
                                   f"({result['edges_moved']} relationships moved); the old keys now point to it.",
            **result, "graph_changed": bool(result["merged"])}


def _skipped_note(ctx: ToolContext, scope: str, result: dict) -> str:
    """Tell the model (and user) when the graph policy dropped part of a write."""
    skipped = int(result.get("skipped_nodes") or 0) + int(result.get("skipped_edges") or 0)
    if not skipped:
        return ""
    off = graph_policy.ingest_off_summary(graph_policy.load(ctx.db, scope))
    return (f" {result.get('skipped_nodes') or 0} node(s) and {result.get('skipped_edges') or 0} relationship(s) "
            f"were not stored because this graph's policy turns off: {off}. Do not retry; the user can change it "
            "in the Graph tab.")


def graph_query(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args)
    mode = str(args.get("mode") or "search").lower()
    limit = _int(args.get("limit"), default=50) or 50
    if mode == "stats":
        data = graph.stats(ctx.db, scope)
        return {"ok": True, "summary": f"{data['nodes']} nodes, {data['edges']} edges.", "scope": scope, **data}
    if mode == "policy":
        policy = graph_policy.load(ctx.db, scope)
        off = graph_policy.ingest_off_summary(policy)
        return {"ok": True, "scope": scope, "policy": policy,
                "summary": ("Not stored in this graph: " + off + ".") if off else "Everything is stored in this graph."}
    if mode == "node":
        node = _g(graph.get_node, ctx.db, scope, args.get("key"))
        if not node:
            raise ToolError("Node not found.")
        return {"ok": True, "summary": f"Node {node['key']} ({node['label']}).", "node": node}
    if mode == "neighbors":
        data = _g(graph.neighborhood, ctx.db, scope, args.get("key"), depth=_int(args.get("depth"), default=1) or 1,
                  rel=_text(args.get("rel"), 60), limit=limit * 4)
        return {"ok": True, "summary": f"{len(data['nodes'])} nodes, {len(data['edges'])} edges around {data['center']}.",
                **data}
    if mode == "audit":
        data = graph.audit(ctx.db, scope, limit=limit)
        return {"ok": True, "summary": (f"{data['unsupported']} of {data['edges']} relationships have no evidence; "
                                        f"{data['low_confidence']} have confidence below 0.5."), **data}
    if mode == "path":
        data = _g(graph.shortest_path, ctx.db, scope, args.get("key"), args.get("target"))
        summary = f"Path of length {data['length']}." if data.get("found") else "No path found."
        return {"ok": True, "summary": summary, **data}
    nodes = graph.search(ctx.db, scope, text=_text(args.get("text"), 120), label=_text(args.get("label"), 40),
                         limit=limit)
    return {"ok": True, "summary": f"{len(nodes)} node(s).", "nodes": nodes}


def graph_import_project(ctx: ToolContext, args: dict) -> dict:
    scope = (ctx.extras or {}).get("scope")
    pid = getattr(scope, "project_id", None) or _project_id(ctx, args)
    _require_project(ctx, pid)
    if scope is not None and not getattr(scope, "writable", False):
        raise ToolError("This project is read-only for you; the graph cannot be changed.")
    result = _g(graph.build_from_project, ctx.db, int(pid))
    summary = (f"Imported project {pid}: {result['jobs']} jobs, {result['files']} files, {result['models']} models "
               f"({result['nodes_created']} new nodes, {result['edges_created']} new edges).")
    summary += _skipped_note(ctx, result["scope"], result)
    return {"ok": True, "summary": summary, **result, "graph_changed": True}


def graph_delete(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args, write=True)
    keys = args.get("keys") or []
    if not keys:
        raise ToolError("Pass the node keys to delete.")
    result = _g(graph.delete_nodes, ctx.db, scope, keys, source="copilot", chat_id=ctx.chat_id)
    return {"ok": True, "summary": f"Removed {result['removed']} node(s) and their edges.", **result,
            "graph_changed": True}


def graph_cypher(ctx: ToolContext, args: dict) -> dict:
    if not graph.neo4j_config(ctx.db).get("enabled"):
        raise ToolError("No Neo4j database is connected. An administrator can add one in Pandora Settings → Connections.")
    scope = _graph_scope(ctx, args)
    params = args.get("params") if isinstance(args.get("params"), dict) else {}
    params = {**params, "scope": scope}
    data = _g(graph.cypher_read, ctx.db, args.get("query"), params, limit=_int(args.get("limit"), default=200) or 200)
    return {"ok": True, "summary": f"{len(data['rows'])} row(s).", "scope": scope, **data}


# ---------------------------------------------------------------------------
# workflows
# ---------------------------------------------------------------------------
def workflow_status(ctx: ToolContext, args: dict) -> dict:
    pid = _scope_project(ctx) or _project_id(ctx, args, required=False)
    access, params = _access(ctx, "p")
    where, values = [access], list(params)
    if pid is not None:
        _require_project(ctx, pid)
        where.append("p.id = %s")
        values.append(pid)
    clause = " AND ".join(where)
    try:
        pipelines = _all(ctx,
                         "SELECT jp.pipeline_id, jp.name, jp.status, jp.total_stages, jp.current_stage, jp.total_jobs, "
                         "jp.completed_jobs, jp.failed_jobs, jp.updated_at, p.name AS project_name "
                         "FROM job_pipelines jp JOIN projects p ON p.id = jp.project_id WHERE " + clause +
                         " ORDER BY jp.updated_at DESC LIMIT 20", tuple(values))
    except Exception:  # noqa: BLE001
        ctx.db.rollback()
        pipelines = []
    try:
        flows = _all(ctx,
                     "SELECT fe.execution_id, f.flow_id, f.name, fe.status, fe.current_step, fe.total_steps, "
                     "fe.error_message, fe.started_at, fe.completed_at, p.name AS project_name "
                     "FROM flow_executions fe JOIN flows f ON f.flow_id = fe.flow_id "
                     "JOIN projects p ON p.id = f.project_id WHERE " + clause +
                     " ORDER BY fe.started_at DESC LIMIT 20", tuple(values))
    except Exception:  # noqa: BLE001
        ctx.db.rollback()
        flows = []
    jobs = _all(ctx,
                "SELECT LOWER(j.status) AS status, COUNT(*) AS count FROM jobs j JOIN projects p ON p.id = j.project_id "
                "WHERE " + clause + " GROUP BY LOWER(j.status)", tuple(values))
    for item in pipelines:
        total = int(item.get("total_jobs") or 0)
        done = int(item.get("completed_jobs") or 0) + int(item.get("failed_jobs") or 0)
        item["progress"] = round(100.0 * done / total, 1) if total else None
    for item in flows:
        total = int(item.get("total_steps") or 0)
        item["progress"] = round(100.0 * int(item.get("current_step") or 0) / total, 1) if total else None
    active = sum(1 for p in pipelines if str(p.get("status") or "").lower() in ("running", "queued", "pending")) + \
        sum(1 for f in flows if str(f.get("status") or "").lower() in ("running", "queued", "pending"))
    return {
        "ok": True,
        "summary": f"{len(pipelines)} pipeline(s), {len(flows)} flow run(s), {active} active.",
        "project_id": pid, "pipelines": pipelines, "flow_runs": flows,
        "jobs_by_status": {row["status"]: int(row["count"]) for row in jobs},
    }


# ---------------------------------------------------------------------------
# platform
# ---------------------------------------------------------------------------
def connections(db, user: dict) -> dict:
    """Status of everything Pandora depends on. Never returns secret values."""
    from . import settings as agent_settings

    is_admin = bool(user.get("is_admin"))
    current = agent_settings.read_settings(db)
    llm_health = agent_settings.llm_key_health(db, current)
    out: dict = {
        "llm": {
            "label": current.get("provider_label"),
            "base_url": current.get("base_url") if is_admin else None,
            "model": current.get("model"),
            "key_set": bool(current.get("api_key_set")),
            "key_source": current.get("api_key_source"),
            "key_hint": llm_health.get("key_hint"),
            "key_status": llm_health.get("status"),
            "working": llm_health.get("working"),
            "last_test": llm_health.get("last_test") or {},
            "keyless": bool(current.get("keyless")),
            "ok": bool(current.get("api_key_set") and current.get("model")),
        },
        "profiles": [
            {"id": p.get("id"), "label": p.get("label"), "model": p.get("model"), "key_set": p.get("api_key_set")}
            for p in agent_settings.list_profiles(db)
        ],
        "web": {"enabled": bool(current.get("web_enabled"))},
    }
    cfg = graph.neo4j_config(db)
    out["graph"] = {
        "builtin": True,
        "neo4j": {k: cfg.get(k) for k in ("enabled", "url", "user", "database", "password_set", "source", "mirror")}
        if is_admin else {"enabled": cfg.get("enabled")},
    }
    try:
        from ..helpers import container_manager as cm

        docker = cm.status()
    except Exception as exc:  # noqa: BLE001
        docker = {"available": False, "detail": str(exc)}
    out["docker"] = {"available": bool(docker.get("available")),
                     "detail": docker.get("detail") if is_admin else None,
                     "version": docker.get("version") if is_admin else None}
    out["shell"] = {"enabled": bool(current.get("shell_enabled", True)),
                    "available": bool(is_admin and docker.get("available"))}
    if is_admin and docker.get("available"):
        try:
            from ..helpers import container_manager as cm

            listing = cm.list_containers()
            models = listing["containers"].get("model") or []
            out["containers"] = {
                "count": listing.get("count"),
                "models": [{"name": c["name"], "model_id": c.get("model_id"), "state": c["state"],
                            "health": c.get("health"), "ports": [p["host"] for p in c.get("ports") or []]}
                           for c in models],
                "by_kind": {k: len(v) for k, v in listing["containers"].items()},
            }
        except Exception as exc:  # noqa: BLE001
            out["containers"] = {"error": str(exc)}
    try:
        from ..helpers.model_providers import list_providers_public, provider_key_status

        providers = []
        for p in list_providers_public(db, user_id=user.get("id")):
            status = provider_key_status(db, p["id"], user_id=user.get("id"))
            last = p.get("last_test") if isinstance(p.get("last_test"), dict) else {}
            providers.append({
                "id": p["id"], "label": p["label"], "category": p["category"], "has_key": p["has_key"],
                "key_source": p["key_source"], "key_hint": p.get("key_hint") or status.get("key_hint") or "",
                "keyless": p["keyless"], "working": status.get("working"),
                "key_status": status.get("status"),
                "last_test": last.get("ok") if last else None,
                "last_test_at": last.get("at"),
                "last_test_detail": str(last.get("detail") or "")[:240],
            })
        out["providers"] = providers
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        out["providers"] = []
        out["providers_error"] = str(exc)[:200]
    return out


def platform_status(ctx: ToolContext, args: dict) -> dict:
    user = ctx.user or {"id": ctx.user_id, "is_admin": ctx.is_admin}
    data = connections(ctx.db, user)
    missing = [p["label"] for p in data.get("providers") or [] if not p.get("has_key")]
    failing = [p["label"] for p in data.get("providers") or [] if p.get("working") is False]
    llm = data.get("llm") or {}
    llm_note = ("ready" if llm.get("ok") else "not configured")
    if llm.get("key_set"):
        llm_note += (f", key {llm.get('key_status')} via {llm.get('key_source')}"
                     + (f" ({llm.get('key_hint')})" if llm.get("key_hint") else ""))
    bits = [
        f"LLM {llm_note}",
        f"Docker {'available' if data['docker']['available'] else 'unavailable'}",
        f"Neo4j {'connected' if (data['graph'].get('neo4j') or {}).get('enabled') else 'off'} (built-in graph on)",
    ]
    if missing:
        bits.append(f"{len(missing)} provider(s) without key")
    if failing:
        bits.append(f"{len(failing)} provider key(s) failing last test")
    return {"ok": True, "summary": "; ".join(bits) + ".", **data,
            "hint": "Keys are set in Server Settings → Providers or Pandora Settings; never ask the user to paste a key into the chat."}


def list_containers_tool(ctx: ToolContext, args: dict) -> dict:
    from ..helpers import container_manager as cm

    try:
        listing = cm.list_containers(with_stats=bool(args.get("stats")))
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Docker is not reachable: {exc}") from exc
    kind = _text(args.get("kind"), 20)
    groups = listing["containers"]
    if kind:
        groups = {kind: groups.get(kind) or []}
    rows = []
    for group, items in groups.items():
        for c in items:
            rows.append({"kind": group, "name": c["name"], "id": c["id"], "image": c["image"], "state": c["state"],
                         "health": c.get("health"), "status": c.get("status"), "model_id": c.get("model_id"),
                         "ports": [p["host"] for p in c.get("ports") or []],
                         **({"cpu": c.get("cpu_percent"), "mem": c.get("mem_usage")} if args.get("stats") else {})})
    return {"ok": True, "summary": f"{len(rows)} container(s).", "containers": rows}


def container_logs_tool(ctx: ToolContext, args: dict) -> dict:
    from ..helpers import container_manager as cm

    ref = _text(args.get("container"), 120)
    if not ref:
        raise ToolError('Parameter "container" is required (name or id).')
    try:
        data = cm.logs(ref, tail=_int(args.get("tail"), default=120) or 120)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Could not read logs: {exc}") from exc
    text = data.get("logs") or ""
    return {"ok": True, "summary": f"Last {data.get('tail')} log lines of {ref}.", "logs": text[-12000:]}


# ---------------------------------------------------------------------------
# catalog
# ---------------------------------------------------------------------------
_KINDS = sorted(artifacts.KINDS)
_NODE = {"type": "object", "properties": {
    "key": {"type": "string", "description": "'<type>:<id>', e.g. protein:P69905, compound:CID2244, job:<job_id>"},
    "label": {"type": "string", "description": "Node label, e.g. Protein, Compound, Target, Paper"},
    "name": {"type": "string"},
    "props": {"type": "object"},
}, "required": ["key"]}
_EDGE = {"type": "object", "properties": {
    "src": {"type": "string"}, "dst": {"type": "string"},
    "rel": {"type": "string", "description": "UPPER_SNAKE relationship, e.g. BINDS, INHIBITS, PREDICTED_BY, CITES"},
    "props": {"type": "object"},
    "confidence": {"type": "number", "description": "0-1: how well supported the relationship is"},
    "evidence": {"type": "string", "description": "Where it comes from: P12:3, PMID:…, doi:…, job:<id>, a database "
                                                  "accession"},
}, "required": ["src", "dst", "rel"]}

PLATFORM_SPECS: list[ToolSpec] = [
    ToolSpec("create_artifact",
             "Create a versioned artifact shown in the chat's Artifacts panel: a report (markdown), table (csv), json, "
             "svg figure, mermaid diagram, code file, structure (pdb/cif), sequences (fasta), molecules (smiles/sdf) or "
             "a static html page (scripts never run). Use for any deliverable the user will keep, view or download "
             "instead of pasting long content into the reply.",
             _schema({"kind": {"type": "string", "description": "One of: " + ", ".join(_KINDS)},
                      "title": {"type": "string"},
                      "content": {"type": "string"}, "language": {"type": "string",
                                                                  "description": "For kind=code: python, r, bash …"},
                      "note": {"type": "string"},
                      "display": {"type": "string", "enum": list(artifacts.DISPLAYS),
                                  "description": "panel = open it in the side frame next to the chat now (the user "
                                                 "should look at it), inline = only a card in the chat, auto "
                                                 "(default) = panel for figures, structures, molecules, html and "
                                                 "long documents"}},
                     ["kind", "title", "content"]),
             create_artifact, "Artifacts", mutates=True),
    ToolSpec("update_artifact",
             "Store a new version of an artifact: either the full new content, or a unique find/replace edit. "
             "Earlier versions stay available.",
             _schema({"uid": {"type": "string"}, "content": {"type": "string"}, "find": {"type": "string"},
                      "replace": {"type": "string"}, "title": {"type": "string"}, "note": {"type": "string"},
                      "display": {"type": "string", "enum": list(artifacts.DISPLAYS),
                                  "description": "panel = also open it in the side frame (an artifact already open "
                                                 "there is refreshed automatically)"}},
                     ["uid"]),
             update_artifact, "Artifacts", mutates=True),
    ToolSpec("show_artifact",
             "Open an existing artifact (any version) in the side frame next to the chat, e.g. to put a figure or "
             "report in front of the user while you explain it. Does not change the artifact.",
             _schema({"uid": {"type": "string"}, "version": {"type": "integer"}}, ["uid"]),
             show_artifact, "Artifacts"),
    ToolSpec("list_artifacts", "List the artifacts of this chat (or of all chats with all_chats=true).",
             _schema({"all_chats": {"type": "boolean"}}), list_artifacts_tool, "Artifacts"),
    ToolSpec("read_artifact", "Read an artifact's content (latest or a given version).",
             _schema({"uid": {"type": "string"}, "version": {"type": "integer"}, "max_chars": {"type": "integer"}},
                     ["uid"]),
             read_artifact, "Artifacts"),

    ToolSpec("graph_upsert",
             "Add or update nodes and relationships in the project's knowledge graph (proteins, compounds, targets, "
             "papers, jobs, results and how they relate). Missing edge endpoints are created. Shown in the Graph tab.",
             _schema({"nodes": {"type": "array", "items": _NODE}, "edges": {"type": "array", "items": _EDGE}}),
             graph_upsert, "Graph", mutates=True),
    ToolSpec("graph_merge",
             "Merge duplicate nodes (the same protein under a UniProt and a gene key, say) into one: relationships "
             "move to the kept node, missing properties are copied, and the old keys become aliases.",
             _schema({"keep": {"type": "string"}, "merge": {"type": "array", "items": {"type": "string"}}},
                     ["keep", "merge"]),
             graph_merge, "Graph", mutates=True),
    ToolSpec("graph_query",
             "Query the knowledge graph. mode: search (text/label, also finds merged aliases), node (key), neighbors "
             "(key, depth 1-3, rel), path (key → target), stats, audit (relationships without evidence or with low "
             "confidence), policy (which node types and sources this graph does not store).",
             _schema({"mode": {"type": "string", "enum": ["search", "node", "neighbors", "path", "stats", "audit",
                                                          "policy"]},
                      "key": {"type": "string"}, "target": {"type": "string"}, "text": {"type": "string"},
                      "label": {"type": "string"}, "rel": {"type": "string"}, "depth": {"type": "integer"},
                      "limit": {"type": "integer"}}),
             graph_query, "Graph"),
    ToolSpec("graph_import_project",
             "Build the Phonos part of the project's graph from its data: project, jobs, models, files, pipelines and "
             "flows with their links. Safe to repeat (updates in place).",
             _schema({"project_id": {"type": "integer"}}), graph_import_project, "Graph", mutates=True),
    ToolSpec("graph_delete", "Delete nodes (and their relationships) from the knowledge graph. Only when the user asks.",
             _schema({"keys": {"type": "array", "items": {"type": "string"}}}, ["keys"]),
             graph_delete, "Graph", mutates=True, approval=True),
    ToolSpec("graph_cypher",
             "Administrators only. Run a read-only Cypher query against the connected Neo4j database. Phonos nodes are "
             "(:PhonosNode {scope, key, label, name}) with [:PHONOS_REL {rel}] edges; filter by scope = $scope.",
             _schema({"query": {"type": "string"}, "params": {"type": "object"}, "limit": {"type": "integer"}},
                     ["query"]),
             graph_cypher, "Graph", admin_only=True),

    ToolSpec("workflow_status",
             "Overview of pipelines, flow runs (with progress %) and jobs by status for a project or all accessible "
             "projects.",
             _schema({"project_id": {"type": "integer"}}), workflow_status, "Pipelines"),

    ToolSpec("platform_status",
             "Check what this Phonos instance is connected to: the Pandora LLM endpoint, Docker and the Phonos Shell, "
             "self-hosted model containers, the graph backend and which science providers have API keys (presence "
             "only, never values). Use it to diagnose 'why does X not work' and to tell users what to configure.",
             _schema(), platform_status, "Platform"),
    ToolSpec("list_containers",
             "List Docker containers on this server (model servers, databases, notebooks, others) with state, health "
             "and ports. Administrators only; read-only.",
             _schema({"kind": {"type": "string", "enum": ["model", "database", "refdb", "notebook", "other"]},
                      "stats": {"type": "boolean"}}),
             list_containers_tool, "Platform", admin_only=True),
    ToolSpec("container_logs", "Read the last log lines of one container (name or id). Administrators only.",
             _schema({"container": {"type": "string"}, "tail": {"type": "integer"}}, ["container"]),
             container_logs_tool, "Platform", admin_only=True),
]

__all__ = ["PLATFORM_SPECS", "connections"]
