"""Reading scientific PDFs: text in reading order, sections, captions, tables, figures, references.

The engine is PyMuPDF when it is installed (layout, tables, images, rendering).  Without it the module falls
back to ``pypdf`` (text and metadata only) and says what is missing when a feature needs more.  A
:class:`Doc` is cheap to build (milliseconds), so tools open it per call and keep no state; nothing here
touches the database or the workspace.

Pages are 1-based everywhere in this module's public functions.
"""

from __future__ import annotations

import io
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field

MAX_PAGES = 1500
MAX_RENDER_SIDE = 2400


class PdfError(Exception):
    """A user-facing PDF problem (not a PDF, encrypted, no renderer …)."""


def _mupdf():
    try:
        import pymupdf
        return pymupdf
    except ImportError:
        try:
            import fitz  # older name of the same library
            return fitz
        except ImportError:
            return None


def features() -> dict:
    """What this server can do with PDFs."""
    from . import ocr

    mu = _mupdf()
    return {"engine": "pymupdf" if mu else "pypdf", "layout": bool(mu), "tables": bool(mu), "figures": bool(mu),
            "render": bool(mu), "ocr": ocr.engine() or None}


@dataclass
class Block:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    size: float = 0.0
    bold: bool = False
    page: int = 0


CAPTION = re.compile(r"^\s*(?P<kind>(?:Supplementary |Extended Data |Supp\. )?(?:Figure|Fig\.|Table|Scheme|Box))\s*"
                     r"(?P<label>S?\d+[A-Za-z]?(?:\.\d+)?)\s*[.:|—–-]?\s", re.I)
HEADING = re.compile(
    r"^\s*(?:(?:\d{1,2}|[IVX]{1,4})[.)]?\s+)?(?P<name>abstract|summary|introduction|background|related work|"
    r"materials and methods|methods?|experimental(?: section| procedures)?|results and discussion|results|"
    r"discussion|conclusions?|limitations|acknowledg(?:e)?ments?|data availability|code availability|"
    r"author contributions|competing interests|references|bibliography|supplementary (?:information|materials?)|"
    r"appendix)\s*:?\s*$", re.I)
DOI = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>,;]+[^\s\"<>,;.)\]])")
PMID = re.compile(r"\bPMID:?\s*(\d{5,9})", re.I)
ARXIV = re.compile(r"\barXiv:?\s*(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})", re.I)


def parse_pages(spec, total: int, *, default_all: bool = False, limit: int = 400) -> list[int]:
    """``"1-3,7,10-"`` → ``[1, 2, 3, 7, 10, …]`` (1-based, in range, de-duplicated, in the order written)."""
    if spec in (None, "", []):
        if default_all:
            return list(range(1, min(total, limit) + 1))
        raise PdfError(f"Name the pages (1-{total}), e.g. pages='1-3,7'.")
    if isinstance(spec, int):
        spec = str(spec)
    if isinstance(spec, (list, tuple)):
        spec = ",".join(str(s) for s in spec)
    text = str(spec).strip().lower()
    if text in ("all", "*"):
        return list(range(1, min(total, limit) + 1))
    pages: list[int] = []
    for part in re.split(r"[,\s;]+", text):
        if not part:
            continue
        match = re.fullmatch(r"(\d+)?\s*(?:-|–|:|\.\.)\s*(\d+)?", part)
        if match and (match.group(1) or match.group(2)):
            first, last = int(match.group(1) or 1), int(match.group(2) or total)
            pages.extend(range(first, last + 1))
        elif part.isdigit():
            pages.append(int(part))
        else:
            raise PdfError(f"'{part}' is not a page or a page range. Use e.g. pages='1-3,7' (the document has {total}).")
    bad = [p for p in pages if p < 1 or p > total]
    if bad:
        raise PdfError(f"Page {bad[0]} does not exist: the document has {total} page(s).")
    seen: set[int] = set()
    out = [p for p in pages if not (p in seen or seen.add(p))]
    return out[:limit]


class Doc:
    def __init__(self, data: bytes, name: str = ""):
        self.data, self.name = data, name
        self._mu = _mupdf()
        self._fz = None
        self._rd = None
        self._blocks: dict[int, list[Block]] = {}
        self._junk: set[str] | None = None
        if not data[:1024].lstrip().startswith(b"%PDF"):
            raise PdfError("This is not a PDF file (it does not start with %PDF).")
        if self._mu is not None:
            try:
                self._fz = self._mu.open(stream=data, filetype="pdf")
            except Exception as exc:  # noqa: BLE001 - library errors are many types
                raise PdfError(f"The PDF could not be opened: {exc}") from exc
            if self._fz.needs_pass:
                raise PdfError("This PDF is password protected.")
            self.n = self._fz.page_count
            self.engine = "pymupdf"
        else:
            try:
                from pypdf import PdfReader
            except ImportError as exc:
                raise PdfError("No PDF reader is installed on this server (PyMuPDF or pypdf).") from exc
            try:
                self._rd = PdfReader(io.BytesIO(data))
                if self._rd.is_encrypted and not self._rd.decrypt(""):
                    raise PdfError("This PDF is password protected.")
                self.n = len(self._rd.pages)
            except PdfError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise PdfError(f"The PDF could not be opened: {exc}") from exc
            self.engine = "pypdf"
        if self.n > MAX_PAGES:
            raise PdfError(f"The document has {self.n} pages; the limit is {MAX_PAGES}.")

    def close(self) -> None:
        if self._fz is not None:
            self._fz.close()

    # -- metadata ------------------------------------------------------------------------------------
    def meta(self) -> dict:
        if self._fz is not None:
            raw = self._fz.metadata or {}
        else:
            raw = {k.lstrip("/").lower(): str(v) for k, v in (self._rd.metadata or {}).items()}
        out = {k: str(raw.get(k) or "").strip() for k in ("title", "author", "subject", "keywords", "creator", "producer")}
        out["created"] = str(raw.get("creationDate") or raw.get("creationdate") or "")[:24]
        return {k: v for k, v in out.items() if v}

    def outline(self) -> list[dict]:
        rows: list[dict] = []
        try:
            if self._fz is not None:
                for level, title, page in self._fz.get_toc(simple=True):
                    rows.append({"level": int(level), "title": str(title).strip()[:160], "page": int(page)})
            else:
                def walk(items, level):
                    for item in items:
                        if isinstance(item, list):
                            walk(item, level + 1)
                        else:
                            rows.append({"level": level, "title": str(item.title).strip()[:160],
                                         "page": self._rd.get_destination_page_number(item) + 1})
                walk(self._rd.outline, 1)
        except Exception:  # noqa: BLE001 - a broken outline is not worth failing for
            return []
        return [r for r in rows if 1 <= r["page"] <= self.n][:300]

    # -- layout --------------------------------------------------------------------------------------
    def size(self, page: int) -> tuple[float, float]:
        if self._fz is not None:
            rect = self._fz[page - 1].rect
            return float(rect.width), float(rect.height)
        box = self._rd.pages[page - 1].mediabox
        return float(box.width), float(box.height)

    def blocks(self, page: int) -> list[Block]:
        """Text blocks of a page in reading order (two columns handled); empty without PyMuPDF."""
        if self._fz is None:
            return []
        if page not in self._blocks:
            raw = self._fz[page - 1].get_text("dict", sort=False)
            out: list[Block] = []
            for block in raw.get("blocks", []):
                if block.get("type") != 0:
                    continue
                lines, sizes, bold = [], [], 0
                for line in block.get("lines", []):
                    spans = line.get("spans", [])
                    text = "".join(s.get("text", "") for s in spans).strip()
                    if text:
                        lines.append(text)
                        for span in spans:
                            if span.get("text", "").strip():
                                sizes.append(float(span.get("size") or 0))
                                bold += 1 if (int(span.get("flags") or 0) & 16) else 0
                if not lines:
                    continue
                x0, y0, x1, y1 = block["bbox"]
                out.append(Block(x0, y0, x1, y1, _join_lines(lines), max(sizes) if sizes else 0.0,
                                 bold > len(sizes) / 2, page))
            self._blocks[page] = _reading_order(out, self.size(page)[0])
        return self._blocks[page]

    def _margin_junk(self) -> set[str]:
        """Running headers/footers and page numbers: margin text that repeats on many pages."""
        if self._junk is not None:
            return self._junk
        counts: Counter = Counter()
        pages = min(self.n, 200)
        for p in range(1, pages + 1):
            height = self.size(p)[1]
            for b in self.blocks(p):
                if b.y1 < 0.08 * height or b.y0 > 0.92 * height:
                    counts[_norm_margin(b.text)] += 1
        need = max(3, int(0.35 * pages))
        self._junk = {text for text, c in counts.items() if text and c >= need}
        return self._junk

    def text(self, page: int, *, clean: bool = True) -> str:
        """The text of one page; with ``clean`` running headers, footers and page numbers are dropped."""
        if self._fz is None:
            try:
                return (self._rd.pages[page - 1].extract_text() or "").strip()
            except Exception as exc:  # noqa: BLE001
                raise PdfError(f"Page {page} could not be read: {exc}") from exc
        junk = self._margin_junk() if clean and self.n >= 4 else set()
        height = self.size(page)[1]
        parts = []
        for b in self.blocks(page):
            in_margin = b.y1 < 0.08 * height or b.y0 > 0.92 * height
            if clean and in_margin and (_norm_margin(b.text) in junk or re.fullmatch(r"\W*\d{1,4}\W*", b.text)):
                continue
            parts.append(b.text)
        return "\n\n".join(parts).strip()

    def page_facts(self, page: int) -> dict:
        """Characters, images and whether the page has a text layer (scanned pages have none)."""
        if self._fz is None:
            chars = len(self.text(page, clean=False))
            return {"page": page, "chars": chars, "images": None, "scanned": chars < 25}
        pg = self._fz[page - 1]
        chars = len(pg.get_text("text").strip())
        images = len(pg.get_images(full=True))
        return {"page": page, "chars": chars, "images": images, "scanned": chars < 25 and images > 0}

    # -- structure -----------------------------------------------------------------------------------
    def sections(self) -> list[dict]:
        """Section starts: from the outline when it names the usual sections, else from headings in the text."""
        found: list[dict] = []
        for row in self.outline():
            match = HEADING.match(row["title"])
            if match:
                found.append({"name": match.group("name").title(), "page": row["page"], "source": "outline"})
        if len(found) >= 3:
            return found
        found = []
        for p in range(1, self.n + 1):
            for b in self.blocks(p):
                if len(b.text) <= 60 and "\n" not in b.text:
                    match = HEADING.match(b.text)
                    if match:
                        found.append({"name": match.group("name").title(), "page": p, "source": "text"})
        return found

    def captions(self, pages: list[int] | None = None) -> list[dict]:
        out = []
        for p in pages or range(1, self.n + 1):
            for b in self.blocks(p):
                match = CAPTION.match(b.text)
                if match:
                    out.append({"kind": match.group("kind").title().replace("Fig.", "Figure"),
                                "label": match.group("label"), "page": p,
                                "text": re.sub(r"\s+", " ", b.text).strip()[:400],
                                "bbox": [round(b.x0), round(b.y0), round(b.x1), round(b.y1)]})
        return out

    def title_guess(self) -> str:
        """The largest text on the first page (many PDFs carry no usable title metadata)."""
        blocks = [b for b in self.blocks(1) if b.size and len(b.text) > 8 and not CAPTION.match(b.text)]
        if not blocks:
            return ""
        top = max(b.size for b in blocks[:12] or blocks)
        lines = [re.sub(r"\s+", " ", b.text) for b in blocks[:12] if b.size >= top - 0.6]
        return " ".join(lines)[:300]

    def doi(self) -> str:
        for p in range(1, min(self.n, 3) + 1):
            match = DOI.search(self.text(p, clean=False))
            if match:
                return match.group(1).rstrip(".,;)")
        return ""

    # -- tables, figures, pictures -------------------------------------------------------------------
    def tables(self, page: int) -> list[dict]:
        if self._fz is None:
            raise PdfError("Table extraction needs PyMuPDF, which is not installed on this server.")
        pg = self._fz[page - 1]
        try:
            finder = pg.find_tables()
        except Exception as exc:  # noqa: BLE001
            raise PdfError(f"Tables on page {page} could not be read: {exc}") from exc
        out = []
        for table in finder.tables:
            rows = [[re.sub(r"\s+", " ", str(c or "")).strip() for c in row] for row in table.extract()]
            rows = [r for r in rows if any(r)]
            if len(rows) < 2 or max(len(r) for r in rows) < 2:
                continue
            x0, y0, x1, y1 = table.bbox
            caption = None
            for c in self.captions([page]):
                if c["kind"].lower().endswith("table") and c["bbox"][3] <= y0 + 4 and y0 - c["bbox"][3] < 80:
                    caption = c
            out.append({"page": page, "bbox": [round(x0), round(y0), round(x1), round(y1)], "rows": rows,
                        "caption": caption["text"] if caption else ""})
        return out

    def figure_regions(self, page: int) -> list[dict]:
        """Where figures are: the area above each figure caption (works for vector graphics as well as images)."""
        width, height = self.size(page)
        blocks = self.blocks(page)
        body = [b for b in blocks if len(b.text) > 200 and (b.x1 - b.x0) > 0.35 * width]
        left = min((b.x0 for b in blocks), default=0.05 * width)
        right = max((b.x1 for b in blocks), default=0.95 * width)
        out = []
        for c in self.captions([page]):
            if not c["kind"].lower().endswith(("figure", "scheme", "box")):
                continue
            top = 0.04 * height
            for b in body:
                if b.y1 <= c["bbox"][1] - 30 and b.y1 > top:
                    top = b.y1 + 4
            bottom = c["bbox"][1] - 2
            if bottom - top < 50:
                continue
            out.append({"page": page, "label": f"{c['kind']} {c['label']}", "caption": c["text"],
                        "bbox": [round(left), round(top), round(right), round(bottom)]})
        return out

    def images(self, page: int) -> list[dict]:
        if self._fz is None:
            return []
        pg = self._fz[page - 1]
        out = []
        for item in pg.get_images(full=True):
            xref, w, h = item[0], item[2], item[3]
            for rect in pg.get_image_rects(xref)[:1]:
                if w >= 80 and h >= 80 and rect.width * rect.height > 0.015 * pg.rect.width * pg.rect.height:
                    out.append({"page": page, "xref": xref, "pixels": [w, h],
                                "bbox": [round(rect.x0), round(rect.y0), round(rect.x1), round(rect.y1)]})
        return out

    def extract_image(self, xref: int) -> bytes:
        pix = self._mu.Pixmap(self._fz, xref)
        if pix.n - pix.alpha >= 4:  # CMYK
            pix = self._mu.Pixmap(self._mu.csRGB, pix)
        if pix.alpha:
            pix = self._mu.Pixmap(pix, 0)
        return pix.tobytes("png")

    def render(self, page: int, *, zoom: float = 2.0, clip: list[float] | None = None, points: bool = False) -> tuple[bytes, tuple[int, int]]:
        """A page (or a region: ``clip`` as fractions 0-1, or PDF points with ``points=True``) as PNG."""
        if self._fz is None:
            raise PdfError("Showing a page as an image needs PyMuPDF, which is not installed on this server. "
                           "An administrator can add it from Server settings → Dependencies.")
        pg = self._fz[page - 1]
        width, height = pg.rect.width, pg.rect.height
        rect = pg.rect
        if clip:
            if len(clip) != 4:
                raise PdfError("clip must be [x0, y0, x1, y1].")
            x0, y0, x1, y1 = (float(v) for v in clip)
            if not points:
                x0, x1, y0, y1 = x0 * width, x1 * width, y0 * height, y1 * height
            rect = self._mu.Rect(max(0, min(x0, x1)), max(0, min(y0, y1)), min(width, max(x0, x1)), min(height, max(y0, y1)))
            if rect.width < 4 or rect.height < 4:
                raise PdfError("The clip region is empty. Give it as fractions of the page, e.g. [0, 0.5, 1, 1].")
        zoom = max(0.5, min(float(zoom), 8.0))
        longest = max(rect.width, rect.height) * zoom
        if longest > MAX_RENDER_SIDE:
            zoom *= MAX_RENDER_SIDE / longest
        pix = pg.get_pixmap(matrix=self._mu.Matrix(zoom, zoom), clip=rect, alpha=False)
        return pix.tobytes("png"), (pix.width, pix.height)

    # -- search and references -----------------------------------------------------------------------
    def references(self) -> list[dict]:
        starts = [s for s in self.sections() if s["name"] in ("References", "Bibliography")]
        if not starts:
            raise PdfError("No reference list was found (no 'References' heading).")
        first = starts[-1]["page"]
        chunks = []
        for p in range(first, self.n + 1):
            text = self.text(p)
            if p == first:
                cut = [m.end() for m in re.finditer(r"(?im)^\s*(?:\d{1,2}[.)]?\s+)?(references|bibliography)\s*:?\s*$", text)]
                text = text[cut[-1]:] if cut else text
            if re.search(r"(?im)^\s*(supplementary|appendix)\b", text) and p > first:
                text = re.split(r"(?im)^\s*(?:supplementary|appendix)\b", text)[0]
                chunks.append(text)
                break
            chunks.append(text)
        body = "\n".join(chunks)
        numbered = re.split(r"(?m)^\s*(?:\[\s*\d{1,3}\s*\]|\d{1,3}[.)])\s+", body)
        if len([e for e in numbered if len(e.strip()) > 25]) >= 5:
            entries = [e for e in numbered if e.strip()]
        else:
            flat = re.sub(r"\s*\n\s*", " ", body)
            entries = re.split(r"(?<=[.\d])\s+(?=[A-Z][A-Za-zÀ-ſ'\-]+,?\s(?:[A-Z]\.|[A-Z][a-z]+\b)[^.]{0,80}\(?(?:19|20)\d\d)", flat)
        out = []
        for entry in entries:
            text = re.sub(r"\s+", " ", entry).strip()
            if len(text) < 25:
                continue
            doi = DOI.search(text)
            year = re.search(r"\b((?:19|20)\d\d)[a-z]?\b", text)
            out.append({"n": len(out) + 1, "text": text[:500],
                        "doi": doi.group(1).rstrip(".,;)") if doi else None,
                        "pmid": (PMID.search(text) or [None, None])[1],
                        "arxiv": (ARXIV.search(text) or [None, None])[1],
                        "year": int(year.group(1)) if year else None})
        return out[:1000]

    def search(self, query: str, *, pages: list[int], regex: bool = False, limit: int = 20, context: int = 160) -> list[dict]:
        query = query.strip()
        if not query:
            raise PdfError("Give something to search for.")
        if regex:
            try:
                patterns = [re.compile(query, re.I)]
            except re.error as exc:
                raise PdfError(f"The regular expression is invalid: {exc}") from exc
            words = []
        else:
            words = [w for w in re.findall(r"[\w\-+./]+", query.lower()) if len(w) > 1]
            patterns = [re.compile(re.escape(w), re.I) for w in words] or [re.compile(re.escape(query), re.I)]
        phrase = re.compile(re.escape(query), re.I) if not regex else None
        hits = []
        for p in pages:
            text = re.sub(r"\s+", " ", self.text(p))
            if not text:
                continue
            counts = [len(pt.findall(text)) for pt in patterns]
            if not any(counts):
                continue
            covered = sum(1 for c in counts if c)
            score = covered * 10 + min(sum(counts), 20) + (15 if phrase and phrase.search(text) else 0)
            if not regex and words and covered < max(1, (len(words) + 1) // 2):
                continue
            snippets = []
            anchor = phrase.search(text) if phrase and phrase.search(text) else next((m for pt in patterns for m in [pt.search(text)] if m), None)
            starts = [anchor.start()] if anchor else []
            for pt in patterns:
                for m in pt.finditer(text):
                    if all(abs(m.start() - s) > 2 * context for s in starts):
                        starts.append(m.start())
                    if len(starts) >= 3:
                        break
            for s in starts[:3]:
                a, b = max(0, s - context), min(len(text), s + context)
                snippets.append(("…" if a else "") + text[a:b] + ("…" if b < len(text) else ""))
            hits.append({"page": p, "score": score, "matches": sum(counts), "snippets": snippets})
        hits.sort(key=lambda h: (-h["score"], h["page"]))
        return hits[:limit]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _join_lines(lines: list[str]) -> str:
    """Lines of one block as running text: hyphenated line ends are rejoined."""
    out = lines[0]
    for line in lines[1:]:
        if re.search(r"[A-Za-z]{2}-$", out) and line[:1].islower():
            out = out[:-1] + line
        else:
            out += " " + line
    return out


def _norm_margin(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\d+", "#", text.lower())).strip()


def _reading_order(blocks: list[Block], width: float) -> list[Block]:
    """Single column: top to bottom. Two columns: bands separated by full-width blocks, left column first."""
    if not blocks:
        return blocks
    mid = width / 2
    slack = 0.06 * width

    def side(b: Block) -> str:
        if b.x1 <= mid + slack:
            return "L"
        if b.x0 >= mid - slack:
            return "R"
        return "S"

    sides = [side(b) for b in blocks]
    if min(sides.count("L"), sides.count("R")) < 3:
        return sorted(blocks, key=lambda b: (round(b.y0 / 3), b.x0))
    out: list[Block] = []
    left: list[Block] = []
    right: list[Block] = []

    def flush():
        out.extend(sorted(left, key=lambda b: b.y0))
        out.extend(sorted(right, key=lambda b: b.y0))
        left.clear()
        right.clear()

    for b, s in sorted(zip(blocks, sides), key=lambda item: item[0].y0):
        if s == "S":
            flush()
            out.append(b)
        elif s == "L":
            left.append(b)
        else:
            right.append(b)
    flush()
    return out


def open_pdf(data: bytes, name: str = "") -> Doc:
    return Doc(data, name)


def median_font(doc: Doc) -> float:
    sizes = [b.size for p in range(1, min(doc.n, 5) + 1) for b in doc.blocks(p) if b.size]
    return statistics.median(sizes) if sizes else 0.0
