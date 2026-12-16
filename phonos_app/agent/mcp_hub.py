"""The bundled MCP servers as Pandora tools.

Each tool of a ``phonos_mcp`` server becomes a normal :class:`ToolSpec` (``rdkit_inspect``,
``stats_fit_curve`` …), so it runs through ``execute_tool`` with the project boundary, approval rules,
result trimming and the knowledge-graph hooks like every other tool.  A call goes to a server process that
belongs to the chat's *scope* (the project, or the user for a personal chat; see ``mcp_client``).

What the hub adds around a call:

* ``@ws:`` references: any text argument may name a workspace file instead of carrying its content, so a
  10 000-compound library or a CSV never has to pass through the model's context:

  - ``"@ws:library.smi"`` is replaced by the file's text, a list element ``"@ws:ids.txt"`` by its lines;
  - ``"@ws:assay.csv#viability"`` by that column as a list;
  - ``"@ws:assay.csv#viability@treatment"`` by ``{treatment: [viability …]}`` (a ready ``groups`` argument).

* big text results (an SDF, a table) are written to ``mcp/…`` in the workspace and replaced by the path and a
  short head, so they stay usable by other tools without filling the context (not in subagents, which must
  not write);
* images a server returns (molecule drawings, fitted curves, Kaplan-Meier plots) go to the model as images.
"""

from __future__ import annotations

import csv
import importlib
import importlib.util
import io
import json
import logging
import os
import re
import sys
import time

from . import boundary, concurrency, workspace
from . import mcp_client as client
from .tools import ToolContext, ToolError, ToolSpec

logger = logging.getLogger(__name__)

SPILL_CHARS = 6000
MAX_REF_BYTES = 8 * 1024 * 1024
CALL_TIMEOUT_S = 180.0

#: server id -> (tree node, category shown in the tool list, python module the server needs, fix when missing)
SERVERS = {
    "rdkit": ("chem.rdkit", "Chemistry", "rdkit", "rdkit"),
    "stats": ("stats", "Statistics", "scipy", "scipy"),
}
FILE_EXT = {"sdf": "sdf", "smiles": "smi", "csv": "csv", "pdb": "pdb", "text": "txt", "json": "json", "xyz": "xyz"}
_REF = re.compile(r"^@ws:(?P<path>[^#]+?)(?:#(?P<col>[^@]+?)(?:@(?P<by>.+))?)?$")


def scope_key(ctx: ToolContext) -> str:
    """The process scope of a call: ``p<project id>`` in a project chat, else ``u<user id>`` (personal)."""
    pid = boundary.bound_project(ctx)
    return f"p{pid}" if pid is not None else f"u{ctx.user_id}"


def _owner(ctx: ToolContext):
    return (ctx.extras or {}).get("scope") or ctx.user_id


def available(server_id: str) -> tuple[bool, str]:
    """Whether the scientific library behind a server is installed (the server code itself always is)."""
    module = SERVERS[server_id][2]
    if importlib.util.find_spec(module) is not None:
        return True, ""
    return False, (f"The Python package '{module}' is not installed on this Phonos server. An administrator can "
                   "install it from Server settings → Dependencies.")


# ---------------------------------------------------------------------------
# @ws: references
# ---------------------------------------------------------------------------
def _file_text(ctx: ToolContext, path: str) -> str:
    try:
        data, _clean = workspace.read_bytes(_owner(ctx), path)
    except workspace.WorkspaceError as exc:
        raise ToolError(str(exc), kind="not_found") from exc
    if len(data) > MAX_REF_BYTES:
        raise ToolError(f"{path} is larger than {MAX_REF_BYTES // (1024 * 1024)} MB.", kind="invalid_args")
    return data.decode("utf-8", "replace")


def _convert(value: str):
    try:
        number = float(value)
        return number if number == number else None
    except (TypeError, ValueError):
        return value


def _table(text: str, path: str):
    dialect = "excel-tab" if path.lower().endswith((".tsv", ".tab")) or text.count("\t") > text.count(",") else "excel"
    rows = list(csv.reader(io.StringIO(text), dialect=dialect))
    if len(rows) < 2:
        raise ToolError(f"{path} has no data rows.", kind="invalid_args")
    return [h.strip() for h in rows[0]], rows[1:]


def _column(header: list[str], name: str, path: str) -> int:
    lookup = {h.lower(): i for i, h in enumerate(header)}
    if name.strip().lower() not in lookup:
        raise ToolError(f"{path} has no column '{name}'. Columns: {', '.join(header[:30])}.", kind="invalid_args")
    return lookup[name.strip().lower()]


def resolve_ref(ctx: ToolContext, value: str):
    """The content a ``@ws:`` reference stands for, or ``value`` itself when it is not one."""
    match = _REF.match(value.strip()) if value.startswith("@ws:") else None
    if not match:
        return value
    path, col, by = match.group("path").strip(), match.group("col"), match.group("by")
    text = _file_text(ctx, path)
    if not col:
        return text
    header, rows = _table(text, path)
    index = _column(header, col, path)
    if not by:
        return [_convert(r[index]) if index < len(r) else None for r in rows]
    group = _column(header, by, path)
    out: dict[str, list] = {}
    for row in rows:
        if index < len(row) and group < len(row) and row[group].strip():
            out.setdefault(row[group].strip(), []).append(_convert(row[index]))
    return out


def resolve_refs(ctx: ToolContext, value, depth: int = 0):
    if depth > 4:
        return value
    if isinstance(value, str):
        return resolve_ref(ctx, value)
    if isinstance(value, list):
        out: list = []
        for item in value:
            if isinstance(item, str) and item.startswith("@ws:"):
                resolved = resolve_ref(ctx, item)
                out.extend(resolved if isinstance(resolved, list) else
                           [line for line in str(resolved).splitlines() if line.strip()])
            else:
                out.append(resolve_refs(ctx, item, depth + 1))
        return out
    if isinstance(value, dict):
        return {k: resolve_refs(ctx, v, depth + 1) for k, v in value.items()}
    return value


# ---------------------------------------------------------------------------
# calling
# ---------------------------------------------------------------------------
def _root() -> str:
    spec = importlib.util.find_spec("phonos_mcp")
    return os.path.dirname(os.path.dirname(spec.origin)) if spec and spec.origin else os.getcwd()


def _module(server_id: str) -> str:
    import phonos_mcp

    return phonos_mcp.BUNDLED[server_id][0]


def _in_process(server_id: str, tool: str, args: dict) -> dict:
    import phonos_mcp

    return phonos_mcp.load(server_id).call(tool, args)


def _via_process(scope: str, server_id: str, tool: str, args: dict, timeout: float) -> dict:
    command = client.python_command(_module(server_id))
    env = client.minimal_env({"PYTHONPATH": _root(), "PHONOS_MCP_MEMORY_MB": os.environ.get("PHONOS_MCP_MEMORY_MB", "4096")})
    proc = client.POOL.acquire((scope, server_id), command, env, label=server_id)
    return proc.call_tool(tool, args, timeout=timeout)


def run_server_tool(scope: str, server_id: str, tool: str, args: dict, timeout: float = CALL_TIMEOUT_S) -> dict:
    """One call, blocking: in a server process of the scope (or in-process when spawning is not possible)."""
    if os.environ.get("PHONOS_MCP_INPROCESS") == "1" or getattr(sys, "frozen", False):
        return _in_process(server_id, tool, args)
    try:
        return _via_process(scope, server_id, tool, args, timeout)
    except client.McpError as exc:
        text = str(exc)
        if "No answer" in text or "stopped" in text or "closed the connection" in text:
            raise
        logger.warning("MCP server %s could not run out of process (%s); using it in-process.", server_id, text)
        return _in_process(server_id, tool, args)


def _text_of(raw: dict) -> str:
    return "\n".join(str(c.get("text") or "") for c in raw.get("content") or [] if c.get("type") == "text")


def _spill(ctx: ToolContext, server_id: str, tool: str, result: dict) -> None:
    """Move big text fields into the workspace (``mcp/…``) and leave a pointer."""
    extras = ctx.extras or {}
    stamp = time.strftime("%H%M%S")
    saved: list[str] = []
    for key, value in list(result.items()):
        if not isinstance(value, str) or len(value) <= SPILL_CHARS:
            continue
        if extras.get("subagent") or ctx.db is None:
            result[key] = value[:SPILL_CHARS] + f"\n… [{len(value) - SPILL_CHARS} more characters cut]"
            continue
        rel = f"mcp/{server_id}_{tool}_{key}_{stamp}.{FILE_EXT.get(key, 'txt')}"
        try:
            out = workspace.write_text(ctx.db, _owner(ctx), rel, value, chat_id=ctx.chat_id, tool=f"mcp:{server_id}")
        except workspace.WorkspaceError:
            result[key] = value[:SPILL_CHARS] + f"\n… [{len(value) - SPILL_CHARS} more characters cut]"
            continue
        result[key] = {"saved_to": out["path"], "chars": len(value), "head": value[:240]}
        saved.append(out["path"])
    if saved:
        result["files_changed"] = saved
        result["hint"] = ("Large output saved to the workspace: " + ", ".join(saved)
                          + ". Pass it on to other tools as '@ws:<path>'.")


def call(ctx: ToolContext, server_id: str, tool: str, args: dict) -> dict:
    ok, why = available(server_id)
    if not ok:
        raise ToolError(why, kind="unavailable")
    args = resolve_refs(ctx, dict(args))
    started = time.monotonic()
    try:
        raw = concurrency.offload(run_server_tool, scope_key(ctx), server_id, tool, args)
    except client.McpError as exc:
        raise ToolError(f"{server_id}_{tool}: {exc}", kind="timeout" if "No answer" in str(exc) else "tool_crash") from exc
    text = _text_of(raw)
    if raw.get("isError"):
        raise ToolError(text or f"{server_id}_{tool} failed.", kind="tool_error")
    try:
        data = raw.get("structuredContent")
        data = data if isinstance(data, dict) else json.loads(text)
    except ValueError:
        data = {"text": text}
    result = data if isinstance(data, dict) else {"result": data}
    images = [{"media_type": c.get("mimeType") or "image/png", "data": c["data"]}
              for c in raw.get("content") or [] if c.get("type") == "image" and c.get("data")]
    if images:
        result["_images"] = images
    _spill(ctx, server_id, tool, result)
    result.setdefault("summary", f"{server_id}_{tool} finished in {time.monotonic() - started:.1f} s.")
    result["ok"] = True
    return result


# ---------------------------------------------------------------------------
# tool specs
# ---------------------------------------------------------------------------
def _node(server_id: str, group: str) -> str:
    base = SERVERS[server_id][0]
    return f"{base}.{group}" if group else base


def build_specs() -> list[ToolSpec]:
    """One ToolSpec per tool of every bundled server (read from the server modules; nothing is started)."""
    try:
        import phonos_mcp
    except ImportError as exc:  # a missing package must cost the MCP tools only, never all of Pandora
        logger.error("Bundled MCP servers unavailable (%s); Pandora runs without them.", exc)
        return []

    specs: list[ToolSpec] = []
    for server_id, (_node_base, category, _module_name, _fix) in SERVERS.items():
        try:
            server = phonos_mcp.load(server_id)
        except Exception as exc:  # noqa: BLE001 - one broken server must not remove the others
            logger.error("MCP server %s could not be loaded: %s", server_id, exc)
            continue
        label = phonos_mcp.BUNDLED[server_id][1]
        for name, item in server.tools.items():
            def handler(ctx: ToolContext, args: dict, _s=server_id, _t=name) -> dict:
                return call(ctx, _s, _t, args)

            specs.append(ToolSpec(
                f"{server_id}_{name}", f"[{label}] {item.description}", item.schema, handler, category,
                tags=(f"pack:{_node(server_id, item.group)}", f"mcp:{server_id}")))
    return specs


def status() -> dict:
    """What an administrator sees: which servers exist, whether their library is installed, what runs."""
    import phonos_mcp

    rows = []
    for server_id, (_n, category, module, _f) in SERVERS.items():
        ok, why = available(server_id)
        server = phonos_mcp.load(server_id)
        rows.append({"id": server_id, "label": phonos_mcp.BUNDLED[server_id][1], "tools": len(server.tools),
                     "library": module, "ready": ok, "problem": why})
    return {"servers": rows, "processes": client.POOL.status()}


MCP_SPECS = build_specs()
