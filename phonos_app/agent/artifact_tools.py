"""Pandora tools that move data between artifacts, jobs, the workspace and the project.

* ``artifact_from_job`` / ``artifact_from_workspace`` turn a job output or a
  workspace file into an artifact of the right kind, with provenance in the
  version note.
* ``save_artifact_to_project`` writes an artifact version into the project's
  ``copilot/`` folder, where it becomes a registered project file usable as job
  input (needs a writable project scope).
* ``artifact_diff`` shows a unified diff between two versions (or artifacts).
* ``table_query`` filters, sorts, selects and aggregates a CSV artifact or a
  workspace CSV, optionally saving the result as a new CSV artifact.
* ``make_chart`` renders a bar, line, scatter or histogram SVG chart from inline
  data, a CSV artifact or a workspace CSV (``charts.py``, pure Python).

Every artifact these tools create streams to the chat as an ``artifact`` event
(``_artifact_event`` / ``_artifact_events``; keys starting with ``_`` never
reach the model).
"""

from __future__ import annotations

import difflib
import os

from . import boundary
from . import artifacts, charts, tabular, workspace
from .tools import (
    TEXT_EXTENSIONS,
    ToolContext,
    ToolError,
    ToolSpec,
    _int,
    _job_artifacts,
    _job_ref,
    _read_text,
    _require_job,
    _require_project,
    _schema,
    _text,
)

EXT_KIND = {
    ".pdb": "pdb", ".ent": "pdb", ".cif": "cif", ".mmcif": "cif",
    ".fasta": "fasta", ".fa": "fasta", ".faa": "fasta", ".fna": "fasta", ".seq": "fasta",
    ".csv": "csv", ".tsv": "csv", ".json": "json", ".sdf": "sdf", ".mol": "sdf",
    ".smi": "smiles", ".smiles": "smiles", ".md": "markdown", ".markdown": "markdown",
    ".svg": "svg", ".html": "html", ".htm": "html", ".mmd": "mermaid", ".mermaid": "mermaid",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image",
    ".txt": "text", ".log": "text", ".yaml": "code", ".yml": "code", ".xml": "text",
    ".xyz": "trajectory", ".traj": "trajectory", ".dcd": "trajectory", ".xtc": "trajectory",
    ".trr": "trajectory", ".qasm": "code", ".prmtop": "text", ".inpcrd": "text",
}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
CODE_LANG = {".py": "python", ".r": "r", ".sh": "bash", ".js": "javascript", ".ts": "typescript",
             ".sql": "sql", ".jl": "julia", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml"}
# Preference when the caller does not name a job output.
JOB_PREFERENCE = (".pdb", ".cif", ".mmcif", ".png", ".svg", ".sdf", ".fasta", ".fa", ".faa",
                  ".xyz", ".traj", ".csv", ".tsv", ".json", ".smi", ".txt", ".log")
MAX_DIFF_LINES = 600
MAX_QUERY_ROWS = 200
MAX_SAVED_ROWS = 20000


def _scope(ctx: ToolContext):
    return (ctx.extras or {}).get("scope")


def _owner(ctx: ToolContext):
    return _scope(ctx) or ctx.user_id


def _project_for_new(ctx: ToolContext, fallback: int | None = None) -> int | None:
    scope = _scope(ctx)
    if scope is not None:
        return scope.project_id
    return fallback


def kind_for(name: str) -> tuple[str, str]:
    """``(kind, language)`` for a file name."""
    ext = os.path.splitext(str(name or ""))[1].lower()
    if ext in CODE_LANG and ext not in EXT_KIND:
        return "code", CODE_LANG[ext]
    if ext in (".yaml", ".yml"):
        return "code", "yaml"
    return EXT_KIND.get(ext, "text"), ""


def new_artifact(ctx: ToolContext, *, kind: str, title: str, content: str, note: str = "", language: str = "",
                 project_id: int | None = None) -> tuple[dict, dict]:
    """Create an artifact in the current chat; returns ``(item, event)``."""
    if (ctx.extras or {}).get("subagent"):
        raise ToolError("Subagents cannot create artifacts; return the content in your answer instead.")
    try:
        item = artifacts.create(ctx.db, user_id=ctx.user_id, chat_id=ctx.chat_id,
                                project_id=_project_for_new(ctx, project_id), kind=kind, title=title,
                                content=content, language=language, note=note)
    except artifacts.ArtifactError as exc:
        raise ToolError(str(exc)) from exc
    return item, artifacts.event_payload(item, action="created")


def brief(item: dict) -> dict:
    return {k: item.get(k) for k in ("uid", "version", "kind", "title", "filename", "size")}


def _get_artifact(ctx: ToolContext, uid, version=None) -> dict:
    uid = _text(uid, 40)
    if not uid:
        raise ToolError('Parameter "uid" is required.')
    item = artifacts.get(ctx.db, ctx.user_id, uid, _int(version, default=None), project_id=boundary.artifact_project(ctx))
    if not item and (ctx.extras or {}).get("ui_call"):
        # The user's own click (not the model): a personal artifact may be put into the open project.
        item = artifacts.get(ctx.db, ctx.user_id, uid, _int(version, default=None), project_id=None)
    if not item:
        raise ToolError(f"Artifact {uid} not found" + (f" (version {version})." if version else "."))
    return item


def _too_big(what: str, kind: str = "") -> ToolError:
    return ToolError(f"{what} is larger than {artifacts.max_content(kind) // 1024} KB, too big for an artifact. "
                     "Copy it into the workspace instead (ws_import_job_output / ws_read).")


def _check_size(content: str, what: str, kind: str = "") -> None:
    if len(content.encode("utf-8")) > artifacts.max_content(kind):
        raise _too_big(what, kind)


# ---------------------------------------------------------------------------
# job / workspace → artifact
# ---------------------------------------------------------------------------
def artifact_from_job(ctx: ToolContext, args: dict) -> dict:
    job = _require_job(ctx, _job_ref(ctx, args))
    project = _require_project(ctx, job.get("project_id"))
    outputs = _job_artifacts(project, job)
    if not outputs:
        raise ToolError("This job has no output files yet.")
    name = _text(args.get("name"), 200)
    if name:
        chosen = next((o for o in outputs if o["name"] == name), None)
        if not chosen:
            raise ToolError(f"No output named {name}. Available: {', '.join(o['name'] for o in outputs[:25])}")
    else:
        supported_ext = set(TEXT_EXTENSIONS) | IMAGE_EXTENSIONS
        ranked = sorted((o for o in outputs if os.path.splitext(o["name"])[1].lower() in supported_ext),
                        key=lambda o: (JOB_PREFERENCE.index(os.path.splitext(o["name"])[1].lower())
                                       if os.path.splitext(o["name"])[1].lower() in JOB_PREFERENCE else 99))
        if not ranked:
            raise ToolError("No supported text or image output is available. Name one: "
                            + ", ".join(o["name"] for o in outputs[:25]))
        chosen = ranked[0]
    ext = os.path.splitext(chosen["name"])[1].lower()
    if ext in IMAGE_EXTENSIONS:
        max_raw = int(artifacts.MAX_CONTENT * 0.72)
        if int(chosen.get("size") or 0) > max_raw:
            raise _too_big(chosen["name"])
        try:
            with open(chosen["path"], "rb") as fh:
                raw_bytes = fh.read(max_raw + 1)
        except OSError as exc:
            raise ToolError(f"Could not read {chosen['name']}: {exc}") from exc
        if len(raw_bytes) > max_raw:
            raise _too_big(chosen["name"])
        try:
            content = artifacts.image_data_url(raw_bytes)
        except artifacts.ArtifactError as exc:
            raise ToolError(str(exc)) from exc
        kind, language = "image", ""
    else:
        kind, language = kind_for(chosen["name"])
        if args.get("kind"):
            kind = str(args["kind"])
        limit = artifacts.max_content(kind)
        if int(chosen.get("size") or 0) > limit:
            raise _too_big(chosen["name"], kind)
        content, truncated = _read_text(chosen["path"], limit)
        if truncated:
            raise _too_big(chosen["name"], kind)
        _check_size(content, chosen["name"], kind)
    if args.get("kind"):
        kind = str(args["kind"])
    job_id = str(job.get("job_id"))
    note = f"From job {job_id} ({job.get('model') or 'model'}), output {chosen['name']}"
    title = _text(args.get("title"), 160) or f"{chosen['name']} · {job.get('name') or job_id}"
    item, event = new_artifact(ctx, kind=kind, title=title, content=content, note=note, language=language,
                               project_id=job.get("project_id"))
    return {
        "ok": True,
        "summary": f"Created artifact \"{item['title']}\" ({item['kind_label']}) from job {job_id}.",
        "artifact": brief(item), "source": {"job_id": job_id, "model": job.get("model"), "output": chosen["name"]},
        "warnings": artifacts.validate(item["kind"], content),
        "_artifact_event": event,
    }


def artifact_from_workspace(ctx: ToolContext, args: dict) -> dict:
    path = _text(args.get("path"), 600)
    if not path:
        raise ToolError('Parameter "path" is required.')
    try:
        data, clean = workspace.read_bytes(_owner(ctx), path)
    except workspace.WorkspaceError as exc:
        raise ToolError(str(exc)) from exc
    ext = os.path.splitext(clean)[1].lower()
    if ext in IMAGE_EXTENSIONS:
        max_raw = int(artifacts.MAX_CONTENT * 0.72)
        if len(data) > max_raw:
            raise _too_big(clean)
        try:
            content = artifacts.image_data_url(data)
        except artifacts.ArtifactError as exc:
            raise ToolError(str(exc)) from exc
        kind, language = "image", ""
    else:
        if b"\x00" in data[:8192]:
            raise ToolError(f"{clean} is a binary file; artifacts support text and PNG/JPEG/WebP images.")
        content = data.decode("utf-8", "replace")
        kind, language = kind_for(clean)
        if args.get("kind"):
            kind = str(args["kind"])
        _check_size(content, clean, kind)
    if args.get("kind"):
        kind = str(args["kind"])
    title = _text(args.get("title"), 160) or os.path.basename(clean)
    item, event = new_artifact(ctx, kind=kind, title=title, content=content, language=language,
                               note=f"From workspace file {clean}")
    return {"ok": True, "summary": f"Created artifact \"{item['title']}\" ({item['kind_label']}) from {clean}.",
            "artifact": brief(item), "warnings": artifacts.validate(item["kind"], content),
            "_artifact_event": event}


# ---------------------------------------------------------------------------
# artifact → project file
# ---------------------------------------------------------------------------
def save_artifact_to_project(ctx: ToolContext, args: dict) -> dict:
    item = _get_artifact(ctx, args.get("uid"), args.get("version"))
    scope = _scope(ctx)
    if scope is None:
        pid = _int(args.get("project_id"), default=None) or item.get("project_id")
        if pid is None:
            raise ToolError("Saving into a project needs a project chat (or project_id). "
                            "Open Pandora inside the project first.")
        from . import project_scope

        try:
            scope = project_scope.resolve(ctx.db, ctx.user or {"id": ctx.user_id, "is_admin": ctx.is_admin}, pid)
        except project_scope.ScopeError as exc:
            raise ToolError(str(exc)) from exc
    if not scope.writable:
        raise ToolError("Your role in this project is read-only; saving files needs Project Manager or Contributor.")
    path = _text(args.get("path"), 600) or f"artifacts/{item['filename']}"
    try:
        data = workspace.write_text(ctx.db, scope, path, str(item.get("content") or ""), chat_id=ctx.chat_id,
                                    tool="save_artifact_to_project")
    except workspace.WorkspaceError as exc:
        raise ToolError(str(exc)) from exc
    full, _ = workspace.resolve(scope, data["path"])
    row = ctx.db.execute("SELECT id FROM files WHERE path = %s", (full,)).fetchone()
    file_id = dict(row).get("id") if row else None
    return {
        "ok": True, "file_id": file_id, "path": data["path"], "bytes": data["bytes"], "project_id": scope.project_id,
        "change_id": data.get("change_id"),
        "summary": (f"Saved \"{item['title']}\" v{item['version']} as {scope.name}/copilot/{data['path']}"
                    + (f" (file {file_id}); use it as job input." if file_id else ".")),
        "client_action": {"type": "open_file", "file_id": file_id} if file_id else None,
    }


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------
def artifact_diff(ctx: ToolContext, args: dict) -> dict:
    base = _get_artifact(ctx, args.get("uid"))
    latest = int(base.get("latest_version") or base.get("version") or 1)
    if args.get("other_uid"):
        old = _get_artifact(ctx, args.get("uid"), args.get("from_version"))
        new = _get_artifact(ctx, args.get("other_uid"), args.get("to_version"))
    else:
        to_v = _int(args.get("to_version"), default=None) or latest
        from_v = _int(args.get("from_version"), default=None) or max(1, to_v - 1)
        if from_v == to_v:
            raise ToolError(f"Artifact has only version {to_v}; nothing to compare." if latest == 1
                            else "from_version and to_version are the same.")
        old = _get_artifact(ctx, args.get("uid"), from_v)
        new = _get_artifact(ctx, args.get("uid"), to_v)
    a = str(old.get("content") or "").splitlines()
    b = str(new.get("content") or "").splitlines()
    label_a = f"{old['title']} v{old['version']}"
    label_b = f"{new['title']} v{new['version']}"
    lines = list(difflib.unified_diff(a, b, fromfile=label_a, tofile=label_b, lineterm="",
                                      n=max(0, min(_int(args.get("context"), default=3) or 3, 10))))
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    text = "\n".join(lines[:MAX_DIFF_LINES])
    result = {
        "ok": True,
        "summary": (f"{label_a} → {label_b}: +{added} / -{removed} line(s)." if lines else
                    f"{label_a} and {label_b} are identical."),
        "added": added, "removed": removed, "identical": not lines,
        "diff": text[:20000], "truncated": len(lines) > MAX_DIFF_LINES or len(text) > 20000,
    }
    if args.get("save") and lines:
        item, event = new_artifact(ctx, kind="code", language="diff", title=f"Diff {label_a} → {label_b}"[:160],
                                   content="\n".join(lines) + "\n", note="artifact_diff")
        result["artifact"] = brief(item)
        result["_artifact_event"] = event
    return result


# ---------------------------------------------------------------------------
# tables
# ---------------------------------------------------------------------------
def load_table(ctx: ToolContext, args: dict) -> tuple[list[str], list[list[str]], str]:
    """Read a CSV from an artifact (uid[, version]) or a workspace file (path)."""
    if args.get("uid"):
        item = _get_artifact(ctx, args.get("uid"), args.get("version"))
        if item["kind"] not in ("csv", "text"):
            raise ToolError(f"Artifact {item['uid']} is {item['kind_label']}, not a table.")
        text, source = str(item.get("content") or ""), f"{item['title']} v{item['version']}"
    elif args.get("path"):
        try:
            data, clean = workspace.read_bytes(_owner(ctx), _text(args.get("path"), 600))
        except workspace.WorkspaceError as exc:
            raise ToolError(str(exc)) from exc
        if b"\x00" in data[:8192]:
            raise ToolError(f"{clean} is binary, not a CSV file.")
        text, source = data.decode("utf-8", "replace"), clean
    else:
        raise ToolError('Pass "uid" (a CSV artifact) or "path" (a workspace CSV file).')
    try:
        headers, rows = tabular.parse_csv(text)
    except tabular.TableError as exc:
        raise ToolError(str(exc)) from exc
    return headers, rows, source


def _list(value) -> list:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [value]


def table_query(ctx: ToolContext, args: dict) -> dict:
    headers, rows, source = load_table(ctx, args)
    limit = max(1, min(_int(args.get("limit"), default=50) or 50, MAX_QUERY_ROWS))
    save_as = _text(args.get("save_as"), 160)
    try:
        result = tabular.query(headers, rows, where=args.get("where") if isinstance(args.get("where"), list) else
                               ([args["where"]] if isinstance(args.get("where"), dict) else None),
                               select=_list(args.get("select")), group_by=_list(args.get("group_by")),
                               aggregates=_list(args.get("aggregates")), sort=args.get("sort"),
                               limit=MAX_SAVED_ROWS if save_as else None)
    except tabular.TableError as exc:
        raise ToolError(str(exc)) from exc
    shown = result["rows"][:limit]
    out = {
        "ok": True,
        "summary": (f"{source}: {len(rows)} row(s), {result['matched']} matched, {result['total']} result row(s)"
                    + (f", showing {len(shown)}." if result["total"] > len(shown) else ".")),
        "source": source, "columns": headers, "rows_in_table": len(rows),
        "headers": result["headers"], "rows": shown, "result_rows": result["total"],
        "truncated": result["total"] > len(shown),
    }
    if save_as:
        content = tabular.to_csv(result["headers"], result["rows"])
        item, event = new_artifact(ctx, kind="csv", title=save_as, content=content,
                                   note=f"table_query on {source}"[:300])
        out["artifact"] = brief(item)
        out["_artifact_event"] = event
        out["summary"] += f" Saved {len(result['rows'])} row(s) as \"{item['title']}\"."
    return out


# ---------------------------------------------------------------------------
# charts
# ---------------------------------------------------------------------------
def _series_from_table(headers, rows, kind: str, args: dict) -> dict:
    y_columns = _list(args.get("y_columns") or args.get("y_column"))
    x_column = _text(args.get("x_column"), 80)
    try:
        if kind == "histogram":
            column = (y_columns or [x_column])[0] if (y_columns or x_column) else ""
            if not column:
                raise ToolError("A histogram from a table needs y_column (the numeric column).")
            index = tabular.column_index(headers, column)
            return {"values": [row[index] for row in rows], "x_label": args.get("x_label") or headers[index]}
        if not x_column or not y_columns:
            raise ToolError("Charts from a table need x_column and y_columns.")
        xi = tabular.column_index(headers, x_column)
        yis = [tabular.column_index(headers, c) for c in y_columns[:charts.MAX_SERIES]]
    except tabular.TableError as exc:
        raise ToolError(str(exc)) from exc
    data = rows[:charts.MAX_CATEGORIES if kind == "bar" else charts.MAX_POINTS]
    series = [{"name": headers[i], "x": [r[xi] for r in data], "y": [r[i] for r in data]} for i in yis]
    return {"categories": [r[xi] for r in data], "series": series,
            "x_label": args.get("x_label") or headers[xi],
            "y_label": args.get("y_label") or (headers[yis[0]] if len(yis) == 1 else "")}


def make_chart(ctx: ToolContext, args: dict) -> dict:
    kind = str(args.get("type") or args.get("kind") or "").lower()
    if kind not in charts.KINDS:
        raise ToolError(f"Parameter \"type\" must be one of: {', '.join(charts.KINDS)}.")
    opts = {"title": _text(args.get("title"), 120), "x_label": _text(args.get("x_label"), 80),
            "y_label": _text(args.get("y_label"), 80), "width": _int(args.get("width"), default=None),
            "height": _int(args.get("height"), default=None)}
    source = "inline data"
    if args.get("uid") or args.get("path"):
        headers, rows, source = load_table(ctx, args)
        data = _series_from_table(headers, rows, kind, args)
        x_label, y_label = data.pop("x_label", ""), data.pop("y_label", "")
        opts["x_label"] = opts["x_label"] or _text(x_label, 80)
        opts["y_label"] = opts["y_label"] or _text(y_label, 80)
    else:
        series = args.get("series")
        if isinstance(series, dict):
            series = [series]
        if not series and isinstance(args.get("y"), list):
            series = [{"name": opts["y_label"] or "value", "x": args.get("x"), "y": args.get("y")}]
        data = {"categories": args.get("categories") or args.get("x") or [], "series": series or [],
                "values": args.get("values") or args.get("y") or []}
    try:
        svg = charts.render(kind, bins=_int(args.get("bins"), default=None), **data, **opts)
    except charts.ChartError as exc:
        raise ToolError(str(exc)) from exc
    title = opts["title"] or f"{kind.title()} chart"
    item, event = new_artifact(ctx, kind="svg", title=title, content=svg,
                               note=f"make_chart ({kind}) from {source}"[:300])
    return {"ok": True, "summary": f"Created {kind} chart \"{item['title']}\" from {source} ({item['size']} bytes).",
            "artifact": brief(item), "_artifact_event": event}


# ---------------------------------------------------------------------------
# catalog
# ---------------------------------------------------------------------------
_FILTER = {"type": "object", "properties": {
    "column": {"type": "string"},
    "op": {"type": "string", "enum": list(tabular.OPS)},
    "value": {"description": "Number, text, or a list for op=in"},
}, "required": ["column"]}
_AGG = {"type": "object", "properties": {
    "op": {"type": "string", "enum": list(tabular.AGGREGATES)},
    "column": {"type": "string"}, "as": {"type": "string"},
}, "required": ["op"]}
_SOURCE = {
    "uid": {"type": "string", "description": "CSV artifact uid"},
    "version": {"type": "integer"},
    "path": {"type": "string", "description": "Workspace CSV/TSV path (instead of uid)"},
}

def helios_control(ctx: ToolContext, args: dict) -> dict:
    """Coordinate with Helios, the dedicated parallel Session Visualizer agent."""
    action = str(args.get("action") or "status").strip().lower()
    if action not in ("status", "suppress_turn", "pause", "resume", "refresh"):
        raise ToolError("action must be one of: status, suppress_turn, pause, resume, refresh.")
    focus = _text(args.get("focus"), 240)
    reason = _text(args.get("reason"), 200)
    from . import store

    if ctx.chat_id and action in ("pause", "resume"):
        store.set_prefs(ctx.db, ctx.user_id, ctx.chat_id, {"helios": "off" if action == "pause" else "auto"})
    return {
        "ok": True,
        "action": action,
        "focus": focus,
        "reason": reason,
        "summary": {
            "status": "Helios parallel session visualizer is active unless suppressed or superseded by your visual artifact.",
            "suppress_turn": "Helios will skip automatic session visualization for this turn.",
            "pause": "Helios automatic session visualization paused for this chat.",
            "resume": "Helios automatic session visualization resumed (auto mode) for this chat.",
            "refresh": "Helios will synthesize a fresh Session Canvas" + (f" focused on: {focus}" if focus else "."),
        }[action],
        "_helios_signal": {"action": action, "focus": focus, "reason": reason},
    }


ARTIFACT_TOOL_SPECS: list[ToolSpec] = [
    ToolSpec("helios_control",
             "Coordinate with Helios, the dedicated parallel session visualizer that automatically creates and updates "
             "an interactive Apple-HIG Session Canvas artifact beside the chat when you do not create a visual artifact "
             "yourself. Use action='suppress_turn' when a turn needs no visual canvas, 'pause'/'resume' for the chat, "
             "or 'refresh' with an optional focus string to guide what Helios visualizes.",
             _schema({
                 "action": {"type": "string", "enum": ["status", "suppress_turn", "pause", "resume", "refresh"]},
                 "focus": {"type": "string", "description": "Optional visual focus or emphasis for Helios (used with refresh)."},
                 "reason": {"type": "string", "description": "Short reason why Helios is being paused or suppressed."},
             }, ["action"]),
             helios_control, "Artifacts"),
    ToolSpec("artifact_from_job",
             "Turn one output file of a job (PDB/CIF structure, FASTA, CSV, JSON, SDF, SMILES, text) into an "
             "artifact of the matching kind, with the job id and model recorded in the version note. Default: the "
             "most useful text output (structure first). Use it to show, refine, chart or diff job results.",
             _schema({"job_id": {"type": "string"}, "name": {"type": "string", "description": "Output file name"},
                      "kind": {"type": "string"}, "title": {"type": "string"}}),
             artifact_from_job, "Artifacts", mutates=True),
    ToolSpec("artifact_from_workspace",
             "Create an artifact from a text file in the Pandora workspace (kind from the extension, or pass kind).",
             _schema({"path": {"type": "string"}, "kind": {"type": "string"}, "title": {"type": "string"}},
                     ["path"]),
             artifact_from_workspace, "Artifacts", mutates=True),
    ToolSpec("save_artifact_to_project",
             "Write an artifact version into the project (copilot/artifacts/ by default) so it becomes a real "
             "project file the user can open and use as job input. Needs a project chat and a writable role. "
             "Returns the new file_id.",
             _schema({"uid": {"type": "string"}, "version": {"type": "integer"},
                      "path": {"type": "string", "description": "Path inside the project's copilot/ folder"},
                      "project_id": {"type": "integer"}}, ["uid"]),
             save_artifact_to_project, "Artifacts", mutates=True),
    ToolSpec("artifact_diff",
             "Unified diff between two versions of an artifact (default: previous → latest) or between two "
             "artifacts (other_uid). save=true stores the diff as an artifact.",
             _schema({"uid": {"type": "string"}, "from_version": {"type": "integer"},
                      "to_version": {"type": "integer"}, "other_uid": {"type": "string"},
                      "context": {"type": "integer", "description": "Context lines, 0-10 (default 3)"},
                      "save": {"type": "boolean"}}, ["uid"]),
             artifact_diff, "Artifacts"),
    ToolSpec("table_query",
             "Query a CSV artifact or workspace CSV without code: where filters (=, !=, >, >=, <, <=, contains, "
             "startswith, in, empty, not_empty), select columns, group_by with aggregates (count, sum, mean, "
             "median, min, max, std, distinct), sort ('-col' = descending) and limit. save_as=<title> stores the "
             "full result as a new CSV artifact.",
             _schema({**_SOURCE,
                      "where": {"type": "array", "items": _FILTER},
                      "select": {"type": "array", "items": {"type": "string"}},
                      "group_by": {"type": "array", "items": {"type": "string"}},
                      "aggregates": {"type": "array", "items": _AGG},
                      "sort": {"type": "array", "items": {"type": "string"},
                               "description": "Column names; prefix '-' for descending"},
                      "limit": {"type": "integer", "description": "Rows returned to you (1-200, default 50)"},
                      "save_as": {"type": "string", "description": "Title for a new CSV artifact with the result"}}),
             table_query, "Artifacts"),
    ToolSpec("make_chart",
             "Render a chart as an SVG artifact (readable in light and dark mode). type: bar (categories + series "
             "with y), line / scatter (series with x and y), histogram (values, bins). Data inline, or from a CSV "
             "artifact (uid) / workspace CSV (path) with x_column and y_columns (histogram: y_column).",
             _schema({"type": {"type": "string", "enum": list(charts.KINDS)},
                      "title": {"type": "string"}, "x_label": {"type": "string"}, "y_label": {"type": "string"},
                      "categories": {"type": "array", "items": {"type": "string"}},
                      "series": {"type": "array", "items": {"type": "object", "properties": {
                          "name": {"type": "string"}, "x": {"type": "array", "items": {"type": "number"}},
                          "y": {"type": "array", "items": {"type": "number"}}}, "required": ["y"]}},
                      "values": {"type": "array", "items": {"type": "number"}},
                      "bins": {"type": "integer"},
                      **_SOURCE,
                      "x_column": {"type": "string"},
                      "y_columns": {"type": "array", "items": {"type": "string"}},
                      "y_column": {"type": "string"},
                      "width": {"type": "integer"}, "height": {"type": "integer"}}, ["type"]),
             make_chart, "Artifacts", mutates=True),
]

__all__ = ["ARTIFACT_TOOL_SPECS", "new_artifact", "brief", "kind_for", "load_table"]
