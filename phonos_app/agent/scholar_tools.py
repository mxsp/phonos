"""Pandora tools for scholarly search and literature mapping.

Beyond ``paper_search`` (one query, three sources): filtered search that combines OpenAlex, Europe PMC,
Semantic Scholar, Crossref and arXiv with real filters (years, type, open access, minimum citations, author,
venue, title-only, exclusions); ``scholar_lookup`` to check that a citation exists and resolve it; author and
venue profiles; related work; multi-hop citation snowballing ranked by how many seed papers a candidate is
linked to; a topic timeline; and ``scholar_review``, which keeps the search log and the include/exclude
decisions of a systematic or scoping review in the project workspace and reports PRISMA-style counts.

All requests go through ``websearch`` (public hosts only) to fixed APIs.  Results use the record shape of
``literature.py`` so that ``library_add`` accepts any id shown here.  Calls run in worker threads so that a
snowball of thirty requests never freezes the server.
"""

from __future__ import annotations

import difflib
import json
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from . import concurrency, library, literature, websearch, workspace
from .literature_tools import _brief
from .platform_tools import _graph_scope
from .tools import ToolContext, ToolError, ToolSpec, _int, _schema, _text

OPENALEX = literature.OPENALEX_API
S2 = "https://api.semanticscholar.org/graph/v1"
CROSSREF = literature.CROSSREF_API
CORE = "https://api.core.ac.uk/v3"
SOURCES = ("openalex", "europepmc", "s2", "crossref", "arxiv", "core")
DEFAULT_SOURCES = ("openalex", "europepmc", "s2")
TYPES = ("article", "review", "preprint", "book", "book-chapter", "dataset", "dissertation", "letter", "editorial")
SOURCE_NOTE = ("openalex (all fields, citation counts, native filters), europepmc (biomedicine incl. PubMed, PMC, "
               "preprints), s2 (Semantic Scholar: filters, one-sentence summaries), crossref (DOI metadata), arxiv "
               "(physics, maths, CS, q-bio), core (open-access papers and theses from repositories).")
NODE_SEARCH, NODE_NET = "pack:scholar.search", "pack:scholar.network"
THIS_YEAR = date.today().year


def _guard(fn, *a, **k):
    try:
        return fn(*a, **k)
    except literature.LiteratureError as exc:
        raise ToolError(str(exc), kind="unavailable") from exc


def _get_json(url: str) -> dict:
    return literature._json(url)


# ---------------------------------------------------------------------------
# record mappers (all give literature's record shape)
# ---------------------------------------------------------------------------
def _oa_record(work: dict) -> dict:
    record = literature._openalex_record(work)
    record["type"] = work.get("type") or ""
    record["related"] = [str(r).rsplit("/", 1)[-1] for r in (work.get("related_works") or [])][:25]
    return record


def _s2_record(item: dict) -> dict:
    ext = item.get("externalIds") or {}
    pdf = (item.get("openAccessPdf") or {}).get("url") or ""
    types = item.get("publicationTypes") or []
    kind = "review" if "Review" in types else ("article" if "JournalArticle" in types else (types[0].lower() if types else ""))
    record = literature._record(
        source="s2", title=literature._clean(item.get("title")),
        authors=[a.get("name") for a in item.get("authors") or [] if a.get("name")], year=item.get("year"),
        venue=literature._clean(item.get("venue")), doi=str(ext.get("DOI") or "").lower(),
        abstract=literature._clean(item.get("abstract")), url=item.get("url") or "", pdf_url=pdf,
        open_access=bool(item.get("isOpenAccess") or pdf), cited_by=item.get("citationCount"),
        ids={"arxiv": ext.get("ArXiv"), "pmid": ext.get("PubMed"),
             "pmcid": ("PMC" + str(ext["PubMedCentral"])) if ext.get("PubMedCentral") else None})
    record["type"] = kind
    record["s2_id"] = item.get("paperId")
    tldr = (item.get("tldr") or {}).get("text")
    if tldr:
        record["tldr"] = tldr
    return record


def _crossref_record(item: dict) -> dict:
    authors = [" ".join(p for p in (a.get("given"), a.get("family")) if p) for a in item.get("author") or []]
    issued = ((item.get("issued") or {}).get("date-parts") or [[None]])[0]
    pdf = next((link.get("URL") for link in item.get("link") or [] if "pdf" in str(link.get("content-type") or "")), "")
    record = literature._record(
        source="crossref", title=literature._clean((item.get("title") or [""])[0]), authors=authors,
        year=issued[0] if issued else None, venue=literature._clean((item.get("container-title") or [""])[0]),
        doi=str(item.get("DOI") or "").lower(), abstract=literature._clean(item.get("abstract")),
        url=item.get("URL") or "", pdf_url=pdf or "", cited_by=item.get("is-referenced-by-count"))
    kind = str(item.get("type") or "")
    record["type"] = {"journal-article": "article", "proceedings-article": "article", "posted-content": "preprint",
                      "book-chapter": "book-chapter", "dissertation": "dissertation", "dataset": "dataset"}.get(kind, kind)
    return record


# ---------------------------------------------------------------------------
# per-source search with native filters
# ---------------------------------------------------------------------------
def _first_id(url: str, prefix: str) -> tuple[str, str]:
    rows = _get_json(url).get("results") or []
    if not rows:
        return "", ""
    return str(rows[0].get("id") or "").rsplit("/", 1)[-1], str(rows[0].get("display_name") or "")


def _search_openalex(q: str, f: dict) -> tuple[list[dict], dict]:
    filters, resolved = [], {}
    if f.get("year_from"):
        filters.append(f"from_publication_date:{f['year_from']}-01-01")
    if f.get("year_to"):
        filters.append(f"to_publication_date:{f['year_to']}-12-31")
    if f.get("types"):
        filters.append("type:" + "|".join(f["types"]))
    if f.get("open_access"):
        filters.append("is_oa:true")
    if f.get("min_citations"):
        filters.append(f"cited_by_count:>{int(f['min_citations']) - 1}")
    if f.get("author"):
        wid, name = _first_id(f"{OPENALEX}/authors?" + urllib.parse.urlencode({"search": f["author"], "per_page": "1"}), "A")
        if wid:
            filters.append(f"authorships.author.id:{wid}")
            resolved["author"] = f"{name} ({wid})"
    if f.get("venue"):
        sid, name = _first_id(f"{OPENALEX}/sources?" + urllib.parse.urlencode({"search": f["venue"], "per_page": "1"}), "S")
        if sid:
            filters.append(f"primary_location.source.id:{sid}")
            resolved["venue"] = f"{name} ({sid})"
    params = {"per_page": str(f["fetch"])}
    if f.get("title_only"):
        filters.append("title.search:" + re.sub(r"[,|]", " ", q))
    else:
        params["search"] = q
    if filters:
        params["filter"] = ",".join(filters)
    sort = {"date": "publication_date:desc", "cited": "cited_by_count:desc"}.get(f.get("sort"))
    if sort:
        params["sort"] = sort
    data = _get_json(f"{OPENALEX}/works?" + urllib.parse.urlencode(params, safe=":,|><"))
    return [_oa_record(w) for w in data.get("results") or []], resolved


def _search_epmc(q: str, f: dict) -> tuple[list[dict], dict]:
    query = f'TITLE:"{q}"' if f.get("title_only") else q
    extra = []
    if f.get("author"):
        extra.append(f'AUTH:"{f["author"]}"')
    if f.get("venue"):
        extra.append(f'JOURNAL:"{f["venue"]}"')
    if f.get("open_access"):
        extra.append("OPEN_ACCESS:y")
    if f.get("min_citations"):
        extra.append(f"CITED:[{int(f['min_citations'])} TO *]")
    types = f.get("types") or []
    if types and "preprint" in types and len(types) == 1:
        extra.append("SRC:PPR")
    elif types and "review" in types and len(types) == 1:
        extra.append('PUB_TYPE:"Review"')
    if extra:
        query = f"({query}) AND " + " AND ".join(extra)
    sort = f.get("sort") if f.get("sort") in ("date", "cited") else "relevance"
    rows = literature.europepmc_search(query, f["fetch"], sort=sort, year_from=f.get("year_from"), year_to=f.get("year_to"))
    for row in rows:
        row.setdefault("type", "preprint" if row.get("source") == "preprints" else "article")
    return rows, {}


def _search_s2(q: str, f: dict) -> tuple[list[dict], dict]:
    fields = "title,year,authors,venue,externalIds,abstract,citationCount,isOpenAccess,openAccessPdf,publicationTypes,tldr,url"
    params = {"query": q, "limit": str(min(f["fetch"], 100)), "fields": fields}
    if f.get("year_from") or f.get("year_to"):
        params["year"] = f"{f.get('year_from') or ''}-{f.get('year_to') or ''}"
    if f.get("min_citations"):
        params["minCitationCount"] = str(int(f["min_citations"]))
    if f.get("venue"):
        params["venue"] = f["venue"]
    url = f"{S2}/paper/search?" + urllib.parse.urlencode(params)
    if f.get("open_access"):
        url += "&openAccessPdf"
    if f.get("types") and "review" in f["types"] and len(f["types"]) == 1:
        url += "&publicationTypes=Review"
    return [_s2_record(item) for item in _get_json(url).get("data") or []], {}


def _search_crossref(q: str, f: dict) -> tuple[list[dict], dict]:
    parts = []
    if f.get("year_from"):
        parts.append(f"from-pub-date:{f['year_from']}")
    if f.get("year_to"):
        parts.append(f"until-pub-date:{f['year_to']}")
    mapped = {"article": "journal-article", "preprint": "posted-content", "book-chapter": "book-chapter",
              "dataset": "dataset", "dissertation": "dissertation"}
    parts += [f"type:{mapped[t]}" for t in (f.get("types") or []) if t in mapped][:1]
    params = {"query.title" if f.get("title_only") else "query.bibliographic": q, "rows": str(min(f["fetch"], 100)),
              "select": "DOI,title,author,issued,container-title,is-referenced-by-count,type,URL,abstract,link"}
    if f.get("author"):
        params["query.author"] = f["author"]
    if f.get("venue"):
        params["query.container-title"] = f["venue"]
    if parts:
        params["filter"] = ",".join(parts)
    if f.get("sort") == "cited":
        params["sort"], params["order"] = "is-referenced-by-count", "desc"
    elif f.get("sort") == "date":
        params["sort"], params["order"] = "issued", "desc"
    data = _get_json(f"{CROSSREF}/works?" + urllib.parse.urlencode(params))
    return [_crossref_record(i) for i in (data.get("message") or {}).get("items") or []], {}


def _search_arxiv(q: str, f: dict) -> tuple[list[dict], dict]:
    words = [w for w in re.findall(r"[\w\-]+", q) if len(w) > 1][:10]
    field = "ti" if f.get("title_only") else "all"
    terms = [f"{field}:{w}" for w in words]
    if f.get("author"):
        terms.append("au:" + re.sub(r"\s+", "_", f["author"].strip()))
    rows = literature.arxiv_search(" AND ".join(terms) or f"all:{q}", f["fetch"],
                                   sort="date" if f.get("sort") == "date" else "relevance")
    for row in rows:
        row["type"] = "preprint"
    return rows, {}


def _search_core(q: str, f: dict) -> tuple[list[dict], dict]:
    def phrase(value: str) -> str:
        return '"' + re.sub(r'["\\]', " ", value).strip() + '"'

    parts = [f"title:{phrase(q)}" if f.get("title_only") else f"({q})"]
    if f.get("year_from"):
        parts.append(f"yearPublished>={f['year_from']}")
    if f.get("year_to"):
        parts.append(f"yearPublished<={f['year_to']}")
    if f.get("author"):
        parts.append(f"authors:{phrase(f['author'])}")
    data = _get_json(f"{CORE}/search/works?" + urllib.parse.urlencode({"q": " AND ".join(parts), "limit": str(min(f["fetch"], 50))}))
    rows = []
    for item in data.get("results") or []:
        kind = str(item.get("documentType") or "").lower()
        record = literature._record(
            source="core", title=literature._clean(item.get("title")),
            authors=[a.get("name") for a in item.get("authors") or [] if a.get("name")], year=item.get("yearPublished"),
            venue=literature._clean(((item.get("journals") or [{}])[0] or {}).get("title") or item.get("publisher")),
            doi=str(item.get("doi") or "").lower(), abstract=literature._clean(item.get("abstract")),
            url=f"https://core.ac.uk/works/{item.get('id')}", pdf_url=item.get("downloadUrl") or "",
            open_access=bool(item.get("downloadUrl")), cited_by=item.get("citationCount") or None,
            ids={"arxiv": item.get("arxivId"), "pmid": item.get("pubmedId")})
        record["type"] = {"thesis": "dissertation", "research": "article"}.get(kind, "")
        rows.append(record)
    return rows, {}


_RUNNERS = {"openalex": _search_openalex, "europepmc": _search_epmc, "s2": _search_s2, "crossref": _search_crossref,
            "arxiv": _search_arxiv, "core": _search_core}


def _passes(record: dict, f: dict) -> str:
    """Why a record fails the filters (``""`` = it passes). Filters a source could not apply natively are applied here."""
    year = record.get("year")
    if f.get("year_from") and year and year < f["year_from"]:
        return "year"
    if f.get("year_to") and year and year > f["year_to"]:
        return "year"
    if f.get("min_citations") and record.get("cited_by") is not None and record["cited_by"] < f["min_citations"]:
        return "citations"
    if f.get("open_access") and not record.get("open_access"):
        return "open access"
    kinds = f.get("types") or []
    if kinds and record.get("type") and record["type"] not in kinds:
        return "type"
    text = f"{record.get('title', '')} {record.get('abstract', '')}".lower()
    if any(term in text for term in f.get("exclude") or []):
        return "excluded term"
    return ""


def _rank(records: list[dict], sort: str) -> list[dict]:
    if sort == "date":
        return sorted(records, key=lambda r: (r.get("published") or str(r.get("year") or 0)), reverse=True)
    if sort == "cited":
        return sorted(records, key=lambda r: r.get("cited_by") or 0, reverse=True)
    if sort == "per_year":
        return sorted(records, key=lambda r: (r.get("cited_by") or 0) / max(1, THIS_YEAR - (r.get("year") or THIS_YEAR) + 1),
                      reverse=True)
    return records


def search_records(query: str, sources: list[str], f: dict) -> dict:
    """Run the sources side by side (threads) and merge duplicates; blocking, call it through ``offload``."""
    f = {**f, "fetch": min(60, max(f.get("limit", 15) * 2, 20))}
    found: dict[str, tuple[list[dict], dict]] = {}
    errors: dict[str, str] = {}

    def run(source: str):
        try:
            found[source] = _RUNNERS[source](query, f)
        except (literature.LiteratureError, ToolError) as exc:
            errors[source] = str(exc)[:160]

    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        list(pool.map(run, sources))
    resolved: dict = {}
    lists = []
    for source in sources:
        if source in found:
            rows, info = found[source]
            resolved.update(info)
            lists.append(rows)
    merged: dict[str, dict] = {}
    order: list[str] = []
    for rank in range(max((len(rows) for rows in lists), default=0)):
        for rows in lists:
            if rank < len(rows):
                row = rows[rank]
                key = literature.paper_key(row)
                if key in merged:
                    literature._merge(merged[key], row)
                    for extra in ("tldr", "type", "related", "s2_id"):
                        if row.get(extra) and not merged[key].get(extra):
                            merged[key][extra] = row[extra]
                else:
                    merged[key] = row
                    order.append(key)
    kept, dropped = [], {}
    for key in order:
        row = merged[key]
        why = _passes(row, f)
        if why:
            dropped[why] = dropped.get(why, 0) + 1
        else:
            kept.append(row)
    return {"records": _rank(kept, f.get("sort") or "relevance"), "errors": errors, "resolved": resolved,
            "dropped": dropped, "raw": len(order), "sources": [s for s in sources if s in found]}


def _filters(args: dict) -> dict:
    types = args.get("types") or []
    if isinstance(types, str):
        types = [t.strip() for t in types.split(",") if t.strip()]
    bad = [t for t in types if t not in TYPES]
    if bad:
        raise ToolError(f"Unknown type(s) {bad}. Choose from {', '.join(TYPES)}.", kind="invalid_args")
    exclude = args.get("exclude") or []
    if isinstance(exclude, str):
        exclude = [e.strip() for e in exclude.split(",") if e.strip()]
    year_from, year_to = _int(args.get("year_from"), default=None), _int(args.get("year_to"), default=None)
    if year_from and year_to and year_from > year_to:
        raise ToolError("year_from is after year_to.", kind="invalid_args")
    return {"year_from": year_from, "year_to": year_to, "types": types, "open_access": bool(args.get("open_access")),
            "min_citations": _int(args.get("min_citations"), default=None), "author": _text(args.get("author"), 120),
            "venue": _text(args.get("venue"), 160), "title_only": bool(args.get("title_only")),
            "exclude": [e.lower() for e in exclude][:20], "sort": str(args.get("sort") or "relevance"),
            "limit": max(1, min(_int(args.get("limit"), default=15) or 15, 40))}


def _sources(args: dict) -> list[str]:
    value = args.get("sources") or list(DEFAULT_SOURCES)
    if isinstance(value, str):
        value = [s.strip() for s in value.split(",") if s.strip()]
    bad = [s for s in value if s not in SOURCES]
    if bad:
        raise ToolError(f"Unknown source(s) {bad}. Choose from {', '.join(SOURCES)}.", kind="invalid_args")
    return list(dict.fromkeys(value)) or list(DEFAULT_SOURCES)


def _row(record: dict, in_library: set[str]) -> dict:
    row = _brief(record, abstract_chars=320)
    row["type"] = record.get("type") or None
    row["found_in"] = [record.get("source"), *(record.get("also_in") or [])]
    row["in_library"] = literature.paper_key(record) in in_library
    if record.get("tldr"):
        row["tldr"] = record["tldr"][:240]
    return row


# ---------------------------------------------------------------------------
# review state (in the workspace)
# ---------------------------------------------------------------------------
def _owner(ctx: ToolContext):
    return (ctx.extras or {}).get("scope") or ctx.user_id


def _review_path(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50] or "review"
    return f"reviews/{slug}/review.json"


def _review_load(ctx: ToolContext, name: str, *, must_exist: bool = True) -> dict:
    try:
        data, _clean = workspace.read_bytes(_owner(ctx), _review_path(name))
        return json.loads(data.decode("utf-8"))
    except workspace.WorkspaceError as exc:
        if must_exist:
            raise ToolError(f"No review named '{name}' in this workspace. Create it with scholar_review(action='create').",
                            kind="not_found") from exc
        return {}
    except ValueError as exc:
        raise ToolError(f"The review file of '{name}' is damaged: {exc}", kind="tool_crash") from exc


def _review_save(ctx: ToolContext, name: str, state: dict) -> str:
    if (ctx.extras or {}).get("subagent"):
        return ""
    try:
        out = workspace.write_text(ctx.db, _owner(ctx), _review_path(name), json.dumps(state, ensure_ascii=False, indent=1),
                                   chat_id=ctx.chat_id, tool="scholar_review")
    except workspace.WorkspaceError as exc:
        raise ToolError(f"The review could not be saved: {exc}") from exc
    return out["path"]


def _log_to_review(ctx: ToolContext, name: str, query: str, sources: list[str], f: dict, result: dict) -> dict | None:
    state = _review_load(ctx, name, must_exist=False)
    if not state:
        raise ToolError(f"No review named '{name}'. Create it first with scholar_review(action='create', name=…, "
                        "question=…).", kind="not_found")
    known = state.setdefault("records", {})
    new = 0
    for record in result["records"]:
        key = literature.paper_key(record)
        if key not in known:
            new += 1
            known[key] = {"title": record.get("title", "")[:300], "year": record.get("year"), "doi": record.get("doi") or None,
                          "first_author": (record.get("authors") or [""])[0], "cited_by": record.get("cited_by"),
                          "decision": "candidate", "reason": "", "abstract": (record.get("abstract") or "")[:600],
                          "found_by": [len(state.get("searches", [])) + 1]}
        else:
            known[key].setdefault("found_by", []).append(len(state.get("searches", [])) + 1)
    entry = {"n": len(state.get("searches", [])) + 1, "date": date.today().isoformat(), "query": query,
             "sources": result["sources"], "filters": {k: v for k, v in f.items() if v and k not in ("fetch",)},
             "returned": len(result["records"]), "new": new, "duplicates": len(result["records"]) - new}
    state.setdefault("searches", []).append(entry)
    path = _review_save(ctx, name, state)
    return {"search_no": entry["n"], "new_candidates": new, "already_known": entry["duplicates"], "file": path}


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------
def scholar_search(ctx: ToolContext, args: dict) -> dict:
    query = _text(args.get("query"), 500)
    if not query:
        raise ToolError('Parameter "query" is required.', kind="invalid_args")
    if not (ctx.extras or {}).get("web_enabled", True):
        raise ToolError("Web access is switched off in the assistant settings.", kind="unavailable")
    sources, f = _sources(args), _filters(args)
    result = concurrency.offload(search_records, query, sources, f)
    records = result["records"][:f["limit"]]
    if not records and result["errors"] and not result["sources"]:
        raise ToolError("No source answered: " + "; ".join(f"{k}: {v}" for k, v in result["errors"].items()), kind="unavailable")
    saved: set[str] = set()
    if not getattr(ctx.db, "_guarded", False):
        try:
            scope = _graph_scope(ctx, args)
            saved = {p["key"] for p in library.list_papers(ctx.db, scope, limit=500)}
        except Exception:  # noqa: BLE001 - the library flag is a convenience
            pass
    out = {"ok": True, "query": query, "papers": [_row(r, saved) for r in records], "sources": result["sources"],
           "errors": result["errors"], "resolved": result["resolved"],
           "filtered_out": result["dropped"] or None}
    summary = f"{len(records)} of {result['raw']} unique papers for \"{query[:80]}\" from {', '.join(result['sources']) or 'no source'}"
    if result["dropped"]:
        summary += f" ({sum(result['dropped'].values())} removed by filters)"
    if result["errors"]:
        summary += "; unavailable: " + ", ".join(result["errors"])
    out["summary"] = summary + "."
    if result["resolved"]:
        out["note"] = ("Author/venue filters use the best name match (" + "; ".join(f"{k}: {v}" for k, v in result["resolved"].items())
                       + "). Check it is the person or journal you mean; scholar_author lists alternatives.")
    if args.get("review"):
        if (ctx.extras or {}).get("subagent"):
            out["review_note"] = "Subagents cannot write to a review log; ask the main assistant to log this search."
        else:
            out["review"] = _log_to_review(ctx, _text(args["review"], 80), query, result["sources"], f, result)
    out["hint"] = "Save with library_add(ids=[…]); chase citations with scholar_snowball."
    return out


def _title_ratio(a: str, b: str) -> float:
    norm = lambda s: re.sub(r"[^a-z0-9 ]+", "", s.lower())  # noqa: E731
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio()


def _lookup(citation: str, year: int | None) -> dict:
    rows: list[dict] = []
    errors = []
    plan = [(_search_crossref, {"fetch": 5, "sort": "relevance"}), (_search_openalex, {"fetch": 5, "title_only": False})]
    # A DOI or arXiv id in the string settles it.
    doi = literature.DOI_RE.search(citation) if hasattr(literature, "DOI_RE") else re.search(r"10\.\d{4,9}/\S+", citation)
    if doi:
        try:
            rows.append(literature.get(doi.group(0).rstrip(".,;)")))
        except literature.LiteratureError as exc:
            errors.append(str(exc)[:120])
    for runner, f in plan:
        try:
            rows.extend(runner(citation[:300], f)[0])
        except (literature.LiteratureError, ToolError) as exc:
            errors.append(str(exc)[:120])
    scored = []
    seen = set()
    for row in rows:
        key = literature.paper_key(row)
        if key in seen:
            continue
        seen.add(key)
        ratio = _title_ratio(citation, row.get("title", ""))
        first = (row.get("authors") or [""])[0].split()[-1:] or [""]
        contains_title = row.get("title") and row["title"].lower()[:60] in citation.lower()
        author_hit = bool(first[0]) and first[0].lower() in citation.lower()
        year_hit = bool(year and row.get("year") == year) or bool(row.get("year") and str(row["year"]) in citation)
        score = max(ratio, 0.9 if contains_title else 0) * 0.7 + 0.15 * author_hit + 0.15 * year_hit
        scored.append((score, row, {"title_similarity": round(ratio, 2), "author_match": author_hit, "year_match": year_hit}))
    scored.sort(key=lambda t: -t[0])
    return {"scored": scored, "errors": errors}


def scholar_lookup(ctx: ToolContext, args: dict) -> dict:
    citation = _text(args.get("citation"), 600)
    if not citation:
        raise ToolError('Parameter "citation" is required: a title, a reference string or a DOI.', kind="invalid_args")
    if not (ctx.extras or {}).get("web_enabled", True):
        raise ToolError("Web access is switched off in the assistant settings.", kind="unavailable")
    found = concurrency.offload(_lookup, citation, _int(args.get("year"), default=None))
    scored = found["scored"]
    if not scored:
        return {"ok": True, "match": "none", "candidates": [], "errors": found["errors"],
                "summary": "No record found for this citation: it may be mis-cited, very new, or not exist.",
                "note": "Do not cite it from memory. Ask the user for a DOI or a PDF."}
    best_score = scored[0][0]
    match = "high" if best_score >= 0.8 else ("medium" if best_score >= 0.55 else "low")
    candidates = []
    for score, row, why in scored[:4]:
        item = _brief(row, abstract_chars=200)
        item.update({"score": round(score, 2), "ids": row.get("ids"), **why})
        candidates.append(item)
    best = candidates[0]
    return {"ok": True, "match": match, "best": best, "alternatives": candidates[1:], "errors": found["errors"],
            "summary": f"{match.capitalize()}-confidence match: \"{best['title'][:100]}\" ({best['year']}, {best['authors']})"
                       + (f", doi:{best['doi']}" if best.get("doi") else "") + ".",
            "note": ("Confirm title, authors and year against the user's citation before treating it as the same work."
                     if match != "high" else "Title, authors and year agree.")}


def _author_profile(item: dict) -> dict:
    stats = item.get("summary_stats") or {}
    topics = [t.get("display_name") for t in (item.get("topics") or item.get("x_concepts") or [])[:6] if t.get("display_name")]
    inst = [i.get("display_name") for i in (item.get("last_known_institutions") or [])][:2]
    return {"id": str(item.get("id") or "").rsplit("/", 1)[-1], "name": item.get("display_name"),
            "institutions": inst, "works": item.get("works_count"), "cited_by": item.get("cited_by_count"),
            "h_index": stats.get("h_index"), "i10_index": stats.get("i10_index"),
            "orcid": item.get("orcid"), "topics": topics}


def _author(name: str, author_id: str, sort: str, limit: int, year_from: int | None) -> dict:
    if not author_id:
        rows = _get_json(f"{OPENALEX}/authors?" + urllib.parse.urlencode({"search": name, "per_page": "5"})).get("results") or []
        if not rows:
            return {"candidates": []}
        if len(rows) > 1 and rows[0].get("cited_by_count", 0) < 1:
            return {"candidates": [_author_profile(r) for r in rows]}
        candidates = [_author_profile(r) for r in rows]
        author_id = candidates[0]["id"]
    else:
        candidates = []
    item = _get_json(f"{OPENALEX}/authors/{urllib.parse.quote(author_id)}")
    params = {"filter": f"authorships.author.id:{author_id}" + (f",from_publication_date:{year_from}-01-01" if year_from else ""),
              "per_page": str(limit), "sort": "cited_by_count:desc" if sort == "cited" else "publication_date:desc"}
    works = _get_json(f"{OPENALEX}/works?" + urllib.parse.urlencode(params, safe=":,")).get("results") or []
    return {"profile": _author_profile(item), "alternatives": candidates[1:], "works": [_oa_record(w) for w in works]}


def scholar_author(ctx: ToolContext, args: dict) -> dict:
    name, author_id = _text(args.get("name"), 120), _text(args.get("id"), 40)
    if not (name or author_id):
        raise ToolError("Pass name or an OpenAlex author id (A…).", kind="invalid_args")
    found = concurrency.offload(_author, name, author_id.upper(), "cited" if args.get("sort") == "cited" else "date",
                                max(1, min(_int(args.get("limit"), default=10) or 10, 30)), _int(args.get("year_from"), default=None))
    if not found.get("profile"):
        if found.get("candidates"):
            return {"ok": True, "candidates": found["candidates"], "summary": "Several authors match; pass id=… for one.",
                    "note": "Names are ambiguous: pick by institution and topics."}
        return {"ok": False, "error": f"No author found for '{name}'."}
    profile = found["profile"]
    out = {"ok": True, "author": profile, "works": [_brief(w, abstract_chars=0) for w in found["works"]],
           "other_candidates": found["alternatives"] or None,
           "summary": f"{profile['name']} ({', '.join(profile['institutions']) or 'no affiliation listed'}): "
                      f"{profile['works']} works, {profile['cited_by']} citations, h-index {profile['h_index']}."}
    if found["alternatives"]:
        out["note"] = "Other authors share this name; check the institution and topics before attributing work."
    return out


def _venue(name: str) -> dict:
    rows = _get_json(f"{OPENALEX}/sources?" + urllib.parse.urlencode({"search": name, "per_page": "3"})).get("results") or []
    out = []
    for item in rows:
        stats = item.get("summary_stats") or {}
        out.append({"id": str(item.get("id") or "").rsplit("/", 1)[-1], "name": item.get("display_name"),
                    "type": item.get("type"), "publisher": item.get("host_organization_name"), "issn": item.get("issn_l"),
                    "works": item.get("works_count"), "cited_by": item.get("cited_by_count"), "h_index": stats.get("h_index"),
                    "two_year_mean_citedness": stats.get("2yr_mean_citedness"), "open_access": item.get("is_oa"),
                    "in_doaj": item.get("is_in_doaj"), "apc_usd": item.get("apc_usd"), "homepage": item.get("homepage_url")})
    return {"venues": out}


def scholar_venue(ctx: ToolContext, args: dict) -> dict:
    name = _text(args.get("name"), 160)
    if not name:
        raise ToolError('Parameter "name" is required.', kind="invalid_args")
    found = concurrency.offload(_venue, name)
    if not found["venues"]:
        return {"ok": False, "error": f"No journal, conference or repository found for '{name}'."}
    top = found["venues"][0]
    return {"ok": True, **found, "summary": f"{top['name']} ({top['type']}, {top['publisher'] or 'publisher unknown'}): {top['works']} works, "
            f"h-index {top['h_index']}, 2-year mean citedness {top['two_year_mean_citedness']}.",
            "note": "2-year mean citedness is OpenAlex's impact-factor-like figure; it is not the Clarivate impact factor."}


def _work_ids(ids: list[str], per_page: int = 50) -> list[dict]:
    out: list[dict] = []
    for start in range(0, len(ids), per_page):
        part = ids[start:start + per_page]
        data = _get_json(f"{OPENALEX}/works?" + urllib.parse.urlencode(
            {"filter": "openalex:" + "|".join(part), "per_page": str(len(part))}, safe=":|"))
        out.extend(_oa_record(w) for w in data.get("results") or [])
    return out


def _resolve_seed(identifier: str) -> dict:
    kind, value = literature.parse_id(identifier)
    if kind == "arxiv":
        kind, value = "doi", f"10.48550/arxiv.{value}"
    return literature.openalex_get(kind, value)


def _related(identifier: str, limit: int) -> dict:
    seed = _resolve_seed(identifier)
    wid = seed["ids"].get("openalex")
    work = _get_json(f"{OPENALEX}/works/{wid}")
    ids = [str(r).rsplit("/", 1)[-1] for r in (work.get("related_works") or [])][:limit]
    return {"seed": seed, "related": _work_ids(ids) if ids else []}


def scholar_related(ctx: ToolContext, args: dict) -> dict:
    ident = _text(args.get("id"), 200)
    if not ident:
        raise ToolError('Parameter "id" is required (arxiv:…, doi:…, pmid:…, openalex:W…).', kind="invalid_args")
    limit = max(1, min(_int(args.get("limit"), default=15) or 15, 25))
    found = _guard(concurrency.offload, _related, ident, limit)
    related = sorted(found["related"], key=lambda r: -(r.get("cited_by") or 0))
    return {"ok": True, "seed": _brief(found["seed"], abstract_chars=0), "related": [_brief(r, abstract_chars=200) for r in related],
            "summary": f"{len(related)} works OpenAlex relates to \"{found['seed']['title'][:80]}\" (similar content and citations).",
            "hint": "These are similar works, not citations: scholar_snowball follows the citation links."}


def _snowball(seeds: list[str], direction: str, depth: int, per_seed: int, filters: dict, budget_s: float) -> dict:
    started = time.monotonic()
    resolved: dict[str, dict] = {}
    failed: list[dict] = []
    for ident in seeds:
        try:
            record = _resolve_seed(ident)
            resolved[record["ids"]["openalex"]] = record
        except (literature.LiteratureError, KeyError) as exc:
            failed.append({"id": ident, "error": str(exc)[:120]})
    if not resolved:
        return {"resolved": {}, "failed": failed, "candidates": {}, "calls": 0}
    candidates: dict[str, dict] = {}
    links: dict[str, set] = {}
    via: dict[str, set] = {}
    frontier = list(resolved)
    seen_seeds = set(resolved)
    calls = 0
    for hop in range(depth):
        next_frontier: list[str] = []
        for wid in frontier:
            if time.monotonic() - started > budget_s:
                break
            record = resolved.get(wid) or candidates.get(wid)
            if direction in ("references", "both"):
                refs = (record.get("referenced_works") or [])[:150]
                if refs:
                    for item in _work_ids(refs):
                        calls += 1
                        key = item["ids"].get("openalex")
                        if key and key not in seen_seeds:
                            candidates.setdefault(key, item)
                            links.setdefault(key, set()).add(wid)
                            via.setdefault(key, set()).add("references")
            if direction in ("cited_by", "both") and time.monotonic() - started <= budget_s:
                data = _get_json(f"{OPENALEX}/works?" + urllib.parse.urlencode(
                    {"filter": f"cites:{wid}", "per_page": str(per_seed), "sort": "cited_by_count:desc"}, safe=":"))
                calls += 1
                for work in data.get("results") or []:
                    item = _oa_record(work)
                    key = item["ids"].get("openalex")
                    if key and key not in seen_seeds:
                        candidates.setdefault(key, item)
                        links.setdefault(key, set()).add(wid)
                        via.setdefault(key, set()).add("cited_by")
        if hop + 1 < depth:
            ranked = sorted(((len(links[k]), candidates[k].get("cited_by") or 0, k) for k in links), reverse=True)
            next_frontier = [k for _n, _c, k in ranked[:5]]
            seen_seeds.update(next_frontier)
            frontier = next_frontier
    kept = {}
    for key, item in candidates.items():
        item["seeds_linked"] = sorted(links.get(key, set()))
        item["via"] = sorted(via.get(key, set()))
        if not _passes(item, filters):
            kept[key] = item
    return {"resolved": resolved, "failed": failed, "candidates": kept, "calls": calls,
            "timed_out": time.monotonic() - started > budget_s}


def scholar_snowball(ctx: ToolContext, args: dict) -> dict:
    seeds = args.get("seeds") or ([args["id"]] if args.get("id") else [])
    if isinstance(seeds, str):
        seeds = [s.strip() for s in re.split(r"[,\n]", seeds) if s.strip()]
    seeds = [str(s) for s in seeds][:10]
    if not seeds:
        raise ToolError("Pass seeds: 1-10 paper ids (arxiv:…, doi:…, pmid:…, openalex:W…).", kind="invalid_args")
    direction = str(args.get("direction") or "both")
    if direction not in ("references", "cited_by", "both"):
        raise ToolError("direction must be references, cited_by or both.", kind="invalid_args")
    depth = max(1, min(_int(args.get("depth"), default=1) or 1, 2))
    filters = {"year_from": _int(args.get("year_from"), default=None), "year_to": _int(args.get("year_to"), default=None),
               "min_citations": _int(args.get("min_citations"), default=None), "open_access": bool(args.get("open_access")),
               "types": [], "exclude": []}
    limit = max(5, min(_int(args.get("limit"), default=25) or 25, 60))
    found = concurrency.offload(_snowball, seeds, direction, depth, 40, filters, 45.0)
    if not found["resolved"]:
        raise ToolError("None of the seeds could be resolved: " + "; ".join(f"{f['id']}: {f['error']}" for f in found["failed"]),
                        kind="not_found")
    names = {wid: (rec.get("authors") or ["?"])[0].split()[-1] + " " + str(rec.get("year") or "") for wid, rec in found["resolved"].items()}
    ranked = sorted(found["candidates"].values(), key=lambda r: (-len(r["seeds_linked"]), -(r.get("cited_by") or 0)))[:limit]
    rows = []
    for item in ranked:
        row = _brief(item, abstract_chars=160)
        row.update({"linked_to_seeds": len(item["seeds_linked"]), "linked_seeds": [names.get(s, s) for s in item["seeds_linked"]],
                    "via": item["via"]})
        rows.append(row)
    multi = sum(1 for r in rows if r["linked_to_seeds"] > 1)
    return {"ok": True, "seeds": [_brief(r, abstract_chars=0) for r in found["resolved"].values()], "unresolved": found["failed"],
            "candidates": rows,
            "summary": f"{len(found['candidates'])} papers connected to {len(found['resolved'])} seed(s) ({found['calls']} requests); "
                       f"top {len(rows)} shown, {multi} linked to more than one seed.",
            "note": ("Ranked by how many seeds a paper is linked to (cited by them, or citing them), then by citations. A paper "
                     "linked to several seeds is usually central to the topic. Stopped at the time limit; results are partial."
                     if found.get("timed_out") else
                     "Ranked by how many seeds a paper is linked to (cited by them, or citing them), then by citations. "
                     "Citation links come from OpenAlex and miss some real citations."),
            "hint": "Save the relevant ones with library_add(ids=['openalex:W…']); run again with new seeds to go deeper."}


def _timeline(query: str, year_from: int, year_to: int) -> dict:
    base = {"search": query}
    counts = _get_json(f"{OPENALEX}/works?" + urllib.parse.urlencode(
        {**base, "filter": f"from_publication_date:{year_from}-01-01,to_publication_date:{year_to}-12-31",
         "group_by": "publication_year"}, safe=":,"))
    per_year = {int(g["key"]): g["count"] for g in counts.get("group_by") or [] if str(g.get("key", "")).isdigit()}
    span = max(1, (year_to - year_from + 1) // 5)
    eras = []
    for start in range(year_from, year_to + 1, span):
        end = min(year_to, start + span - 1)
        data = _get_json(f"{OPENALEX}/works?" + urllib.parse.urlencode(
            {**base, "filter": f"from_publication_date:{start}-01-01,to_publication_date:{end}-12-31", "sort": "cited_by_count:desc",
             "per_page": "2"}, safe=":,"))
        eras.append({"years": f"{start}-{end}", "works": sum(per_year.get(y, 0) for y in range(start, end + 1)),
                     "most_cited": [_oa_record(w) for w in data.get("results") or []]})
    return {"per_year": per_year, "eras": eras}


def scholar_timeline(ctx: ToolContext, args: dict) -> dict:
    query = _text(args.get("query"), 300)
    if not query:
        raise ToolError('Parameter "query" is required.', kind="invalid_args")
    year_to = _int(args.get("year_to"), default=THIS_YEAR) or THIS_YEAR
    year_from = _int(args.get("year_from"), default=year_to - 24) or year_to - 24
    if year_from >= year_to:
        raise ToolError("year_from must be before year_to.", kind="invalid_args")
    found = concurrency.offload(_timeline, query, year_from, year_to)
    per_year = found["per_year"]
    if not per_year:
        return {"ok": True, "summary": f"OpenAlex has no works matching \"{query[:80]}\" in {year_from}-{year_to}.", "per_year": {}}
    peak = max(per_year, key=per_year.get)
    recent = [per_year.get(y, 0) for y in range(max(year_from, year_to - 4), year_to)]
    earlier = [per_year.get(y, 0) for y in range(max(year_from, year_to - 9), max(year_from, year_to - 4))]
    trend = ""
    if recent and earlier and sum(earlier):
        trend = f"; last 5 full years vs the 5 before: {sum(recent) / sum(earlier):.1f}x"
    return {"ok": True, "per_year": {str(y): per_year[y] for y in sorted(per_year)},
            "eras": [{"years": e["years"], "works": e["works"],
                      "most_cited": [_brief(r, abstract_chars=0) for r in e["most_cited"]]} for e in found["eras"]],
            "summary": f"{sum(per_year.values())} works for \"{query[:60]}\" in {year_from}-{year_to}, peak {peak} ({per_year[peak]}){trend}.",
            "note": f"{year_to} is a partial year. Counts depend on how well the words match; compare similar queries before concluding."}


def scholar_review(ctx: ToolContext, args: dict) -> dict:
    action = str(args.get("action") or "status")
    name = _text(args.get("name"), 80)
    if not name:
        raise ToolError('Parameter "name" is required.', kind="invalid_args")
    if action == "create":
        if _review_load(ctx, name, must_exist=False):
            raise ToolError(f"A review named '{name}' already exists; use action='status'.", kind="invalid_args")
        state = {"name": name, "created": date.today().isoformat(), "question": _text(args.get("question"), 800),
                 "include_criteria": [str(c)[:200] for c in (args.get("include_criteria") or [])][:20],
                 "exclude_criteria": [str(c)[:200] for c in (args.get("exclude_criteria") or [])][:20],
                 "searches": [], "records": {}}
        path = _review_save(ctx, name, state)
        return {"ok": True, "file": path, "files_changed": [path] if path else [],
                "summary": f"Review '{name}' created. Run searches with scholar_search(review='{name}'), then screen.",
                "hint": "State the question and the inclusion/exclusion criteria before searching; log every search."}
    state = _review_load(ctx, name)
    records = state.get("records", {})
    if action == "screen":
        decisions = args.get("decisions") or []
        if not isinstance(decisions, list) or not decisions:
            raise ToolError("decisions must be a list of {id, decision: include|exclude|maybe, reason}.", kind="invalid_args")
        changed, missing = 0, []
        for item in decisions[:200]:
            key = str((item or {}).get("id") or "")
            verdict = str((item or {}).get("decision") or "").lower()
            if key not in records:
                missing.append(key[:60])
                continue
            if verdict not in ("include", "exclude", "maybe"):
                raise ToolError("decision must be include, exclude or maybe.", kind="invalid_args")
            records[key]["decision"] = verdict
            records[key]["reason"] = str(item.get("reason") or "")[:200]
            changed += 1
        path = _review_save(ctx, name, state)
        return {"ok": changed > 0, "updated": changed, "unknown_ids": missing, "files_changed": [path] if path else [],
                "summary": f"{changed} decision(s) recorded." + (f" {len(missing)} id(s) not in the review." if missing else "")}
    counts: dict[str, int] = {}
    reasons: dict[str, int] = {}
    for rec in records.values():
        counts[rec["decision"]] = counts.get(rec["decision"], 0) + 1
        if rec["decision"] == "exclude" and rec.get("reason"):
            reasons[rec["reason"]] = reasons.get(rec["reason"], 0) + 1
    identified = sum(s["returned"] for s in state.get("searches", []))
    prisma = {"records_identified": identified, "duplicates_removed": identified - len(records),
              "records_screened": len(records) - counts.get("candidate", 0), "to_screen": counts.get("candidate", 0),
              "excluded": counts.get("exclude", 0), "maybe": counts.get("maybe", 0), "included": counts.get("include", 0),
              "exclusion_reasons": reasons}
    if action == "export":
        lines = [f"# {state['name']}", "", f"**Question:** {state.get('question') or '(not stated)'}", ""]
        if state.get("include_criteria"):
            lines += ["**Inclusion criteria:** " + "; ".join(state["include_criteria"]), ""]
        if state.get("exclude_criteria"):
            lines += ["**Exclusion criteria:** " + "; ".join(state["exclude_criteria"]), ""]
        lines += ["## Searches", "", "| # | date | sources | query | filters | returned | new |", "|---|---|---|---|---|---|---|"]
        for s in state.get("searches", []):
            lines.append(f"| {s['n']} | {s['date']} | {', '.join(s['sources'])} | {s['query'].replace('|', '/')} | "
                         f"{json.dumps(s['filters'], ensure_ascii=False).replace('|', '/')} | {s['returned']} | {s['new']} |")
        lines += ["", "## Flow (PRISMA-style)", ""] + [f"- {k.replace('_', ' ')}: {v}" for k, v in prisma.items() if k != "exclusion_reasons"]
        if reasons:
            lines += ["- exclusion reasons: " + "; ".join(f"{k} ({v})" for k, v in sorted(reasons.items(), key=lambda t: -t[1]))]
        lines += ["", "## Included", ""]
        for key, rec in records.items():
            if rec["decision"] == "include":
                lines.append(f"- {rec['first_author']} et al. ({rec['year']}). {rec['title']}" + (f" doi:{rec['doi']}" if rec.get("doi") else f" [{key}]"))
        text = "\n".join(lines)
        path = ""
        if not (ctx.extras or {}).get("subagent"):
            try:
                path = workspace.write_text(ctx.db, _owner(ctx), _review_path(name).replace("review.json", "report.md"), text,
                                            chat_id=ctx.chat_id, tool="scholar_review")["path"]
            except workspace.WorkspaceError:
                path = ""
        return {"ok": True, "prisma": prisma, "report": text[:12000], "file": path, "files_changed": [path] if path else [],
                "summary": f"Report for '{name}': {prisma['included']} included of {len(records)} unique records."}
    batch = max(1, min(_int(args.get("limit"), default=10) or 10, 40))
    todo = [{"id": k, "title": r["title"], "year": r["year"], "first_author": r["first_author"], "cited_by": r.get("cited_by"),
             "abstract": r["abstract"][:300], "found_by_searches": r.get("found_by")}
            for k, r in records.items() if r["decision"] == "candidate"][:batch]
    return {"ok": True, "name": state["name"], "question": state.get("question"), "include_criteria": state.get("include_criteria"),
            "exclude_criteria": state.get("exclude_criteria"), "searches": state.get("searches", [])[-10:], "prisma": prisma,
            "next_to_screen": todo,
            "summary": f"'{name}': {identified} records from {len(state.get('searches', []))} search(es), {len(records)} unique, "
                       f"{prisma['included']} included, {prisma['to_screen']} still to screen.",
            "hint": "Screen with scholar_review(action='screen', decisions=[{id, decision, reason}]); write it up with action='export'."}


# ---------------------------------------------------------------------------
# specs
# ---------------------------------------------------------------------------
_FILTERS = {
    "year_from": {"type": "integer"}, "year_to": {"type": "integer"},
    "types": {"type": "array", "items": {"type": "string", "enum": list(TYPES)},
              "description": "article, review, preprint, book, book-chapter, dataset, dissertation, …"},
    "open_access": {"type": "boolean"}, "min_citations": {"type": "integer"},
    "author": {"type": "string", "description": "Name; resolved to the best-matching author (see 'resolved' in the result)."},
    "venue": {"type": "string", "description": "Journal or conference name."},
    "title_only": {"type": "boolean"}, "exclude": {"type": "array", "items": {"type": "string"},
                                                  "description": "Drop papers whose title/abstract contain any of these."},
}
SCHOLAR_SPECS = [
    ToolSpec("scholar_search",
             "Advanced literature search across OpenAlex, Europe PMC, Semantic Scholar, Crossref and arXiv at once, "
             "merged and de-duplicated, with real filters: years, type (review, preprint, article…), open access, "
             "minimum citations, author, venue, title-only, excluded terms; sort by relevance, date, cited or "
             "per_year (citations per year). OpenAlex accepts boolean syntax (\"gene editing\" AND (prime OR base) "
             "NOT review). Sources: " + SOURCE_NOTE + " review='<name>' logs the search into a review "
             "(scholar_review).",
             _schema({"query": {"type": "string"},
                      "sources": {"type": "array", "items": {"type": "string", "enum": list(SOURCES)}},
                      **_FILTERS, "sort": {"type": "string", "enum": ["relevance", "date", "cited", "per_year"]},
                      "limit": {"type": "integer"}, "review": {"type": "string"}}, ["query"]),
             scholar_search, "Scholar", network=True, tags=(NODE_SEARCH,)),
    ToolSpec("scholar_lookup",
             "Check that a citation exists and find the real record: give a title, a reference string "
             "('Doudna & Charpentier 2012 Science programmable RNA-guided') or a DOI. Returns the best match with "
             "confidence (high/medium/low/none), why, and alternatives. Use it before you cite from memory or "
             "accept a reference list the user pasted.",
             _schema({"citation": {"type": "string"}, "year": {"type": "integer"}}, ["citation"]),
             scholar_lookup, "Scholar", network=True, tags=(NODE_SEARCH,)),
    ToolSpec("scholar_author",
             "An author's profile and works (OpenAlex): institutions, works, citations, h-index, topics, plus their "
             "most recent or most cited papers. Names are ambiguous: the result lists alternatives; pass id=A… to fix "
             "one.",
             _schema({"name": {"type": "string"}, "id": {"type": "string"}, "sort": {"type": "string", "enum": ["recent", "cited"]},
                      "year_from": {"type": "integer"}, "limit": {"type": "integer"}}),
             scholar_author, "Scholar", network=True, tags=(NODE_SEARCH,)),
    ToolSpec("scholar_venue",
             "A journal, conference or repository: publisher, works, h-index, 2-year mean citedness (impact-factor-"
             "like), open-access and DOAJ status, APC. For judging where work appeared.",
             _schema({"name": {"type": "string"}}, ["name"]), scholar_venue, "Scholar", network=True, tags=(NODE_SEARCH,)),
    ToolSpec("scholar_related",
             "Works similar to a paper (OpenAlex related works), most cited first. Different from citations: it finds "
             "papers on the same subject that neither cites the other.",
             _schema({"id": {"type": "string"}, "limit": {"type": "integer"}}, ["id"]),
             scholar_related, "Scholar", network=True, tags=(NODE_NET,)),
    ToolSpec("scholar_snowball",
             "Citation snowballing from 1-10 seed papers: collects what they cite and what cites them (depth 2 follows "
             "the best new papers one more hop) and ranks candidates by how many seeds they are linked to, then by "
             "citations. The standard way to find the core of a field from a few known papers. Filters: years, "
             "min_citations, open_access.",
             _schema({"seeds": {"type": "array", "items": {"type": "string"}},
                      "direction": {"type": "string", "enum": ["both", "references", "cited_by"]},
                      "depth": {"type": "integer"}, "year_from": {"type": "integer"}, "year_to": {"type": "integer"},
                      "min_citations": {"type": "integer"}, "open_access": {"type": "boolean"}, "limit": {"type": "integer"}},
                     ["seeds"]),
             scholar_snowball, "Scholar", network=True, tags=(NODE_NET,)),
    ToolSpec("scholar_timeline",
             "How a topic developed: publications per year, the most cited works of each period, and the recent "
             "trend (OpenAlex counts). Good for 'when did X take off' and for naming the landmark papers per era.",
             _schema({"query": {"type": "string"}, "year_from": {"type": "integer"}, "year_to": {"type": "integer"}}, ["query"]),
             scholar_timeline, "Scholar", network=True, tags=(NODE_NET,)),
    ToolSpec("scholar_review",
             "Keep a systematic or scoping review in the workspace (reviews/<name>/): create it with the question and "
             "criteria; scholar_search(review=name) logs each search and collects candidates; screen candidates with "
             "decisions; status shows PRISMA-style counts and what to screen next; export writes a methods table, "
             "flow numbers and the included list. State survives restarts, so a review can run over days.",
             _schema({"action": {"type": "string", "enum": ["create", "status", "screen", "export"]}, "name": {"type": "string"},
                      "question": {"type": "string"}, "include_criteria": {"type": "array", "items": {"type": "string"}},
                      "exclude_criteria": {"type": "array", "items": {"type": "string"}},
                      "decisions": {"type": "array", "items": {"type": "object"}, "description": "[{id, decision, reason}]"},
                      "limit": {"type": "integer"}}, ["name"]),
             scholar_review, "Scholar", mutates=True, tags=(NODE_NET,)),
]
