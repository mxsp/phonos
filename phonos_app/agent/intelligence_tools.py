"""Pandora Phase 4 (biological workbenches) and Phase 5 (project intelligence) tools."""
from __future__ import annotations

from ..helpers import intelligence, workbenches
from . import artifacts, boundary
from .tools import ToolError, ToolSpec, _schema


def _project(ctx, *, write: bool = False) -> int:
    pid = boundary.bound_project(ctx)
    if not pid:
        raise ToolError("Open Pandora inside a project to use biological workbenches and project intelligence.", kind="permission")
    if write and not getattr(ctx.extras.get("scope"), "writable", False):
        raise ToolError("The project is read-only.", kind="permission")
    try:
        intelligence.access(ctx.db, ctx.user_id, pid, write=write)
    except intelligence.IntelligenceError as exc:
        raise ToolError(str(exc), kind="permission") from exc
    return pid


def _wrap(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (intelligence.IntelligenceError, workbenches.WorkbenchError) as exc:
        raise ToolError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Phase 4 — Context-Aware Tools for Every Biological Workbench
# ---------------------------------------------------------------------------
def workbench_list(ctx, args):
    pid = _project(ctx)
    wb = args.get("workbench") or None
    q = str(args.get("query") or "").strip().casefold()
    items = _wrap(workbenches.list_records, ctx.db, pid, wb)
    if q:
        items = [
            it for it in items
            if q in " ".join([it["id"], it["workbench"], it["title"], it.get("notes", ""), it.get("source", "")]).casefold()
        ]
    return {
        "summary": f"{len(items)} saved biological workbench record(s).",
        "total": len(items),
        "records": [
            {k: it.get(k) for k in ("id", "workbench", "title", "state", "revision", "metrics", "saved")}
            for it in items[:25]
        ],
    }


def workbench_get(ctx, args):
    pid = _project(ctx)
    rid = str(args.get("record_id") or "")
    if not rid:
        raise ToolError("Provide record_id from workbench_list.")
    versions = _wrap(workbenches.history, ctx.db, pid, rid)
    rev = args.get("revision", versions[0]["revision"])
    item = next((v for v in versions if v["revision"] == rev), None)
    if not item:
        raise ToolError("Unknown workbench revision.")
    out = {"summary": f"{item['title']} ({item['workbench']} · rev {rev})", "record": item, "latest_revision": versions[0]["revision"]}
    if args.get("include_payload") is True:
        payload = _wrap(workbenches.get_payload, ctx.db, pid, rid, rev)
        preview = {}
        for k, v in payload.items():
            if isinstance(v, list):
                preview[k] = v[:15]
            elif isinstance(v, (dict, str, int, float, bool)) or v is None:
                preview[k] = v
        out["payload_preview"] = preview
    return out


def workbench_analyze(ctx, args):
    pid = _project(ctx)
    rid = str(args.get("record_id") or "")
    if not rid:
        raise ToolError("Provide record_id from workbench_list.")
    item = _wrap(workbenches.history, ctx.db, pid, rid)[0]
    payload = _wrap(workbenches.get_payload, ctx.db, pid, rid)
    metrics = workbenches.summarize_workbench_payload(item["workbench"], payload)
    return {
        "summary": f"Analyzed {item['workbench']} record '{item['title']}' (rev {item['revision']}).",
        "record": {k: item.get(k) for k in ("id", "workbench", "title", "revision", "state")},
        "metrics": metrics,
    }


def workbench_save(ctx, args):
    pid = _project(ctx, write=True)
    rid = args.get("record_id")
    data = {}
    if rid:
        prev = _wrap(workbenches.history, ctx.db, pid, rid)[0]
        if args.get("revision") != prev["revision"]:
            raise ToolError("Read the current revision with workbench_get before editing.")
        data.update(prev)
    data.update({k: v for k, v in args.items() if k not in ("record_id",)})
    saved = _wrap(workbenches.save, ctx.db, ctx.user_id, pid, data, rid)
    intelligence.record_activity(
        ctx.db,
        pid,
        category="workbench",
        action="workbench_save",
        status="approved",
        actor_id=ctx.user_id,
        details={"workbench": saved["workbench"], "record_id": saved["id"], "revision": saved["revision"], "title": saved["title"]},
    )
    return {"summary": f"Saved {saved['workbench']} record '{saved['title']}' at revision {saved['revision']}.", "record": saved}


# ---------------------------------------------------------------------------
# Phase 5 — Pandora Project Intelligence Tools
# ---------------------------------------------------------------------------
def memory_search(ctx, args):
    pid = _project(ctx)
    items = _wrap(
        intelligence.list_memory,
        ctx.db,
        pid,
        kind=args.get("kind") or None,
        status=args.get("status") or None,
        query=str(args.get("query") or ""),
    )
    return {
        "summary": f"{len(items)} project scientific memory/claim entry(ies).",
        "total": len(items),
        "items": items[:30],
    }


def memory_save(ctx, args):
    pid = _project(ctx, write=True)
    mid = args.get("memory_id")
    data = {}
    if mid:
        prev = _wrap(intelligence.memory_history, ctx.db, pid, mid)[0]
        if args.get("revision") != prev["revision"]:
            raise ToolError("Read current memory revision with memory_search before editing.")
        data.update(prev)
    data.update({k: v for k, v in args.items() if k != "memory_id"})
    saved = _wrap(intelligence.save_memory, ctx.db, ctx.user_id, pid, data, mid)
    return {
        "summary": f"Saved project {saved['kind']} '{saved['title']}' at revision {saved['revision']}.",
        "item": saved,
    }


def experiment_summarize(ctx, args):
    pid = _project(ctx)
    res = _wrap(intelligence.summarize_experiments, ctx.db, pid, args.get("experiment_id") or None)
    return {"summary": f"Summarized {res['count']} experiment(s).", **res}


def experiments_compare(ctx, args):
    pid = _project(ctx)
    res = _wrap(intelligence.compare_experiments, ctx.db, pid, args.get("record_ids") or [], column=args.get("column", 1))
    return {"summary": f"Compared {len(res['records'])} project records.", **res}


def stats_assist(ctx, args):
    pid = _project(ctx)
    res = _wrap(
        intelligence.statistical_assistant,
        ctx.db,
        pid,
        record_id=str(args.get("record_id") or ""),
        test_type=str(args.get("test_type") or "descriptive"),
        column=args.get("column", 1),
        group_column=args.get("group_column"),
        second_column=args.get("second_column"),
        second_record_id=args.get("second_record_id"),
    )
    return {"summary": res["interpretation"], **res}


def chart_generate(ctx, args):
    pid = _project(ctx)
    res = _wrap(
        intelligence.generate_chart_spec,
        ctx.db,
        pid,
        record_id=str(args.get("record_id") or ""),
        chart_type=str(args.get("chart_type") or "line"),
        x_column=args.get("x_column", 1),
        y_column=args.get("y_column", 2),
        title=args.get("title"),
    )
    out = {"summary": f"Generated {res['chart_type']} figure '{res['title']}' ({res['point_count']} points).", **res}
    try:
        item = artifacts.create(
            ctx.db,
            user_id=ctx.user_id,
            chat_id=ctx.chat_id,
            project_id=pid,
            kind="svg",
            title=res["title"],
            content=res["svg"],
            note="Auto-generated by Pandora Intelligence chart_generate.",
        )
        out["artifact"] = {k: item.get(k) for k in ("uid", "version", "kind", "title")}
        out["_artifact_event"] = artifacts.event_payload(item, action="created", display="panel")
    except Exception:
        pass
    return out


def data_quality_audit(ctx, args):
    pid = _project(ctx)
    res = _wrap(intelligence.audit_data_quality, ctx.db, pid, args.get("record_id") or None)
    return {"summary": f"Data quality score: {res['quality_score']}/100 ({res['issue_count']} issue(s)).", **res}


def contradictions_detect(ctx, args):
    pid = _project(ctx)
    res = _wrap(intelligence.detect_contradictions, ctx.db, pid)
    return {"summary": f"Detected {res['contradiction_count']} contradiction(s) across project findings.", **res}


def reproducibility_check(ctx, args):
    pid = _project(ctx)
    res = _wrap(intelligence.check_reproducibility, ctx.db, pid)
    return {
        "summary": f"Reproducibility score: {res['reproducibility_score']}/100 ({res['passed']}/{res['total']} checks passed).",
        **res,
    }


def intelligence_report(ctx, args):
    pid = _project(ctx)
    res = _wrap(intelligence.build_intelligence_report, ctx.db, pid, title=args.get("title"))
    out = {"summary": f"Built report '{res['title']}' ({len(res['markdown'])} chars).", **res}
    try:
        item = artifacts.create(
            ctx.db,
            user_id=ctx.user_id,
            chat_id=ctx.chat_id,
            project_id=pid,
            kind="markdown",
            title=res["title"],
            content=res["markdown"],
            note="Generated by Pandora Intelligence.",
        )
        out["artifact"] = {k: item.get(k) for k in ("uid", "version", "kind", "title")}
        out["_artifact_event"] = artifacts.event_payload(item, action="created", display="panel")
    except Exception:
        pass
    intelligence.record_activity(
        ctx.db,
        pid,
        category="intelligence",
        action="intelligence_report",
        status="completed",
        actor_id=ctx.user_id,
        details={"title": res["title"], "metrics": res["metrics"]},
    )
    return out


def activity_history(ctx, args):
    pid = _project(ctx)
    events = _wrap(
        intelligence.unified_activity_history,
        ctx.db,
        pid,
        category=args.get("category") or None,
        limit=int(args.get("limit") or 50),
    )
    return {"summary": f"{len(events)} unified project activity/approval event(s).", "events": events}


_WB_ENUM = list(workbenches.WORKBENCHES.keys())
_MEM_ENUM = list(intelligence.MEMORY_KINDS)

INTELLIGENCE_READ_TOOLS = {
    "workbench_list",
    "workbench_get",
    "workbench_analyze",
    "memory_search",
    "experiment_summarize",
    "experiments_compare",
    "stats_assist",
    "chart_generate",
    "data_quality_audit",
    "contradictions_detect",
    "reproducibility_check",
    "intelligence_report",
    "activity_history",
}
INTELLIGENCE_WRITE_TOOLS = {"workbench_save", "memory_save"}
INTELLIGENCE_ALL_TOOLS = INTELLIGENCE_READ_TOOLS | INTELLIGENCE_WRITE_TOOLS

INTELLIGENCE_SPECS = [
    ToolSpec(
        "workbench_list",
        "List saved biological workbench records across Microscopy, Genomics, Transcriptomics, Proteomics, "
        "Metabolomics, Flow Cytometry, Pathology, Chemistry and Ecology in the current project.",
        _schema({"workbench": {"type": "string", "enum": _WB_ENUM}, "query": {"type": "string"}}),
        workbench_list,
        "Workbenches",
    ),
    ToolSpec(
        "workbench_get",
        "Read a biological workbench record and optionally preview its stored annotations, rows or parameters.",
        _schema({"record_id": {"type": "string"}, "revision": {"type": "integer"}, "include_payload": {"type": "boolean"}}, ["record_id"]),
        workbench_get,
        "Workbenches",
    ),
    ToolSpec(
        "workbench_analyze",
        "Compute domain-specific metrics for a saved biological workbench record (channels/ROIs, variants, DE hits, "
        "spectrum peaks, matched compounds, gated populations, Lipinski Ro5, or biodiversity indices).",
        _schema({"record_id": {"type": "string"}}, ["record_id"]),
        workbench_analyze,
        "Workbenches",
    ),
    ToolSpec(
        "workbench_save",
        "Save or revise a biological workbench record in the current project with linked scientific provenance.",
        _schema({
            "record_id": {"type": "string"},
            "revision": {"type": "integer"},
            "workbench": {"type": "string", "enum": _WB_ENUM},
            "title": {"type": "string"},
            "state": {"type": "string", "enum": list(workbenches.STATES)},
            "notes": {"type": "string"},
            "source": {"type": "string"},
            "links": {"type": "array", "items": {"type": "string"}},
            "payload": {"type": "object"},
        }),
        workbench_save,
        "Workbenches",
        mutates=True,
        approval=True,
    ),
    ToolSpec(
        "memory_search",
        "Search persistent project-level scientific memory and evidence-linked scientific claims.",
        _schema({
            "kind": {"type": "string", "enum": _MEM_ENUM},
            "status": {"type": "string", "enum": list(intelligence.MEMORY_STATUSES)},
            "query": {"type": "string"},
        }),
        memory_search,
        "Journal",
    ),
    ToolSpec(
        "memory_save",
        "Save or revise a persistent project-level scientific memory entry or evidence-linked claim.",
        _schema({
            "memory_id": {"type": "string"},
            "revision": {"type": "integer"},
            "kind": {"type": "string", "enum": _MEM_ENUM},
            "title": {"type": "string"},
            "content": {"type": "string"},
            "claim": {"type": "string"},
            "stance": {"type": "string", "enum": list(intelligence.CLAIM_STANCES)},
            "confidence": {"type": "number"},
            "status": {"type": "string", "enum": list(intelligence.MEMORY_STATUSES)},
            "tags": {"type": "array", "items": {"type": "string"}},
            "links": {"type": "array", "items": {"type": "string"}},
        }),
        memory_save,
        "Journal",
        mutates=True,
        approval=True,
    ),
    ToolSpec(
        "experiment_summarize",
        "Automatically summarize one or all experiments in the current project with linked samples, analyses, workbenches and memory.",
        _schema({"experiment_id": {"type": "string"}}),
        experiment_summarize,
        "Journal",
    ),
    ToolSpec(
        "experiments_compare",
        "Compare two or more experiments or saved analyses side-by-side (shared/unique links and Welch t-test / Cohen's d).",
        _schema({"record_ids": {"type": "array", "items": {"type": "string"}}, "column": {"type": "integer", "minimum": 1}}, ["record_ids"]),
        experiments_compare,
        "Journal",
    ),
    ToolSpec(
        "stats_assist",
        "Statistical analysis assistant for saved worksheets or workbench tables: descriptive stats with 95% CI & Shapiro-Wilk, "
        "Welch t-test with Cohen's d, Mann-Whitney U, one-way ANOVA with eta^2, or Pearson/Spearman correlation.",
        _schema({
            "record_id": {"type": "string"},
            "test_type": {"type": "string", "enum": ["descriptive", "ttest", "mannwhitney", "anova", "correlation"]},
            "column": {"type": "string"},
            "group_column": {"type": "string"},
            "second_column": {"type": "string"},
            "second_record_id": {"type": "string"},
        }, ["record_id"]),
        stats_assist,
        "Journal",
    ),
    ToolSpec(
        "chart_generate",
        "Automatically generate a Chart.js + SVG figure artifact from a saved worksheet or biological workbench record.",
        _schema({
            "record_id": {"type": "string"},
            "chart_type": {"type": "string", "enum": ["line", "scatter", "bar", "histogram"]},
            "x_column": {"type": "string"},
            "y_column": {"type": "string"},
            "title": {"type": "string"},
        }, ["record_id"]),
        chart_generate,
        "Journal",
    ),
    ToolSpec(
        "data_quality_audit",
        "Audit saved worksheets and workbench datasets for missingness, mixed types, duplicate rows, IQR outliers, "
        "formula errors, unlinked records and stale provenance revisions.",
        _schema({"record_id": {"type": "string"}}),
        data_quality_audit,
        "Journal",
    ),
    ToolSpec(
        "contradictions_detect",
        "Detect direct claim conflicts, opposite directional findings, and outdated evidence links across the project.",
        _schema({}),
        contradictions_detect,
        "Journal",
    ),
    ToolSpec(
        "reproducibility_check",
        "Evaluate project reproducibility across sample provenance, documentation, revision currency, formula integrity, "
        "sample sizes and workbench calibration (0-100 score).",
        _schema({}),
        reproducibility_check,
        "Journal",
    ),
    ToolSpec(
        "intelligence_report",
        "Generate a comprehensive Markdown research report combining project memory, experiments, claims, contradictions, "
        "data quality, reproducibility checks and workbench findings.",
        _schema({"title": {"type": "string"}}),
        intelligence_report,
        "Journal",
        mutates=True,
    ),
    ToolSpec(
        "activity_history",
        "Inspect the unified chronological project activity and approval history across registry, workbenches, memory and Pandora actions.",
        _schema({"category": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 250}}),
        activity_history,
        "Journal",
    ),
]
