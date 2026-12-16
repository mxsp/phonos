"""Scientific literature sources: arXiv, Europe PMC (with bioRxiv/medRxiv preprints),
OpenAlex and Crossref.

Every request goes through :mod:`websearch` (public hosts only, checked redirects,
10 MB cap) to fixed public APIs; the model never picks the host.  Results are
normalised to one record shape so the library can store papers from any source:

    {"id": "arxiv:2401.01234", "source": "arxiv", "title": ..., "authors": [...],
     "year": 2024, "venue": ..., "doi": ..., "abstract": ..., "url": ...,
     "pdf_url": ..., "open_access": True, "cited_by": 12, "ids": {...}}

Identifiers accepted everywhere: ``arxiv:<id>``, ``doi:<doi>`` (or a bare DOI),
``pmid:<n>``, ``pmcid:PMC<n>``, ``ppr:PPR<n>`` (Europe PMC preprint) and
``openalex:W<n>``.
"""

from __future__ import annotations

import html
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

from ..helpers import service_keys
from . import concurrency, websearch

ARXIV_API = "https://export.arxiv.org/api/query"
EPMC_API = "https://www.ebi.ac.uk/europepmc/webservices/rest"
OPENALEX_API = "https://api.openalex.org"
CROSSREF_API = "https://api.crossref.org"
UNPAYWALL_API = "https://api.unpaywall.org/v2"

SOURCES = ("arxiv", "europepmc", "preprints", "openalex")
ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom",
        "os": "http://a9.com/-/spec/opensearch/1.1/"}

_ARXIV_ID = re.compile(r"^(?:arxiv:)?((?:\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?)$", re.I)
_DOI = re.compile(r"^(?:doi:|https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/\S+)$", re.I)
_WS = re.compile(r"\s+")


class LiteratureError(Exception):
    pass


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _get(url: str, accept: str = "application/json") -> str:
    try:
        text, _ctype = concurrency.offload(websearch._open, url, accept=accept)
    except websearch.WebError as exc:
        raise LiteratureError(str(exc)) from exc
    return text


def _json(url: str) -> dict:
    try:
        return json.loads(_get(url))
    except ValueError as exc:
        raise LiteratureError("The service did not return JSON.") from exc


def _clean(text: str | None, limit: int = 0) -> str:
    value = _WS.sub(" ", html.unescape(re.sub(r"<[^>]+>", " ", str(text or "")))).strip()
    return value[:limit] if limit else value


def _year(value) -> int | None:
    match = re.search(r"(19|20)\d\d", str(value or ""))
    return int(match.group(0)) if match else None


def parse_id(value: str) -> tuple[str, str]:
    """``(kind, id)`` for any accepted identifier; LiteratureError when it is not one."""
    raw = str(value or "").strip()
    if not raw:
        raise LiteratureError("An empty paper id.")
    lowered = raw.lower()
    for prefix, kind in (("pmid:", "pmid"), ("pmcid:", "pmcid"), ("ppr:", "ppr"), ("openalex:", "openalex")):
        if lowered.startswith(prefix):
            return kind, raw[len(prefix):].strip()
    if re.match(r"^PMC\d+$", raw, re.I):
        return "pmcid", raw.upper()
    if re.match(r"^PPR\d+$", raw, re.I):
        return "ppr", raw.upper()
    if re.match(r"^W\d+$", raw):
        return "openalex", raw
    if re.match(r"^\d{5,9}$", raw):
        return "pmid", raw
    match = _DOI.match(raw)
    if match:
        return "doi", match.group(1).rstrip(".")
    match = _ARXIV_ID.match(raw.replace("https://arxiv.org/abs/", "").replace("http://arxiv.org/abs/", ""))
    if match:
        return "arxiv", match.group(1)
    raise LiteratureError(f"Not a paper id: {raw!r}. Use arxiv:<id>, doi:<doi>, pmid:<n>, pmcid:PMC<n> or openalex:W<n>.")


def paper_key(record: dict) -> str:
    """A stable key for de-duplication and the library: DOI first, then arXiv, PMID, OpenAlex."""
    ids = record.get("ids") or {}
    if record.get("doi"):
        return "doi:" + str(record["doi"]).lower()
    for kind in ("arxiv", "pmid", "pmcid", "ppr", "openalex"):
        if ids.get(kind):
            return f"{kind}:{ids[kind]}"
    return "title:" + re.sub(r"[^a-z0-9]+", "-", str(record.get("title") or "").lower())[:80]


def _record(**fields) -> dict:
    record = {"id": "", "source": "", "title": "", "authors": [], "year": None, "venue": "", "doi": "",
              "abstract": "", "url": "", "pdf_url": "", "open_access": False, "cited_by": None, "ids": {}}
    record.update({k: v for k, v in fields.items() if v is not None})
    record["ids"] = {k: v for k, v in (record.get("ids") or {}).items() if v}
    record["id"] = record["id"] or paper_key(record)
    return record


# ---------------------------------------------------------------------------
# arXiv
# ---------------------------------------------------------------------------
def _arxiv_entries(xml_text: str) -> list[dict]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise LiteratureError("arXiv returned an unreadable answer.") from exc
    out = []
    for entry in root.findall("a:entry", ATOM):
        abs_url = (entry.findtext("a:id", default="", namespaces=ATOM) or "").strip()
        arxiv_id = abs_url.rsplit("/abs/", 1)[-1] if "/abs/" in abs_url else ""
        if not arxiv_id:
            continue
        base_id = re.sub(r"v\d+$", "", arxiv_id)
        pdf = ""
        for link in entry.findall("a:link", ATOM):
            if link.get("title") == "pdf" or link.get("type") == "application/pdf":
                pdf = link.get("href") or ""
        primary = entry.find("arxiv:primary_category", ATOM)
        out.append(_record(
            id="arxiv:" + base_id, source="arxiv",
            title=_clean(entry.findtext("a:title", default="", namespaces=ATOM)),
            authors=[_clean(a.findtext("a:name", default="", namespaces=ATOM))
                     for a in entry.findall("a:author", ATOM)],
            year=_year(entry.findtext("a:published", default="", namespaces=ATOM)),
            venue=_clean(entry.findtext("arxiv:journal_ref", default="", namespaces=ATOM))
            or ("arXiv " + (primary.get("term") if primary is not None else "")).strip(),
            doi=_clean(entry.findtext("arxiv:doi", default="", namespaces=ATOM)).lower(),
            abstract=_clean(entry.findtext("a:summary", default="", namespaces=ATOM)),
            url="https://arxiv.org/abs/" + base_id, pdf_url=pdf.replace("http://", "https://") or
            "https://arxiv.org/pdf/" + base_id,
            open_access=True, ids={"arxiv": base_id},
            published=entry.findtext("a:published", default="", namespaces=ATOM)[:10],
            categories=[c.get("term") for c in entry.findall("a:category", ATOM) if c.get("term")][:6],
        ))
    return out


def arxiv_search(query: str, limit: int = 10, *, sort: str = "relevance", category: str = "") -> list[dict]:
    terms = query.strip()
    # Plain words become an all-fields AND search; field syntax (ti:, au:, abs:, cat:) passes through.
    if not re.search(r"\b(ti|au|abs|cat|all|co|jr|id):", terms):
        words = [w for w in re.findall(r"[\w\-]+", terms) if len(w) > 1][:12]
        terms = " AND ".join(f"all:{w}" for w in words) or "all:" + _clean(terms)
    if category:
        terms = f"({terms}) AND cat:{category}"
    params = {"search_query": terms, "start": "0", "max_results": str(max(1, min(limit, 50))),
              "sortBy": {"date": "submittedDate", "updated": "lastUpdatedDate"}.get(sort, "relevance"),
              "sortOrder": "descending"}
    return _arxiv_entries(_get(ARXIV_API + "?" + urllib.parse.urlencode(params), accept="application/atom+xml"))


def arxiv_get(arxiv_id: str) -> dict:
    items = _arxiv_entries(_get(ARXIV_API + "?" + urllib.parse.urlencode({"id_list": arxiv_id}),
                                accept="application/atom+xml"))
    if not items:
        raise LiteratureError(f"arXiv has no paper {arxiv_id}.")
    return items[0]


# ---------------------------------------------------------------------------
# Europe PMC (journals, PubMed, PMC and preprints from bioRxiv/medRxiv and others)
# ---------------------------------------------------------------------------
def _epmc_record(row: dict) -> dict:
    pmid, pmcid = row.get("pmid"), row.get("pmcid")
    ppr = row.get("id") if row.get("source") == "PPR" else None
    authors = [a.get("fullName") for a in ((row.get("authorList") or {}).get("author") or []) if a.get("fullName")]
    if not authors and row.get("authorString"):
        authors = [a.strip() for a in str(row["authorString"]).rstrip(".").split(",") if a.strip()]
    venue = ((row.get("journalInfo") or {}).get("journal") or {}).get("title") or row.get("journalTitle") or ""
    if row.get("source") == "PPR":
        venue = (row.get("bookOrReportDetails") or {}).get("publisher") or "Preprint"
    pdf = ""
    for item in ((row.get("fullTextUrlList") or {}).get("fullTextUrl") or []):
        if item.get("documentStyle") == "pdf" and item.get("availabilityCode") in ("OA", "F"):
            pdf = item.get("url") or ""
            break
    open_access = row.get("isOpenAccess") == "Y" or bool(pmcid) or bool(pdf)
    url = (f"https://europepmc.org/article/{row.get('source')}/{row.get('id')}" if row.get("id") else "")
    return _record(
        source="preprints" if row.get("source") == "PPR" else "europepmc",
        title=_clean(row.get("title")), authors=authors, year=_year(row.get("pubYear") or row.get("firstPublicationDate")),
        venue=_clean(venue), doi=str(row.get("doi") or "").lower(), abstract=_clean(row.get("abstractText")),
        url=url, pdf_url=pdf, open_access=open_access, cited_by=row.get("citedByCount"),
        ids={"pmid": pmid, "pmcid": pmcid, "ppr": ppr},
        published=row.get("firstPublicationDate") or "",
    )


def europepmc_search(query: str, limit: int = 10, *, preprints_only: bool = False, sort: str = "relevance",
                     year_from: int | None = None, year_to: int | None = None) -> list[dict]:
    q = query.strip()
    if preprints_only:
        q = f"({q}) AND SRC:PPR"
    if year_from or year_to:
        q = f"({q}) AND PUB_YEAR:[{year_from or 1900} TO {year_to or 2100}]"
    params = {"query": q, "format": "json", "resultType": "core", "pageSize": str(max(1, min(limit, 50)))}
    if sort == "date":
        params["sort"] = "FIRST_PDATE_D desc"
    elif sort == "cited":
        params["sort"] = "CITED desc"
    data = _json(EPMC_API + "/search?" + urllib.parse.urlencode(params))
    return [_epmc_record(row) for row in ((data.get("resultList") or {}).get("result") or [])]


def europepmc_get(kind: str, value: str) -> dict:
    field = {"pmid": "EXT_ID", "pmcid": "PMCID", "ppr": "EXT_ID", "doi": "DOI"}[kind]
    suffix = (" AND SRC:MED" if kind == "pmid" else "") + (" AND SRC:PPR" if kind == "ppr" else "")
    queries = (
        [f"{field}:{value}{suffix}", f'{field}:"{value}"{suffix}']
        if kind in ("pmid", "pmcid", "ppr")
        else [f'{field}:"{value}"{suffix}']
    )
    for q in queries:
        rows = europepmc_search(q, 1)
        if rows:
            return rows[0]
    raise LiteratureError(f"Europe PMC has no record for {kind}:{value}.")


def _jats_sections(xml_text: str) -> list[tuple[str, str]]:
    """``(section, paragraph)`` pairs from a JATS full-text XML (Europe PMC)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out: list[tuple[str, str]] = []

    def text_of(node) -> str:
        return _clean(" ".join(node.itertext()))

    abstract = root.find(".//abstract")
    if abstract is not None:
        out.append(("Abstract", text_of(abstract)))
    body = root.find(".//body")

    def walk(node, path: list[str]):
        title = node.find("title")
        here = path + ([text_of(title)] if title is not None and text_of(title) else [])
        for child in node:
            if child.tag == "p":
                para = text_of(child)
                if para:
                    out.append((" › ".join(here) or "Body", para))
            elif child.tag == "sec":
                walk(child, here)
            elif child.tag in ("fig", "table-wrap"):
                caption = child.find("caption")
                if caption is not None and text_of(caption):
                    out.append((" › ".join(here) or "Body", "[Figure/Table] " + text_of(caption)))

    if body is not None:
        walk(body, [])
    return out


def europepmc_full_text(pmcid_or_ppr: str) -> list[tuple[str, str]]:
    return _jats_sections(_get(f"{EPMC_API}/{urllib.parse.quote(pmcid_or_ppr)}/fullTextXML", accept="application/xml"))


# ---------------------------------------------------------------------------
# OpenAlex (all fields, citation graph)
# ---------------------------------------------------------------------------
def _inverted_abstract(index: dict | None) -> str:
    if not index:
        return ""
    words: list[tuple[int, str]] = []
    for word, positions in index.items():
        for position in positions:
            words.append((position, word))
    return " ".join(word for _pos, word in sorted(words))


def _openalex_record(work: dict) -> dict:
    ids = work.get("ids") or {}
    doi = str(work.get("doi") or ids.get("doi") or "").replace("https://doi.org/", "").lower()
    pmid = str(ids.get("pmid") or "").rsplit("/", 1)[-1] or None
    pmcid = str(ids.get("pmcid") or "").rsplit("/", 1)[-1] or None
    wid = str(work.get("id") or "").rsplit("/", 1)[-1]
    location = work.get("primary_location") or {}
    source = location.get("source") or {}
    oa = work.get("open_access") or {}
    best = work.get("best_oa_location") or {}
    arxiv_id = None
    for loc in work.get("locations") or []:
        landing = str((loc or {}).get("landing_page_url") or "")
        if "arxiv.org/abs/" in landing:
            arxiv_id = re.sub(r"v\d+$", "", landing.rsplit("/abs/", 1)[-1])
            break
    return _record(
        source="openalex", title=_clean(work.get("title") or work.get("display_name")),
        authors=[(a.get("author") or {}).get("display_name") for a in (work.get("authorships") or [])
                 if (a.get("author") or {}).get("display_name")],
        year=work.get("publication_year"), venue=_clean(source.get("display_name")), doi=doi,
        abstract=_clean(_inverted_abstract(work.get("abstract_inverted_index"))),
        url=location.get("landing_page_url") or (f"https://doi.org/{doi}" if doi else work.get("id") or ""),
        pdf_url=best.get("pdf_url") or "", open_access=bool(oa.get("is_oa")), cited_by=work.get("cited_by_count"),
        ids={"openalex": wid, "pmid": pmid, "pmcid": pmcid, "arxiv": arxiv_id},
        referenced_works=[str(r).rsplit("/", 1)[-1] for r in (work.get("referenced_works") or [])][:200],
        concepts=[c.get("display_name") for c in (work.get("concepts") or work.get("topics") or [])[:6]
                  if c.get("display_name")],
    )


def openalex_search(query: str, limit: int = 10, *, sort: str = "relevance", year_from: int | None = None,
                    year_to: int | None = None) -> list[dict]:
    params = {"search": query.strip(), "per_page": str(max(1, min(limit, 50)))}
    filters = []
    if year_from:
        filters.append(f"from_publication_date:{int(year_from)}-01-01")
    if year_to:
        filters.append(f"to_publication_date:{int(year_to)}-12-31")
    if filters:
        params["filter"] = ",".join(filters)
    if sort == "date":
        params["sort"] = "publication_date:desc"
    elif sort == "cited":
        params["sort"] = "cited_by_count:desc"
    data = _json(OPENALEX_API + "/works?" + urllib.parse.urlencode(params))
    return [_openalex_record(work) for work in data.get("results") or []]


def openalex_get(kind: str, value: str) -> dict:
    path = {"openalex": value, "doi": "doi:" + value, "pmid": "pmid:" + value, "pmcid": "pmcid:" + value}.get(kind)
    if not path:
        raise LiteratureError(f"OpenAlex cannot look up {kind} ids.")
    return _openalex_record(_json(f"{OPENALEX_API}/works/{urllib.parse.quote(path, safe=':')}"))


def citations(kind: str, value: str, *, direction: str = "references", limit: int = 25) -> tuple[dict, list[dict]]:
    """``(paper, related)``: the works a paper cites (references) or the works citing it (cited_by)."""
    paper = openalex_get(kind, value)
    wid = paper["ids"].get("openalex")
    limit = max(1, min(limit, 50))
    if direction == "cited_by":
        data = _json(f"{OPENALEX_API}/works?" + urllib.parse.urlencode(
            {"filter": f"cites:{wid}", "per_page": str(limit), "sort": "cited_by_count:desc"}))
        return paper, [_openalex_record(w) for w in data.get("results") or []]
    refs = (paper.get("referenced_works") or [])[:limit]
    if not refs:
        return paper, []
    data = _json(f"{OPENALEX_API}/works?" + urllib.parse.urlencode(
        {"filter": "openalex:" + "|".join(refs), "per_page": str(len(refs))}))
    return paper, [_openalex_record(w) for w in data.get("results") or []]


# ---------------------------------------------------------------------------
# Crossref (DOI metadata for anything else)
# ---------------------------------------------------------------------------
def crossref_get(doi: str) -> dict:
    data = _json(f"{CROSSREF_API}/works/{urllib.parse.quote(doi, safe='/')}").get("message") or {}
    authors = [" ".join(p for p in (a.get("given"), a.get("family")) if p) for a in data.get("author") or []]
    issued = ((data.get("issued") or {}).get("date-parts") or [[None]])[0]
    pdf = ""
    for link in data.get("link") or []:
        if "pdf" in str(link.get("content-type") or ""):
            pdf = link.get("URL") or ""
    return _record(
        source="crossref", title=_clean((data.get("title") or [""])[0]), authors=authors,
        year=issued[0] if issued else None, venue=_clean((data.get("container-title") or [""])[0]),
        doi=str(data.get("DOI") or doi).lower(), abstract=_clean(data.get("abstract")),
        url=data.get("URL") or f"https://doi.org/{doi}", pdf_url=pdf, cited_by=data.get("is-referenced-by-count"),
    )


# ---------------------------------------------------------------------------
# one search over several sources, de-duplicated
# ---------------------------------------------------------------------------
def search(query: str, *, sources: list[str] | None = None, limit: int = 10, sort: str = "relevance",
           year_from: int | None = None, year_to: int | None = None) -> dict:
    """Search the chosen sources; returns ``{"results": [...], "errors": {...}}`` merged by paper key."""
    chosen = [s for s in (sources or ["arxiv", "europepmc", "openalex"]) if s in SOURCES] or ["arxiv"]
    per = max(3, min(limit, 25))
    errors: dict[str, str] = {}
    lists: list[list[dict]] = []
    for source in chosen:
        try:
            if source == "arxiv":
                rows = arxiv_search(query, per, sort="date" if sort == "date" else "relevance")
                if year_from or year_to:
                    rows = [r for r in rows if r.get("year") and (year_from or 0) <= r["year"] <= (year_to or 9999)]
            elif source == "europepmc":
                rows = europepmc_search(query, per, sort=sort, year_from=year_from, year_to=year_to)
            elif source == "preprints":
                rows = europepmc_search(query, per, preprints_only=True, sort=sort, year_from=year_from,
                                        year_to=year_to)
            else:
                rows = openalex_search(query, per, sort=sort, year_from=year_from, year_to=year_to)
        except LiteratureError as exc:
            errors[source] = str(exc)
            continue
        lists.append(rows)
    # Round-robin over the sources (each list is already in its source's relevance order),
    # merging records that are the same paper.
    merged: dict[str, dict] = {}
    order: list[str] = []
    for rank in range(max((len(rows) for rows in lists), default=0)):
        for rows in lists:
            if rank >= len(rows):
                continue
            row = rows[rank]
            key = paper_key(row)
            if key in merged:
                _merge(merged[key], row)
            else:
                merged[key] = row
                order.append(key)
    results = [merged[k] for k in order]
    if sort == "date":
        results.sort(key=lambda r: r.get("year") or 0, reverse=True)
    elif sort == "cited":
        results.sort(key=lambda r: r.get("cited_by") or 0, reverse=True)
    return {"results": results[:limit], "errors": errors, "sources": chosen}


def _merge(into: dict, other: dict) -> None:
    for field in ("abstract", "pdf_url", "venue", "doi", "url"):
        if not into.get(field) and other.get(field):
            into[field] = other[field]
    if other.get("open_access"):
        into["open_access"] = True
    if (other.get("cited_by") or 0) > (into.get("cited_by") or 0):
        into["cited_by"] = other["cited_by"]
    into["ids"] = {**(other.get("ids") or {}), **(into.get("ids") or {})}
    into.setdefault("also_in", []).append(other.get("source"))


def get(identifier: str) -> dict:
    """Full metadata for one paper id, from the best source for that id."""
    kind, value = parse_id(identifier)
    if kind == "arxiv":
        return arxiv_get(value)
    if kind in ("pmid", "pmcid", "ppr"):
        try:
            return europepmc_get(kind, value)
        except LiteratureError:
            if kind in ("pmid", "pmcid"):
                return openalex_get(kind, value)
            raise
    if kind == "openalex":
        return openalex_get(kind, value)
    # DOI: OpenAlex has most, Crossref has the rest; Europe PMC adds PMCID for full text.
    record = None
    for fetch in (lambda: openalex_get("doi", value), lambda: crossref_get(value)):
        try:
            record = fetch()
            break
        except LiteratureError:
            continue
    if record is None:
        raise LiteratureError(f"No metadata found for doi:{value}.")
    if not record["ids"].get("pmcid"):
        try:
            epmc = europepmc_get("doi", value)
            _merge(record, epmc)
        except LiteratureError:
            pass
    return record


# ---------------------------------------------------------------------------
# full text
# ---------------------------------------------------------------------------
class _ArxivHtml(HTMLParser):
    """Sections and paragraphs from arXiv's HTML rendering (LaTeXML)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[tuple[str, str]] = []
        self.section = "Body"
        self._buf: list[str] = []
        self._mode: str | None = None
        self._depth = 0
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        cls = dict(attrs).get("class") or ""
        if tag in ("script", "style", "math", "nav", "footer") or "ltx_bibliography" in cls:
            self._skip += 1
            return
        if self._skip:
            return
        if tag in ("h2", "h3", "h4"):
            self._flush()
            self._mode, self._buf = "h", []
        elif tag == "p" and self._mode is None:
            self._mode, self._buf = "p", []
        elif tag == "figcaption" and self._mode is None:
            self._mode, self._buf = "c", []

    def handle_endtag(self, tag):
        if tag in ("script", "style", "math", "nav", "footer") and self._skip:
            self._skip -= 1
            return
        if self._skip:
            if tag == "section":
                pass
            return
        if (tag in ("h2", "h3", "h4") and self._mode == "h") or (tag == "p" and self._mode == "p") or \
                (tag == "figcaption" and self._mode == "c"):
            self._flush()

    def handle_data(self, data):
        if self._mode and not self._skip:
            self._buf.append(data)

    def _flush(self):
        text = _clean(" ".join(self._buf))
        if self._mode == "h" and text:
            self.section = text[:160]
        elif self._mode == "p" and len(text) > 30:
            self.out.append((self.section, text))
        elif self._mode == "c" and text:
            self.out.append((self.section, "[Figure/Table] " + text))
        self._mode, self._buf = None, []


def arxiv_full_text(arxiv_id: str) -> tuple[list[tuple[str, str]], str]:
    """``(sections, how)``: arXiv's HTML when it exists, else the PDF's text by page."""
    try:
        page = _get(f"https://arxiv.org/html/{arxiv_id}", accept="text/html")
        parser = _ArxivHtml()
        parser.feed(page)
        if sum(len(t) for _s, t in parser.out) > 2000:
            return parser.out, "arxiv-html"
    except LiteratureError:
        pass
    return pdf_sections(f"https://arxiv.org/pdf/{arxiv_id}"), "pdf"


def pdf_sections(url: str) -> list[tuple[str, str]]:
    try:
        data, ctype, _final = websearch._open_bytes(url, accept="application/pdf")
    except websearch.WebError as exc:
        raise LiteratureError(str(exc)) from exc
    if not data.startswith(b"%PDF") and "pdf" not in ctype:
        raise LiteratureError("The full-text link did not return a PDF.")
    try:
        text = websearch.pdf_text(data, max_pages=60)
    except websearch.WebError as exc:
        raise LiteratureError(str(exc)) from exc
    out: list[tuple[str, str]] = []
    pages = re.split(r"\[page (\d+)\]\n", text)
    # pages = ["", "1", text1, "2", text2, ...]
    for index in range(1, len(pages) - 1, 2):
        body = pages[index + 1].strip()
        if body:
            out.append((f"Page {pages[index]}", body))
    return out


def unpaywall_pdf(doi: str) -> str:
    """The open-access PDF of a DOI according to Unpaywall (``""`` when there is none or no address is set)."""
    if not doi or not service_keys.key("contact"):
        return ""
    data = _json(f"{UNPAYWALL_API}/{urllib.parse.quote(doi, safe='/')}")
    places = [data.get("best_oa_location") or {}, *(data.get("oa_locations") or [])]
    return next((p["url_for_pdf"] for p in places if p.get("url_for_pdf")), "")


def full_text(record: dict) -> tuple[list[tuple[str, str]], str]:
    """Open-access full text for a record: ``(sections, how)``; ``([], reason)`` when there is none."""
    ids = record.get("ids") or {}
    attempts = []
    if ids.get("arxiv"):
        attempts.append(("arxiv", lambda: arxiv_full_text(ids["arxiv"])))
    if ids.get("pmcid"):
        attempts.append(("europepmc", lambda: (europepmc_full_text(ids["pmcid"]), "europepmc-xml")))
    if ids.get("ppr"):
        attempts.append(("europepmc", lambda: (europepmc_full_text(ids["ppr"]), "europepmc-xml")))
    if record.get("pdf_url"):
        attempts.append(("pdf", lambda: (pdf_sections(record["pdf_url"]), "pdf")))
    errors = []
    for name, attempt in attempts:
        try:
            sections, how = attempt()
            if sections and sum(len(t) for _s, t in sections) > 1000:
                return sections, how
            errors.append(f"{name}: no usable text")
        except LiteratureError as exc:
            errors.append(f"{name}: {exc}")
    try:
        pdf = unpaywall_pdf(str(record.get("doi") or ""))
        if pdf and pdf != record.get("pdf_url"):
            sections = pdf_sections(pdf)
            if sum(len(t) for _s, t in sections) > 1000:
                return sections, "unpaywall-pdf"
            errors.append("unpaywall: no usable text")
    except LiteratureError as exc:
        errors.append(f"unpaywall: {exc}")
    return [], ("; ".join(errors) if errors else "no open-access full text is known for this paper")
