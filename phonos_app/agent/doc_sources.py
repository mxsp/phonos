"""Where a PDF or an image comes from, for the document and vision tools.

One ``source`` string covers every place Pandora can look, and always goes through the same access checks
as the other tools (project boundary, project membership, public hosts only):

* ``ws:<path>`` or a bare path       the chat's workspace (attachments are in ``attachments/chat-<id>/``)
* ``file:<id>``                       a project file
* ``job:<job id>/<artifact name>``    an output of a job
* ``artifact:<uid>``                  a Pandora artifact (images, SVG)
* ``paper:<id>`` or ``arxiv:…``, ``doi:…``, ``pmid:…``, ``pmcid:…``   an open-access paper's PDF
* ``https://…``                       a public web address (needs web access to be on)

Downloaded PDFs are cached for a quarter of an hour, per project or personal scope, so a series of calls on one
paper fetches it once.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from . import artifacts, boundary, literature, websearch, workspace
from .tools import (ToolContext, ToolError, _job_artifacts, _job_ref, _require_file, _require_job, _require_project,
                    resolve_file_path)

MAX_BYTES = 80 * 1024 * 1024
CACHE_TTL_S = 900.0
CACHE_ITEMS = 6
_PAPER_ID = re.compile(r"^(paper:|arxiv:|doi:|pmid:|pmcid:|ppr:|openalex:)", re.I)
_BARE_DOI = re.compile(r"^10\.\d{4,9}/\S+$")

_cache: "OrderedDict[tuple, tuple[float, bytes, str]]" = OrderedDict()
_lock = threading.Lock()


@dataclass
class Loaded:
    data: bytes
    name: str
    origin: str                 # "workspace", "project file", "job output", "artifact", "web", "paper"
    workspace_path: str = ""    # set when the bytes live in the workspace (tools may refer to them by it)
    url: str = ""


def owner(ctx: ToolContext):
    return (ctx.extras or {}).get("scope") or ctx.user_id


def scope_key(ctx: ToolContext) -> str:
    pid = boundary.bound_project(ctx)
    return f"p{pid}" if pid is not None else f"u{ctx.user_id}"


def _read(path: str, limit: int = MAX_BYTES) -> bytes:
    if os.path.getsize(path) > limit:
        raise ToolError(f"The file is larger than {limit // (1024 * 1024)} MB.", kind="invalid_args")
    with open(path, "rb") as handle:
        return handle.read()


def _web(ctx: ToolContext) -> None:
    if not (ctx.extras or {}).get("web_enabled", True):
        raise ToolError("Web access is switched off in the assistant settings, so a web address or an online paper "
                        "cannot be fetched. Use a file from the workspace or the project.", kind="unavailable")


def _download(ctx: ToolContext, url: str, accept: str) -> tuple[bytes, str]:
    _web(ctx)
    key = (scope_key(ctx), url)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_S:
            _cache.move_to_end(key)
            return hit[1], hit[2]
    try:
        data, _ctype, final = websearch._open_bytes(url, accept=accept)
    except websearch.WebError as exc:
        raise ToolError(str(exc), kind="unavailable") from exc
    with _lock:
        _cache[key] = (now, data, final)
        while len(_cache) > CACHE_ITEMS:
            _cache.popitem(last=False)
    return data, final


def _paper_pdf_url(ref: str) -> tuple[str, str]:
    """``(pdf url, title)`` of an open-access paper id."""
    ref = re.sub(r"^paper:", "", ref, flags=re.I)
    try:
        record = literature.get(ref)
    except literature.LiteratureError as exc:
        raise ToolError(str(exc), kind="not_found") from exc
    url = record.get("pdf_url") or ""
    ids = record.get("ids") or {}
    if not url and ids.get("arxiv"):
        url = f"https://arxiv.org/pdf/{ids['arxiv']}"
    if not url and ids.get("pmcid"):
        url = f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={ids['pmcid']}&blobtype=pdf"
    if not url:
        raise ToolError(f"No open-access PDF is known for {record.get('title', ref)[:100]!r}. Ask the user to add the "
                        "PDF to the workspace, or look for a preprint with scholar_search.", kind="not_found")
    return url, str(record.get("title") or ref)


def load(ctx: ToolContext, source: str, *, accept: str = "application/pdf,*/*;q=0.5") -> Loaded:
    source = str(source or "").strip()
    if not source:
        raise ToolError('Parameter "source" is required: a workspace path, file:<id>, job:<id>/<name>, a paper id '
                        "or a web address.", kind="invalid_args")
    lowered = source.lower()
    if lowered.startswith("file:"):
        ref = source[5:].strip()
        if not ref.isdigit():
            raise ToolError("file:<id> needs the numeric id of a project file.", kind="invalid_args")
        row = _require_file(ctx, int(ref))
        path = resolve_file_path(row.get("path") or "")
        if not path or not os.path.isfile(path):
            raise ToolError("The stored file is not available on disk.", kind="not_found")
        return Loaded(_read(path), str(row.get("name") or f"file_{ref}"), "project file")
    if lowered.startswith("job:"):
        ref, _, name = source[4:].partition("/")
        job = _require_job(ctx, _job_ref(ctx, {"job_id": ref.strip()}))
        found = _job_artifacts(_require_project(ctx, job.get("project_id")), job)
        chosen = next((a for a in found if a["name"] == name.strip()), None) if name.strip() else None
        if chosen is None:
            raise ToolError("Name the output as job:<job id>/<file name>. Available: "
                            + ", ".join(a["name"] for a in found[:20]), kind="invalid_args")
        return Loaded(_read(chosen["path"]), chosen["name"], "job output")
    if lowered.startswith("artifact:"):
        item = artifacts.get(ctx.db, ctx.user_id, source[9:].strip(), project_id=boundary.artifact_project(ctx))
        if not item:
            raise ToolError("Artifact not found.", kind="not_found")
        content = str(item.get("content") or "")
        if content.startswith("data:image/"):
            raw, _mt = artifacts.image_bytes(content)
            return Loaded(raw, str(item.get("title") or "artifact"), "artifact")
        return Loaded(content.encode("utf-8"), str(item.get("title") or "artifact"), "artifact")
    if lowered.startswith(("http://", "https://", "url:")):
        if (ctx.extras or {}).get("observe"):
            # An unattended AutoEvolve episode reads untrusted text; a fetched address could carry project data out in
            # its query string. It may read a PMID, DOI, library paper, project file or workspace path instead.
            raise ToolError("Web addresses are not opened in an AutoEvolve episode. Use a PMID, DOI, library paper, "
                            "project file or workspace path.", kind="permission")
        url = source[4:].strip() if lowered.startswith("url:") else source
        data, final = _download(ctx, url, accept)
        return Loaded(data, os.path.basename(final.split("?")[0]) or "download", "web", url=final)
    if _PAPER_ID.match(source) or _BARE_DOI.match(source):
        url, title = _paper_pdf_url(source if _PAPER_ID.match(source) else "doi:" + source)
        data, final = _download(ctx, url, accept)
        return Loaded(data, re.sub(r"[^\w.-]+", "_", title)[:80] + ".pdf", "paper", url=final)
    path = source[3:].strip() if lowered.startswith("ws:") else source
    try:
        full, clean = workspace.resolve(owner(ctx), path)
    except workspace.WorkspaceError as exc:
        raise ToolError(str(exc), kind="not_found") from exc
    if not clean or not os.path.isfile(full):
        raise ToolError(f"No such file in the workspace: {clean or path}. List the folder with ws_list.", kind="not_found")
    return Loaded(_read(full), os.path.basename(clean), "workspace", workspace_path=clean)


def save_to_workspace(ctx: ToolContext, rel: str, data: bytes, tool: str) -> str:
    """Store bytes in the workspace (not in a subagent, which must not write); returns the path or ''."""
    if (ctx.extras or {}).get("subagent") or (ctx.extras or {}).get("observe") or ctx.db is None:
        return ""  # a subagent and an unattended AutoEvolve episode never write into the workspace
    try:
        return workspace.store_bytes(ctx.db, owner(ctx), rel, data, chat_id=ctx.chat_id, tool=tool)["path"]
    except workspace.WorkspaceError:
        return ""


def slug(text: str, fallback: str = "document") -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(text or "")).strip("._")[:60] or fallback
