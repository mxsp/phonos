"""HTTP routes for artifacts, the knowledge graph, workflows and connections.

Registered on the Pandora blueprint (``router.agent_bp``), so the same opt-in
gate, session login and CSRF rules apply.
"""

from __future__ import annotations

import io

from flask import Response, request, send_file, session

from ..helpers import get_db, login_required
from ..helpers.security import csrf_protect
from . import artifacts, graph, graph_policy, project_scope, workspace
from .db import as_dict
from .platform_tools import connections, workflow_status
from .router import _error, _json, _require_admin, _user, agent_bp
from .tools import ToolContext, ToolError

# Served artifacts (HTML, SVG) can never run script or reach the session.
SANDBOX_CSP = ("sandbox; default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; "
               "font-src data:; frame-ancestors 'self'")


def _project_arg():
    payload = request.get_json(silent=True) if request.is_json else None
    value = request.args.get("project") or (payload or {}).get("project_id")
    return None if value in (None, "", "0", "null") else value


def _scope_for(db, user, *, write: bool = False):
    """``(scope_key, project_scope|None)`` for ``?project=``, else the personal graph."""
    project_id = _project_arg()
    if project_id is None:
        return graph.scope_key(project_id=None, user_id=user["id"]), None
    scope = project_scope.resolve(db, user, project_id)
    if write and not scope.writable:
        raise project_scope.ScopeError("This project is read-only for you.")
    return graph.scope_key(project_id=scope.project_id, user_id=user["id"]), scope


# ---------------------------------------------------------------------------
# artifacts
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/chats/<int:chat_id>/artifacts", methods=["GET"])
@login_required
def chat_artifacts(chat_id: int):
    db = get_db()
    return _json({"status": "success", "artifacts": artifacts.list_for_chat(db, int(session["user_id"]), chat_id)})


@agent_bp.route("/api/agent/artifacts", methods=["GET"])
@login_required
def all_artifacts():
    db = get_db()
    project_id = _project_arg()
    items = artifacts.list_for_user(db, int(session["user_id"]),
                                    project_id=int(project_id) if project_id and str(project_id).isdigit() else None)
    return _json({"status": "success", "artifacts": items})


def _artifact_or_404(uid: str):
    db = get_db()
    version = request.args.get("version")
    if version is not None and (not version.isascii() or not version.isdigit() or len(version) > 4):
        return None
    item = artifacts.get(db, int(session["user_id"]), uid, int(version) if version else None)
    return item


@agent_bp.route("/api/agent/artifacts/<uid>", methods=["GET"])
@login_required
def artifact_detail(uid: str):
    item = _artifact_or_404(uid)
    if not item:
        return _error("Artifact not found.", 404)
    if request.args.get("download") in ("1", "true"):
        mime = item.get("mime") or "text/plain"
        if item.get("kind") == "image":
            try:
                raw, mime = artifacts.image_bytes(str(item.get("content") or ""))
            except artifacts.ArtifactError as exc:
                return _error(str(exc), 422)
            data = io.BytesIO(raw)
        else:
            data = io.BytesIO(str(item.get("content") or "").encode("utf-8"))
        response = send_file(data, as_attachment=True, download_name=item["filename"], mimetype=mime)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Artifact-Version"] = str(item["version"])
        response.headers["X-Artifact-SHA256"] = item["sha256"]
        response.headers["Content-Security-Policy"] = SANDBOX_CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    return _json({"status": "success", "artifact": item})


@agent_bp.route("/api/agent/artifacts/<uid>/raw", methods=["GET"])
@login_required
def artifact_raw(uid: str):
    """The artifact as a page of its own (HTML/SVG preview in a new tab), fully sandboxed."""
    item = _artifact_or_404(uid)
    if not item:
        return _error("Artifact not found.", 404)
    mime = item.get("mime") or "text/plain"
    if item.get("kind") not in ("html", "svg"):
        mime = "text/plain"
    response = Response(str(item.get("content") or ""), mimetype=mime)
    response.headers["Content-Security-Policy"] = SANDBOX_CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


@agent_bp.route("/api/agent/artifacts/<uid>/diff", methods=["GET"])
@login_required
def artifact_diff_view(uid: str):
    """Unified diff between two versions of an artifact for the Artifact Viewer UI."""
    import difflib

    db = get_db()
    user_id = int(session["user_id"])
    latest = artifacts.get(db, user_id, uid)
    if not latest:
        return _error("Artifact not found.", 404)
    to_v = request.args.get("to")
    from_v = request.args.get("from")
    for raw in (from_v, to_v):
        if raw is not None and (not raw.isascii() or not raw.isdigit() or len(raw) > 4 or int(raw) < 1):
            return _error("Invalid revision number.", 422)
    to_num = int(to_v) if to_v else latest["version"]
    from_num = int(from_v) if from_v else max(1, to_num - 1)
    old = artifacts.get(db, user_id, uid, from_num)
    new = artifacts.get(db, user_id, uid, to_num)
    if not old or not new:
        return _error("Requested version not found.", 404)
    same = old["sha256"] == new["sha256"]
    summary = {"status": "success", "from_version": from_num, "to_version": to_num, "identical": same,
               "from_size": old["download_size"], "to_size": new["download_size"], "diff": "",
               "added": 0, "removed": 0, "truncated": False}
    if same:
        return _json(summary)
    if old["kind"] == "image" or max(old["size"], new["size"]) > 512 * 1024:
        return _json({**summary, "summary_only": True})
    a, b = old["content"].splitlines(keepends=True), new["content"].splitlines(keepends=True)
    if max(len(a), len(b)) > 12000:
        return _json({**summary, "summary_only": True})
    lines = []
    remaining = 96000
    for i, line in enumerate(difflib.unified_diff(a, b, fromfile=f"v{from_num}", tofile=f"v{to_num}", lineterm="")):
        if i >= 2 and line.startswith(("+", "-")):
            summary["added" if line[0] == "+" else "removed"] += 1
        if i >= 800 or remaining <= 0:
            summary["truncated"] = True
            continue
        text = line.rstrip("\r\n")
        if len(text) > remaining:
            summary["truncated"] = True
        lines.append(text[:remaining])
        remaining -= len(text) + 1
    return _json({**summary, "diff": "\n".join(lines)})


@agent_bp.route("/api/agent/artifacts/<uid>/restore", methods=["POST"])
@login_required
@csrf_protect
def restore_artifact(uid: str):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict) or any(type(data.get(k)) is not int or not 1 <= data[k] <= artifacts.MAX_VERSIONS
                                         for k in ("version", "expected_version")):
        return _error("Specify a source and current version.", 422)
    try:
        item = artifacts.restore(get_db(), int(session["user_id"]), uid, data["version"], data["expected_version"])
    except artifacts.RevisionConflict as exc:
        return _error(str(exc), 409)
    except artifacts.ArtifactError as exc:
        return _error(str(exc), 422)
    return _json({"status": "success", "artifact": item})


@agent_bp.route("/api/agent/artifacts/<uid>", methods=["DELETE"])
@login_required
@csrf_protect
def artifact_delete(uid: str):
    db = get_db()
    if not artifacts.delete(db, int(session["user_id"]), uid):
        return _error("Artifact not found.", 404)
    return _json({"status": "success"})


@agent_bp.route("/api/agent/artifacts/<uid>/save", methods=["POST"])
@login_required
@csrf_protect
def artifact_save(uid: str):
    """Copy an artifact version into the Pandora workspace (personal or the project's copilot/ folder)."""
    db = get_db()
    user = _user(db)
    item = _artifact_or_404(uid)
    if not item:
        return _error("Artifact not found.", 404)
    payload = request.get_json(silent=True) or {}
    path = str(payload.get("path") or f"artifacts/{item['filename']}").strip()
    project_id = payload.get("project_id") or item.get("project_id")
    try:
        owner = project_scope.resolve(db, user, project_id) if project_id else int(user["id"])
        data = workspace.write_text(db, owner, path, str(item.get("content") or ""), chat_id=item.get("chat_id"),
                                    tool="artifact_save")
    except (workspace.WorkspaceError, project_scope.ScopeError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", **data})


# ---------------------------------------------------------------------------
# graph
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/graph", methods=["GET"])
@login_required
def graph_snapshot():
    db = get_db()
    user = _user(db)
    try:
        key, _scope = _scope_for(db, user)
        limit = int(request.args.get("limit") or 2000)
        explicit = any(name in request.args for name in ("hide_labels", "hide_sources", "hide_rels"))
        if explicit:  # ?hide_labels=File,Job overrides the saved display defaults for this request
            filters = {
                "labels_off": graph_policy.clean({"display": {"labels_off": _csv("hide_labels")}})["display"]["labels_off"],
                "sources_off": graph_policy.clean({"display": {"sources_off": _csv("hide_sources")}})["display"]["sources_off"],
                "rels_off": graph_policy.clean({"display": {"rels_off": _csv("hide_rels")}})["display"]["rels_off"],
            }
        else:
            filters = graph_policy.load(db, key)["display"]
        data = graph.snapshot(db, key, limit=limit, label=(request.args.get("label") or "").strip(), filters=filters)
    except (project_scope.ScopeError, graph.GraphError, graph_policy.PolicyError, ValueError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "scope": key, "display": filters, **data})


def _csv(name: str) -> list[str]:
    return [part.strip() for part in (request.args.get(name) or "").split(",") if part.strip()]


@agent_bp.route("/api/agent/graph/search", methods=["GET"])
@login_required
def graph_search():
    """Find nodes in the whole graph, also those the view left out."""
    db = get_db()
    try:
        key, _scope = _scope_for(db, _user(db))
        text = (request.args.get("q") or "").strip()
        found = graph.search(db, key, text=text, limit=min(int(request.args.get("limit") or 25), 100)) if text else []
    except (project_scope.ScopeError, graph.GraphError, ValueError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "nodes": [{k: n[k] for k in ("key", "label", "name")} for n in found]})


@agent_bp.route("/api/agent/graph/policy", methods=["GET"])
@login_required
def graph_policy_get():
    db = get_db()
    user = _user(db)
    try:
        key, _scope = _scope_for(db, user)
        stats = graph.stats(db, key)
        sources = [as_dict(r)["source"] for r in db.execute(
            "SELECT DISTINCT COALESCE(source, '') AS source FROM phonos_agent_graph_nodes WHERE scope_key = %s",
            (key,)).fetchall()]
    except (project_scope.ScopeError, graph.GraphError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "scope": key, "policy": graph_policy.load(db, key),
                  "catalog": graph_policy.catalog(stats["labels"], sources), "stats": stats})


@agent_bp.route("/api/agent/graph/policy", methods=["PUT"])
@login_required
@csrf_protect
def graph_policy_put():
    """Save the policy. ``{"prune": true}`` also deletes stored data the new ingest policy no longer allows."""
    db = get_db()
    user = _user(db)
    payload = request.get_json(silent=True) or {}
    try:
        key, _scope = _scope_for(db, user, write=True)
        policy = graph_policy.save(db, key, int(user["id"]), payload)
        pruned = graph.prune(db, key, policy) if payload.get("prune") is True else None
    except (project_scope.ScopeError, graph.GraphError, graph_policy.PolicyError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "scope": key, "policy": policy, "pruned": pruned,
                  "graph_changed": bool(pruned and (pruned["removed_nodes"] or pruned["removed_edges"]))})


@agent_bp.route("/api/agent/graph/node", methods=["GET"])
@login_required
def graph_node():
    db = get_db()
    user = _user(db)
    try:
        key, _scope = _scope_for(db, user)
        data = graph.neighborhood(db, key, request.args.get("key") or "",
                                  depth=int(request.args.get("depth") or 1))
    except (project_scope.ScopeError, graph.GraphError, ValueError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "scope": key, **data})


@agent_bp.route("/api/agent/graph/import", methods=["POST"])
@login_required
@csrf_protect
def graph_import():
    db = get_db()
    user = _user(db)
    try:
        _key, scope = _scope_for(db, user, write=True)
        if scope is None:
            return _error("Choose a project to import.", 400)
        result = graph.build_from_project(db, scope.project_id)
    except (project_scope.ScopeError, graph.GraphError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", **result})


@agent_bp.route("/api/agent/graph/auto-map", methods=["POST"])
@login_required
@csrf_protect
def graph_auto_map():
    """Auto-map a project's files, structures, sequences, compounds, jobs, members, notebooks, and chat."""
    db = get_db()
    user = _user(db)
    payload = request.get_json(silent=True) or {}
    use_ai = payload.get("use_ai", True) is not False
    try:
        _key, scope = _scope_for(db, user, write=True)
        if scope is None:
            return _error("Choose a project to auto-map.", 400)
        result = graph.auto_map_project(db, scope.project_id, use_ai=use_ai)
    except (project_scope.ScopeError, graph.GraphError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", **result})


@agent_bp.route("/api/agent/graph", methods=["DELETE"])
@login_required
@csrf_protect
def graph_clear():
    db = get_db()
    user = _user(db)
    if (request.get_json(silent=True) or {}).get("confirm") is not True:
        return _error("Send {\"confirm\": true} to clear the graph.", 400)
    try:
        key, _scope = _scope_for(db, user, write=True)
        graph.clear(db, key)
    except (project_scope.ScopeError, graph.GraphError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "scope": key})


# ---------------------------------------------------------------------------
# workflows + connections
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/workflows", methods=["GET"])
@login_required
def workflows():
    db = get_db()
    user = _user(db)
    ctx = ToolContext(db=db, user_id=int(user["id"]), is_admin=bool(user.get("is_admin")), user=user)
    project_id = _project_arg()
    try:
        data = workflow_status(ctx, {"project_id": int(project_id)} if project_id else {})
    except (ToolError, ValueError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", **data})


@agent_bp.route("/api/agent/connections", methods=["GET"])
@login_required
def connections_status():
    db = get_db()
    return _json({"status": "success", **connections(db, _user(db))})


@agent_bp.route("/api/agent/connections/graph", methods=["PUT"])
@login_required
@csrf_protect
def connections_graph_save():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    try:
        saved = graph.save_neo4j_config(db, int(user["id"]), request.get_json(silent=True) or {})
    except graph.GraphError as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "neo4j": saved})


@agent_bp.route("/api/agent/connections/graph/test", methods=["POST"])
@login_required
@csrf_protect
def connections_graph_test():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    return _json({"status": "success", **graph.neo4j_test(db)})
