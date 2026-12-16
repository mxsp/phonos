"""Pandora tools for scientific literature and the paper library.

Remote search and metadata (``paper_search``, ``paper_details``, ``citation_graph``)
use arXiv, Europe PMC (journals and bioRxiv/medRxiv preprints), OpenAlex and
Crossref.  ``library_add`` saves papers with their open-access full text into the
project's library, where ``library_search`` finds passages to quote with citation
handles ``[P<paper>:<passage>]``.  Saved papers also appear as ``Paper`` nodes in
the project's knowledge graph, linked by ``CITES`` edges when the citation graph
is explored.
"""

from __future__ import annotations

import re

from . import graph, library, literature
from .platform_tools import _graph_scope
from .tools import ToolContext, ToolError, ToolSpec, _int, _schema, _text

MAX_ADD = 10


def _lit(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except literature.LiteratureError as exc:
        raise ToolError(str(exc)) from exc


def _lib(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except library.LibraryError as exc:
        raise ToolError(str(exc)) from exc


def _brief(record: dict, *, abstract_chars: int = 400) -> dict:
    authors = record.get("authors") or []
    return {
        "id": record.get("id"), "title": record.get("title"),
        "authors": (", ".join(authors[:3]) + (" et al." if len(authors) > 3 else "")),
        "year": record.get("year"), "venue": record.get("venue"), "doi": record.get("doi") or None,
        "cited_by": record.get("cited_by"), "open_access": bool(record.get("open_access")),
        "source": record.get("source"),
        "abstract": (record.get("abstract") or "")[:abstract_chars] + ("…" if len(record.get("abstract") or "") > abstract_chars else ""),
    }


def _graph_node(paper_key: str, record: dict) -> dict:
    authors = record.get("authors") or []
    return {"key": "paper:" + paper_key[:190], "label": "Paper", "name": (record.get("title") or paper_key)[:200],
            "props": {"year": record.get("year"), "doi": record.get("doi") or None,
                      "first_author": authors[0] if authors else None, "venue": record.get("venue") or None}}


def _year(value):
    return _int(value, default=None)


# ---------------------------------------------------------------------------
# remote search
# ---------------------------------------------------------------------------
def paper_search(ctx: ToolContext, args: dict) -> dict:
    query = _text(args.get("query"), 400)
    if not query:
        raise ToolError("Pass a query.")
    sources = args.get("sources") or None
    if isinstance(sources, str):
        sources = [s.strip() for s in sources.split(",") if s.strip()]
    limit = max(1, min(_int(args.get("limit"), default=10) or 10, 25))
    data = literature.search(query, sources=sources, limit=limit, sort=str(args.get("sort") or "relevance"),
                             year_from=_year(args.get("year_from")), year_to=_year(args.get("year_to")))
    rows = [_brief(r) for r in data["results"]]
    saved: set[str] = set()
    if rows and not getattr(ctx.db, "_guarded", False):
        scope = _graph_scope(ctx, args)
        saved = {p["key"] for p in library.list_papers(ctx.db, scope, limit=500)}
    for row, record in zip(rows, data["results"]):
        row["in_library"] = literature.paper_key(record) in saved
    summary = f"{len(rows)} papers for \"{query}\" from {', '.join(data['sources'])}."
    if data["errors"]:
        summary += " Unavailable: " + "; ".join(f"{k} ({v[:80]})" for k, v in data["errors"].items())
    return {"ok": bool(rows) or not data["errors"], "summary": summary, "results": rows,
            "errors": data["errors"],
            "hint": "Save the relevant ones with library_add(ids=[...]) to read and cite their full text."}


def paper_details(ctx: ToolContext, args: dict) -> dict:
    record = _lit(literature.get, str(args.get("id") or ""))
    out = _brief(record, abstract_chars=4000)
    out.update({"authors_all": (record.get("authors") or [])[:40], "url": record.get("url"),
                "pdf_url": record.get("pdf_url") or None, "ids": record.get("ids"),
                "concepts": record.get("concepts") or record.get("categories") or [],
                "references": len(record.get("referenced_works") or [])})
    if not getattr(ctx.db, "_guarded", False):
        saved = library.get_paper(ctx.db, _graph_scope(ctx, args), literature.paper_key(record))
        out["in_library"] = bool(saved)
    else:
        out["in_library"] = False
    return {"ok": True, "summary": f"{record['title']} ({record.get('year') or 'n.d.'}).", "paper": out}


def citation_graph(ctx: ToolContext, args: dict) -> dict:
    kind, value = _lit(literature.parse_id, str(args.get("id") or ""))
    if kind == "arxiv":
        # OpenAlex knows arXiv papers by DOI (10.48550/arXiv.<id>).
        kind, value = "doi", f"10.48550/arxiv.{value}"
    direction = "cited_by" if args.get("direction") == "cited_by" else "references"
    limit = max(1, min(_int(args.get("limit"), default=20) or 20, 50))
    paper, related = _lit(literature.citations, kind, value, direction=direction, limit=limit)
    result = {"ok": True, "paper": _brief(paper, abstract_chars=0), "direction": direction,
              "papers": [_brief(r, abstract_chars=200) for r in related]}
    summary = (f"{len(related)} works {'citing' if direction == 'cited_by' else 'cited by'} "
               f"\"{(paper.get('title') or '')[:80]}\".")
    if args.get("add_to_graph"):
        scope = _graph_scope(ctx, args, write=True)
        center = _graph_node(literature.paper_key(paper), paper)
        nodes = [center] + [_graph_node(literature.paper_key(r), r) for r in related]
        edges = [{"src": center["key"] if direction == "references" else node["key"],
                  "dst": node["key"] if direction == "references" else center["key"], "rel": "CITES",
                  "evidence": "OpenAlex"}
                 for node in nodes[1:]]
        try:
            stats = graph.upsert(ctx.db, scope, nodes, edges, source="literature", chat_id=ctx.chat_id)
            summary += f" Added to the graph ({stats.get('nodes_created', 0)} new papers)."
            result["graph_changed"] = True
        except graph.GraphError as exc:
            summary += f" Not added to the graph: {exc}"
    result["summary"] = summary
    return result


# ---------------------------------------------------------------------------
# library
# ---------------------------------------------------------------------------
def library_add(ctx: ToolContext, args: dict) -> dict:
    ids = args.get("ids") or ([args["id"]] if args.get("id") else [])
    if isinstance(ids, str):
        ids = [i.strip() for i in ids.split(",") if i.strip()]
    ids = [str(i) for i in ids][:MAX_ADD]
    if not ids:
        raise ToolError("Pass ids: paper ids from paper_search (arxiv:…, doi:…, pmid:…, pmcid:…, openalex:W…).")
    scope = _graph_scope(ctx, args, write=True)
    want_text = args.get("full_text", True) is not False
    tags = args.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",")]
    added, failed, nodes = [], [], []
    for identifier in ids:
        if ctx.extras.get("should_stop") and ctx.extras["should_stop"]():
            break
        try:
            record = literature.get(identifier)
        except literature.LiteratureError as exc:
            failed.append({"id": identifier, "error": str(exc)[:200]})
            continue
        sections, how = ([], "")
        if want_text:
            sections, how = literature.full_text(record)
        try:
            paper = library.add_paper(ctx.db, scope, record, sections=sections or None,
                                      full_text_how=how if sections else "", user_id=ctx.user_id,
                                      chat_id=ctx.chat_id, tags=tags, notes=_text(args.get("notes"), 2000))
        except library.LibraryError as exc:
            failed.append({"id": identifier, "error": str(exc)})
            continue
        added.append({"cite": paper["cite"], "title": paper["title"][:160], "year": paper["year"],
                      "full_text": paper["full_text"], "passages": paper["chunks"],
                      **({"no_full_text": how[:200]} if want_text and not sections else {})})
        nodes.append(_graph_node(paper["key"], record))
    result = {"ok": bool(added), "added": added, "failed": failed}
    if nodes:
        try:
            graph.upsert(ctx.db, scope, nodes, [], source="literature", chat_id=ctx.chat_id)
            result["graph_changed"] = True
        except graph.GraphError:
            pass
    full = sum(1 for a in added if a["full_text"])
    result["summary"] = (f"Saved {len(added)} paper(s) to the library ({full} with full text, the rest abstract only)."
                         + (f" {len(failed)} failed." if failed else ""))
    if added:
        result["hint"] = "Find passages with library_search; cite them as [P<paper>:<passage>]."
    return result


def library_search(ctx: ToolContext, args: dict) -> dict:
    query = _text(args.get("query"), 400)
    if not query:
        raise ToolError("Pass a query.")
    scope = _graph_scope(ctx, args)
    paper_ids = None
    if args.get("papers"):
        refs = args["papers"] if isinstance(args["papers"], list) else str(args["papers"]).split(",")
        paper_ids = []
        for ref in refs:
            paper = library.get_paper(ctx.db, scope, str(ref).strip())
            if paper:
                paper_ids.append(paper["id"])
        if not paper_ids:
            raise ToolError("None of those papers is in the library.")
    hits = library.search(ctx.db, scope, query, limit=_int(args.get("limit"), default=8) or 8, paper_ids=paper_ids)
    total = library.count(ctx.db, scope)
    if not total:
        return {"ok": True, "summary": "The library is empty. Find papers with paper_search and save them with "
                                       "library_add.", "passages": []}
    return {"ok": True, "summary": f"{len(hits)} passages from {len({h['paper_id'] for h in hits})} of {total} papers.",
            "passages": [{k: h[k] for k in ("cite", "title", "year", "first_author", "section", "page", "text")}
                         for h in hits],
            "mode": "hybrid" if library.embeddings_enabled() else "keyword"}


def library_list(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args)
    papers = library.list_papers(ctx.db, scope, text=_text(args.get("text"), 200), tag=_text(args.get("tag"), 40),
                                 limit=_int(args.get("limit"), default=30) or 30)
    total = library.count(ctx.db, scope)
    return {"ok": True, "summary": f"{len(papers)} of {total} papers in the library.",
            "papers": [{k: p[k] for k in ("cite", "title", "authors", "year", "venue", "doi", "full_text", "chunks", "tags")}
                       | {"authors": ", ".join(p["authors"][:3]) + (" et al." if len(p["authors"]) > 3 else "")}
                       for p in papers]}


def library_read(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args)
    data = _lib(library.read_passages, ctx.db, scope, str(args.get("paper") or ""),
                start=_int(args.get("start"), default=1) or 1, count_=_int(args.get("count"), default=8) or 8,
                section=_text(args.get("section"), 120))
    paper = data["paper"]
    return {"ok": True,
            "summary": f"{len(data['passages'])} passages of \"{paper['title'][:100]}\" ({paper['chunks']} in all).",
            "paper": {k: paper[k] for k in ("cite", "title", "authors", "year", "venue", "doi", "url", "full_text",
                                            "notes")},
            "abstract": paper["abstract"][:3000] if (_int(args.get("start"), default=1) or 1) <= 1 else None,
            "outline": data["outline"], "passages": data["passages"]}


def library_update(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args, write=True)
    tags = args.get("tags")
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",")]
    paper = _lib(library.update_paper, ctx.db, scope, str(args.get("paper") or ""), tags=tags,
                 notes=args.get("notes") if args.get("notes") is not None else None)
    return {"ok": True, "summary": f"Updated {paper['cite']}.", "paper": {k: paper[k] for k in ("cite", "title", "tags", "notes")}}


def library_remove(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args, write=True)
    paper = _lib(library.remove_paper, ctx.db, scope, str(args.get("paper") or ""))
    return {"ok": True, "summary": f"Removed \"{paper['title'][:100]}\" from the library."}


def library_cite(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args)
    refs = args.get("papers") or []
    if isinstance(refs, str):
        refs = [r.strip() for r in refs.split(",") if r.strip()]
    papers = []
    for ref in refs[:200] if refs else []:
        ref = str(ref).strip()
        handle = re.match(r"^(P\d+)(?::\d+)?$", ref, re.I)
        paper = library.get_paper(ctx.db, scope, handle.group(1) if handle else ref)
        if paper:
            papers.append(paper)
    if not refs:
        papers = [library.get_paper(ctx.db, scope, p["id"]) for p in library.list_papers(ctx.db, scope, limit=200)]
    if not papers:
        raise ToolError("No matching papers in the library.")
    style = args.get("style") or "bibtex"
    if style == "bibtex":
        text = "\n\n".join(library.bibtex(p) for p in papers)
    else:
        lines = []
        for p in papers:
            authors = p["authors"]
            who = ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else "")
            lines.append(f"[{p['cite']}] {who} ({p['year'] or 'n.d.'}). {p['title']}. {p['venue']}."
                         + (f" https://doi.org/{p['doi']}" if p["doi"] else (f" {p['url']}" if p["url"] else "")))
        text = "\n".join(lines)
    return {"ok": True, "summary": f"{len(papers)} references ({style}).", "text": text}


_SOURCES = {"type": "array", "items": {"type": "string", "enum": list(literature.SOURCES)},
            "description": "arxiv (physics, CS, q-bio, maths), europepmc (biomedical journals incl. PubMed/PMC), "
                           "preprints (bioRxiv, medRxiv and other preprints via Europe PMC), openalex (all fields, "
                           "citation counts). Default: arxiv, europepmc, openalex."}

LITERATURE_SPECS = [
    ToolSpec("paper_search",
             "Search scientific literature across arXiv, Europe PMC (journals, bioRxiv/medRxiv preprints) and OpenAlex "
             "in one call; results are de-duplicated and show which are already in the library. Use specific terms "
             "(method, target, organism); for recent work sort=date.",
             _schema({"query": {"type": "string"}, "sources": _SOURCES, "limit": {"type": "integer"},
                      "sort": {"type": "string", "enum": ["relevance", "date", "cited"]},
                      "year_from": {"type": "integer"}, "year_to": {"type": "integer"}}, ["query"]),
             paper_search, "Literature", network=True),
    ToolSpec("paper_details",
             "Full metadata and abstract of one paper by id (arxiv:<id>, doi:<doi>, pmid:<n>, pmcid:PMC<n>, "
             "openalex:W<n>).",
             _schema({"id": {"type": "string"}}, ["id"]), paper_details, "Literature", network=True),
    ToolSpec("citation_graph",
             "The papers a paper cites (direction=references) or the papers citing it (direction=cited_by, most cited "
             "first), from OpenAlex. add_to_graph=true stores them as Paper nodes with CITES edges in the knowledge "
             "graph.",
             _schema({"id": {"type": "string"}, "direction": {"type": "string", "enum": ["references", "cited_by"]},
                      "limit": {"type": "integer"}, "add_to_graph": {"type": "boolean"}}, ["id"]),
             citation_graph, "Literature", network=True),
    ToolSpec("library_add",
             "Save papers to the project's paper library with their open-access full text (arXiv HTML/PDF, Europe PMC "
             "full text, open PDFs; abstract only when none is available), so they can be searched and cited later "
             "and in other chats. Up to 10 ids per call.",
             _schema({"ids": {"type": "array", "items": {"type": "string"}}, "full_text": {"type": "boolean"},
                      "tags": {"type": "array", "items": {"type": "string"}}, "notes": {"type": "string"}}, ["ids"]),
             library_add, "Literature", network=True, mutates=True),
    ToolSpec("library_search",
             "Search the text of the papers saved in the library and return the best passages with citation handles "
             "[P<paper>:<passage>]. Use before answering from saved literature; quote the handle next to each claim.",
             _schema({"query": {"type": "string"}, "limit": {"type": "integer"},
                      "papers": {"type": "array", "items": {"type": "string"},
                                 "description": "Limit to these papers (P12, doi:…)"}}, ["query"]),
             library_search, "Literature"),
    ToolSpec("library_list", "List the papers in the library (filter by text in title/authors/abstract or by tag).",
             _schema({"text": {"type": "string"}, "tag": {"type": "string"}, "limit": {"type": "integer"}}),
             library_list, "Literature"),
    ToolSpec("library_read",
             "Read a saved paper passage by passage: its outline (sections) and passages from start, or one section "
             "by name (e.g. section='Methods').",
             _schema({"paper": {"type": "string", "description": "P12 or a paper key"}, "start": {"type": "integer"},
                      "count": {"type": "integer"}, "section": {"type": "string"}}, ["paper"]),
             library_read, "Literature"),
    ToolSpec("library_update", "Set a saved paper's tags or notes.",
             _schema({"paper": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}},
                      "notes": {"type": "string"}}, ["paper"]),
             library_update, "Literature", mutates=True),
    ToolSpec("library_remove", "Remove a paper from the library. Only when the user asks.",
             _schema({"paper": {"type": "string"}}, ["paper"]), library_remove, "Literature", mutates=True),
    ToolSpec("library_cite",
             "References for saved papers: style=bibtex (default) or text. Without papers, the whole library.",
             _schema({"papers": {"type": "array", "items": {"type": "string"}},
                      "style": {"type": "string", "enum": ["bibtex", "text"]}}),
             library_cite, "Literature"),
]
