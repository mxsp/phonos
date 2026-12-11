"""Copilot ↔ Notebook IDE: read cells and live outputs, edit cells, run a cell in the user's live kernel.

* ``notebook_read`` returns the cells with their *live* outputs (the kernel session's replay buffer: what the
  user sees after their last runs) or the saved ones, plus the kernel state.
* ``notebook_edit`` inserts, replaces, moves or deletes cells.  A history commit is made first (the user can
  restore it in Notebook → History) and every open tab of the notebook reloads the new cells at once.
* ``notebook_run`` runs one cell in the notebook's running kernel through the same path as the Run button,
  so the output appears live in the user's notebook too, and returns the outputs (text, errors, and images,
  which the model can look at when its endpoint supports vision).

Copilot never starts a kernel (explicit start): with no running kernel it asks the user to start one.
Edits and runs need the user's approval and write access to the notebook.
"""

from __future__ import annotations

import json
import re
import time
import uuid

from . import boundary
from .tools import ToolContext, ToolError, ToolSpec, _int, _schema

MAX_SOURCE_CHARS = 4000
MAX_OUTPUT_CHARS = 4000
MAX_CELLS = 400
MAX_IMAGES = 3
MAX_IMAGE_B64 = 1_500_000
RUN_TIMEOUT_DEFAULT = 60
RUN_TIMEOUT_MAX = 600
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_B64 = re.compile(r"[A-Za-z0-9+/]+={0,2}")
WRITE_ROLES = ("Project Manager", "Project Contributor")


# ---------------------------------------------------------------------------
# access and storage
# ---------------------------------------------------------------------------
def _notebook_id(ctx: ToolContext, args: dict) -> int:
    nid = _int(args.get("notebook_id"))
    context = ctx.context or {}
    if nid is None and isinstance(context.get("notebook"), dict):
        nid = _int(context["notebook"].get("id"))
    if nid is None and isinstance(context.get("entity"), dict) and context["entity"].get("type") == "notebook":
        nid = _int(context["entity"].get("id"))  # never a project or job id from the view settings
    if nid is None:
        raise ToolError("Pass notebook_id (list_notebooks finds it), or open the notebook.", kind="invalid_args")
    return nid


def _load(ctx: ToolContext, nid: int, *, write: bool = False) -> dict:
    """The notebook row if the user may read it (and write it, with ``write``); same rule as the IDE."""
    row = ctx.db.execute(
        "SELECT n.id, n.name, n.project_id, n.creator_id, n.cells, n.metadata, pa.role AS project_role "
        "FROM notebooks n LEFT JOIN project_assignments pa ON pa.project_id = n.project_id AND pa.user_id = %s "
        "WHERE n.id = %s AND (n.is_deleted IS NULL OR n.is_deleted::int = 0)",
        (ctx.user_id, nid)).fetchone()
    if not row:
        raise ToolError("Notebook not found.", kind="not_found")
    row = dict(row)
    bound = boundary.bound_project(ctx)
    if bound is not None and row.get("project_id") != bound:
        raise ToolError("Notebook not found.", kind="not_found")
    owner = row.get("creator_id") == ctx.user_id
    if not owner and not row.get("project_role"):
        raise ToolError("You have no access to this notebook.", kind="permission")
    if write and not owner and row.get("project_role") not in WRITE_ROLES:
        raise ToolError("You can read this notebook but not change it (needs Project Manager or Contributor).",
                        kind="permission")
    row["cells"] = _parse(row.get("cells"), [])
    row["metadata"] = _parse(row.get("metadata"), {})
    return row


def _parse(value, default):
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def _live_session(ctx: ToolContext, nid: int) -> tuple[str | None, str]:
    """``(session_token, status)`` of the user's running kernel for this notebook, or ``(None, reason)``."""
    row = ctx.db.execute(
        "SELECT session_token, kernel_status FROM notebook_sessions WHERE notebook_id = %s AND user_id = %s "
        "AND kernel_status IN ('idle', 'busy', 'starting') AND ended_at IS NULL "
        "ORDER BY started_at DESC LIMIT 1", (nid, ctx.user_id)).fetchone()
    if not row:
        return None, "no kernel running"
    try:
        from ..helpers.kernel_manager import kernel_manager

        session = kernel_manager.get_session(row["session_token"])
    except Exception:  # noqa: BLE001
        session = None
    if session is None:
        return None, "kernel not reachable (restart it in the notebook)"
    return row["session_token"], getattr(session, "status", row["kernel_status"]) or row["kernel_status"]


def _username(ctx: ToolContext) -> str:
    return str((ctx.extras or {}).get("username") or (ctx.user or {}).get("username") or "")


def _broadcast(nid: int, cells: list, summary: str, username: str) -> None:
    """Every open tab of the notebook reloads the cells (otherwise its autosave would undo the edit)."""
    try:
        from ..socket_handlers_notebook import _AGENT

        socketio = _AGENT.get("socketio")
        if socketio is not None:
            socketio.emit("notebook:copilot_edit", {"notebook_id": nid, "cells": cells, "summary": summary,
                                                    "by": username}, room=f"notebook_collab:{nid}",
                          namespace="/notebook")
    except Exception:  # noqa: BLE001 - the edit is saved either way
        pass


# ---------------------------------------------------------------------------
# outputs
# ---------------------------------------------------------------------------
def _text(value) -> str:
    if isinstance(value, list):
        value = "".join(str(v) for v in value)
    return _ANSI.sub("", str(value or ""))


def shape_outputs(outputs: list) -> tuple[list[dict], list[dict]]:
    """Compact outputs for the model, plus images (``{"media_type", "data"}``) it may look at."""
    shaped, images = [], []
    budget = MAX_OUTPUT_CHARS
    for out in outputs or []:
        kind = out.get("output_type")
        if kind == "stream":
            text = _text(out.get("text"))
            item = {"type": out.get("name") or "stdout", "text": text[:budget]}
        elif kind == "error":
            trace = [_text(line) for line in (out.get("traceback") or [])][-8:]
            item = {"type": "error", "ename": out.get("ename"), "evalue": _text(out.get("evalue"))[:600],
                    "traceback": "\n".join(trace)[-2000:]}
        elif kind in ("execute_result", "display_data", "update_display_data"):
            data = out.get("data") or {}
            item = {"type": "result" if kind == "execute_result" else "display"}
            if data.get("text/plain"):
                item["text"] = _text(data["text/plain"])[:budget]
            for mime in ("image/png", "image/jpeg"):
                raw = data.get(mime)
                if not raw:
                    continue
                raw = "".join(raw) if isinstance(raw, list) else str(raw)
                item["image"] = f"{mime}, {len(raw) * 3 // 4 // 1024} KB"
                if len(images) < MAX_IMAGES and len(raw) <= MAX_IMAGE_B64 and _B64.fullmatch(raw.replace("\n", "")):
                    images.append({"media_type": mime, "data": raw.replace("\n", "")})
                    item["image"] += " (attached for viewing)"
                break
            if "text/html" in data and "text" not in item:
                item["text"] = re.sub(r"<[^>]+>", " ", _text(data["text/html"]))[:budget]
        else:
            continue
        budget -= len(item.get("text") or "")
        shaped.append(item)
        if budget <= 0:
            shaped.append({"type": "note", "text": "More output was cut off."})
            break
    return shaped, images


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------
def notebook_read(ctx: ToolContext, args: dict) -> dict:
    nid = _notebook_id(ctx, args)
    nb = _load(ctx, nid)
    wanted = {str(c) for c in (args.get("cell_ids") or [])}
    token, status = _live_session(ctx, nid)
    live = {}
    if token and args.get("include_outputs", True) is not False:
        try:
            from ..socket_handlers_notebook import session_outputs

            live = session_outputs(token)
        except Exception:  # noqa: BLE001
            live = {}
    cells, images = [], []
    for index, cell in enumerate(nb["cells"][:MAX_CELLS]):
        cid = str(cell.get("id") or "")
        if wanted and cid not in wanted:
            continue
        source = str(cell.get("source") or "")
        item = {"index": index, "id": cid, "type": cell.get("type") or "code",
                "source": source[:MAX_SOURCE_CHARS]}
        if len(source) > MAX_SOURCE_CHARS:
            item["source_truncated"] = len(source)
        if args.get("include_outputs", True) is not False and item["type"] != "markdown":
            outs = (live.get(cid) or {}).get("outputs")
            item["outputs_from"] = "live" if outs else "saved"
            shaped, imgs = shape_outputs(outs if outs else cell.get("outputs") or [])
            if shaped:
                item["outputs"] = shaped
            if (live.get(cid) or {}).get("status"):
                item["last_run"] = live[cid]["status"]
            images.extend(imgs[: max(0, MAX_IMAGES - len(images))])
        cells.append(item)
    errors = [c["id"] for c in cells if any(o.get("type") == "error" for o in c.get("outputs") or [])]
    result = {"ok": True, "notebook": {"id": nid, "name": nb.get("name"), "project_id": nb.get("project_id"),
                                       "kernel": nb["metadata"].get("kernel") or "python3"},
              "kernel_status": status, "cells": cells, "cell_count": len(nb["cells"]),
              "summary": f"Notebook \"{nb.get('name')}\": {len(nb['cells'])} cells, kernel {status}"
                         + (f"; errors in {len(errors)} cell(s)" if errors else "") + "."}
    if images:
        result["_images"] = images
    return result


def _new_cell(op: dict) -> dict:
    kind = str(op.get("type") or "code").lower()
    if kind not in ("code", "markdown"):
        kind = "code"
    return {"id": f"cell-{int(time.time() * 1000)}{uuid.uuid4().hex[:5]}", "type": kind,
            "source": str(op.get("source") or ""), "outputs": [], "metadata": {"created_by": "copilot"}}


def _position(cells: list, after) -> int:
    if after in (None, "", "start", "top"):
        return 0 if after in ("start", "top") else len(cells)
    if after == "end":
        return len(cells)
    for index, cell in enumerate(cells):
        if str(cell.get("id")) == str(after):
            return index + 1
    raise ToolError(f"Cell {after!r} not found (notebook_read lists the ids).", kind="not_found")


def notebook_edit(ctx: ToolContext, args: dict) -> dict:
    nid = _notebook_id(ctx, args)
    ops = args.get("operations")
    if isinstance(ops, dict):
        ops = [ops]
    if not isinstance(ops, list) or not ops:
        raise ToolError("Pass operations: a list of {op: insert|replace|delete|move, ...}.", kind="invalid_args")
    if len(ops) > 30:
        raise ToolError("At most 30 operations per call.", kind="invalid_args")
    nb = _load(ctx, nid, write=True)
    cells = [dict(c) for c in nb["cells"]]
    changed, inserted = [], []
    for op in ops:
        kind = str((op or {}).get("op") or "").lower()
        if kind == "insert":
            cell = _new_cell(op)
            cells.insert(_position(cells, op.get("after")), cell)
            inserted.append(cell["id"])
            changed.append(cell["id"])
            continue
        cid = str(op.get("cell_id") or "")
        index = next((i for i, c in enumerate(cells) if str(c.get("id")) == cid), None)
        if index is None:
            raise ToolError(f"Cell {cid!r} not found (notebook_read lists the ids).", kind="not_found")
        if kind == "replace":
            cells[index] = dict(cells[index], source=str(op.get("source") or ""), outputs=[])
            if op.get("type") in ("code", "markdown"):
                cells[index]["type"] = op["type"]
        elif kind == "delete":
            cells.pop(index)
        elif kind == "move":
            cell = cells.pop(index)
            cells.insert(_position(cells, op.get("after")), cell)
        else:
            raise ToolError(f"Unknown op {kind!r}: use insert, replace, delete or move.", kind="invalid_args")
        changed.append(cid)
    if len(cells) > MAX_CELLS:
        raise ToolError(f"A notebook holds at most {MAX_CELLS} cells.", kind="invalid_args")
    message = str(args.get("message") or "Copilot edit")[:200]
    commit = None
    try:
        from ..helpers.notebook_history import create_notebook_snapshot

        commit = create_notebook_snapshot(nid, ctx.user_id, action="copilot_edit",
                                          message=f"Before: {message}", metadata={"cells": changed[:50]})
    except Exception:  # noqa: BLE001 - history is a safety net, not a requirement
        commit = None
    ctx.db.execute("UPDATE notebooks SET cells = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                   (json.dumps(cells), nid))
    ctx.db.commit()
    _broadcast(nid, cells, message, _username(ctx) or "Copilot")
    result = {"ok": True, "notebook_id": nid, "changed": changed, "inserted": inserted, "cell_count": len(cells),
              "summary": f"Applied {len(ops)} change(s) to \"{nb.get('name')}\""
                         + (f"; new cell id(s): {', '.join(inserted)}" if inserted else "")
                         + ". Open tabs reloaded; the previous version is in Notebook → History."}
    if commit and commit.get("commit_hash"):
        result["restore_point"] = commit["commit_hash"]
    return result


def notebook_run(ctx: ToolContext, args: dict) -> dict:
    nid = _notebook_id(ctx, args)
    nb = _load(ctx, nid, write=True)
    cid = str(args.get("cell_id") or "")
    cell = next((c for c in nb["cells"] if str(c.get("id")) == cid), None)
    if cell is None:
        raise ToolError("Pass cell_id of an existing cell (insert one with notebook_edit first).", kind="invalid_args")
    if (cell.get("type") or "code") == "markdown":
        raise ToolError("That is a markdown cell; nothing to run.", kind="invalid_args")
    token, status = _live_session(ctx, nid)
    if not token:
        raise ToolError(f"The notebook has {status}. Copilot does not start kernels: ask the user to start the "
                        "kernel in the notebook (Run ▶ or Kernel → Start), then try again.", kind="unavailable")
    timeout = max(5, min(RUN_TIMEOUT_MAX, _int(args.get("timeout_s"), default=RUN_TIMEOUT_DEFAULT)
                         or RUN_TIMEOUT_DEFAULT))
    from ..socket_handlers_notebook import agent_execute, collect_cell_run

    user = {"id": ctx.user_id, "username": _username(ctx)}
    try:
        msg_id = agent_execute(user, token, cid, str(cell.get("source") or ""), cell.get("type") or "code")
    except RuntimeError as exc:
        raise ToolError(str(exc), kind="unavailable") from exc
    deadline = time.monotonic() + timeout
    run = collect_cell_run(token, msg_id)
    while not run["done"] and time.monotonic() < deadline:
        time.sleep(0.4)
        run = collect_cell_run(token, msg_id)
    shaped, images = shape_outputs(run["outputs"])
    status = (run.get("reply") or {}).get("status") or ("running" if not run["done"] else "unknown")
    error = next((o for o in shaped if o.get("type") == "error"), None)
    result = {"ok": status != "error", "cell_id": cid, "status": status, "outputs": shaped,
              "execution_count": (run.get("reply") or {}).get("execution_count"),
              "summary": f"Cell {cid}: " + ({"ok": "ran", "error": "failed", "running": "still running"}
                                            .get(status, status))
                         + (f" ({error['ename']}: {error['evalue'][:120]})" if error else "")
                         + ". The output is shown in the notebook too."}
    if status == "running":
        result["ok"] = True
        result["hint"] = "Still running: call notebook_read later for its output, or ask the user."
    if status == "error":
        result["error"] = f"{error['ename']}: {error['evalue']}" if error else "The cell failed."
    if images:
        result["_images"] = images
    return result


_OPS = {"type": "array", "items": {"type": "object", "properties": {
    "op": {"type": "string", "enum": ["insert", "replace", "delete", "move"]},
    "cell_id": {"type": "string", "description": "Target cell (replace, delete, move)."},
    "after": {"type": "string", "description": "Cell id to insert/move after; \"start\" or \"end\" (default)."},
    "type": {"type": "string", "enum": ["code", "markdown"]},
    "source": {"type": "string"}}, "required": ["op"]}}

NOTEBOOK_SPECS = [
    ToolSpec("notebook_read", "Read a notebook's cells with their live outputs (errors, printed text, results, "
             "plots) and the kernel state. Defaults to the open notebook. cell_ids limits it to some cells.",
             _schema({"notebook_id": {"type": "integer"}, "cell_ids": {"type": "array", "items": {"type": "string"}},
                      "include_outputs": {"type": "boolean"}}), notebook_read, "Notebooks"),
    ToolSpec("notebook_edit", "Change notebook cells: insert (after a cell id, \"start\" or \"end\"), replace "
             "source, delete or move. Makes a restore point in Notebook → History first; open tabs reload. "
             "Returns new cell ids. The user approves.",
             _schema({"notebook_id": {"type": "integer"}, "operations": _OPS,
                      "message": {"type": "string", "description": "Short description of the change."}},
                     ["operations"]), notebook_edit, "Notebooks", approval=True, mutates=True),
    ToolSpec("notebook_run", "Run one cell in the notebook's running kernel (same as the Run button; the user "
             "sees the output live) and return its output. Copilot never starts kernels. The user approves.",
             _schema({"notebook_id": {"type": "integer"}, "cell_id": {"type": "string"},
                      "timeout_s": {"type": "integer", "description": "Wait up to this long (default 60, max 600)."}},
                     ["cell_id"]), notebook_run, "Notebooks", approval=True, mutates=True),
]
