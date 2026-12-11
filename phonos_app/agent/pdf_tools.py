"""Copilot tools for reading PDFs closely: papers, supplements, manuscripts, scanned reports.

``pdf_open`` gives the map of a document (pages, sections, figures and tables, scanned pages); ``pdf_read``
reads pages or a named section as text in reading order; ``pdf_search`` finds where something is said;
``pdf_tables`` and ``pdf_figures`` pull out tables and figures; ``pdf_page_image`` shows a page or a zoomed
region to a model that takes images (the way to read a plot or a gel); ``pdf_references`` parses the
reference list; ``pdf_to_library`` puts the PDF into the project's paper library so passages can be searched
and cited like any saved paper.

A ``source`` is a workspace path, ``file:<id>``, ``job:<id>/<name>``, an open-access paper id or a public URL
(see ``doc_sources``).  Every tool opens the document afresh, keeps no state, and checks access like the others.
"""

from __future__ import annotations

import base64
import re

from . import doc_sources, library, literature, ocr, pdf_docs
from .platform_tools import _graph_scope
from .tools import ToolContext, ToolError, ToolSpec, _int, _schema, _text

DEFAULT_CHARS = 12000
MAX_CHARS = 40000
NODE = "pack:docs.pdf"

SOURCE = {"type": "string", "description": "A workspace path (chat attachments are in attachments/chat-<id>/), "
          "file:<id>, job:<job id>/<name>, an open-access paper id (arxiv:…, doi:…, pmcid:…) or a public URL."}
PAGES = {"type": "string", "description": "Pages, 1-based: '1-3,7', '5-' (to the end) or 'all'."}


def _doc(ctx: ToolContext, args: dict, *, keep: bool = False):
    loaded = doc_sources.load(ctx, args.get("source"))
    try:
        return pdf_docs.open_pdf(loaded.data, loaded.name), loaded
    except pdf_docs.PdfError as exc:
        raise ToolError(f"{loaded.name}: {exc}", kind="invalid_args") from exc


def _guard(fn, *a, **k):
    try:
        return fn(*a, **k)
    except pdf_docs.PdfError as exc:
        raise ToolError(str(exc), kind="invalid_args") from exc


def _png(data: bytes) -> dict:
    return {"media_type": "image/png", "data": base64.b64encode(data).decode("ascii")}


def _page_text(doc: pdf_docs.Doc, page: int, notes: list[str], *, allow_ocr: bool = True) -> str:
    text = doc.text(page)
    facts = doc.page_facts(page)
    if facts["scanned"] and allow_ocr:
        if ocr.engine() and doc.engine == "pymupdf":
            try:
                png, _size = doc.render(page, zoom=2.5)
                text = "\n".join(line["text"] for line in ocr.read(png))
                notes.append(f"Page {page} is a scan; its text was recognised by OCR and may contain errors.")
            except (RuntimeError, pdf_docs.PdfError, OSError) as exc:
                notes.append(f"Page {page} is a scan and OCR failed ({exc}).")
        else:
            notes.append(f"Page {page} is a scan without a text layer. Look at it with pdf_page_image (a model that "
                         "takes images can read it); OCR is not installed on this server.")
    return text


def _section_pages(doc: pdf_docs.Doc, wanted: str) -> tuple[list[int], str, str]:
    """``(pages, start heading, end heading)`` of the section named ``wanted`` (substring, case-insensitive)."""
    sections = doc.sections()
    if not sections:
        raise ToolError("No section headings were found in this PDF. Read by pages instead (pages='1-4').", kind="not_found")
    wanted_l = wanted.strip().lower()
    for i, item in enumerate(sections):
        if wanted_l in item["name"].lower():
            end_page = doc.n
            end_name = ""
            for later in sections[i + 1:]:
                if later["page"] >= item["page"] and later["name"] != item["name"]:
                    end_page, end_name = later["page"], later["name"]
                    break
            return list(range(item["page"], max(item["page"], end_page) + 1)), item["name"], end_name
    raise ToolError(f"No section named '{wanted}'. Found: " + ", ".join(f"{s['name']} (p. {s['page']})" for s in sections),
                    kind="not_found")


def _trim_section(text: str, start: str, end: str, first: bool, last: bool) -> str:
    if first and start:
        match = re.search(rf"(?im)^\s*(?:\d{{1,2}}[.)]?\s+)?{re.escape(start)}\s*:?\s*$", text)
        if match:
            text = text[match.end():]
    if last and end:
        match = re.search(rf"(?im)^\s*(?:\d{{1,2}}[.)]?\s+)?{re.escape(end)}\s*:?\s*$", text)
        if match:
            text = text[:match.start()]
    return text.strip()


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------
def pdf_open(ctx: ToolContext, args: dict) -> dict:
    doc, loaded = _doc(ctx, args)
    try:
        meta = doc.meta()
        facts = [doc.page_facts(p) for p in range(1, min(doc.n, 400) + 1)]
        scanned = [f["page"] for f in facts if f["scanned"]]
        total_chars = sum(f["chars"] for f in facts)
        title = meta.get("title") or doc.title_guess()
        captions = doc.captions(list(range(1, min(doc.n, 400) + 1)))
        figures = [c for c in captions if c["kind"].lower().endswith(("figure", "scheme", "box"))]
        tables = [c for c in captions if c["kind"].lower().endswith("table")]
        out = {
            "ok": True, "name": loaded.name, "origin": loaded.origin, "pages": doc.n, "engine": doc.engine,
            "title": title, "metadata": meta, "doi": doc.doi() or None, "text_characters": total_chars,
            "sections": doc.sections()[:30], "outline": doc.outline()[:40],
            "figures": [{"label": f"{c['kind']} {c['label']}", "page": c["page"], "caption": c["text"][:160]}
                        for c in figures[:40]],
            "tables": [{"label": f"{c['kind']} {c['label']}", "page": c["page"], "caption": c["text"][:160]}
                       for c in tables[:40]],
            "scanned_pages": scanned[:100], "features": pdf_docs.features(),
        }
        if doc.n <= 40:
            out["page_previews"] = [{"page": p, "chars": f["chars"], "starts": re.sub(r"\s+", " ", doc.text(p, clean=True))[:90]}
                                    for p, f in zip(range(1, doc.n + 1), facts)]
        if loaded.workspace_path:
            out["path"] = loaded.workspace_path
        elif args.get("save") and loaded.origin in ("web", "paper"):
            saved = doc_sources.save_to_workspace(ctx, f"papers/{doc_sources.slug(title or loaded.name)}.pdf",
                                                  loaded.data, "pdf_open")
            if saved:
                out["path"] = saved
        notes = []
        if scanned:
            notes.append(f"{len(scanned)} page(s) have no text layer (scans)."
                         + (" OCR is available." if ocr.engine() else " No OCR engine is installed."))
        if doc.engine != "pymupdf":
            notes.append("PyMuPDF is not installed: reading order, tables, figures and page images are unavailable.")
        if total_chars < 200 * doc.n and not scanned and doc.n:
            notes.append("Very little text per page: the document may be mostly figures.")
        out["notes"] = notes
        out["summary"] = (f"{loaded.name}: {doc.n} pages, \"{(title or 'untitled')[:90]}\"; "
                          f"{len(figures)} figure and {len(tables)} table captions"
                          + (f", {len(scanned)} scanned page(s)" if scanned else "") + ".")
        out["hint"] = ("Read with pdf_read (pages= or section=), find with pdf_search, see a page with pdf_page_image, "
                       "put it in the library with pdf_to_library to cite passages.")
        return out
    finally:
        doc.close()


def pdf_read(ctx: ToolContext, args: dict) -> dict:
    doc, loaded = _doc(ctx, args)
    try:
        max_chars = max(1000, min(_int(args.get("max_chars"), default=DEFAULT_CHARS) or DEFAULT_CHARS, MAX_CHARS))
        notes: list[str] = []
        start_name = end_name = ""
        section = _text(args.get("section"), 80)
        if section:
            pages, start_name, end_name = _section_pages(doc, section)
        else:
            pages = _guard(pdf_docs.parse_pages, args.get("pages"), doc.n, default_all=not args.get("pages") and doc.n <= 3)
        parts: list[str] = []
        used = 0
        done: list[int] = []
        for index, page in enumerate(pages):
            text = _page_text(doc, page, notes)
            if section:
                text = _trim_section(text, start_name, end_name, index == 0, index == len(pages) - 1)
            block = f"[page {page}]\n{text}"
            if used + len(block) > max_chars and done:
                break
            if used + len(block) > max_chars:
                block = block[:max_chars] + "\n… [page cut]"
                notes.append(f"Page {page} is longer than max_chars; raise max_chars (up to {MAX_CHARS}) or read in parts.")
            parts.append(block)
            used += len(block)
            done.append(page)
        rest = [p for p in pages if p not in done]
        out = {"ok": True, "name": loaded.name, "pages_read": done, "chars": used, "text": "\n\n".join(parts),
               "notes": notes[:6]}
        if section:
            out["section"] = start_name
        if rest:
            out["next_pages"] = f"{rest[0]}-{rest[-1]}" if len(rest) > 1 else str(rest[0])
            out["truncated"] = True
        words = len(out["text"].split())
        out["summary"] = (f"Read {len(done)} page(s) of {loaded.name} (~{words} words)"
                          + (f"; {len(rest)} more page(s) not shown (next_pages)" if rest else "") + ".")
        if not out["text"].replace("[page", "").strip():
            out["ok"] = False
            out["error"] = "No text found on those pages."
        return out
    finally:
        doc.close()


def pdf_search(ctx: ToolContext, args: dict) -> dict:
    doc, loaded = _doc(ctx, args)
    try:
        query = _text(args.get("query"), 300)
        if not query:
            raise ToolError('Parameter "query" is required.', kind="invalid_args")
        pages = _guard(pdf_docs.parse_pages, args.get("pages"), doc.n, default_all=True, limit=doc.n)
        limit = max(1, min(_int(args.get("limit"), default=8) or 8, 30))
        hits = _guard(doc.search, query, pages=pages, regex=bool(args.get("regex")), limit=limit,
                      context=max(60, min(_int(args.get("context"), default=160) or 160, 400)))
        scanned = [p for p in pages if doc.page_facts(p)["scanned"]][:20]
        note = (f"Pages without a text layer cannot be searched: {scanned}." if scanned else "")
        return {"ok": True, "name": loaded.name, "query": query, "hits": hits, "notes": [note] if note else [],
                "summary": (f"{len(hits)} page(s) match '{query[:60]}' in {loaded.name}"
                            + (f"; best: page {hits[0]['page']}" if hits else "") + ".")}
    finally:
        doc.close()


def _markdown(rows: list[list[str]], max_rows: int) -> str:
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(c.replace("|", "/") for c in rows[0]) + " |", "|" + "---|" * width]
    lines += ["| " + " | ".join(c.replace("|", "/") for c in r) + " |" for r in rows[1:max_rows]]
    return "\n".join(lines)


def pdf_tables(ctx: ToolContext, args: dict) -> dict:
    doc, loaded = _doc(ctx, args)
    try:
        if args.get("pages"):
            pages = _guard(pdf_docs.parse_pages, args.get("pages"), doc.n, limit=60)
        else:
            with_caption = sorted({c["page"] for c in doc.captions() if c["kind"].lower().endswith("table")})
            pages = with_caption[:30] or list(range(1, min(doc.n, 30) + 1))
        max_rows = max(5, min(_int(args.get("max_rows"), default=30) or 30, 200))
        found, saved = [], []
        for page in pages:
            for index, table in enumerate(_guard(doc.tables, page), start=1):
                item = {"page": page, "caption": table["caption"][:200] or None, "rows": len(table["rows"]),
                        "columns": max(len(r) for r in table["rows"]), "bbox": table["bbox"],
                        "markdown": _markdown(table["rows"], max_rows)}
                if len(table["rows"]) > max_rows:
                    item["truncated_rows"] = len(table["rows"]) - max_rows
                if args.get("save"):
                    import csv
                    import io

                    buffer = io.StringIO()
                    csv.writer(buffer).writerows(table["rows"])
                    path = doc_sources.save_to_workspace(
                        ctx, f"tables/{doc_sources.slug(loaded.name.rsplit('.', 1)[0])}_p{page}_t{index}.csv",
                        buffer.getvalue().encode("utf-8"), "pdf_tables")
                    if path:
                        item["csv_path"] = path
                        saved.append(path)
                found.append(item)
        out = {"ok": True, "name": loaded.name, "tables": found, "pages_searched": pages[:60],
               "summary": f"{len(found)} table(s) found on {len({t['page'] for t in found})} page(s) of {loaded.name}."}
        if saved:
            out["files_changed"] = saved
        if not found:
            out["hint"] = ("No ruled or aligned tables were detected. The table may be an image: look at the page with "
                           "pdf_page_image, or read the text with pdf_read.")
        out["notes"] = ["Extracted cell text can be wrong in merged or multi-line cells: check numbers that matter "
                        "against pdf_page_image."]
        return out
    finally:
        doc.close()


def pdf_figures(ctx: ToolContext, args: dict) -> dict:
    doc, loaded = _doc(ctx, args)
    try:
        if args.get("pages"):
            pages = _guard(pdf_docs.parse_pages, args.get("pages"), doc.n, limit=80)
        else:
            pages = list(range(1, min(doc.n, 80) + 1))
        show = max(0, min(_int(args.get("show"), default=0) or 0, 3))
        found, images, saved = [], [], []
        base = doc_sources.slug(loaded.name.rsplit(".", 1)[0])
        for page in pages:
            regions = _guard(doc.figure_regions, page)
            raster = _guard(doc.images, page)
            for region in regions:
                item = {"page": page, "label": region["label"], "caption": region["caption"][:300],
                        "bbox_points": region["bbox"]}
                if args.get("save") or len(images) < show:
                    png, _size = _guard(doc.render, page, zoom=2.2, clip=region["bbox"], points=True)
                    if len(images) < show:
                        images.append(_png(png))
                    if args.get("save"):
                        label = re.sub(r"[^A-Za-z0-9]+", "_", region["label"]).strip("_")
                        path = doc_sources.save_to_workspace(ctx, f"figures/{base}_p{page}_{label}.png", png, "pdf_figures")
                        if path:
                            item["path"] = path
                            saved.append(path)
                found.append(item)
            if not regions:
                for pic in raster[:4]:
                    found.append({"page": page, "label": "image without caption", "caption": "", "bbox_points": pic["bbox"],
                                  "pixels": pic["pixels"]})
        out = {"ok": True, "name": loaded.name, "figures": found[:80],
               "summary": f"{len(found)} figure region(s) in {loaded.name}" + (f"; {len(images)} shown" if images else "") + "."}
        if images:
            out["_images"] = images
        if saved:
            out["files_changed"] = saved
        out["hint"] = ("A figure's numbers are in the picture, not in the text: pass show=1-3 to look at it, or use "
                       "pdf_page_image with a clip for a closer look; plot_digitize reads values off a saved image.")
        return out
    finally:
        doc.close()


def pdf_page_image(ctx: ToolContext, args: dict) -> dict:
    doc, loaded = _doc(ctx, args)
    try:
        page = _int(args.get("page"), default=1) or 1
        if page < 1 or page > doc.n:
            raise ToolError(f"The document has {doc.n} page(s); there is no page {page}.", kind="invalid_args")
        clip = args.get("clip")
        if isinstance(clip, str):
            try:
                clip = [float(v) for v in re.split(r"[,\s]+", clip.strip("[] ")) if v]
            except ValueError as exc:
                raise ToolError("clip must be four numbers: x0, y0, x1, y1 as fractions of the page.", kind="invalid_args") from exc
        zoom = float(args.get("zoom") or (2.0 if not clip else 3.0))
        png, (w, h) = _guard(doc.render, page, zoom=zoom, clip=clip or None)
        out = {"ok": True, "name": loaded.name, "page": page, "pixels": [w, h], "clip": clip or None,
               "summary": f"Page {page} of {loaded.name}" + (f", region {clip}" if clip else "") + f" as a {w}x{h} image.",
               "_images": [_png(png)]}
        if args.get("save"):
            region = "_".join(f"{v:.2f}" for v in clip) if clip else "full"
            path = doc_sources.save_to_workspace(
                ctx, f"pdf_pages/{doc_sources.slug(loaded.name.rsplit('.', 1)[0])}_p{page}_{region}.png", png, "pdf_page_image")
            if path:
                out["path"] = path
                out["files_changed"] = [path]
        return out
    finally:
        doc.close()


def pdf_references(ctx: ToolContext, args: dict) -> dict:
    doc, loaded = _doc(ctx, args)
    try:
        entries = _guard(doc.references)
        grep = _text(args.get("grep"), 100).lower()
        if grep:
            entries = [e for e in entries if grep in e["text"].lower()]
        number = _int(args.get("number"), default=None)
        if number is not None:
            entries = [e for e in entries if e["n"] == number]
        limit = max(1, min(_int(args.get("limit"), default=60) or 60, 300))
        with_id = sum(1 for e in entries if e["doi"] or e["pmid"] or e["arxiv"])
        return {"ok": True, "name": loaded.name, "references": entries[:limit], "total": len(entries),
                "with_identifier": with_id,
                "summary": f"{len(entries)} reference(s) in {loaded.name}, {with_id} with a DOI/PMID/arXiv id.",
                "hint": "Fetch one with paper_details(id='doi:…') or save it with library_add; entries are parsed from "
                        "layout text, so check a citation before you rely on it."}
    finally:
        doc.close()


def pdf_to_library(ctx: ToolContext, args: dict) -> dict:
    doc, loaded = _doc(ctx, args)
    try:
        meta = doc.meta()
        title = _text(args.get("title"), 300) or meta.get("title") or doc.title_guess() or loaded.name
        doi = (_text(args.get("doi"), 120) or doc.doi() or "").lower()
        authors = [a.strip() for a in re.split(r";|, and | and |\n", _text(args.get("authors"), 600) or meta.get("author", ""))
                   if a.strip()][:30]
        year = _int(args.get("year"), default=None)
        if year is None:
            found = re.search(r"((?:19|20)\d\d)", meta.get("created", "")) or re.search(r"\b((?:19|20)\d\d)\b", doc.text(1)[:1500])
            year = int(found.group(1)) if found else None
        sections, scanned = [], []
        notes: list[str] = []
        for page in range(1, min(doc.n, 400) + 1):
            text = _page_text(doc, page, notes)
            if len(text.strip()) < 40:
                scanned.append(page)
                continue
            sections.append((f"Page {page}", text))
        if not sections:
            raise ToolError("No text could be read from this PDF (it looks scanned, and no OCR engine is installed).",
                            kind="unavailable")
        abstract = ""
        match = re.search(r"(?is)\babstract\b[:.\s]*(.{200,2500}?)(?:\n\n|\bkeywords?\b|\b1[.)]?\s+introduction)", doc.text(1))
        if match:
            abstract = re.sub(r"\s+", " ", match.group(1)).strip()
        record = literature._record(source="pdf", title=title, authors=authors, year=year, doi=doi, abstract=abstract,
                                    url=loaded.url or "", open_access=False, venue=_text(args.get("venue"), 200),
                                    ids={})
        scope = _graph_scope(ctx, args, write=True)
        tags = args.get("tags") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        try:
            paper = library.add_paper(ctx.db, scope, record, sections=sections, full_text_how="pdf", user_id=ctx.user_id,
                                      chat_id=ctx.chat_id, tags=tags, notes=_text(args.get("notes"), 2000))
        except library.LibraryError as exc:
            raise ToolError(str(exc)) from exc
        return {"ok": True, "paper": {"cite": paper["cite"], "title": paper["title"][:200], "year": paper["year"],
                                      "passages": paper["chunks"], "pages": len(sections)},
                "unreadable_pages": scanned[:50], "notes": notes[:4],
                "summary": f"Saved \"{paper['title'][:80]}\" to the library as {paper['cite']} ({paper['chunks']} passages from "
                           f"{len(sections)} page(s)).",
                "hint": "Search it with library_search; cite passages as [P<n>:<passage>]. Check the title, authors and "
                        "year; library_update can fix tags and notes."}
    finally:
        doc.close()


PDF_SPECS = [
    ToolSpec("pdf_open",
             "Open a PDF and get its map: page count, title, DOI, sections with pages, the figure and table captions, "
             "scanned pages and what this server can do with it. Start here for any PDF the user attached, a paper's "
             "PDF, a supplement or a report. save=true stores a downloaded PDF in the workspace.",
             _schema({"source": SOURCE, "save": {"type": "boolean"}}, ["source"]),
             pdf_open, "Documents", tags=(NODE,)),
    ToolSpec("pdf_read",
             "Read a PDF as text in reading order (two columns handled, running headers and page numbers removed, "
             "scans via OCR when installed): by pages ('1-3,7') or by section name ('Methods', 'Results'). Long "
             "reads continue with next_pages. For figures, plots and gels use pdf_page_image instead.",
             _schema({"source": SOURCE, "pages": PAGES, "section": {"type": "string", "description": "e.g. Methods"},
                      "max_chars": {"type": "integer"}}, ["source"]),
             pdf_read, "Documents", tags=(NODE,), parallel=True),
    ToolSpec("pdf_search",
             "Find where something is said in a PDF: pages ranked by how well they match, with snippets. Several "
             "words match pages that contain most of them; regex=true for patterns (e.g. 'IC50\\s*=\\s*[\\d.]+').",
             _schema({"source": SOURCE, "query": {"type": "string"}, "regex": {"type": "boolean"}, "pages": PAGES,
                      "limit": {"type": "integer"}, "context": {"type": "integer"}}, ["source", "query"]),
             pdf_search, "Documents", tags=(NODE,), parallel=True),
    ToolSpec("pdf_tables",
             "Extract tables from a PDF as Markdown (header and rows), with the caption; save=true also writes each "
             "as a CSV in the workspace for table_query or stats tools. Without pages it looks at the pages that "
             "carry a table caption. Needs PyMuPDF.",
             _schema({"source": SOURCE, "pages": PAGES, "max_rows": {"type": "integer"}, "save": {"type": "boolean"}},
                     ["source"]),
             pdf_tables, "Documents", tags=(NODE,), parallel=True),
    ToolSpec("pdf_figures",
             "List the figures of a PDF with page, caption and region; show=1-3 lets you look at the first ones, "
             "save=true stores each as a PNG in the workspace. Works for vector graphics too (the area above the "
             "caption). Needs PyMuPDF.",
             _schema({"source": SOURCE, "pages": PAGES, "show": {"type": "integer"}, "save": {"type": "boolean"}},
                     ["source"]),
             pdf_figures, "Documents", tags=(NODE,), parallel=True),
    ToolSpec("pdf_page_image",
             "Show one page, or a zoomed region of it, as an image you can look at: the way to read a plot, a gel, a "
             "structure drawing, an equation or a table that text extraction gets wrong. clip=[x0,y0,x1,y1] as "
             "fractions of the page (e.g. [0,0.4,0.5,0.8] = left half, middle part); zoom 1-8. save=true keeps the PNG "
             "in the workspace (for image_view, plot_digitize). Needs PyMuPDF.",
             _schema({"source": SOURCE, "page": {"type": "integer"},
                      "clip": {"type": "array", "items": {"type": "number"}, "description": "[x0, y0, x1, y1], 0-1."},
                      "zoom": {"type": "number"}, "save": {"type": "boolean"}}, ["source", "page"]),
             pdf_page_image, "Documents", tags=(NODE,), parallel=True),
    ToolSpec("pdf_references",
             "The reference list of a PDF as entries with parsed DOI, PMID, arXiv id and year. grep filters by text, "
             "number=<n> returns one entry (to resolve an in-text [n]).",
             _schema({"source": SOURCE, "grep": {"type": "string"}, "number": {"type": "integer"},
                      "limit": {"type": "integer"}}, ["source"]),
             pdf_references, "Documents", tags=(NODE,), parallel=True),
    ToolSpec("pdf_to_library",
             "Save a PDF (the user's own manuscript, a supplement, a paywalled paper they provided) into the "
             "project's paper library with its full text, so library_search finds passages and you can cite them as "
             "[P<n>:<passage>] with page numbers. Title, authors, year and DOI are read from the file; pass them to "
             "override.",
             _schema({"source": SOURCE, "title": {"type": "string"}, "authors": {"type": "string"},
                      "year": {"type": "integer"}, "doi": {"type": "string"}, "venue": {"type": "string"},
                      "tags": {"type": "array", "items": {"type": "string"}}, "notes": {"type": "string"}}, ["source"]),
             pdf_to_library, "Literature", mutates=True, tags=(NODE,)),
]
