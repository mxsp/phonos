"""The wall around a project: a chat in a project works with that project and nothing else.

Membership does not matter here.  A user may belong to ten projects and an administrator can open
all of them, but Pandora in project A must not read, list, quote or change anything of project B,
because whatever it reads ends up in A's files, artifacts, graph and answers.

Four layers, so that one forgotten check is not a leak:

1. **Access** – ``tools._access`` (the SQL every project, job, file … lookup goes through) and the
   few lookups outside it are limited to ``bound_project(ctx)``.
2. **Tools** – ``CLOSED_IN_PROJECT`` are not offered and refuse to run in a project chat: they answer
   for the whole account or server (activity, teams, the Phonos CLI, server logs, raw Cypher).
3. **Browser** – the page and the 3D viewer show whatever the user has open.  ``page`` / ``viewer``
   let them through only when they demonstrably belong to the chat's project.
4. **Result check** – ``check_result`` refuses a tool result that names another project.

A chat without a project (personal) may look at what its user can see, but it cannot write into a
project or start jobs there (``WRITES_INTO_PROJECT``): that would carry one project's data into
another.  Code runs in a container per project (``helpers/sandbox_container``).
"""

from __future__ import annotations

import logging
import re

from .db import as_dict

logger = logging.getLogger(__name__)

# Answer for the whole account, team or server, so they cannot be limited to one project.
CLOSED_IN_PROJECT = {
    "phonos_cli": "it acts on your whole account",
    "graph_cypher": "raw Cypher can read every project's graph",
    "get_activity": "it covers all your projects",
    "get_notifications": "it covers all your projects",
    "get_usage": "it covers all your projects",
    "list_tickets": "support tickets are not part of a project",
    "get_ticket": "support tickets are not part of a project",
    "list_teams": "teams span several projects",
    "get_team": "teams span several projects",
    "container_logs": "server logs mix all projects",
    "get_library_model_logs": "server logs mix all projects",
}
# In a personal chat: tools that would put content into a project.
WRITES_INTO_PROJECT = {
    "registry_save",
    "workbench_save",
    "memory_save",
    "run_model", "run_models", "propose_job", "propose_custom_model_job", "prepare_job", "save_artifact_to_project",
    "database_import", "graph_import_project", "notebook_edit", "notebook_run",
}
_WRITES_WITH_PROJECT_ARG = {
    "graph_upsert", "graph_merge", "graph_enrich", "graph_delete", "library_add", "library_update", "library_remove",
    "journal_add", "journal_update", "evidence_add", "create_artifact",
}
_PROJECT_KEYS = {"project_id", "projectid"}


def bound_project(ctx) -> int | None:
    """The project this context is locked to (``None``: a personal chat or a direct call from the UI)."""
    scope = (ctx.extras or {}).get("scope")
    pid = getattr(scope, "project_id", None)
    return int(pid) if pid is not None else None


def artifact_project(ctx):
    """What ``artifacts.get`` may look at: the chat's project, else everything of the user."""
    from .artifacts import ANY

    pid = bound_project(ctx)
    return ANY if pid is None else pid


def is_personal_chat(ctx) -> bool:
    return bound_project(ctx) is None and bool((ctx.extras or {}).get("personal_chat"))


def hidden_tools(scope) -> set[str]:
    """Tools that are not offered in this chat."""
    from .intelligence_tools import INTELLIGENCE_ALL_TOOLS, INTELLIGENCE_WRITE_TOOLS

    if scope is None:
        return {"registry_search", "registry_get", "registry_stats", "registry_save"} | INTELLIGENCE_ALL_TOOLS
    hidden = set(CLOSED_IN_PROJECT)
    if not getattr(scope, "writable", False):
        hidden.add("registry_save")
        hidden.update(INTELLIGENCE_WRITE_TOOLS)
    return hidden


def refusal(ctx, name: str, args: dict) -> str:
    """Why ``name`` may not run in this chat, or ``""``."""
    pid = bound_project(ctx)
    if pid is not None:
        if name in CLOSED_IN_PROJECT:
            return f"{name} is not available in a project chat: {CLOSED_IN_PROJECT[name]}. Use a personal chat for that."
        if name == "superadmin_model_lifecycle" and str(args.get("action") or "").lower() == "logs":
            return "Server logs mix all projects, so they are not available in a project chat."
        for other in _project_ids(args):
            if other != pid:
                return "This chat is locked to its own project and cannot use another one."
        return ""
    if is_personal_chat(ctx) and (name in WRITES_INTO_PROJECT
                                  or (name in _WRITES_WITH_PROJECT_ARG and args.get("project_id") not in (None, ""))):
        return ("A personal chat cannot write into a project or start jobs there, so that data of one project never "
                "reaches another. Tell the user to open Pandora inside the project.")
    return ""


def _project_ids(value, depth: int = 0) -> set[int]:
    """Every project id named under a ``project_id`` key, at any depth."""
    found: set[int] = set()
    if depth > 8:
        return found
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).replace("_", "").lower() == "projectid" or str(key).lower() in _PROJECT_KEYS:
                if isinstance(item, int) or (isinstance(item, str) and item.strip().isdigit()):
                    found.add(int(item))
                    continue
            found |= _project_ids(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            found |= _project_ids(item, depth + 1)
    return found


def check_result(ctx, name: str, result) -> bool:
    """Whether a tool result may reach the chat. A result that names another project is a bug upstream: stop it."""
    pid = bound_project(ctx)
    if pid is None:
        return True
    others = _project_ids(result) - {pid}
    if others:
        logger.error("Project boundary: %s in project %s returned data of project(s) %s; withheld.", name, pid,
                     sorted(others))
        return False
    return True


# ---------------------------------------------------------------------------
# where a job, file or notebook lives
# ---------------------------------------------------------------------------
_TABLES = {
    "registry": ("research_records", "record_id"),
    "job": ("jobs", "job_id"),
    "file": ("files", "id"),
    "notebook": ("notebooks", "id"),
    "pipeline": ("job_pipelines", "pipeline_id"),
    "flow": ("flows", "flow_id"),
    "artifact": ("phonos_agent_artifacts", "uid"),
    "chat": ("phonos_agent_chats", "id"),
}
_UNKNOWN = object()


def owner(db, kind: str, ref):
    """The project id of an entity, ``None`` when it has none, ``_UNKNOWN`` when there is no such entity."""
    kind = {"jobs": "job", "files": "file", "projects": "project", "notebooks": "notebook"}.get(kind, kind)
    ref = str(ref if ref is not None else "").strip()
    if not ref:
        return _UNKNOWN
    if kind == "project":
        return int(ref) if ref.isdigit() else _UNKNOWN
    if kind not in _TABLES or (kind in ("file", "notebook", "chat") and not ref.isdigit()):
        return _UNKNOWN
    try:
        table, column = _TABLES[kind]
        row = db.execute(f"SELECT project_id FROM {table} WHERE {column} = %s LIMIT 1", (int(ref) if kind in ("file", "notebook", "chat") else ref,)).fetchone()
    except Exception:  # noqa: BLE001 - optional tables
        db.rollback()
        return _UNKNOWN
    return (as_dict(row) or {}).get("project_id") if row else _UNKNOWN


_GRAPH_KEY = re.compile(r"^(project|job|file|notebook|pipeline|flow|artifact|chat|question):(.+)$")


def foreign_graph_keys(db, scope_key: str, keys) -> set[str]:
    """Graph keys that name something of another project; they are never written into this project's graph."""
    if not scope_key.startswith("project:"):
        return set()
    pid = int(scope_key.split(":", 1)[1])
    wanted: dict[str, dict[str, set]] = {}
    for key in set(keys):
        match = _GRAPH_KEY.match(key)
        if match:
            kind, ref = match.groups()
            if kind == "question":
                kind, ref = "chat", ref.split("_", 1)[0]
            wanted.setdefault(kind, {}).setdefault(ref, set()).add(key)
    out: set[str] = set()
    for kind, refs in wanted.items():
        if kind == "project":
            for ref, named in refs.items():
                if ref != str(pid):
                    out |= named
            continue
        numeric = kind in ("file", "notebook", "chat")
        values = [int(r) if numeric else r for r in refs if not numeric or r.isdigit()]
        table, column = _TABLES[kind]
        for start in range(0, len(values), 500):
            part = values[start:start + 500]
            try:
                rows = db.execute(f"SELECT {column} AS ref, project_id FROM {table} WHERE {column} IN ("
                                  + ", ".join(["%s"] * len(part)) + ")", tuple(part)).fetchall()
            except Exception:  # noqa: BLE001 - optional tables on older installs
                db.rollback()
                break
            for row in rows:
                item = as_dict(row)
                if item.get("project_id") != pid:
                    out |= refs.get(str(item["ref"]), set())
    return out


# ---------------------------------------------------------------------------
# what the browser shows
# ---------------------------------------------------------------------------
def page_inside(db, pid: int, context: dict | None) -> bool:
    """Whether the reported page shows this project: it names something of it and nothing of another."""
    if not isinstance(context, dict):
        return False
    owners = []
    entities = [context.get("entity"), *(context.get("selection") or [])]
    for item in entities:
        if isinstance(item, dict) and item.get("id") not in (None, ""):
            owners.append(owner(db, str(item.get("type") or "").lower(), item["id"]))
    view = context.get("settings") if isinstance(context.get("settings"), dict) else {}
    for key, kind in (("project_id", "project"), ("projectId", "project"), ("job_id", "job"), ("jobId", "job"),
                      ("file_id", "file")):
        if view.get(key) not in (None, ""):
            owners.append(owner(db, kind, view[key]))
    for part, keys in ((context.get("viewer"), (("project_id", "project"), ("job_id", "job"), ("file_id", "file"))),
                       (context.get("notebook"), (("project_id", "project"), ("id", "notebook")))):
        if isinstance(part, dict):
            owners += [owner(db, kind, part[key]) for key, kind in keys if part.get(key) not in (None, "")]
    known = [o for o in owners if o is not _UNKNOWN]
    return bool(known) and all(o == pid for o in known)


def page(db, pid: int | None, context: dict | None) -> dict | None:
    """The page as this chat may know it. Outside the project only the kind of page is left."""
    if pid is None or not context:
        return context
    if page_inside(db, pid, context):
        return context
    view = re.match(r"[#/]*([A-Za-z-]{1,30})", str(context.get("route") or ""))
    return {"route": view.group(1), "outside_project": True} if view else {"outside_project": True}


def viewer(ctx) -> dict | None:
    """The 3D viewer's content for this chat, or ``None`` when it is not (provably) of its project."""
    from . import viewer_context

    item = viewer_context.get(ctx.user_id)
    return item if item and viewer_inside(ctx, item) else None


def viewer_summary(ctx) -> dict:
    from . import viewer_context

    item = viewer_context.summary(ctx.user_id)
    if item.get("attached") and not viewer_inside(ctx, item):
        return {"attached": False, "outside_project": True}
    return item


def viewer_inside(ctx, item: dict) -> bool:
    pid = bound_project(ctx)
    if pid is None:
        return True
    return page_inside(ctx.db, pid, {"viewer": {k: item.get(k) for k in ("project_id", "job_id", "file_id")}})
