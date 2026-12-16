"""Local databases for Phonos: downloads public databases, indexes them, answers searches without internet.

Runs in the container ``phonos-ref-library`` (Model Library -> Database). Standard library only.

Every request except ``/health`` needs the header ``X-Phonos-Token`` (``PHONOS_LOCALDB_TOKEN``).

  GET    /health
  GET    /v1/status                                   packs, progress, disk use, kept structures
  POST   /v1/packs/<pack>/install {"budget": bytes}   download + index in the background (also: update, resume)
  POST   /v1/packs/<pack>/cancel
  DELETE /v1/packs/<pack>
  GET    /v1/db/<database>/search?q=&limit=&offset=&organism=   (empty q: list all entries)
  GET    /v1/db/<database>/entry/<id>
  GET    /v1/db/<database>/file/<id>?format=
  PUT    /v1/db/pdb/file/<id>?format=pdb|cif          keep one structure for offline use
  DELETE /v1/db/pdb/file/<id>

Files: ``/data/packs/<pack>/<version>/`` holds one finished copy and ``CURRENT`` names it. A new copy is
built next to it and only then becomes current, so an update that fails leaves the old one working.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

import indexers

DATA = os.environ.get("PHONOS_DATA", "/data")
TOKEN = os.environ.get("PHONOS_LOCALDB_TOKEN", "")
PORT = int(os.environ.get("PHONOS_LOCALDB_INNER_PORT", "8000"))
HERE = os.path.dirname(os.path.abspath(__file__))
USER_AGENT = "Phonos-LocalDB/1.0"
CHUNK = 1024 * 1024
MIN_FREE = 200 * 1024 * 1024     # never fill the volume completely, whatever the budget says
MAX_KEEP = 64 * 1024 * 1024      # one kept structure file
COUNT_LIMIT = 10_000
RETRIES = 4

log = logging.getLogger("phonos-localdb")

with open(os.path.join(HERE, "catalog.json"), encoding="utf-8") as _handle:
    CATALOG = json.load(_handle)
PACKS: Dict[str, Dict[str, Any]] = {p["id"]: p for p in CATALOG["packs"]}
HOSTS = set(CATALOG["allowed_hosts"])
DATABASES = {p["database"] for p in CATALOG["packs"]}
FORMATS = {"uniprot": ("fasta", "txt"), "pdb": ("fasta", "pdb", "cif"), "alphafold": ("pdb", "cif"), "chebi": ("sdf", "mol", "smiles"),
           "chembl": ("smiles",), "go": ("txt", "json"), "clinvar": ("json",)}


class Stopped(Exception):
    """The download was cancelled."""


class NotFound(LookupError):
    pass


# --------------------------------------------------------------------------- storage layout
def _pack_dir(pack: str) -> str:
    return os.path.join(DATA, "packs", pack)


def _work_dir(pack: str) -> str:
    return os.path.join(DATA, "work", pack)


def _current(pack: str) -> Optional[str]:
    """Folder of the installed copy, or None."""
    try:
        with open(os.path.join(_pack_dir(pack), "CURRENT"), encoding="utf-8") as fh:
            version = fh.read().strip()
    except OSError:
        return None
    path = os.path.join(_pack_dir(pack), version)
    return path if re.fullmatch(r"v\d+", version) and os.path.isfile(os.path.join(path, "index.sqlite")) else None


def _meta(folder: str) -> Dict[str, Any]:
    try:
        with open(os.path.join(folder, "meta.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


# --------------------------------------------------------------------------- downloading
class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects only over https and only to the hosts of the catalog."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _check_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in HOSTS:
        raise ValueError(f"refusing to download from {parts.scheme}://{parts.hostname}")


_OPENER = urllib.request.build_opener(_CheckedRedirects())


def _get(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 60):
    _check_url(url)
    return _OPENER.open(urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})}), timeout=timeout)


def _published_checksum(spec: Optional[Dict[str, str]], name: str) -> Optional[Tuple[str, str]]:
    """``(algorithm, hex digest)`` the source publishes for ``name``; raises when it should exist but does not."""
    if not spec:
        return None
    with _get(spec["url"]) as response:
        text = response.read(2 * 1024 * 1024).decode("utf-8", "replace")
    if spec["kind"] == "metalink":
        m = re.search(rf'<file name="{re.escape(name)}">.*?<hash type="md5">([0-9a-f]{{32}})</hash>', text, re.S)
        found = ("md5", m.group(1)) if m else None
    elif spec["kind"] == "sha256sums":
        m = re.search(rf"^([0-9a-f]{{64}})\s+\*?(?:\./)?{re.escape(name)}\s*$", text, re.M)
        found = ("sha256", m.group(1)) if m else None
    else:
        m = re.match(r"\s*([0-9a-f]{32})\b", text)
        found = ("md5", m.group(1)) if m else None
    if not found:
        raise ValueError(f"the source no longer publishes a checksum for {name}")
    return found


class Job:
    """One install: progress for the status page, the cancel flag and the byte budget."""

    def __init__(self, pack: str, budget: Optional[int]):
        self.pack, self.budget = pack, budget
        self.state, self.phase, self.error = "queued", "Waiting", ""
        self.done_bytes, self.total_bytes, self.entries = 0, int(PACKS[pack]["download_bytes"]), 0
        self.cancel = threading.Event()

    def public(self) -> Dict[str, Any]:
        percent = None
        if self.state == "downloading" and self.total_bytes:
            percent = round(min(100.0, self.done_bytes * 100.0 / self.total_bytes), 1)
        return {"state": self.state, "phase": self.phase, "error": self.error, "downloaded_bytes": self.done_bytes,
                "total_bytes": self.total_bytes, "percent": percent, "entries": self.entries}

    def check(self) -> None:
        if self.cancel.is_set():
            raise Stopped()
        if self.budget is not None and _size(_work_dir(self.pack)) > self.budget:
            raise ValueError("stopped because it would use more disk space than is free")
        if shutil.disk_usage(DATA).free < MIN_FREE:
            raise ValueError("stopped because the disk is almost full")


JOBS: Dict[str, Job] = {}
QUEUE: List[str] = []
LOCK = threading.Condition()


def _download(job: Job, spec: Dict[str, Any], folder: str) -> Dict[str, Any]:
    """Fetch one file, continuing a partial one when the source still has the same file."""
    name, url = spec["name"], spec["url"]
    target, part, note = (os.path.join(folder, name + s) for s in ("", ".part", ".part.json"))
    if os.path.isfile(target):  # finished before an interruption
        job.done_bytes += os.path.getsize(target)
        return _meta_file(note)
    expected = _published_checksum(spec.get("checksum"), name)
    base = job.done_bytes
    for attempt in range(RETRIES + 1):
        known = _meta_file(note)
        have = os.path.getsize(part) if os.path.isfile(part) and known.get("validator") else 0
        headers = {"Range": f"bytes={have}-", "If-Range": known["validator"]} if have else {}
        try:
            with _get(url, headers) as response:
                if have and response.status != 206:  # the file changed, or the server cannot resume
                    have = 0
                length = response.headers.get("Content-Length")
                size = have + int(length) if length else None
                etag = response.headers.get("ETag") or ""
                info = {"url": url, "last_modified": response.headers.get("Last-Modified") or "", "size": size,
                        # weak ETags may not be used for ranges
                        "validator": etag if etag and not etag.startswith("W/") else response.headers.get("Last-Modified") or ""}
                with open(note, "w", encoding="utf-8") as fh:
                    json.dump(info, fh)
                job.total_bytes = max(job.total_bytes, base + (size or 0))
                last_check = 0.0
                with open(part, "ab" if have else "wb") as out:
                    while True:
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        have += len(chunk)
                        job.done_bytes = base + have
                        if time.monotonic() - last_check > 1:
                            last_check = time.monotonic()
                            job.check()
            if size is not None and have != size:
                raise OSError(f"connection closed after {have} of {size} bytes")
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 416:  # the partial file is longer than the source: start over
                os.remove(part)
            elif exc.code < 500 and exc.code != 429:
                raise ValueError(f"the source answered HTTP {exc.code} for {name}") from exc
            if attempt == RETRIES:
                raise ValueError(f"the source answered HTTP {exc.code} for {name}") from exc
        except (OSError, urllib.error.URLError) as exc:
            if attempt == RETRIES:
                raise ValueError(f"the download of {name} was interrupted ({exc}); start it again to continue") from exc
        job.check()
        job.cancel.wait(2 ** attempt)
        job.check()
    if expected:
        job.phase = f"Checking {name}"
        digest = hashlib.new(expected[0])
        with open(part, "rb") as fh:
            while chunk := fh.read(CHUNK):
                digest.update(chunk)
                if job.cancel.is_set():
                    raise Stopped()
        if digest.hexdigest() != expected[1]:
            os.remove(part)
            raise ValueError(f"{name} arrived damaged (wrong checksum) and was deleted; start the download again")
    os.replace(part, target)
    return info


def _meta_file(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _install(job: Job) -> None:
    pack = PACKS[job.pack]
    work = _work_dir(job.pack)
    os.makedirs(work, exist_ok=True)
    index = os.path.join(work, "index.sqlite")
    if os.path.exists(index):
        os.remove(index)
    job.state, infos = "downloading", []
    for spec in pack["files"]:
        job.phase = f"Downloading {spec['name']}"
        job.check()
        infos.append(_download(job, spec, work))
    job.state, job.phase = "indexing", "Building the search index"

    def tick(count: int) -> None:
        job.entries = count
        job.check()

    paths = [os.path.join(work, spec["name"]) for spec in pack["files"]]
    try:
        count = indexers.build(pack["indexer"], paths, index, tick)
    except (OSError, EOFError, zlib.error, ValueError, sqlite3.Error) as exc:
        for path in paths:  # a damaged file would fail the same way again
            if os.path.exists(path) and not str(exc).startswith("stopped"):
                os.remove(path)
        raise ValueError(f"the downloaded file could not be read: {exc}" if not str(exc).startswith("stopped") else str(exc)) from exc
    keep_source = pack["indexer"] == "alphafold"  # its structures are read from the archive itself
    for name in os.listdir(work):
        if name != "index.sqlite" and not (keep_source and name in {s["name"] for s in pack["files"]}):
            os.remove(os.path.join(work, name))
    with open(os.path.join(work, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump({"entries": count, "installed_at": int(time.time()), "bytes": _size(work),
                   "release": next((i["last_modified"] for i in infos if i.get("last_modified")), "")}, fh)
    version = f"v{int(time.time() * 1000)}"
    os.makedirs(_pack_dir(job.pack), exist_ok=True)
    os.replace(work, os.path.join(_pack_dir(job.pack), version))
    pointer = os.path.join(_pack_dir(job.pack), "CURRENT")
    with open(pointer + ".tmp", "w", encoding="utf-8") as fh:
        fh.write(version)
    os.replace(pointer + ".tmp", pointer)
    _drop_old(job.pack, version)


def _drop_old(pack: str, keep: str) -> None:
    for name in os.listdir(_pack_dir(pack)):
        if re.fullmatch(r"v\d+", name) and name != keep:
            shutil.rmtree(os.path.join(_pack_dir(pack), name), ignore_errors=True)


def _worker() -> None:
    while True:
        with LOCK:
            while not QUEUE:
                LOCK.wait()
            job = JOBS[QUEUE.pop(0)]
        try:
            job.check()
            log.info("Installing %s", job.pack)
            _install(job)
            job.state, job.phase = "ready", ""
        except Stopped:
            job.state, job.phase = "cancelled", ""
        except Exception as exc:  # noqa: BLE001 - shown on the card
            log.warning("Installing %s failed: %s", job.pack, exc)
            job.state, job.phase, job.error = "failed", "", str(exc)[:500]


BUSY = ("queued", "downloading", "indexing")


def install(pack: str, budget: Optional[int]) -> Dict[str, Any]:
    with LOCK:
        job = JOBS.get(pack)
        if job and job.state in BUSY:
            raise ValueError("this database is already being installed")
        job = JOBS[pack] = Job(pack, budget)
        QUEUE.append(pack)
        LOCK.notify_all()
    return job.public()


def cancel(pack: str) -> bool:
    with LOCK:
        job = JOBS.get(pack)
        if not job or job.state not in BUSY:
            return False
        job.cancel.set()
        if pack in QUEUE:
            QUEUE.remove(pack)
            job.state, job.phase = "cancelled", ""
    return True


def remove(pack: str) -> None:
    with LOCK:
        job = JOBS.get(pack)
        if job and job.state in BUSY:
            raise ValueError("cancel the download first")
        JOBS.pop(pack, None)
    shutil.rmtree(_pack_dir(pack), ignore_errors=True)
    shutil.rmtree(_work_dir(pack), ignore_errors=True)


def status() -> Dict[str, Any]:
    packs = []
    for pack in PACKS:
        folder = _current(pack)
        job = JOBS.get(pack)
        row = {"id": pack, "installed": bool(folder), "job": job.public() if job and job.state != "ready" else None,
               "partial_bytes": 0}
        if folder:
            row.update({k: v for k, v in _meta(folder).items() if k in ("entries", "installed_at", "bytes", "release")})
        if not (job and job.state in BUSY) and os.path.isdir(_work_dir(pack)):
            row["partial_bytes"] = _size(_work_dir(pack))  # a cancelled or interrupted download that can be continued
        packs.append(row)
    kept = _kept_ids()
    return {"packs": packs, "kept_structures": len(kept), "kept_bytes": _size(_keep_dir()), "free_bytes": shutil.disk_usage(DATA).free}


# --------------------------------------------------------------------------- kept structures
def _keep_dir() -> str:
    return os.path.join(DATA, "kept", "pdb")


def _keep_path(pdb_id: str, kind: str) -> str:
    if not re.fullmatch(r"[0-9][A-Z0-9]{3}", pdb_id) or kind not in ("pdb", "cif"):
        raise ValueError("structures are kept by PDB ID, as pdb or cif")
    return os.path.join(_keep_dir(), f"{pdb_id}.{kind}.gz")


def _kept_ids() -> List[str]:
    try:
        return sorted({name[:4] for name in os.listdir(_keep_dir())})
    except OSError:
        return []


def _kept_formats(pdb_id: str) -> List[str]:
    return [k for k in ("pdb", "cif") if re.fullmatch(r"[0-9][A-Z0-9]{3}", pdb_id) and os.path.isfile(_keep_path(pdb_id, k))]


def keep(pdb_id: str, kind: str, content: bytes) -> None:
    path = _keep_path(pdb_id, kind)
    if not content or len(content) > MAX_KEEP:
        raise ValueError("the structure file is empty or too large")
    if shutil.disk_usage(DATA).free < MIN_FREE + len(content):
        raise ValueError("the disk is almost full")
    os.makedirs(_keep_dir(), exist_ok=True)
    with gzip.open(path + ".tmp", "wb") as fh:
        fh.write(content)
    os.replace(path + ".tmp", path)


def unkeep(pdb_id: str) -> None:
    for kind in ("pdb", "cif"):
        path = _keep_path(pdb_id, kind)
        if os.path.exists(path):
            os.remove(path)


# --------------------------------------------------------------------------- searching
def _connect(pack: str) -> Optional[sqlite3.Connection]:
    folder = _current(pack)
    if not folder:
        return None
    uri = "file:" + urllib.parse.quote(os.path.join(folder, "index.sqlite")) + "?mode=ro&immutable=1"
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    return db


def _packs_of(database: str) -> List[str]:
    if database not in DATABASES:
        raise NotFound("unknown database")
    found = [p["id"] for p in CATALOG["packs"] if p["database"] == database and _current(p["id"])]
    if not found:
        raise NotFound("this database is not installed")
    return found


def _match(query: str) -> str:
    """A full-text expression in which nothing the user typed is an operator."""
    words = re.findall(r"\w+", query.lower())[:12]
    if not words:
        return ""
    out = [f'"{w}"' for w in words]
    if len(words[-1]) >= 3:
        out[-1] += "*"  # the last word may still be incomplete
    return " AND ".join(out)


def _hit(database: str, pack: str, row: sqlite3.Row) -> Dict[str, Any]:
    meta = json.loads(row["meta"])
    meta.pop("files", None)
    out = {"id": row["id"], "title": row["title"], **meta, "pack": pack}
    if database == "pdb":
        out["offline_formats"] = ["fasta", *_kept_formats(row["id"])]
    return out


def search(database: str, query: str, limit: int, offset: int, organism: Optional[int]) -> Dict[str, Any]:
    """Exact identifiers first, then full text by relevance; several packs of a database are searched in turn."""
    query = " ".join(query.split())[:300]
    results, total, exact, capped, seen = [], 0, False, False, set()
    for pack in _packs_of(database):
        db = _connect(pack)
        if db is None:
            continue
        with db_closing(db):
            where, extra = (" AND e.taxid = ?", [organism]) if organism else ("", [])
            if not query:  # browse: every entry of the installed packs, in stored order
                size = db.execute(f"SELECT count(*) FROM entries e WHERE 1 = 1{where}", extra).fetchone()[0]
                start, want = max(0, offset - total), limit - len(results)
                if want > 0 and start < size:
                    for row in db.execute(f"SELECT e.* FROM entries e WHERE 1 = 1{where} ORDER BY e.rid LIMIT ? OFFSET ?",
                                          [*extra, want, start]).fetchall():
                        if row["id"] not in seen:
                            seen.add(row["id"])
                            results.append(_hit(database, pack, row))
                total += size
                continue
            keys = [indexers.key(query), "SMILES:" + query]
            direct = [] if not query else db.execute(
                f"SELECT DISTINCT e.* FROM alias a JOIN entries e ON e.rid = a.rid WHERE a.key IN (?, ?){where} LIMIT 50", keys + extra).fetchall()
            rids = {r["rid"] for r in direct}
            exact = exact or bool(direct)
            match = _match(query)
            count = 0
            if match:
                count = db.execute(f"SELECT count(*) FROM (SELECT 1 FROM fts {'JOIN entries e ON e.rid = fts.rowid ' if organism else ''}"
                                   f"WHERE fts MATCH ?{where} LIMIT {COUNT_LIMIT + 1})", [match] + extra).fetchone()[0]
            capped = capped or count > COUNT_LIMIT
            overlap = 0
            if match and rids:
                marks = ",".join("?" * len(rids))
                overlap = db.execute(f"SELECT count(*) FROM fts WHERE fts MATCH ? AND rowid IN ({marks})", [match, *rids]).fetchone()[0]
            size = len(direct) + min(count, COUNT_LIMIT) - overlap
            # This pack covers positions [total, total + size) of the combined list.
            start, want = max(0, offset - total), limit - len(results)
            rows = list(direct[start:start + want]) if want > 0 and start < size else []
            if want - len(rows) > 0 and match and start < size:
                skip = max(0, start - len(direct))
                marks = ",".join("?" * len(rids))  # empty is fine: SQLite reads "NOT IN ()" as true
                rows += db.execute(
                    f"SELECT e.* FROM fts JOIN entries e ON e.rid = fts.rowid WHERE fts MATCH ?{where} AND fts.rowid NOT IN ({marks}) "
                    f"ORDER BY bm25(fts, 8.0, 1.0), fts.rowid LIMIT ? OFFSET ?", [match, *extra, *rids, want - len(rows), skip]).fetchall()
            for row in rows:
                if row["id"] not in seen:  # human is also part of Swiss-Prot
                    seen.add(row["id"])
                    results.append(_hit(database, pack, row))
            total += size
    return {"results": results, "total": total, "exact": exact and offset == 0, "capped": capped}


class db_closing:  # noqa: N801 - reads like contextlib.closing
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, *exc):
        self.db.close()


def _find(database: str, identifier: str) -> Tuple[str, sqlite3.Row]:
    for pack in _packs_of(database):
        db = _connect(pack)
        if db is None:
            continue
        with db_closing(db):
            rows = db.execute("SELECT e.* FROM alias a JOIN entries e ON e.rid = a.rid WHERE a.key = ? LIMIT 20",
                              [indexers.key(identifier)]).fetchall()
        # An identifier of its own beats an alias (a secondary accession, a CAS number) of another entry.
        rows.sort(key=lambda r: r["id"].upper() != indexers.key(identifier))
        if rows:
            return pack, rows[0]
    raise NotFound(f"{identifier} is not in the local copy")


def entry(database: str, identifier: str) -> Dict[str, Any]:
    pack, row = _find(database, identifier)
    out = _hit(database, pack, row)
    if database == "uniprot":
        text = zlib.decompress(row["data"]).decode("utf-8")
        out["sequence"] = "".join(indexers.uniprot_fasta(text, row["id"]).split("\n")[1:])
        out["taxid"] = row["taxid"]
    elif database == "pdb" and row["data"]:
        out["fasta"] = zlib.decompress(row["data"]).decode("utf-8")[:20_000]
    return out


def file(database: str, identifier: str, kind: str) -> Tuple[bytes, str]:
    """Content and file name of one entry in one format."""
    if kind not in FORMATS[database]:
        raise ValueError(f"format must be one of {', '.join(FORMATS[database])}")
    pack, row = _find(database, identifier)
    entry_id = row["id"]
    data = zlib.decompress(row["data"]) if row["data"] else b""
    meta = json.loads(row["meta"])
    if database == "uniprot":
        return (data if kind == "txt" else indexers.uniprot_fasta(data.decode("utf-8"), entry_id).encode()), f"{entry_id}.{kind}"
    if database == "pdb":
        if kind == "fasta":
            if not data:
                raise NotFound(f"{entry_id} has no sequence in the local copy")
            return data, f"{entry_id}.fasta"
        if kind not in _kept_formats(entry_id):
            raise NotFound(f"The structure file of {entry_id} is not on this server. Open the entry online and choose "
                           "\"Keep offline\" to have it here.")
        with gzip.open(_keep_path(entry_id, kind), "rb") as fh:
            return fh.read(), f"{entry_id}.{kind}"
    if database == "alphafold":
        place = (meta.get("files") or {}).get(kind)
        if not place:
            raise NotFound(f"{entry_id} is stored here as {' and '.join(meta.get('files') or {}) or 'nothing'}, not as {kind}")
        archive = os.path.join(_current(pack) or "", PACKS[pack]["files"][0]["name"])
        with open(archive, "rb") as fh:
            fh.seek(place[0])
            content = gzip.decompress(fh.read(place[1]))
        return content, f"{entry_id if entry_id.startswith('AF-') else f'AF-{entry_id}-F1'}.{kind}"
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", entry_id)
    if kind == "smiles":
        return f"{meta.get('smiles') or ''} {entry_id}\n".encode(), f"{name}.smi"
    if kind == "json":
        return json.dumps({"id": entry_id, "title": row["title"], **meta}, indent=2, ensure_ascii=False).encode(), f"{name}.json"
    if kind == "mol":
        return data.partition(b"M  END")[0] + b"M  END\n", f"{name}.mol"
    return data, f"{name}.{kind}"


# --------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "phonos-localdb"
    sys_version = ""

    def log_message(self, fmt, *args):  # queries are not logged
        pass

    def _send(self, code: int, body: bytes, kind: str = "application/json", name: str = "") -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        if name:
            self.send_header("X-Filename", name)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data: Any) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _body(self, limit: int) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            self.close_connection = True
            raise ValueError("the request is too large")
        return self.rfile.read(length)

    def _route(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        parts = [urllib.parse.unquote(p) for p in url.path.strip("/").split("/")]
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        method = self.command
        if method == "GET" and parts == ["health"]:
            return self._json(200, {"ok": True})
        if not TOKEN or not hmac.compare_digest(self.headers.get("X-Phonos-Token") or "", TOKEN):
            self.close_connection = True
            return self._json(401, {"error": "token required"})
        if method == "GET" and parts == ["v1", "status"]:
            return self._json(200, status())
        if len(parts) >= 3 and parts[:2] == ["v1", "packs"]:
            pack = parts[2]
            if pack not in PACKS:
                raise NotFound("unknown database")
            if method == "POST" and parts[3:] == ["install"]:
                budget = json.loads(self._body(4096) or b"{}").get("budget")
                return self._json(202, install(pack, int(budget) if budget is not None else None))
            if method == "POST" and parts[3:] == ["cancel"]:
                self._body(4096)
                return self._json(200, {"cancelled": cancel(pack)})
            if method == "DELETE" and len(parts) == 3:
                remove(pack)
                return self._json(200, {"removed": True})
        if len(parts) >= 4 and parts[:2] == ["v1", "db"] and parts[2] in DATABASES:
            database = parts[2]
            if method == "GET" and parts[3:] == ["search"]:
                organism = query.get("organism") or ""
                return self._json(200, search(database, query.get("q", ""), max(1, min(100, int(query.get("limit", 20)))),
                                              max(0, int(query.get("offset", 0))), int(organism) if organism.isdigit() else None))
            if len(parts) == 5 and parts[3] == "entry" and method == "GET":
                return self._json(200, entry(database, parts[4]))
            if len(parts) == 5 and parts[3] == "file":
                kind = query.get("format") or FORMATS[database][0]
                if method == "GET":
                    content, name = file(database, parts[4], kind)
                    return self._send(200, content, "application/octet-stream", name)
                if database == "pdb" and method == "PUT":
                    keep(parts[4].upper(), kind, self._body(MAX_KEEP))
                    return self._json(200, {"kept": True})
                if database == "pdb" and method == "DELETE":
                    unkeep(parts[4].upper())
                    return self._json(200, {"kept": False})
        return self._json(404, {"error": "not found"})

    def _handle(self) -> None:
        try:
            self._route()
        except NotFound as exc:
            self._json(404, {"error": str(exc)})
        except (ValueError, sqlite3.Error) as exc:
            self._json(400, {"error": str(exc)[:400]})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("Request failed")
            self._json(500, {"error": "internal error"})

    do_GET = do_POST = do_PUT = do_DELETE = _handle


def serve(port: int = PORT) -> ThreadingHTTPServer:
    if not TOKEN:
        raise SystemExit("PHONOS_LOCALDB_TOKEN is not set")
    for name in ("packs", "work", "kept"):
        os.makedirs(os.path.join(DATA, name), exist_ok=True)
    for pack in PACKS:  # leftovers of a copy that was being replaced when the container stopped
        current = _current(pack)
        if current:
            _drop_old(pack, os.path.basename(current))
    threading.Thread(target=_worker, daemon=True, name="installer").start()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    return server


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    serve().serve_forever()
