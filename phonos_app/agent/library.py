"""The paper library: papers saved to a project (or a user's own space) with their
text split into passages and indexed for search.

* Keyword search everywhere: SQLite FTS5 with BM25, PostgreSQL ``tsvector`` with
  ``ts_rank_cd``, and a LIKE scan when neither index exists.
* Optional semantic search: when ``PHONOS_EMBED_URL`` (an OpenAI-compatible
  ``/embeddings`` endpoint) and ``PHONOS_EMBED_MODEL`` are set, passages are embedded
  on import and search blends cosine similarity with the keyword rank.
* Every passage returned carries a citation handle ``[P<paper>:<seq>]`` the model
  quotes back, so claims can be traced to the exact passage.

Scopes are the graph's: ``project:<id>`` or ``user:<id>``.
"""

from __future__ import annotations

import json
import math
import os
import re
import urllib.request

from .db import as_dict, as_dicts, ensure_schema, has_fts, is_sqlite, load_json

CHUNK_CHARS = 1200
MAX_CHUNKS = 400          # ~480k characters: long reviews still fit, books do not
MAX_PAPERS = 2000         # per scope
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]{1,40}")
_STOP = set("""a an and are as at be by for from has have in into is it its of on or that the this to was
were which with we our their these those than then there can may also using used use based""".split())


class LibraryError(Exception):
    pass


# ---------------------------------------------------------------------------
# chunking
# ---------------------------------------------------------------------------
def chunk_sections(sections: list[tuple[str, str]], size: int = CHUNK_CHARS) -> list[dict]:
    """Pack paragraphs into passages of about ``size`` characters, never across sections."""
    chunks: list[dict] = []
    for section, text in sections:
        page = None
        match = re.match(r"Page (\d+)$", section or "")
        if match:
            page = int(match.group(1))
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n|\n(?=[A-Z])", text or "") if p.strip()] or [text or ""]
        buf = ""
        for para in paragraphs:
            while len(para) > size * 1.5:
                cut = para.rfind(". ", 0, size)
                cut = cut + 1 if cut > size // 3 else size
                if buf:
                    chunks.append({"section": section, "page": page, "text": buf.strip()})
                    buf = ""
                chunks.append({"section": section, "page": page, "text": para[:cut].strip()})
                para = para[cut:].strip()
            if len(buf) + len(para) + 1 > size and buf:
                chunks.append({"section": section, "page": page, "text": buf.strip()})
                buf = ""
            buf = (buf + "\n" + para) if buf else para
        if buf.strip():
            chunks.append({"section": section, "page": page, "text": buf.strip()})
    out = [c for c in chunks if len(c["text"]) >= 40]
    for seq, chunk in enumerate(out[:MAX_CHUNKS], start=1):
        chunk["seq"] = seq
    return out[:MAX_CHUNKS]


# ---------------------------------------------------------------------------
# embeddings (optional)
# ---------------------------------------------------------------------------
def embeddings_enabled() -> bool:
    return bool(os.environ.get("PHONOS_EMBED_URL") and os.environ.get("PHONOS_EMBED_MODEL"))


def embed(texts: list[str]) -> list[list[float]] | None:
    """Vectors for ``texts`` from the configured endpoint; None when not configured or it fails."""
    if not embeddings_enabled() or not texts:
        return None
    url = os.environ["PHONOS_EMBED_URL"].rstrip("/")
    if not url.endswith("/embeddings"):
        url += "/embeddings"
    headers = {"Content-Type": "application/json"}
    if os.environ.get("PHONOS_EMBED_KEY"):
        headers["Authorization"] = "Bearer " + os.environ["PHONOS_EMBED_KEY"]
    vectors: list[list[float]] = []
    try:
        for start in range(0, len(texts), 64):
            body = json.dumps({"model": os.environ["PHONOS_EMBED_MODEL"],
                               "input": [t[:6000] for t in texts[start:start + 64]]}).encode()
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - admin-configured URL
                data = json.loads(response.read().decode("utf-8"))
            rows = sorted(data.get("data") or [], key=lambda r: r.get("index", 0))
            vectors.extend([[round(float(x), 6) for x in row.get("embedding") or []] for row in rows])
    except Exception:  # noqa: BLE001 - search falls back to keywords
        return None
    return vectors if len(vectors) == len(texts) else None


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


# ---------------------------------------------------------------------------
# papers
# ---------------------------------------------------------------------------
def _paper_out(row: dict | None, *, brief: bool = False) -> dict | None:
    if not row:
        return None
    out = {
        "id": row["id"], "key": row["paper_key"], "source": row.get("source") or "",
        "title": row["title"], "authors": load_json(row.get("authors"), []) or [],
        "year": row.get("year"), "venue": row.get("venue") or "", "doi": row.get("doi") or "",
        "url": row.get("url") or "", "full_text": bool(row.get("full_text")),
        "chunks": int(row.get("chunks") or 0), "chars": int(row.get("chars") or 0),
        "tags": load_json(row.get("tags"), []) or [], "added": str(row.get("created_at") or "")[:19],
        "cite": f"P{row['id']}",
    }
    if not brief:
        out.update({"abstract": row.get("abstract") or "", "pdf_url": row.get("pdf_url") or "",
                    "notes": row.get("notes") or "", "meta": load_json(row.get("meta"), {}) or {}})
    return out


def get_paper(db, scope: str, ref) -> dict | None:
    """A paper by its numeric id, ``P<id>`` handle or paper key (``doi:...``, ``arxiv:...``)."""
    ensure_schema(db)
    text = str(ref or "").strip()
    match = re.match(r"^P?(\d+)$", text, re.I)
    if match:
        row = db.execute("SELECT * FROM phonos_agent_papers WHERE scope_key = %s AND id = %s",
                         (scope, int(match.group(1)))).fetchone()
    else:
        key = text.lower() if text.lower().startswith("doi:") else text
        row = db.execute("SELECT * FROM phonos_agent_papers WHERE scope_key = %s AND paper_key = %s",
                         (scope, key)).fetchone()
    return _paper_out(as_dict(row))


def list_papers(db, scope: str, *, text: str = "", tag: str = "", limit: int = 50) -> list[dict]:
    ensure_schema(db)
    sql = "SELECT * FROM phonos_agent_papers WHERE scope_key = %s"
    params: list = [scope]
    if text:
        sql += " AND (LOWER(title) LIKE %s OR LOWER(COALESCE(authors, '')) LIKE %s OR LOWER(COALESCE(abstract, '')) LIKE %s)"
        like = f"%{text.lower()}%"
        params += [like, like, like]
    if tag:
        sql += " AND LOWER(COALESCE(tags, '')) LIKE %s"
        params.append(f'%"{tag.lower()}"%')
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 50), 500)))
    return [_paper_out(r, brief=True) for r in as_dicts(db.execute(sql, tuple(params)).fetchall())]


def count(db, scope: str) -> int:
    ensure_schema(db)
    row = as_dict(db.execute("SELECT COUNT(*) AS n FROM phonos_agent_papers WHERE scope_key = %s", (scope,)).fetchone())
    return int((row or {}).get("n") or 0)


def add_paper(db, scope: str, record: dict, *, sections: list[tuple[str, str]] | None = None,
              full_text_how: str = "", user_id: int | None = None, chat_id: int | None = None,
              tags: list[str] | None = None, notes: str = "") -> dict:
    """Save a paper (normalised record from :mod:`literature`) and index its passages.

    Without full text the abstract is indexed, so every saved paper is searchable.
    Saving a paper again refreshes its metadata and, when new text is given, its passages.
    """
    from .literature import paper_key

    ensure_schema(db)
    title = " ".join(str(record.get("title") or "").split())[:500]
    if not title:
        raise LibraryError("A paper needs a title.")
    key = paper_key(record)
    existing = as_dict(db.execute("SELECT id, full_text, tags FROM phonos_agent_papers WHERE scope_key = %s AND paper_key = %s",
                                  (scope, key)).fetchone())
    if not existing and count(db, scope) >= MAX_PAPERS:
        raise LibraryError(f"The library holds at most {MAX_PAPERS} papers; remove some first.")
    abstract = str(record.get("abstract") or "")[:20000]
    clean_tags = sorted({str(t).strip().lower()[:40] for t in (tags or []) if str(t).strip()})
    if existing:
        clean_tags = sorted(set(load_json(existing.get("tags"), []) or []) | set(clean_tags))
    meta = {k: record.get(k) for k in ("ids", "cited_by", "open_access", "published", "categories", "concepts")
            if record.get(k)}
    if full_text_how:
        meta["full_text_from"] = full_text_how
    values = (record.get("source") or "", record.get("id") or key, str(record.get("doi") or "").lower(), title,
              json.dumps(list(record.get("authors") or [])[:60]), record.get("year"),
              str(record.get("venue") or "")[:300], abstract, str(record.get("url") or "")[:1000],
              str(record.get("pdf_url") or "")[:1000], json.dumps(clean_tags), json.dumps(meta))
    if existing:
        paper_id = existing["id"]
        db.execute(
            "UPDATE phonos_agent_papers SET source = %s, external_id = %s, doi = %s, title = %s, authors = %s, "
            "year = %s, venue = %s, abstract = %s, url = %s, pdf_url = %s, tags = %s, meta = %s, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            values + (paper_id,),
        )
        if notes:
            db.execute("UPDATE phonos_agent_papers SET notes = %s WHERE id = %s", (notes[:4000], paper_id))
    else:
        cursor = db.execute(
            "INSERT INTO phonos_agent_papers (scope_key, paper_key, source, external_id, doi, title, authors, year, "
            "venue, abstract, url, pdf_url, tags, meta, notes, added_by, chat_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (scope, key) + values + (notes[:4000] or None, user_id, chat_id),
        )
        paper_id = cursor.lastrowid
    reindex = bool(sections) or not existing or not existing.get("full_text")
    if reindex:
        body = list(sections or [])
        has_full = bool(body)
        if not body and abstract:
            body = [("Abstract", abstract)]
        _index(db, scope, paper_id, chunk_sections(body))
        chars = sum(len(t) for _s, t in body)
        db.execute("UPDATE phonos_agent_papers SET full_text = %s, chars = %s, "
                   "chunks = (SELECT COUNT(*) FROM phonos_agent_paper_chunks WHERE paper_id = %s) WHERE id = %s",
                   (1 if has_full else 0, chars, paper_id, paper_id))
    db.commit()
    paper = get_paper(db, scope, paper_id)
    paper["created"] = not existing
    return paper


def _index(db, scope: str, paper_id: int, chunks: list[dict]) -> None:
    _drop_chunks(db, scope, paper_id)
    vectors = embed([f"{c['section']}\n{c['text']}" for c in chunks]) if chunks else None
    fts = has_fts(db)
    for index, chunk in enumerate(chunks):
        vec = json.dumps(vectors[index]) if vectors else None
        cursor = db.execute(
            "INSERT INTO phonos_agent_paper_chunks (paper_id, scope_key, seq, section, page, text, embedding) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (paper_id, scope, chunk["seq"], (chunk.get("section") or "")[:300], chunk.get("page"), chunk["text"], vec),
        )
        if fts:
            db.execute("INSERT INTO phonos_agent_paper_fts (text, section, chunk_id, paper_id, scope_key) "
                       "VALUES (%s, %s, %s, %s, %s)",
                       (chunk["text"], chunk.get("section") or "", cursor.lastrowid, paper_id, scope))


def _drop_chunks(db, scope: str, paper_id: int) -> None:
    if has_fts(db):
        db.execute("DELETE FROM phonos_agent_paper_fts WHERE paper_id = %s AND scope_key = %s", (paper_id, scope))
    db.execute("DELETE FROM phonos_agent_paper_chunks WHERE paper_id = %s AND scope_key = %s", (paper_id, scope))


def remove_paper(db, scope: str, ref) -> dict:
    paper = get_paper(db, scope, ref)
    if not paper:
        raise LibraryError(f"No paper {ref} in this library.")
    _drop_chunks(db, scope, paper["id"])
    db.execute("DELETE FROM phonos_agent_papers WHERE id = %s AND scope_key = %s", (paper["id"], scope))
    db.commit()
    return paper


def update_paper(db, scope: str, ref, *, tags: list[str] | None = None, notes: str | None = None) -> dict:
    paper = get_paper(db, scope, ref)
    if not paper:
        raise LibraryError(f"No paper {ref} in this library.")
    if tags is not None:
        clean = sorted({str(t).strip().lower()[:40] for t in tags if str(t).strip()})
        db.execute("UPDATE phonos_agent_papers SET tags = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                   (json.dumps(clean), paper["id"]))
    if notes is not None:
        db.execute("UPDATE phonos_agent_papers SET notes = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                   (str(notes)[:4000], paper["id"]))
    db.commit()
    return get_paper(db, scope, paper["id"])


def read_passages(db, scope: str, ref, *, start: int = 1, count_: int = 8, section: str = "") -> dict:
    paper = get_paper(db, scope, ref)
    if not paper:
        raise LibraryError(f"No paper {ref} in this library.")
    sql = "SELECT seq, section, page, text FROM phonos_agent_paper_chunks WHERE paper_id = %s"
    params: list = [paper["id"]]
    if section:
        sql += " AND LOWER(COALESCE(section, '')) LIKE %s"
        params.append(f"%{section.lower()}%")
    else:
        sql += " AND seq >= %s"
        params.append(max(1, int(start or 1)))
    sql += " ORDER BY seq LIMIT %s"
    params.append(max(1, min(int(count_ or 8), 30)))
    rows = as_dicts(db.execute(sql, tuple(params)).fetchall())
    sections = as_dicts(db.execute(
        "SELECT section, MIN(seq) AS first FROM phonos_agent_paper_chunks WHERE paper_id = %s "
        "GROUP BY section ORDER BY MIN(seq)", (paper["id"],)).fetchall())
    return {
        "paper": paper,
        "passages": [{"cite": f"P{paper['id']}:{r['seq']}", "seq": r["seq"], "section": r.get("section") or "",
                      "page": r.get("page"), "text": r["text"]} for r in rows],
        "outline": [{"section": s.get("section") or "", "first": s.get("first")} for s in sections][:80],
    }


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------
def query_terms(text: str) -> list[str]:
    seen: list[str] = []
    for token in _TOKEN.findall(text or ""):
        low = token.lower()
        if low not in _STOP and low not in seen:
            seen.append(low)
    return seen[:24]


def search(db, scope: str, query: str, *, limit: int = 8, paper_ids: list[int] | None = None,
           per_paper: int = 3) -> list[dict]:
    """Passages that best match ``query``: ``[{cite, paper_id, title, section, text, score}]``."""
    ensure_schema(db)
    terms = query_terms(query)
    if not terms:
        return []
    limit = max(1, min(int(limit or 8), 40))
    pool = limit * 6
    rows = _keyword(db, scope, terms, pool, paper_ids)
    if embeddings_enabled():
        rows = _blend_semantic(db, scope, query, rows, pool, paper_ids)
    # Diversity: at most ``per_paper`` passages from one paper.
    out, per = [], {}
    for row in rows:
        pid = row["paper_id"]
        if per.get(pid, 0) >= per_paper:
            continue
        per[pid] = per.get(pid, 0) + 1
        out.append(row)
        if len(out) >= limit:
            break
    if not out:
        return []
    titles = {r["id"]: r for r in as_dicts(db.execute(
        "SELECT id, title, year, authors, doi FROM phonos_agent_papers WHERE id IN (%s)"
        % ",".join(str(int(r["paper_id"])) for r in out)).fetchall())}
    results = []
    for row in out:
        paper = titles.get(row["paper_id"]) or {}
        authors = load_json(paper.get("authors"), []) or []
        results.append({
            "cite": f"P{row['paper_id']}:{row['seq']}", "paper_id": row["paper_id"], "seq": row["seq"],
            "title": paper.get("title") or "", "year": paper.get("year"),
            "first_author": (authors[0].split()[-1] if authors else ""), "doi": paper.get("doi") or "",
            "section": row.get("section") or "", "page": row.get("page"), "text": row["text"],
            "score": round(float(row.get("score") or 0), 4),
        })
    return results


def _paper_filter(paper_ids: list[int] | None, column: str) -> str:
    if not paper_ids:
        return ""
    return f" AND {column} IN (" + ",".join(str(int(p)) for p in paper_ids[:200]) + ")"


def _keyword(db, scope: str, terms: list[str], pool: int, paper_ids: list[int] | None) -> list[dict]:
    if is_sqlite() and has_fts(db):
        match = " OR ".join('"' + t.replace('"', "") + '"' for t in terms)
        try:
            rows = as_dicts(db.execute(
                "SELECT c.id, c.paper_id, c.seq, c.section, c.page, c.text, bm25(phonos_agent_paper_fts) AS rank "
                "FROM phonos_agent_paper_fts f JOIN phonos_agent_paper_chunks c ON c.id = f.chunk_id "
                "WHERE phonos_agent_paper_fts MATCH %s AND f.scope_key = %s" + _paper_filter(paper_ids, "c.paper_id") +
                " ORDER BY rank LIMIT %s", (match, scope, pool)).fetchall())
            for row in rows:
                row["score"] = -float(row.pop("rank") or 0)  # bm25: lower is better
            return rows
        except Exception:  # noqa: BLE001 - malformed MATCH: fall back to LIKE
            db.rollback()
    if not is_sqlite():
        tsquery = " | ".join(re.sub(r"[^a-z0-9]", "", t) + ":*" for t in terms if re.sub(r"[^a-z0-9]", "", t))
        try:
            rows = as_dicts(db.execute(
                "SELECT id, paper_id, seq, section, page, text, ts_rank_cd(to_tsvector('english', "
                "coalesce(section, '') || ' ' || coalesce(text, '')), to_tsquery('english', %s)) AS score "
                "FROM phonos_agent_paper_chunks WHERE scope_key = %s AND to_tsvector('english', "
                "coalesce(section, '') || ' ' || coalesce(text, '')) @@ to_tsquery('english', %s)"
                + _paper_filter(paper_ids, "paper_id") + " ORDER BY score DESC LIMIT %s",
                (tsquery, scope, tsquery, pool)).fetchall())
            return rows
        except Exception:  # noqa: BLE001
            db.rollback()
    # LIKE scan, scored by how many terms (and how often) appear.
    clauses = " OR ".join(["LOWER(text) LIKE %s"] * len(terms))
    rows = as_dicts(db.execute(
        "SELECT id, paper_id, seq, section, page, text FROM phonos_agent_paper_chunks WHERE scope_key = %s AND ("
        + clauses + ")" + _paper_filter(paper_ids, "paper_id") + " LIMIT %s",
        (scope, *[f"%{t}%" for t in terms], pool * 4)).fetchall())
    for row in rows:
        low = row["text"].lower()
        row["score"] = sum((1 + math.log(1 + low.count(t))) for t in terms if t in low)
    rows.sort(key=lambda r: r["score"], reverse=True)
    return rows[:pool]


def _blend_semantic(db, scope: str, query: str, rows: list[dict], pool: int, paper_ids) -> list[dict]:
    vectors = embed([query])
    if not vectors:
        return rows
    qvec = vectors[0]
    candidates = as_dicts(db.execute(
        "SELECT id, paper_id, seq, section, page, text, embedding FROM phonos_agent_paper_chunks "
        "WHERE scope_key = %s AND embedding IS NOT NULL" + _paper_filter(paper_ids, "paper_id")
        + " ORDER BY id DESC LIMIT 4000", (scope,)).fetchall())
    semantic = []
    for row in candidates:
        sim = _cosine(qvec, load_json(row.pop("embedding"), []) or [])
        if sim > 0:
            row["score"] = sim
            semantic.append(row)
    semantic.sort(key=lambda r: r["score"], reverse=True)
    # Reciprocal rank fusion of the keyword and semantic lists.
    fused: dict[int, dict] = {}
    for ranked in (rows, semantic[:pool]):
        for rank, row in enumerate(ranked):
            item = fused.setdefault(row["id"], dict(row, score=0.0))
            item["score"] += 1.0 / (60 + rank)
    return sorted(fused.values(), key=lambda r: r["score"], reverse=True)


def context_block(db, scope: str, query: str, *, limit: int = 4, max_chars: int = 3200) -> str:
    """Passages from the library relevant to ``query``, formatted for the system prompt."""
    if not count(db, scope):
        return ""
    hits = search(db, scope, query, limit=limit, per_paper=2)
    if not hits:
        return ""
    lines, used = [], 0
    for hit in hits:
        text = hit["text"][:900]
        label = f"[{hit['cite']}] {hit['first_author'] or ''} {hit['year'] or ''} — {hit['title'][:120]}"
        if hit["section"]:
            label += f" · {hit['section'][:60]}"
        entry = f"{label.strip()}\n{text}"
        if used + len(entry) > max_chars:
            break
        lines.append(entry)
        used += len(entry)
    return "\n\n".join(lines)


def bibtex(paper: dict) -> str:
    """A BibTeX entry for a library paper."""
    authors = paper.get("authors") or []
    last = re.sub(r"[^A-Za-z]", "", (authors[0].split()[-1] if authors else "anon")) or "anon"
    word = next((w for w in re.findall(r"[A-Za-z]{4,}", paper.get("title") or "") if w.lower() not in _STOP), "paper")
    key = f"{last.lower()}{paper.get('year') or ''}{word.lower()}"
    ids = (paper.get("meta") or {}).get("ids") or {}
    fields = [("title", "{" + (paper.get("title") or "") + "}"), ("author", " and ".join(authors[:40])),
              ("year", str(paper.get("year") or "")), ("journal", paper.get("venue") or ""),
              ("doi", paper.get("doi") or ""), ("url", paper.get("url") or "")]
    kind = "article"
    if ids.get("arxiv") and not paper.get("doi"):
        kind = "misc"
        fields += [("eprint", ids["arxiv"]), ("archivePrefix", "arXiv")]
    body = ",\n".join(f"  {name} = {{{value}}}" for name, value in fields if value)
    return f"@{kind}{{{key},\n{body}\n}}"
