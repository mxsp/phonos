"""Cowork tools (mxgpt parity): workspace files, memory notes, terminal, plan, delegation.

* Workspace tools change only the user's private Pandora workspace; every write
  is logged and undoable (``workspace.py``).
* Memory tools keep notes across chats (``notes.py``).
* ``run_command`` / ``run_python`` / ``python_session`` run in the user's
  Phonos Sandbox (scientific Python, no network by default, no Phonos token;
  ``helpers/sandbox_container.py``) or, with the *shell* execution backend, in
  the Phonos Shell.  ``phonos_cli`` always uses the Phonos Shell, because the CLI
  calls the Phonos API with the user's token.  All of them pause for approval
  unless the chat's permission mode is *auto*.  The runner does the pausing;
  these handlers assume the call is approved.  New figures and tables a run
  writes become artifacts (``_figure_artifacts``).
* ``update_plan`` keeps a visible step list for multi-step work.
* ``delegate_task`` / ``delegate_parallel`` are executed by the runner so their
  progress streams live; the handlers below are the synchronous fallback used
  by the Tools tab.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime

from . import notes as notes_store
from . import boundary, shell_exec, subagents, workspace
from .tools import (
    ToolContext,
    ToolError,
    ToolSpec,
    _int,
    _job_artifacts,
    _job_ref,
    _require_file,
    _require_job,
    _require_project,
    _schema,
    _text,
    resolve_file_path,
)


def _owner(ctx: ToolContext):
    """The workspace owner: the chat's project scope, else the user's personal folder."""
    return (ctx.extras or {}).get("scope") or ctx.user_id


def _ws(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except workspace.WorkspaceError as exc:
        raise ToolError(str(exc)) from exc
    except OSError as exc:
        raise ToolError(f"Workspace I/O failed: {exc}") from exc


# ---------------------------------------------------------------------------
# workspace
# ---------------------------------------------------------------------------
def ws_list(ctx: ToolContext, args: dict) -> dict:
    data = _ws(workspace.list_dir, _owner(ctx), args.get("path") or "", recursive=bool(args.get("recursive")))
    info = workspace.usage(_owner(ctx))
    data.update({"ok": True, "usage": info,
                 "summary": f"{len(data['entries'])} entries in /{data['path']}" + (" (truncated)" if data["truncated"] else "")})
    return data


def ws_read(ctx: ToolContext, args: dict) -> dict:
    path = _text(args.get("path"), 600)
    if not path:
        raise ToolError('Parameter "path" is required.')
    data = _ws(workspace.read_text, _owner(ctx), path,
               start_line=_int(args.get("start_line")), end_line=_int(args.get("end_line")))
    data["ok"] = True
    data["summary"] = (f"Read {data['path']}" + (f" lines {data.get('start_line')}-{data.get('end_line')} of {data.get('total_lines')}"
                                                 if not data.get("binary") else " (binary)"))
    return data


def ws_write(ctx: ToolContext, args: dict) -> dict:
    path = _text(args.get("path"), 600)
    if not path:
        raise ToolError('Parameter "path" is required.')
    if "content" not in args:
        raise ToolError('Parameter "content" is required.')
    data = _ws(workspace.write_text, ctx.db, _owner(ctx), path, str(args.get("content") or ""), chat_id=ctx.chat_id)
    fid_note = f" (project file_id={data['file_id']})" if data.get("file_id") else ""
    data.update({"ok": True, "summary": f"{'Created' if data['created'] else 'Updated'} {data['path']} ({data['bytes']} bytes){fid_note}. Undo is available in Changes."})
    return data


def ws_edit(ctx: ToolContext, args: dict) -> dict:
    path = _text(args.get("path"), 600)
    if not path:
        raise ToolError('Parameter "path" is required.')
    data = _ws(workspace.edit_text, ctx.db, _owner(ctx), path, str(args.get("find") or ""),
               str(args.get("replace") if args.get("replace") is not None else ""),
               replace_all=bool(args.get("all")), chat_id=ctx.chat_id)
    data.update({"ok": True, "summary": f"Edited {data['path']} ({data['replacements']} replacement(s))."})
    return data


def ws_search(ctx: ToolContext, args: dict) -> dict:
    data = _ws(workspace.search, _owner(ctx), str(args.get("query") or ""), args.get("path") or "",
               content=args.get("content", True) is not False, regex=bool(args.get("regex")),
               glob=_text(args.get("glob"), 200), context=_int(args.get("context_lines"), default=0) or 0,
               case_sensitive=bool(args.get("case_sensitive")),
               limit=_int(args.get("limit"), default=50) or 50)
    data.update({"ok": True, "summary": f"{len(data['hits'])} match(es) for {data['query']!r}."})
    return data


def ws_delete(ctx: ToolContext, args: dict) -> dict:
    path = _text(args.get("path"), 600)
    if not path:
        raise ToolError('Parameter "path" is required.')
    data = _ws(workspace.delete, ctx.db, _owner(ctx), path, chat_id=ctx.chat_id)
    data.update({"ok": True, "summary": f"Deleted {data['path']}" + (" (undoable)." if data.get("undoable") else ".")})
    return data


def _dest(args: dict, fallback: str) -> str:
    dest = _text(args.get("dest") or args.get("path"), 600) or fallback
    return dest


def ws_import_project_file(ctx: ToolContext, args: dict) -> dict:
    """Copy a project file (read access checked) into the workspace."""
    file_id = _int(args.get("file_id"))
    if file_id is None:
        entity = (ctx.context or {}).get("entity") or {}
        if entity.get("type") == "file":
            file_id = _int(entity.get("id"))
    row = _require_file(ctx, file_id)
    path = resolve_file_path(row.get("path") or "")
    if not path or not os.path.isfile(path):
        raise ToolError("The stored file is not available on disk.")
    size = os.path.getsize(path)
    if size > workspace.MAX_UPLOAD_BYTES:
        raise ToolError(f"The file is larger than {workspace.size_label(workspace.MAX_UPLOAD_BYTES)}.")
    name = re.sub(r"[\\/]+", "_", str(row.get("name") or f"file_{file_id}"))
    with open(path, "rb") as handle:
        result = _ws(workspace.store_stream, ctx.db, _owner(ctx), _dest(args, f"imports/{name}"), handle,
                     chat_id=ctx.chat_id, tool="ws_import_project_file", size_hint=size)
    result.update({"ok": True, "source": {"file_id": row.get("id"), "name": row.get("name"),
                                          "project": row.get("project_name")},
                   "summary": f"Copied {row.get('name')} into the workspace as {result['path']}."})
    return result


def ws_import_job_output(ctx: ToolContext, args: dict) -> dict:
    """Copy one output artifact of a job into the workspace."""
    job = _require_job(ctx, _job_ref(ctx, args))
    project = _require_project(ctx, job.get("project_id"))
    artifacts = _job_artifacts(project, job)
    if not artifacts:
        raise ToolError("This job has no output files yet.")
    name = _text(args.get("name"), 200)
    chosen = next((a for a in artifacts if a["name"] == name), None) if name else artifacts[0]
    if not chosen:
        raise ToolError(f"No artifact named {name}. Available: {', '.join(a['name'] for a in artifacts[:20])}")
    source = chosen.get("path")
    if not source or not os.path.isfile(source):
        raise ToolError("The artifact is not available on disk.")
    size = os.path.getsize(source)
    if size > workspace.MAX_UPLOAD_BYTES:
        raise ToolError(f"The artifact is larger than {workspace.size_label(workspace.MAX_UPLOAD_BYTES)}.")
    job_id = str(job.get("job_id") or job.get("id"))
    with open(source, "rb") as handle:
        result = _ws(workspace.store_stream, ctx.db, _owner(ctx),
                     _dest(args, f"jobs/{job_id}/{chosen['name']}"), handle, chat_id=ctx.chat_id,
                     tool="ws_import_job_output", size_hint=size)
    fid_note = f" (project file_id={result['file_id']})" if result.get("file_id") else ""
    result.update({"ok": True, "job_id": job_id, "artifact": chosen["name"],
                   "summary": f"Copied {chosen['name']} of job {job_id} into the workspace as {result['path']}{fid_note}."})
    return result


# ---------------------------------------------------------------------------
# Phonos public databases (same connectors as the Databases view)
# ---------------------------------------------------------------------------
def _db_source(args: dict) -> str:
    from ..helpers.local_connectors import clean_source

    try:
        return clean_source(args.get("source"))
    except ValueError as exc:
        raise ToolError(str(exc), kind="invalid_args") from exc


def _db_manager(source: str = "online", database: str = ""):
    """The online services, or with ``offline`` (and for databases without an online service) the local copies."""
    try:
        from ..helpers import local_connectors
        from ..routes.api_databases import get_db_manager

        local = local_connectors.manager_for(source, database)
        return local if local is local_connectors.offline_manager() else get_db_manager()
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Database integration is not available: {exc}") from exc


DATABASE_IDS = ["pdb", "uniprot", "alphafold", "pubchem", "ncbi_protein", "ncbi_nucleotide", "chembl",
                "chebi", "go", "clinvar"]  # the last three exist only when installed on this server
_SOURCE_ARG = {"type": "string", "enum": ["online", "offline"],
               "description": "offline = only databases installed on this server, no internet (default online)"}
# Fields the model needs from a search hit (keeps tool results small).
_HIT_FIELDS = ("id", "title", "organism", "gene", "method", "resolution", "ligands", "uniprot_ids", "release_date",
               "entry_name", "sequence_length", "reviewed", "plddt", "uniprot_id", "formula", "molecular_weight",
               "smiles", "xlogp", "max_phase", "first_approval", "molecule")
_DETAIL_TOOLS = {"pdb": "pdb_entry", "uniprot": "uniprot_entry", "alphafold": "alphafold_entry",
                 "pubchem": "pubchem_compound", "ncbi_protein": "ncbi_fetch", "ncbi_nucleotide": "ncbi_fetch",
                 "chembl": "chembl_activities"}


def _unavailable():
    from ..helpers.public_databases import DatabaseUnavailable

    return DatabaseUnavailable


def database_list(ctx: ToolContext, args: dict) -> dict:
    from ..helpers import local_connectors

    source = _db_source(args)
    found = local_connectors.available(source, None if source == "offline" else _db_manager())
    items = [{
        **({"installed_here": True} if d.get("local") else {}),
        "id": d["id"], "name": d["name"], "description": d["description"], "id_format": d.get("idFormat"),
        "examples": d.get("exampleQueries"), "formats": [f["id"] for f in d.get("formats") or []],
        "default_format": d.get("defaultFormat"), "filters": [f["key"] for f in d.get("filters") or []],
    } for d in found["databases"]]
    if source == "offline":
        return {"ok": True, "source": source, "databases": items,
                "summary": found["message"] or f"{len(items)} database(s) installed on this server."}
    return {"ok": True, "databases": items, "summary": f"{len(items)} public databases available."}


def database_search(ctx: ToolContext, args: dict) -> dict:
    database = _text(args.get("database"), 40).lower()
    query = _text(args.get("query"), 300)
    source = _db_source(args)
    if not database or not query:
        raise ToolError('Parameters "database" and "query" are required (database: ' + ", ".join(DATABASE_IDS) + ").")
    limit = max(1, min(_int(args.get("limit"), default=10) or 10, 25))
    offset = max(0, _int(args.get("offset"), default=0) or 0)
    filters = {}
    if args.get("reviewed") is not None:
        filters["reviewed"] = bool(args.get("reviewed"))
    if args.get("organism"):
        filters["organism"] = str(args.get("organism"))
    try:
        page = _db_manager(source, database).search_page(database, query, limit=limit, offset=offset, filters=filters)
    except ValueError as exc:
        raise ToolError(str(exc), kind="invalid_args") from exc
    except _unavailable() as exc:
        raise ToolError(str(exc), kind="unavailable") from exc
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Search in {database} failed: {exc}") from exc
    hits = [{k: r.get(k) for k in _HIT_FIELDS if r.get(k) not in (None, "", [])} for r in page["results"]]
    shown = f"{offset + 1}–{offset + len(hits)}" if hits else "0"
    out = {"ok": True, "database": page["database"], "query": page["query"], "total": page["total"],
           "results": hits,
           "summary": f"{page['total']} hit(s) in {page['database']} for {query!r}; showing {shown}."}
    if page.get("has_more"):
        out["next_offset"] = offset + len(hits)
    if page.get("filters"):
        out["filters"] = page["filters"]
    if page.get("matched"):
        out["note"] = f"No exact name match; these are {page['matched']}."
    suggestions = page.get("suggestions") or []
    if suggestions:
        out["also_try"] = [f"database_search(database={s['database']!r}, query={s['id']!r}) – {s['kind']}"
                           for s in suggestions]
    if hits:
        out["hint"] = (f"Details: {_DETAIL_TOOLS.get(page['database'], 'the entry tool')}. Import: database_import("
                       f"database={page['database']!r}, identifiers=[…]) – several ids in one call.")
    elif not suggestions:
        out["hint"] = {
            "pdb": "Try fewer or broader words, a gene name, or a 4-character PDB ID.",
            "uniprot": "Try the gene symbol, an accession (P69905) or drop the reviewed/organism filters.",
            "alphafold": "Try the UniProt accession, or the gene with organism=9606.",
            "pubchem": "Try the common name, a CID or a formula such as C9H8O4.",
            "ncbi_protein": "Try the accession (NP_000537.3) or protein name plus organism.",
            "ncbi_nucleotide": "Try the accession (NM_000546.6) or gene name plus organism.",
            "chembl": "Try the generic name or a ChEMBL id (CHEMBL941).",
        }.get(page["database"], "Try a different query.")
    return out


def database_import(ctx: ToolContext, args: dict) -> dict:
    """Import entries (structures, sequences, compounds) into the chat's project."""
    scope = (ctx.extras or {}).get("scope")
    if scope is None:
        raise ToolError("Importing needs a project chat; open Pandora inside a project.", kind="permission")
    if not scope.writable:
        raise ToolError("Your role in this project is read-only; imports need Project Manager or Contributor.",
                        kind="permission")
    database = _text(args.get("database"), 40).lower()
    identifiers = args.get("identifiers") or []
    if isinstance(identifiers, str):
        identifiers = [part for part in re.split(r"[\s,;]+", identifiers) if part]
    if args.get("identifier"):
        identifiers = [args.get("identifier"), *identifiers]
    identifiers = list(dict.fromkeys(_text(i, 120) for i in identifiers if _text(i, 120)))
    if not database or not identifiers:
        raise ToolError('Parameters "database" and "identifiers" (or "identifier") are required.')
    if len(identifiers) > 10:
        raise ToolError("Import at most 10 entries per call.", kind="invalid_args")
    source = _db_source(args)
    manager = _db_manager(source, database)
    try:
        known = manager.get_connector(database)
    except _unavailable() as exc:
        raise ToolError(str(exc), kind="unavailable") from exc
    if not known:
        raise ToolError(f"{database} is not installed on this server; database_list(source=\"offline\") shows what is."
                        if source == "offline" or database in ("chebi", "go", "clinvar")
                        else f"Unknown database {database!r}; use one of {', '.join(DATABASE_IDS)}.", kind="invalid_args")
    from werkzeug.utils import secure_filename

    from . import project_scope

    folder = os.path.join(scope.project_path, "database-imports")
    imported, failed = [], []
    for identifier in identifiers:
        try:
            content, original = manager.fetch_file(database, identifier, args.get("file_format") or None)
        except (LookupError, ValueError) as exc:
            failed.append({"identifier": identifier, "error": str(exc)})
            continue
        except Exception as exc:  # noqa: BLE001 - one bad entry must not stop the others
            failed.append({"identifier": identifier, "error": f"Fetching failed: {exc}"})
            continue
        if len(content) > workspace.MAX_UPLOAD_BYTES:
            failed.append({"identifier": identifier,
                           "error": f"Larger than {workspace.size_label(workspace.MAX_UPLOAD_BYTES)}."})
            continue
        available = project_scope.storage_available(ctx.db, ctx.user_id)
        if available is not None and len(content) > available:
            failed.append({"identifier": identifier, "error": "Not enough storage left in the Phonos quota."})
            break
        os.makedirs(folder, exist_ok=True)
        name = secure_filename(original) or secure_filename(f"{database}_{identifier}") or "entry"
        path = os.path.join(folder, name)
        if os.path.exists(path):
            stem, ext = os.path.splitext(name)
            path = os.path.join(folder, f"{stem}_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}")
        try:
            from ..helpers.file_scanner import scan_upload

            tmp = path + ".tmp"
            with open(tmp, "wb") as handle:
                handle.write(content)
            safe, message = scan_upload(tmp, os.path.basename(path), ctx.user_id, "copilot")
            if not safe:
                os.remove(tmp)
                failed.append({"identifier": identifier, "error": f"Rejected by the file scanner: {message}"})
                continue
            os.replace(tmp, path)
        except ImportError:
            with open(path, "wb") as handle:
                handle.write(content)
        file_id = project_scope.register_file(ctx.db, scope, path,
                                              notes=f"Imported from {database.upper()}: {identifier} (Phonos Pandora)")
        imported.append({"identifier": identifier, "file_id": file_id, "name": os.path.basename(path),
                         "bytes": len(content)})
    if not imported:
        detail = "; ".join(f"{f['identifier']}: {f['error']}" for f in failed[:5])
        raise ToolError(f"Nothing was imported from {database}. {detail}", kind="not_found")
    names = ", ".join(item["name"] for item in imported[:6]) + (" …" if len(imported) > 6 else "")
    out = {"ok": True, "project_id": scope.project_id, "folder": "database-imports", "imported": imported,
           "summary": f"Imported {len(imported)} of {len(identifiers)} from {database} into "
                      f"{scope.name}/database-imports/: {names}."}
    if failed:
        out["failed"] = failed
        out["summary"] += f" {len(failed)} failed."
    if len(imported) == 1:  # keep the single-import shape older prompts rely on
        out.update({"file_id": imported[0]["file_id"], "name": imported[0]["name"], "bytes": imported[0]["bytes"]})
        if imported[0]["file_id"]:
            out["client_action"] = {"type": "open_file", "file_id": imported[0]["file_id"]}
    return out


# ---------------------------------------------------------------------------
# memory
# ---------------------------------------------------------------------------
def save_note(ctx: ToolContext, args: dict) -> dict:
    try:
        note = notes_store.save(ctx.db, ctx.user_id, args.get("title"), args.get("content") or "",
                                tags=args.get("tags"), pinned=args.get("pinned"),
                                append=bool(args.get("append")), project_id=boundary.bound_project(ctx))
    except notes_store.NoteError as exc:
        raise ToolError(str(exc)) from exc
    return {"ok": True, "note": {"id": note["id"], "title": note["title"], "pinned": note["pinned"]},
            "summary": f"{'Saved' if note.get('created') else 'Updated'} note “{note['title']}”."}


def list_notes(ctx: ToolContext, args: dict) -> dict:
    items = notes_store.search(ctx.db, ctx.user_id, str(args.get("query") or ""), limit=_int(args.get("limit"), default=50) or 50,
                               project_id=boundary.bound_project(ctx))
    return {"ok": True, "notes": items, "summary": f"{len(items)} note(s)."}


def read_note(ctx: ToolContext, args: dict) -> dict:
    try:
        note = notes_store.get(ctx.db, ctx.user_id, args.get("title"), project_id=boundary.bound_project(ctx))
    except notes_store.NoteError as exc:
        raise ToolError(str(exc)) from exc
    if not note:
        raise ToolError(f"No note titled {args.get('title')!r}. Use list_notes.")
    return {"ok": True, "note": note, "summary": f"Read note “{note['title']}”."}


def delete_note(ctx: ToolContext, args: dict) -> dict:
    try:
        deleted = notes_store.delete(ctx.db, ctx.user_id, title=args.get("title"),
                                     project_id=boundary.bound_project(ctx))
    except notes_store.NoteError as exc:
        raise ToolError(str(exc)) from exc
    if not deleted:
        raise ToolError(f"No note titled {args.get('title')!r}.")
    return {"ok": True, "summary": f"Deleted note “{args.get('title')}”."}


# ---------------------------------------------------------------------------
# terminal (Phonos Shell container)
# ---------------------------------------------------------------------------
def _shell_context(ctx: ToolContext, backend: str = "shell") -> dict:
    extras = ctx.extras or {}
    if not extras.get("shell_enabled", True):
        raise ToolError("Terminal tools are switched off in the Pandora settings.")
    available = shell_exec.availability(ctx.is_admin, backend, users_allowed=extras.get("sandbox_users", True) is not False)
    if not available["available"]:
        raise ToolError(available["reason"], kind="permission" if "administrators" in available["reason"] or "switched off" in available["reason"] else "unavailable")
    phonos_url = extras.get("phonos_url") if backend == "shell" else ""
    if backend == "shell" and not phonos_url:  # a turn without a browser request (resumed after a restart): the server's own port
        from ..helpers.shell_container import own_url

        phonos_url = own_url()
    if backend == "shell" and not phonos_url:
        raise ToolError("The server address for the shell is unknown; open Pandora in the browser.")
    return {"phonos_url": phonos_url, "username": extras.get("username") or (ctx.user or {}).get("username") or f"user{ctx.user_id}"}


FIGURE_EXTENSIONS = {".png": "image", ".jpg": "image", ".jpeg": "image", ".svg": "svg", ".csv": "csv"}
MAX_FIGURE_ARTIFACTS = 6
MAX_FIGURE_BYTES = 360 * 1024


def _backend(ctx: ToolContext) -> str:
    if boundary.bound_project(ctx) is not None:
        return "sandbox"  # the project's own container; the Phonos Shell can reach the whole account
    if not ctx.is_admin:
        return "sandbox"  # non-admins never get the Phonos Shell
    backend = str((ctx.extras or {}).get("exec_backend") or "sandbox")
    return backend if backend in ("sandbox", "shell") else "sandbox"


def _figure_artifacts(ctx: ToolContext, changed: list[str]) -> tuple[list[dict], list[dict]]:
    """Turn new figures/tables a run wrote into artifacts: ``(briefs, events)``."""
    if (ctx.extras or {}).get("subagent") or not ctx.chat_id:
        return [], []
    from . import artifact_tools, artifacts

    briefs, events = [], []
    for path in changed:
        if len(briefs) >= MAX_FIGURE_ARTIFACTS:
            break
        clean = str(path or "")
        if clean.startswith(".copilot/"):
            continue
        kind = FIGURE_EXTENSIONS.get(os.path.splitext(clean)[1].lower())
        if not kind:
            continue
        try:
            data, clean = workspace.read_bytes(_owner(ctx), clean)
            if len(data) > MAX_FIGURE_BYTES:
                continue
            content = artifacts.image_data_url(data) if kind == "image" else data.decode("utf-8", "replace")
            if kind == "csv" and len(content) > 200_000:
                continue
            item, event = artifact_tools.new_artifact(ctx, kind=kind, title=os.path.basename(clean), content=content,
                                                      note=f"Written by code at {clean}")
        except Exception:  # noqa: BLE001 - a figure that cannot become an artifact stays a workspace file
            continue
        briefs.append({"uid": item.get("uid"), "kind": kind, "path": clean})
        events.append(event)
        if kind == "image" and sum(1 for b in briefs if b.get("_image")) < 2:
            # The model may look at the figure itself (vision), not only at its file name.
            briefs[-1]["_image"] = {"media_type": content[5:].split(";", 1)[0], "data": content.split(",", 1)[1]}
    return briefs, events


def _run(ctx: ToolContext, command: str, timeout_s, sync: bool = True, backend: str | None = None) -> dict:
    backend = backend or _backend(ctx)
    if not ctx.is_admin:
        backend = "sandbox"
    info = _shell_context(ctx, backend)
    extras = ctx.extras or {}
    stop = extras.get("should_stop")
    try:
        result = shell_exec.run(ctx.db, user_id=ctx.user_id, owner=_owner(ctx), username=info["username"],
                                phonos_url=info["phonos_url"], command=command,
                                timeout_s=_int(timeout_s, default=shell_exec.DEFAULT_TIMEOUT) or shell_exec.DEFAULT_TIMEOUT,
                                sync=sync, chat_id=ctx.chat_id, should_stop=stop, backend=backend,
                                network=bool(extras.get("sandbox_network")))
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    except shell_exec.sbx.SandboxPreparing as exc:
        raise ToolError(str(exc), kind="unavailable") from exc
    except Exception as exc:  # noqa: BLE001 - Docker errors become readable tool errors
        raise ToolError(f"The command could not run ({backend}): {exc}") from exc
    code = result.get("exit_code")
    state = "timed out" if result.get("timed_out") else ("stopped" if result.get("stopped") else f"exit {code}")
    changed = result.get("files_changed") or []
    result["ok"] = code == 0 and not result.get("timed_out") and not result.get("stopped")
    if not result["ok"]:
        from .feedback import classify_error

        if result.get("stopped") or code is None:
            state = "interrupted, completion unconfirmed"
        if result.get("timed_out"):
            state = "timed out"
        diagnostic = str(result.get("output") or "").strip().splitlines()
        last = diagnostic[-1][:320] if diagnostic else ""
        kind = classify_error(last)
        if code is None or result.get("stopped"):
            kind = "interrupted"
        if result.get("timed_out"):
            kind = "timeout"
        result["error_kind"] = "execution" if kind == "tool_error" else kind
        result["error"] = f"Command {state}" + (f". {last}" if last else "")
    result["summary"] = (f"`{command[:80]}` → {state} in {result.get('duration_s')}s"
                         + (f"; {len(changed)} workspace file(s) changed" if changed else ""))
    if result.get("timed_out"):
        result["hint"] = "The run hit its time limit. Make it faster, work on a subset, or raise timeout_s (max 900)."
    if changed:
        briefs, events = _figure_artifacts(ctx, changed)
        if briefs:
            images = [b.pop("_image") for b in briefs if b.get("_image")]
            result["artifacts"] = briefs
            result["_artifact_events"] = events
            if images:
                result["_images"] = images
            result["summary"] += f"; {len(briefs)} figure/table artifact(s)"
    return result


def run_command(ctx: ToolContext, args: dict) -> dict:
    command = str(args.get("command") or "").strip()
    if not command:
        raise ToolError('Parameter "command" is required.')
    return _run(ctx, command, args.get("timeout_s"), sync=args.get("sync_workspace", True) is not False)


def run_python(ctx: ToolContext, args: dict) -> dict:
    code = str(args.get("code") or "")
    if not code.strip():
        raise ToolError('Parameter "code" is required.')
    name = f".copilot/run_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(2)}.py"
    _ws(workspace.write_text, ctx.db, _owner(ctx), name, code, chat_id=ctx.chat_id, tool="run_python")
    result = _run(ctx, f"python3 {name}", args.get("timeout_s"))
    result["script"] = name
    return result


SESSION_CELL = ".copilot/session_cell.py"


def python_session(ctx: ToolContext, args: dict) -> dict:
    """Run a cell in the persistent Python session of the sandbox (variables survive between calls)."""
    code = str(args.get("code") or "")
    reset = bool(args.get("reset"))
    if not code.strip() and not reset:
        raise ToolError('Parameter "code" is required (or reset=true).')
    if _backend(ctx) != "sandbox":
        raise ToolError("python_session needs the sandbox execution backend; use run_python instead.",
                        kind="unavailable")
    timeout = max(5, min(_int(args.get("timeout_s"), default=120) or 120, shell_exec.MAX_TIMEOUT))
    if not code.strip():
        return _run(ctx, "python3 /opt/phonos/repl.py reset", 30, sync=False)
    _ws(workspace.write_text, ctx.db, _owner(ctx), SESSION_CELL, code, chat_id=ctx.chat_id, tool="python_session")
    command = f"python3 /opt/phonos/repl.py run {SESSION_CELL} --timeout {timeout}" + (" --reset" if reset else "")
    # The outer kill timer gets a margin so the session can report its own timeout first.
    result = _run(ctx, command, timeout + 15)
    output = str(result.get("output") or "")
    meta: dict = {}
    marker = ""
    for line in reversed(output.splitlines()):
        if line.startswith("[session] {"):
            try:
                meta = json.loads(line[len("[session] "):])
                marker = line
            except ValueError:
                meta = {}
            break
    if meta:
        result["output"] = output.replace(marker, "").rstrip()
        result["session"] = meta
        if meta.get("fresh_session") and not reset:
            result["note"] = ("A new session was started: variables from earlier cells are not defined (the "
                              "sandbox was restarted or idle). Re-run setup code if needed.")
    if result.get("exit_code") == 124:
        result.update(ok=False, timed_out=True, error_kind="timeout", error="Cell timed out and session reset.")
        result["hint"] = "The cell timed out and the session was reset; all variables are lost."
    result["summary"] = (f"cell {meta.get('cell', '?')} → " + ("ok" if result.get("ok") else "error")
                         + f" in {result.get('duration_s')}s"
                         + (f"; {len(meta.get('figures') or [])} figure(s)" if meta.get("figures") else ""))
    return result


def phonos_cli(ctx: ToolContext, args: dict) -> dict:
    raw = args.get("args")
    if isinstance(raw, list):
        import shlex

        line = " ".join(shlex.quote(str(part)) for part in raw)
    else:
        line = str(raw or "").strip()
    if not line:
        raise ToolError('Parameter "args" is required, e.g. "models" or "routes jobs".')
    if line.startswith("phonos "):
        line = line[len("phonos "):]
    if re.search(r"[;&|`$<>\n]", line):
        raise ToolError("phonos_cli takes CLI arguments only; use run_command for shell syntax.")
    # The CLI needs the user's Phonos token, which only the Phonos Shell has.
    return _run(ctx, "phonos " + line, args.get("timeout_s"), backend="shell")


# ---------------------------------------------------------------------------
# plan + delegation
# ---------------------------------------------------------------------------
PLAN_STATES = ("pending", "in_progress", "done", "skipped")


def update_plan(ctx: ToolContext, args: dict) -> dict:
    steps = args.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ToolError('Parameter "steps" must be a non-empty list of {"step", "status"}.')
    clean = []
    for item in steps[:20]:
        if isinstance(item, str):
            item = {"step": item, "status": "pending"}
        if not isinstance(item, dict):
            continue
        text = _text(item.get("step") or item.get("title"), 200)
        status = str(item.get("status") or "pending").lower()
        if status not in PLAN_STATES:
            status = "pending"
        if text:
            clean.append({"step": text, "status": status})
    if not clean:
        raise ToolError("The plan has no steps.")
    done = sum(1 for item in clean if item["status"] in ("done", "skipped"))
    return {"ok": True, "plan": clean, "summary": f"Plan: {done}/{len(clean)} steps done.",
            "client_action": {"type": "plan", "steps": clean}}


def _delegate_sync(ctx: ToolContext, tasks: list[dict], save: bool = False) -> dict:
    from flask import current_app

    extras = ctx.extras or {}
    results = []
    for event in subagents.run_many(
        app=current_app._get_current_object(), user=ctx.user or {"id": ctx.user_id, "is_admin": ctx.is_admin},
        tasks=tasks, profile_id=extras.get("sub_profile"), model=extras.get("sub_model") or "",
        web_enabled=bool(extras.get("web_enabled", True)), reasoning_effort=None,
        should_stop=extras.get("should_stop") or (lambda: False), page_context=ctx.context,
        scope=extras.get("scope"), chat_id=ctx.chat_id,
    ):
        if event.get("type") == "_results":
            results = event["results"]
    return delegate_result(results, ctx=ctx, save=bool(save))


def _answer_markdown(item: dict) -> str:
    role = str(item.get("role") or "general")
    lines = [f"# {role.title()} answer", "", f"**Task:** {item.get('task') or ''}", "",
             str(item.get("answer") or "").strip()]
    used = item.get("tools_used") or []
    if used:
        lines += ["", f"_Tools used: {', '.join(dict.fromkeys(str(u) for u in used))}._"]
    return "\n".join(lines) + "\n"


def save_answers(ctx: ToolContext, results: list[dict]) -> tuple[list[dict], list[dict]]:
    """Store each successful subagent answer as a Markdown artifact; returns ``(briefs, events)``."""
    from .artifact_tools import brief, new_artifact

    briefs, events = [], []
    for item in results:
        if (not item.get("ok") and not item.get("salvaged")) or not str(item.get("answer") or "").strip():
            continue
        title = f"{str(item.get('role') or 'helper').title()}: {' '.join(str(item.get('task') or '').split())}"
        try:
            art, event = new_artifact(ctx, kind="markdown", title=title[:120], content=_answer_markdown(item),
                                      note=f"Subagent answer ({item.get('sub_id') or 'sub'})")
        except ToolError:
            continue
        item["artifact_uid"] = art["uid"]
        briefs.append(brief(art))
        events.append(event)
    return briefs, events


_DOI_OR_ID = re.compile(
    r"\b(?:10\.\d{4,9}/\S+|PMID:?\s*\d+|PDB[: ]?\s*[0-9A-Z]{4}|[OPQ][0-9][A-Z0-9]{3}[0-9]|CHEMBL\d+|job_[A-Za-z0-9_-]+)\b", re.I)
_METRIC_CLAIM_RE = re.compile(
    r"\b(ipTM|pTM|pLDDT|RMSD|ddG|ΔΔG|IC50|Ki|Kd|EC50|QED|p-?value|logFC|CNNscore|affinity)\s*(?:=|:|of|is|≈|~)?\s*(-?\d+(?:\.\d+)?)\s*(nM|µM|uM|mM|pM|kcal/mol|kJ/mol|Å|A|%)?",
    re.IGNORECASE,
)


def _tokens(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z]{4,}", str(text or "").lower())}


def _metric_claims(text: str) -> dict[str, list[tuple[float, str]]]:
    claims: dict[str, list[tuple[float, str]]] = {}
    for m in _METRIC_CLAIM_RE.finditer(str(text or "")):
        metric = m.group(1).lower().replace("ΔΔg", "ddg").replace("p-value", "pvalue")
        try:
            val = float(m.group(2))
        except ValueError:
            continue
        unit = (m.group(3) or "").lower()
        claims.setdefault(metric, []).append((val, unit))
    return claims


def compose(results: list[dict]) -> dict:
    """Deterministic claim-level contrastive composer for subagents & Team Leads (Harness²-inspired).

    Checks tool usage, answer length, endpoint switches, pairwise lexical overlap, shared grounded
    identifiers, and quantitative metric divergences across helpers working on the same track.
    """
    helpers: list[dict] = []
    answers: dict[str, str] = {}
    tasks: dict[str, str] = {}
    metrics_by_helper: dict[str, dict[str, list[tuple[float, str]]]] = {}
    ids_by_helper: dict[str, set[str]] = {}
    flags: list[str] = []
    for item in results:
        name = str(item.get("codename") or item.get("lead_id") or item.get("sub_id") or "helper")
        tools = [str(x) for x in (item.get("tools_used") or [])]
        answer = str(item.get("answer") or "")
        answers[name] = answer
        tasks[name] = str(item.get("task") or "")
        metrics_by_helper[name] = _metric_claims(answer)
        ids_by_helper[name] = {m.group(0).upper() for m in _DOI_OR_ID.finditer(answer)}
        ok = bool(item.get("ok"))
        row = {"codename": name, "role": str(item.get("role") or "general"), "ok": ok,
               "steps": int(item.get("steps") or 0), "tools": len(tools),
               "answer_chars": len(answer), "cites": bool(ids_by_helper[name])}
        traces = item.get("tool_traces") or []
        report = item.get("verification_report") or {}
        successes = report.get("observations", sum(t.get("ok") is True for t in traces))
        row["observations"] = successes
        row["partial"] = bool(item.get("partial") or item.get("salvaged"))
        row["unverified"] = report.get("ungrounded_ids", [])[:8]
        if tools and not successes:
            flags.append(f"{name} returned no confirmed tool observations. Verify its claims independently.")
        if item.get("tier") is not None:
            row["tier"] = int(item["tier"])
        if item.get("jobs_used"):
            row["jobs_used"] = int(item["jobs_used"])
        helpers.append(row)
        if not ok:
            reason = str(item.get('error') or 'no reason given')[:120]
            if item.get("salvaged"):
                flags.append(
                    f"{name} stopped early ({reason}), but {len(tools)} tool result(s) and partial notes "
                    "were salvaged in its answer — reuse them instead of repeating those lookups; "
                    "the remaining part of the task is still open."
                )
            else:
                flags.append(f"{name} failed ({reason}): its part of the task is still open.")
            continue
        if not tools:
            flags.append(f"{name} used no tool: its answer rests on the brief alone, so treat its ids, "
                         "numbers and citations as unverified.")
        if row["answer_chars"] < 200:
            flags.append(f"{name} returned a very short answer ({row['answer_chars']} chars): check that it "
                         "covered the whole brief before building on it.")
        if item.get("fallback"):
            fb = item["fallback"] or {}
            flags.append(f"{name} switched endpoint ({fb.get('from')} -> {fb.get('to')}): its answer came from "
                         "a model the chat did not choose.")
        v_rep = item.get("verification_report")
        if isinstance(v_rep, dict) and v_rep.get("critical_issues"):
            flags.append(f"{name} deterministic audit flagged {len(v_rep['critical_issues'])} critical issue(s): "
                         + str(v_rep["critical_issues"][0])[:160])
    done = [row["codename"] for row in helpers if row["ok"]]
    pairs = []
    numeric_divergences: list[dict] = []
    shared_ids: set[str] = set()
    for index, first in enumerate(done):
        for second in done[index + 1:]:
            a, b = _tokens(answers.get(first)), _tokens(answers.get(second))
            if not a or not b:
                continue
            shared = len(a & b) / max(1, len(a | b))
            ta, tb = _tokens(tasks.get(first)), _tokens(tasks.get(second))
            same_track = (not ta or not tb) or (len(ta & tb) / max(1, len(ta | tb)) >= 0.25)
            common_ids = ids_by_helper.get(first, set()) & ids_by_helper.get(second, set())
            shared_ids |= common_ids
            pair = {"a": first, "b": second, "overlap": round(shared, 2)}
            if common_ids:
                pair["shared_ids"] = sorted(common_ids)[:6]
            if not same_track:
                pair["distinct_tasks"] = True
            pairs.append(pair)
            if same_track and shared < 0.20:
                flags.append(f"{first} and {second} barely overlap in wording: check that they answered the "
                             "same question before merging them.")
            # Claim-level numeric divergence detection on overlapping metrics
            if same_track or common_ids:
                ma, mb = metrics_by_helper.get(first, {}), metrics_by_helper.get(second, {})
                for metric in sorted(set(ma) & set(mb)):
                    va, ua = ma[metric][0]
                    vb, ub = mb[metric][0]
                    if ua == ub:
                        scale = max(abs(va), abs(vb), 1e-6)
                        if abs(va - vb) / scale > 0.25 and abs(va - vb) > 0.05:
                            div = {"metric": metric, "a": first, "a_val": f"{va}{(' ' + ua) if ua else ''}",
                                   "b": second, "b_val": f"{vb}{(' ' + ub) if ub else ''}"}
                            numeric_divergences.append(div)
                            flags.append(
                                f"Numeric divergence on {metric}: {first} reported {div['a_val']} while "
                                f"{second} reported {div['b_val']} — verify which tool result is authoritative."
                            )
    follow_up = []
    for row in helpers:
        if not row["ok"] or row["partial"]:
            action = "Check retained observations and finish only the missing part of the brief."
        elif row["unverified"]:
            action = "Verify unsupported references against primary results or omit them."
        elif not row["observations"]:
            action = "Treat as interpretation only. Check factual claims against a source."
        else:
            continue
        follow_up.append({"helper": row["codename"], "action": action, "ids": row["unverified"]})
    for div in numeric_divergences[:6]:
        follow_up.append({"helpers": [div["a"], div["b"]], "metric": div["metric"],
                          "action": "Check the original values and units before merging the answers."})
    out: dict = {"helpers": helpers, "pairs": pairs[:6], "flags": flags[:10], "follow_up": follow_up}
    if shared_ids:
        out["shared_ids"] = sorted(shared_ids)[:12]
    if numeric_divergences:
        out["numeric_divergences"] = numeric_divergences[:6]
    return out


def delegate_result(results: list[dict], *, ctx: ToolContext | None = None, save: bool = False) -> dict:
    ok = sum(1 for item in results if item.get("ok"))
    salvaged = sum(1 for item in results if not item.get("ok") and item.get("salvaged"))
    summary = f"{ok}/{len(results)} subagent(s) finished."
    if salvaged:
        summary += f" {salvaged} stopped early with partial work salvaged."
    out = {"ok": (ok > 0) or (salvaged > 0), "results": results,
           "summary": summary,
           "verification": compose(results)}
    out["partial"] = ok < len(results) or any(row.get("partial") for row in results)
    if not out["ok"]:
        out["error"] = "No helper completed. Inspect individual errors before retrying."
    if save and ctx is not None and results:
        briefs, events = save_answers(ctx, results)
        if briefs:
            out["artifacts"] = briefs
            out["_artifact_events"] = events
            out["summary"] += f" Saved {len(briefs)} answer(s) as artifacts."
    out["hint"] = SUBAGENT_RESULT_HINT
    return out


SUBAGENT_RESULT_HINT = (
    "These are helper findings, not verified facts: keep the citations and ids they give, check the numbers "
    "that matter before relying on them, and add papers they recommend with library_add before citing them. "
    "If a helper stopped early with salvaged partial work (partial/salvaged=true), reuse every verified tool "
    "result, id, and partial note it already collected instead of wasting or repeating those calls, and only "
    "follow up on the remaining gaps. If a helper failed with nothing salvaged, follow that up yourself or "
    "with another delegation. Helpers that agree are not independent proof (they share your brief and model "
    "biases): agreement supports, a contradiction means read what each helper actually checked, not a vote. "
    "Build the answer from what the helpers verified and say plainly what none of them covered."
)


def parse_delegate_args(name: str, args: dict, max_parallel: int | None = None) -> list[dict]:
    cap = max_parallel or subagents.MAX_PARALLEL
    if name == "delegate_task":
        task = str(args.get("task") or "").strip()
        if not task:
            raise ToolError('Parameter "task" is required.')
        return [{"task": task, "role": args.get("role"), "context": args.get("context")}]
    tasks = args.get("tasks")
    if not isinstance(tasks, list) or not 2 <= len(tasks) <= cap:
        raise ToolError(f"delegate_parallel needs 2 to {cap} tasks in this chat.", kind="invalid_args")
    clean = []
    for item in tasks:
        if not isinstance(item, dict) or not str(item.get("task") or "").strip():
            raise ToolError('Every task needs a "task" text.')
        clean.append({"task": str(item["task"]), "role": item.get("role"), "context": item.get("context")})
    return clean


def delegate_task(ctx: ToolContext, args: dict) -> dict:
    return _delegate_sync(ctx, parse_delegate_args("delegate_task", args), bool(args.get("save_as_artifacts")))


def delegate_parallel(ctx: ToolContext, args: dict) -> dict:
    return _delegate_sync(ctx, parse_delegate_args("delegate_parallel", args), bool(args.get("save_as_artifacts")))


_PATH = {"path": {"type": "string", "description": "Path relative to the workspace root, e.g. analysis/plot.py"}}
_ROLE = {"type": "string", "enum": list(subagents.ROLES),
         "description": "researcher (literature, databases, web), analyst (data, structures, sequences, numbers), "
                        "coder (writes code), reviewer (checks a draft, plan or claim), summarizer, "
                        "crispr (CRISPR-GPT guide & Cas design), general"}
_BRIEF = {"type": "string", "description": "A self-contained brief; the helper cannot see this chat. State the goal, "
                                           "what is known (exact ids, sequences, file and job ids, constraints) and "
                                           "what to return in which form (table, ranked list, yes/no with evidence)."}
_CONTEXT = {"type": "string", "description": "Optional material the helper needs: data, excerpts, earlier findings."}

COWORK_SPECS = [
    # workspace
    ToolSpec("ws_list", "List files in the user's private Pandora workspace (the only place you may create or change files).",
             _schema({"path": {"type": "string"}, "recursive": {"type": "boolean"}}), ws_list, "Workspace"),
    ToolSpec("ws_read", "Read a text file from the Pandora workspace, optionally a line range.",
             _schema({**_PATH, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, ["path"]),
             ws_read, "Workspace"),
    ToolSpec("ws_write", "Create or overwrite a text file in the Pandora workspace (max 1 MB). Logged and undoable by the user.",
             _schema({**_PATH, "content": {"type": "string"}}, ["path", "content"]),
             ws_write, "Workspace", mutates=True),
    ToolSpec("ws_edit", "Search-and-replace inside a workspace text file. 'find' must match exactly once unless all=true. Undoable.",
             _schema({**_PATH, "find": {"type": "string"}, "replace": {"type": "string"}, "all": {"type": "boolean"}},
                     ["path", "find", "replace"]),
             ws_edit, "Workspace", mutates=True),
    ToolSpec("ws_search", "Search workspace file names and text content (grep). regex=true for regular expressions, glob to limit files (e.g. '*.py'), context_lines for surrounding lines.",
             _schema({"query": {"type": "string"}, "path": {"type": "string"}, "content": {"type": "boolean"},
                      "regex": {"type": "boolean"}, "glob": {"type": "string"},
                      "context_lines": {"type": "integer"}, "case_sensitive": {"type": "boolean"},
                      "limit": {"type": "integer"}}, ["query"]),
             ws_search, "Workspace"),
    ToolSpec("ws_delete", "Delete a workspace file (or an empty folder). Undoable for text files.",
             _schema(_PATH, ["path"]), ws_delete, "Workspace", mutates=True),
    ToolSpec("ws_import_project_file", "Copy a Phonos project file (by file_id; default: the open file) into the workspace so it can be edited or used by commands. The original is not changed.",
             _schema({"file_id": {"type": "integer"}, "dest": {"type": "string"}}),
             ws_import_project_file, "Workspace", mutates=True),
    ToolSpec("ws_import_job_output", "Copy one output artifact of a job (default: first artifact) into the workspace for analysis.",
             _schema({"job_id": {"type": "string"}, "name": {"type": "string"}, "dest": {"type": "string"}}),
             ws_import_job_output, "Workspace", mutates=True),

    # Phonos public databases
    ToolSpec("database_list", "List the public databases Phonos searches and imports from (pdb, uniprot, alphafold, "
                              "pubchem, ncbi_protein, ncbi_nucleotide, chembl) with their ID formats, file formats and filters.",
             _schema({"source": _SOURCE_ARG}), database_list, "Databases", network=True, parallel=True),
    ToolSpec("database_search",
             "Search one public database with the same connectors as the Databases view. pdb: words or a PDB ID "
             "(4HHB) → title, organism, method, resolution, ligands, UniProt ids. uniprot: protein/gene name, accession "
             "(P69905) or entry name (HBA_HUMAN); reviewed=true for Swiss-Prot, organism=9606/human. alphafold: "
             "accession, AF-…-F1 id or gene/protein name → mean pLDDT. pubchem: name (partial names get close "
             "matches), CID or formula (C9H8O4). ncbi_protein / ncbi_nucleotide: words or an accession (NP_000537.3, "
             "NM_000546.6), organism filter. chembl: drug or compound name or CHEMBL id. Returns total and next_offset for paging. The Databases view's "
             "results and selection arrive in the page context (selection items 'pdb:4HHB' = database:identifier).",
             _schema({"database": {"type": "string", "enum": DATABASE_IDS},
                      "query": {"type": "string"},
                      "limit": {"type": "integer", "description": "1-25, default 10"},
                      "offset": {"type": "integer", "description": "skip this many hits (paging)"},
                      "reviewed": {"type": "boolean", "description": "uniprot/alphafold: Swiss-Prot entries only"},
                      "organism": {"type": "string", "description": "uniprot/alphafold/ncbi: NCBI taxon id or human, "
                                                                     "mouse, rat, yeast, ecoli"},
                      "source": _SOURCE_ARG},
                     ["database", "query"]),
             database_search, "Databases", network=True, parallel=True),
    ToolSpec("database_import",
             "Import entries from a public database into the chat's project (folder database-imports/) as real "
             "project files usable as job input: up to 10 identifiers in one call (several structures, sequences or "
             "compounds at once). Needs Project Manager/Contributor.",
             _schema({"database": {"type": "string", "enum": DATABASE_IDS},
                      "identifiers": {"type": "array", "items": {"type": "string"},
                                      "description": "e.g. [\"4HHB\", \"1A3N\"]"},
                      "identifier": {"type": "string", "description": "one id (same as identifiers=[id])"},
                      "file_format": {"type": "string",
                                      "description": "optional: pdb|cif|xml (pdb, alphafold), fasta|txt|json "
                                                     "(uniprot), sdf|sdf3d|mol|smiles (pubchem), fasta|gb (ncbi), "
                                                     "sdf|smiles|json (chembl)"},
                      "source": _SOURCE_ARG},
                     ["database"]),
             database_import, "Databases", network=True, mutates=True),

    # memory
    ToolSpec("save_note", "Save something to the user's persistent memory (preferences, project facts, protocols). Same title updates the note; append=true adds to it; pinned notes are always in your context.",
             _schema({"title": {"type": "string"}, "content": {"type": "string"},
                      "tags": {"type": "array", "items": {"type": "string"}}, "pinned": {"type": "boolean"},
                      "append": {"type": "boolean"}}, ["title", "content"]),
             save_note, "Memory", mutates=True),
    ToolSpec("list_notes", "List or search the user's memory notes.",
             _schema({"query": {"type": "string"}, "limit": {"type": "integer"}}), list_notes, "Memory"),
    ToolSpec("read_note", "Read one memory note by title.",
             _schema({"title": {"type": "string"}}, ["title"]), read_note, "Memory"),
    ToolSpec("delete_note", "Delete one memory note by title (only when the user asks).",
             _schema({"title": {"type": "string"}}, ["title"]), delete_note, "Memory", mutates=True),

    # terminal
    ToolSpec("run_command", "Run a bash command in the code sandbox (Debian, Python 3.12 with numpy/pandas/scipy/matplotlib/biopython/rdkit/scikit-learn, ViennaRNA (`import RNA`) and the simulation stack OpenMM/MDAnalysis/ASE/xTB/ParmEd/Qiskit; no network unless enabled) with the workspace as working directory (~/copilot). Files written there sync back to the workspace; new PNG/SVG/CSV files become artifacts. For the phonos CLI use phonos_cli.",
             _schema({"command": {"type": "string"}, "timeout_s": {"type": "integer", "description": "5-900, default 120"},
                      "sync_workspace": {"type": "boolean"}}, ["command"]),
             run_command, "Terminal", approval=True, mutates=True),
    ToolSpec("run_python", "Run a self-contained Python 3 script in the code sandbox (numpy, pandas, scipy, matplotlib, seaborn, biopython, rdkit, scikit-learn, statsmodels, ViennaRNA as `import RNA`; simulation stack OpenMM, MDAnalysis, ASE, xTB, ParmEd, Qiskit/Aer when prepared), working directory = workspace. The script is saved under .copilot/. Print results; save figures (plt.savefig) and tables to the working directory — they become artifacts. For step-by-step exploration use python_session.",
             _schema({"code": {"type": "string"}, "timeout_s": {"type": "integer"}}, ["code"]),
             run_python, "Terminal", approval=True, mutates=True),
    ToolSpec("python_session", "Run a cell in a persistent Python session in the code sandbox: variables, imports and loaded data survive between calls (like a notebook). The value of a trailing expression is shown; open matplotlib figures are saved to figures/ and become artifacts. reset=true starts a fresh session.",
             _schema({"code": {"type": "string"}, "reset": {"type": "boolean"}, "timeout_s": {"type": "integer"}}),
             python_session, "Terminal", approval=True, mutates=True),
    ToolSpec("phonos_cli", "Run the `phonos` CLI in the Phonos Shell as the user (e.g. 'models', 'routes jobs', 'describe <route>', 'call GET /api/...', 'deploy <model>'). Arguments only, no shell syntax. The user approves each run.",
             _schema({"args": {"type": "string"}, "timeout_s": {"type": "integer"}}, ["args"]),
             phonos_cli, "Terminal", approval=True, admin_only=True, mutates=True),

    # planning + delegation
    ToolSpec("update_plan", "Show or update a step list for multi-step work (3+ steps). Send the whole list each time with status pending/in_progress/done/skipped.",
             _schema({"steps": {"type": "array", "items": {"type": "object", "properties": {
                 "step": {"type": "string"}, "status": {"type": "string", "enum": list(PLAN_STATES)}},
                 "required": ["step"]}}}, ["steps"]),
             update_plan, "Planning"),
    ToolSpec("delegate_task", "Hand one self-contained sub-task to a subagent: a helper model that works on its own with the read-only tools in this project (literature, databases, web if enabled, project files, jobs, structures, analysis) and returns a written answer. Use it for a side investigation that would take several calls or long results (read and summarise papers, survey records, check a structure) and for a reviewer pass over your draft, plan or analysis. Its tool calls do not use your steps; only its answer comes back. It cannot write, run jobs or code. save_as_artifacts=true keeps the answer as a Markdown artifact.",
             _schema({"task": _BRIEF, "role": _ROLE, "context": _CONTEXT,
                      "save_as_artifacts": {"type": "boolean"}}, ["task"]),
             delegate_task, "Planning", special="delegate"),
    ToolSpec("delegate_parallel", "Run 2-4 independent sub-tasks (up to 8 in Baller mode) at the same time, one subagent each, in a single step: e.g. literature on the target + UniProt/PDB facts + a look at the project's job results, or one helper per paper, protein, compound or candidate to compare. Much faster than making the same calls one by one, and their tool output stays out of your context; you get one written answer per helper. Helpers have the read-only tools in this project and cannot see this chat: give each a self-contained brief. save_as_artifacts=true keeps each answer as a Markdown artifact.",
             _schema({"tasks": {"type": "array", "minItems": 2, "maxItems": 8, "items": {"type": "object", "properties": {
                 "task": _BRIEF, "role": _ROLE, "context": _CONTEXT}, "required": ["task"]}},
                 "save_as_artifacts": {"type": "boolean"}},
                 ["tasks"]),
             delegate_parallel, "Planning", special="delegate"),
]
