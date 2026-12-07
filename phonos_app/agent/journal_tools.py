"""Copilot tools for the research journal, the evidence log and research reports."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from . import artifacts, journal, library
from .platform_tools import _graph_scope, _scope_project
from .tools import ToolContext, ToolError, ToolSpec, _int, _schema, _text


def _j(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except journal.JournalError as exc:
        raise ToolError(str(exc)) from exc


def journal_add(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args, write=True)
    entry = _j(journal.add_entry, ctx.db, scope, user_id=ctx.user_id, chat_id=ctx.chat_id, kind=args.get("kind"),
               title=args.get("title"), body=args.get("body") or "", status=args.get("status") or "",
               tags=args.get("tags"), refs=args.get("refs"))
    return {"ok": True, "summary": f"Journal {entry['ref']} ({entry['kind']}{', ' + entry['status'] if entry['status'] else ''}): "
                                   f"{entry['title'][:100]}", "entry": entry, "journal_changed": True}


def journal_update(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args, write=True)
    entry = _j(journal.update_entry, ctx.db, scope, args.get("entry"), status=args.get("status"),
               body=args.get("body"), append=args.get("append"), title=args.get("title"), tags=args.get("tags"),
               refs=args.get("refs"))
    return {"ok": True, "summary": f"Updated {entry['ref']} ({entry['status'] or entry['kind']}).", "entry": entry,
            "journal_changed": True}


def journal_list(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args)
    entries = _j(journal.list_entries, ctx.db, scope, kind=_text(args.get("kind"), 20), status=_text(args.get("status"), 20),
                 text=_text(args.get("text"), 120), open_only=bool(args.get("open_only")),
                 limit=_int(args.get("limit"), default=30) or 30)
    return {"ok": True, "summary": f"{len(entries)} journal entr{'y' if len(entries) == 1 else 'ies'}.",
            "entries": entries}


def evidence_add(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args, write=True)
    item = _j(journal.add_evidence, ctx.db, scope, user_id=ctx.user_id, chat_id=ctx.chat_id, claim=args.get("claim"),
              source=args.get("source"), stance=args.get("stance") or "supports",
              source_type=args.get("source_type") or "", quote=args.get("quote") or "",
              confidence=args.get("confidence"), note=args.get("note") or "")
    return {"ok": True, "summary": f"Evidence {item['ref']}: {item['source']} {item['stance']} \"{item['claim'][:80]}\".",
            "evidence": item, "journal_changed": True}


def evidence_list(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args)
    groups = journal.claims(ctx.db, scope, limit=_int(args.get("limit"), default=40) or 40)
    text = _text(args.get("text"), 120).lower()
    if text:
        groups = [g for g in groups if text in g["claim"].lower()
                  or any(text in (i["source"] + " " + i["quote"]).lower() for i in g["items"])]
    return {"ok": True, "summary": f"{len(groups)} claim(s) in the evidence log.",
            "claims": [{"claim": g["claim"], "supports": g["supports"], "refutes": g["refutes"], "mixed": g["mixed"],
                        "items": [{k: i[k] for k in ("ref", "stance", "source", "quote", "confidence")} for i in g["items"][:8]]}
                       for g in groups]}


# ---------------------------------------------------------------------------
# research report
# ---------------------------------------------------------------------------
def _md_cell(text) -> str:
    return " ".join(str(text or "").split()).replace("|", "\\|")[:300]


def build_report(db, scope: str, *, title: str, summary: str = "", methods: str = "", extra: str = "",
                 include_evidence: bool = True) -> tuple[str, list[dict]]:
    """Markdown for a research report from the journal, evidence log and library; ``(markdown, papers)``."""
    entries = journal.list_entries(db, scope, limit=500)
    by_kind: dict[str, list[dict]] = {}
    for entry in entries:
        by_kind.setdefault(entry["kind"], []).append(entry)
    groups = journal.claims(db, scope, limit=200) if include_evidence else []
    out = [f"# {title}", "", f"_Generated {datetime.now(timezone.utc).date().isoformat()} by Phonos Copilot from the "
                             "research journal, evidence log and paper library._", ""]
    if summary:
        out += ["## Summary", "", summary.strip(), ""]
    if by_kind.get("hypothesis"):
        out += ["## Hypotheses", "", "| | Hypothesis | Status | Sources |", "|---|---|---|---|"]
        for e in by_kind["hypothesis"]:
            out.append(f"| {e['ref']} | {_md_cell(e['title'])} | {e['status']} | {_md_cell(', '.join(e['refs']))} |")
        out.append("")
    if groups:
        out += ["## Evidence", ""]
        for g in groups:
            tally = ", ".join(f"{g[s]} {s}" for s in ("supports", "refutes", "mixed") if g[s])
            out.append(f"**{g['claim']}** ({tally or 'context'})")
            out.append("")
            for item in g["items"]:
                conf = f", confidence {item['confidence']:.2f}" if item["confidence"] is not None else ""
                quote = f" — “{_md_cell(item['quote'])}”" if item["quote"] else ""
                out.append(f"- {item['stance']}: [{item['source']}]{conf}{quote}")
            out.append("")
    for kind, heading in (("result", "Results"), ("decision", "Decisions"), ("question", "Open questions"),
                          ("todo", "Next steps")):
        items = by_kind.get(kind) or []
        if kind in ("question", "todo"):
            items = [e for e in items if e["status"] in ("open", "testing", "")]
        if not items:
            continue
        out += [f"## {heading}", ""]
        for e in items:
            body = f" {e['body'].strip()[:600]}" if e["body"] else ""
            refs = f" ({', '.join(e['refs'])})" if e["refs"] else ""
            out.append(f"- **{e['title']}**{refs}.{body}" if not e["title"].endswith(".") else f"- **{e['title']}**{refs}{body}")
        out.append("")
    if methods:
        out += ["## Methods", "", methods.strip(), ""]
    if extra:
        out += [extra.strip(), ""]
    # References: library papers cited anywhere in the report.
    text = "\n".join(out)
    cited = sorted({int(m) for m in re.findall(r"\bP(\d+)(?::\d+)?\b", text)})
    papers = [p for p in (library.get_paper(db, scope, pid) for pid in cited) if p]
    if papers:
        out += ["## References", ""]
        for p in papers:
            who = ", ".join(p["authors"][:3]) + (" et al." if len(p["authors"]) > 3 else "")
            link = f" https://doi.org/{p['doi']}" if p["doi"] else (f" {p['url']}" if p["url"] else "")
            out.append(f"- [{p['cite']}] {who} ({p['year'] or 'n.d.'}). {p['title']}. {p['venue']}.{link}")
        out += ["", "### BibTeX", "", "```bibtex", "\n\n".join(library.bibtex(p) for p in papers), "```", ""]
    return "\n".join(out).rstrip() + "\n", papers


def research_report(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args)
    title = _text(args.get("title"), 160) or "Research report"
    markdown, papers = build_report(ctx.db, scope, title=title, summary=str(args.get("summary") or "")[:8000],
                                    methods=str(args.get("methods") or "")[:8000],
                                    extra=str(args.get("extra") or "")[:20000],
                                    include_evidence=args.get("include_evidence", True) is not False)
    try:
        item = artifacts.create(ctx.db, user_id=ctx.user_id, chat_id=ctx.chat_id, project_id=_scope_project(ctx),
                                kind="markdown", title=title, content=markdown,
                                note="Built from the research journal, evidence log and paper library.")
    except artifacts.ArtifactError as exc:
        raise ToolError(str(exc)) from exc
    return {"ok": True,
            "summary": f"Report \"{title}\" created as artifact {item['uid']} ({len(markdown)} characters, "
                       f"{len(papers)} references with BibTeX); it is open beside the chat.",
            "artifact": {k: item.get(k) for k in ("uid", "version", "kind", "title")},
            "_artifact_event": artifacts.event_payload(item, action="created", display="panel")}


_SCOPE_NOTE = "Shared by every chat in the project."
JOURNAL_SPECS = [
    ToolSpec("journal_add",
             "Record a hypothesis, open question, decision, result, to-do or note in the project's research journal "
             "so later turns and other chats build on it. " + _SCOPE_NOTE + " Hypotheses, questions and to-dos start "
             "open. Put sources in refs (P12:3, PMID:…, job:…).",
             _schema({"kind": {"type": "string", "enum": list(journal.KINDS)}, "title": {"type": "string"},
                      "body": {"type": "string"}, "status": {"type": "string", "enum": list(journal.STATUSES)},
                      "tags": {"type": "array", "items": {"type": "string"}},
                      "refs": {"type": "array", "items": {"type": "string"}}}, ["kind", "title"]),
             journal_add, "Journal", mutates=True),
    ToolSpec("journal_update",
             "Update a journal entry (J12): set its status (e.g. a hypothesis → supported/refuted, a to-do → done), "
             "append findings, change the text, add tags or sources.",
             _schema({"entry": {"type": "string"}, "status": {"type": "string", "enum": list(journal.STATUSES)},
                      "append": {"type": "string"}, "body": {"type": "string"}, "title": {"type": "string"},
                      "tags": {"type": "array", "items": {"type": "string"}},
                      "refs": {"type": "array", "items": {"type": "string"}}}, ["entry"]),
             journal_update, "Journal", mutates=True),
    ToolSpec("journal_list",
             "List journal entries, newest first: filter by kind, status, text, or open_only=true for what is still "
             "open.",
             _schema({"kind": {"type": "string", "enum": list(journal.KINDS)},
                      "status": {"type": "string", "enum": list(journal.STATUSES)}, "text": {"type": "string"},
                      "open_only": {"type": "boolean"}, "limit": {"type": "integer"}}),
             journal_list, "Journal"),
    ToolSpec("evidence_add",
             "Log a piece of evidence for or against a claim, with its source (P12:3, PMID:…, doi:…, job:<id>, an "
             "accession), an exact quote or number where there is one, and a confidence (0-1). Use the same wording "
             "for the same claim so items group together.",
             _schema({"claim": {"type": "string"}, "source": {"type": "string"},
                      "stance": {"type": "string", "enum": list(journal.STANCES)},
                      "source_type": {"type": "string", "enum": list(journal.SOURCE_TYPES)},
                      "quote": {"type": "string"}, "confidence": {"type": "number"}, "note": {"type": "string"}},
                     ["claim", "source"]),
             evidence_add, "Journal", mutates=True),
    ToolSpec("evidence_list", "The evidence log grouped by claim, with how many sources support or refute each.",
             _schema({"text": {"type": "string"}, "limit": {"type": "integer"}}), evidence_list, "Journal"),
    ToolSpec("research_report",
             "Write a research report from the journal, the evidence log and the cited library papers (hypotheses "
             "with status, evidence by claim, results, decisions, open questions, next steps, references with "
             "BibTeX) as a markdown artifact beside the chat. Pass your own summary (and methods) to lead it.",
             _schema({"title": {"type": "string"}, "summary": {"type": "string"}, "methods": {"type": "string"},
                      "extra": {"type": "string", "description": "Further markdown sections to include"},
                      "include_evidence": {"type": "boolean"}}, ["title"]),
             research_report, "Journal", mutates=True),
]
