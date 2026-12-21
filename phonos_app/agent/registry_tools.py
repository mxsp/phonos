"""Pandora access to saved research records, limited to its bound project."""
import math
import statistics

from ..helpers import research
from . import boundary
from .tools import ToolError, ToolSpec, _schema


def _project(ctx, write=False):
    pid = boundary.bound_project(ctx)
    if not pid:
        raise ToolError("Open Pandora in a project to use its Research tab.", kind="permission")
    if write and not getattr(ctx.extras["scope"], "writable", False):
        raise ToolError("The project is read-only.", kind="permission")
    try:
        research.access(ctx.db, ctx.user_id, pid, write=write)
    except research.ResearchError as exc:
        raise ToolError(str(exc), kind="permission") from exc
    return pid


def _short(item):
    return {k: item[k] for k in ("kind", "id", "revision", "title", "state", "label")}


def registry_search(ctx, args):
    pid = _project(ctx)
    query = str(args.get("query") or "").casefold()
    kind = args.get("kind")
    items = [r for r in research.records(ctx.db, pid)
             if (not kind or kind == r["kind"]) and
             query in " ".join([r["id"], r["title"], r["state"], r["label"], r["notes"], *r["links"]]).casefold()]
    start = _offset(args)
    return {"summary": f"{len(items)} matching project records.", "total": len(items),
            "records": [_short(r) for r in items[start:start+25]]}


def _offset(args):
    n = args.get("offset", 0)
    if type(n) is not int or n < 0:
        raise ToolError("Use a nonnegative offset.")
    return n


def _history(ctx, pid, ref):
    if not isinstance(ref, str) or not ref:
        raise ToolError("Choose a record_id from registry_search.")
    try:
        return research.history(ctx.db, pid, ref)
    except research.ResearchError as exc:
        raise ToolError(str(exc)) from exc


def registry_get(ctx, args):
    pid = _project(ctx)
    versions = _history(ctx, pid, args.get("record_id"))
    revision = args.get("revision", versions[0]["revision"])
    item = next((v for v in versions if v["revision"] == revision), None)
    if not item:
        raise ToolError("Unknown record revision.")
    ref = item["kind"] + ":" + item["id"]
    linked = [_short(r) for r in research.records(ctx.db, pid)
              if ref in r["links"] or r["kind"] + ":" + r["id"] in item["links"]]
    result = {"summary": f"{item['title']} · revision {revision}", "record": item,
              "latest_revision": versions[0]["revision"], "current_related_records": linked[:25],
              "related_count": len(linked)}
    if item["kind"] == "analysis" and args.get("preview") is True:
        book = research.worksheet(ctx.db, pid, item["id"])
        start = _offset(args)
        result["raw_preview"] = {
            "first_row": start + 1, "columns": [c[:100] for c in book["columns"][:12]],
            "rows": [[cell[:120] for cell in row[:12]] for row in book["raw"][start:start+10]],
            "limits": "10 rows, 12 columns, 120 characters per cell. Formulas are unevaluated.",
        }
    return result


def registry_stats(ctx, args):
    """Report aggregates over stored numbers without executing user-entered expressions."""
    pid = _project(ctx)
    item = _history(ctx, pid, args.get("record_id"))[0]
    if item["kind"] != "analysis":
        raise ToolError("Select a saved analysis worksheet.")
    book = research.worksheet(ctx.db, pid, item["id"])
    index = args.get("column")
    if type(index) is not int or not 1 <= index <= item["columns"]:
        raise ToolError(f"Choose a column number from 1 to {item['columns']}.")
    numbers = []
    skipped = {"formula": 0, "blank": 0, "other": 0}
    for row in book["raw"]:
        cell = row[index - 1]
        if cell.startswith("="):
            skipped["formula"] += 1
        elif not cell.strip():
            skipped["blank"] += 1
        else:
            try:
                value = float(cell)
                if "_" in cell or not math.isfinite(value):
                    raise ValueError
                numbers.append(value)
            except ValueError:
                skipped["other"] += 1
    stats = {"count": len(numbers)}
    if numbers:
        try:
            stats.update(min=min(numbers), max=max(numbers), mean=statistics.mean(numbers),
                         median=statistics.median(numbers),
                         sample_sd=statistics.stdev(numbers) if len(numbers) > 1 else None)
        except OverflowError as exc:
            raise ToolError("Values exceed the supported numeric range.") from exc
        if any(v is not None and not math.isfinite(v) for v in stats.values()):
            raise ToolError("Values exceed the supported numeric range.")
    return {"record": _short(item), "column": index,
            "label": book["columns"][index-1][:120] if index <= len(book["columns"]) else "",
            "summary": f"{len(numbers)} numeric literals. Formula cells excluded. "
                       "Use Analytics to calculate formulas.",
            "statistics": stats, "excluded": skipped}


def registry_save(ctx, args):
    pid = _project(ctx, write=True)
    ref = args.get("record_id")
    data = {}
    if ref is not None:
        data = _history(ctx, pid, ref)[0]
        if args.get("revision") != data["revision"]:
            raise ToolError("Read the current revision with registry_get before editing.")
    if any(key not in {"kind", "title", "label", "state", "links", "notes", "record_id", "revision"}
           for key in args):
        raise ToolError("Unsupported registry field.")
    if not any(key in args for key in ("title", "label", "state", "links", "notes")):
        raise ToolError("Specify a record field to save.")
    data.update(args)
    if data.get("kind") not in ("sample", "experiment"):
        raise ToolError("Choose sample or experiment. Save worksheet snapshots from Analytics.")
    try:
        item = research.save(ctx.db, ctx.user_id, pid, data, ref)
    except research.ResearchError as exc:
        raise ToolError(str(exc)) from exc
    return {"summary": f"Saved {item['kind']} {item['title']} at revision {item['revision']}.",
            "record": _short(item)}


_ID = {"type": "string", "description": "Exact registry ID, without the kind prefix."}
_OFFSET = {"type": "integer", "minimum": 0}
REGISTRY_SPECS = [
    ToolSpec("registry_search", "Find saved samples, experiments and analysis snapshots in the current project. "
             "Search titles, notes, labels, states or linked references. Returns 25 at a time.",
             _schema({"kind": {"type": "string", "enum": list(research.STATES)},
                      "query": {"type": "string"}, "offset": _OFFSET}), registry_search, "Journal"),
    ToolSpec("registry_get", "Read a record, its source references and current related records. "
             "Set preview=true only when raw worksheet data is needed. Offset skips preview rows.",
             _schema({"record_id": _ID, "revision": {"type": "integer"}, "preview": {"type": "boolean"},
                      "offset": _OFFSET}, ["record_id"]), registry_get, "Journal"),
    ToolSpec("registry_stats", "Summarize one column of a saved worksheet across all rows. Counts numeric "
             "literals only and reports skipped blanks, formulas and text separately.",
             _schema({"record_id": _ID, "column": {"type": "integer", "minimum": 1,
                      "description": "1 for A, 2 for B, and so on."}}, ["record_id", "column"]),
             registry_stats, "Journal"),
    ToolSpec("registry_save", "Register a sample or experiment with a title, or edit one using record_id and "
             "its current revision. Omitted fields on edits stay unchanged. Links replace the complete list.",
             _schema({"record_id": _ID, "revision": {"type": "integer"},
                      "kind": {"type": "string", "enum": ["sample", "experiment"]},
                      "title": {"type": "string"}, "label": {"type": "string", "description": "Location or objective"},
                      "notes": {"type": "string"}, "state": {"type": "string", "description": str(research.STATES)},
                      "links": {"type": "array", "items": {"type": "string"},
                                "description": "file:<id>, job:<job_id>, notebook:<id>, or sample:<id> for experiments."}}),
             registry_save, "Journal", mutates=True, approval=True),
]
