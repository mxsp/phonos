"""Pandora artifacts: versioned outputs the assistant produces in a chat.

An artifact is a self-contained document the user wants to keep, look at or
download — a report in Markdown, a results table (CSV), a JSON record, an SVG
figure, a Mermaid diagram, a code file, a structure (PDB/mmCIF), molecules
(SMILES/SDF) or a sandboxed HTML page.  Every update stores a new version, so
nothing the assistant wrote is ever lost; the user can step back through the
history, download any version or copy one into the Pandora workspace.

HTML artifacts are rendered by the browser inside ``<iframe sandbox>`` without
``allow-scripts`` and are served with a restrictive CSP, so they cannot run
code or reach the Phonos session.
"""

from __future__ import annotations

import hashlib
import re
import secrets

from .db import as_dict, as_dicts, ensure_schema, jsonable

MAX_CONTENT = 512 * 1024          # per version
# Structures and molecules are shown by the 3D viewer, not inlined in the chat: a predicted complex is
# often 1-5 MB of mmCIF (Boltz-2 XYS-DNA, 2026-12-18: 1.0 MB), far over the text limit.
MAX_STRUCTURE = 8 * 1024 * 1024
LARGE_KINDS = frozenset({"pdb", "cif", "trajectory", "sdf"})


def max_content(kind: str = "") -> int:
    """Size limit of one version of an artifact of ``kind`` (bytes)."""
    return MAX_STRUCTURE if kind in LARGE_KINDS else MAX_CONTENT
MAX_VERSIONS = 50                 # per artifact
MAX_PER_CHAT = 200
MAX_TITLE = 160

KINDS: dict[str, dict] = {
    "markdown": {"mime": "text/markdown", "ext": "md", "label": "Document"},
    "html": {"mime": "text/html", "ext": "html", "label": "HTML page"},
    "svg": {"mime": "image/svg+xml", "ext": "svg", "label": "SVG figure"},
    "csv": {"mime": "text/csv", "ext": "csv", "label": "Table"},
    "json": {"mime": "application/json", "ext": "json", "label": "JSON"},
    "mermaid": {"mime": "text/plain", "ext": "mmd", "label": "Diagram"},
    "code": {"mime": "text/plain", "ext": "txt", "label": "Code"},
    "pdb": {"mime": "chemical/x-pdb", "ext": "pdb", "label": "Structure (PDB)"},
    "cif": {"mime": "chemical/x-mmcif", "ext": "cif", "label": "Structure (mmCIF)"},
    "fasta": {"mime": "text/plain", "ext": "fasta", "label": "Sequences"},
    "smiles": {"mime": "text/plain", "ext": "smi", "label": "Molecules (SMILES)"},
    "sdf": {"mime": "chemical/x-mdl-sdfile", "ext": "sdf", "label": "Molecules (SDF)"},
    "text": {"mime": "text/plain", "ext": "txt", "label": "Text"},
    # Raster figures (sandbox plots, browser screenshots): content is a base64 data URL.
    "image": {"mime": "image/png", "ext": "png", "label": "Image"},
    # Simulation outputs: molecular trajectories, run records/manifests and metric tables.
    "trajectory": {"mime": "chemical/x-pdb", "ext": "pdb", "label": "Trajectory"},
    "simulation": {"mime": "application/json", "ext": "json", "label": "Simulation run"},
    "metrics": {"mime": "application/json", "ext": "json", "label": "Metrics"},
}

IMAGE_DATA_URL = re.compile(r"^data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=\s]+$")
IMAGE_MAGIC = {"png": b"\x89PNG\r\n\x1a\n", "jpeg": b"\xff\xd8\xff", "webp": b"RIFF"}


def image_data_url(data: bytes) -> str:
    """A data URL for PNG/JPEG/WebP bytes (checked by magic number), else ArtifactError."""
    import base64

    for kind, magic in IMAGE_MAGIC.items():
        if data.startswith(magic):
            return f"data:image/{kind};base64," + base64.b64encode(data).decode("ascii")
    raise ArtifactError("Only PNG, JPEG and WebP images can be image artifacts.")


def image_bytes(content: str) -> tuple[bytes, str]:
    """Decode an image artifact's data URL into ``(bytes, mime)``."""
    import base64

    match = IMAGE_DATA_URL.match(content or "")
    if not match:
        raise ArtifactError("The image artifact is not a valid data URL.")
    head, payload = content.split(",", 1)
    return base64.b64decode(payload), head[5:].split(";", 1)[0]

CODE_EXT = {
    "python": "py", "py": "py", "javascript": "js", "js": "js", "typescript": "ts", "bash": "sh",
    "shell": "sh", "sh": "sh", "r": "R", "sql": "sql", "yaml": "yaml", "toml": "toml", "julia": "jl",
    "rust": "rs", "go": "go", "c": "c", "cpp": "cpp", "java": "java", "cypher": "cypher",
    "diff": "diff", "patch": "patch",
}


class ArtifactError(Exception):
    pass


class RevisionConflict(ArtifactError):
    """The selected head revision changed while the user was editing."""


def _title(value) -> str:
    title = " ".join(str(value or "").split())[:MAX_TITLE]
    if not title:
        raise ArtifactError("An artifact needs a title.")
    return title


def _kind(value) -> str:
    kind = str(value or "").strip().lower()
    aliases = {"md": "markdown", "table": "csv", "tsv": "csv", "mmcif": "cif", "smi": "smiles",
               "diagram": "mermaid", "txt": "text", "document": "markdown", "report": "markdown",
               "traj": "trajectory", "frames": "trajectory", "sim": "simulation", "sim_run": "simulation",
               "simulation_run": "simulation", "metric": "metrics", "scores": "metrics"}
    kind = aliases.get(kind, kind)
    if kind not in KINDS:
        raise ArtifactError(f"Unknown artifact kind '{value}'. Use one of: {', '.join(KINDS)}.")
    return kind


def _content(value, kind: str = "") -> str:
    content = str(value if value is not None else "")
    if not content.strip():
        raise ArtifactError("The artifact content is empty.")
    limit = max_content(kind)
    if len(content.encode("utf-8")) > limit:
        raise ArtifactError(f"The artifact is larger than {limit // 1024} KB. Split it or write a workspace file.")
    return content


def validate(kind: str, content: str) -> list[str]:
    """Light structural checks; problems are warnings returned to the model."""
    warnings: list[str] = []
    if kind == "json":
        import json

        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            warnings.append(f"JSON does not parse: {exc}")
    elif kind == "csv":
        lines = [line for line in content.splitlines() if line.strip()]
        if lines:
            sep = "\t" if lines[0].count("\t") > lines[0].count(",") else ","
            widths = {line.count(sep) for line in lines[:200]}
            if len(widths) > 1:
                warnings.append("Rows have different numbers of columns.")
    elif kind == "svg":
        if "<svg" not in content.lower():
            warnings.append("SVG content has no <svg> element.")
        if re.search(r"<script|on\w+\s*=", content, re.I):
            warnings.append("Scripts and event handlers in SVG are not displayed.")
    elif kind == "pdb":
        if not re.search(r"^(ATOM|HETATM)", content, re.M):
            warnings.append("No ATOM/HETATM records found.")
    elif kind == "fasta":
        if not content.lstrip().startswith(">"):
            warnings.append("FASTA should start with a '>' header line.")
    elif kind == "image":
        if not IMAGE_DATA_URL.match(content):
            warnings.append("An image artifact must be a data:image/png|jpeg|webp;base64 URL.")
    elif kind in ("simulation", "metrics"):
        import json

        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            warnings.append(f"JSON does not parse: {exc}")
        else:
            if not isinstance(parsed, (dict, list)):
                warnings.append(f"{kind} content should be a JSON object or array.")
            elif kind == "simulation" and isinstance(parsed, dict):
                missing = [k for k in ("simulation_id", "engine", "status") if not parsed.get(k)]
                if missing:
                    warnings.append("Simulation record is missing: " + ", ".join(missing) + ".")
    elif kind == "trajectory":
        import json

        body = content.lstrip()
        n_frames = 0
        if re.search(r"^(ATOM|HETATM)", content, re.M):
            blocks = re.findall(r"^MODEL\b.*?^ENDMDL\b", content, re.M | re.S | re.I)
            n_frames = len(blocks) or 1
        elif body[:1] in "[{":
            try:
                parsed = json.loads(content)
                frames = parsed.get("frames") if isinstance(parsed, dict) else parsed
                n_frames = len(frames) if isinstance(frames, list) else 0
            except json.JSONDecodeError as exc:
                warnings.append(f"Trajectory JSON does not parse: {exc}")
                n_frames = 1
        elif re.match(r"^\s*\d+\s*\n", content):
            n_frames = len(re.findall(r"(?m)^\s*\d+\s*$", content))
        else:
            warnings.append("Trajectory content is not recognised as multi-model PDB, multi-frame XYZ or JSON frames.")
            n_frames = 1
        if 0 < n_frames < 10:
            warnings.append(f"Trajectory has only {n_frames} frame(s); too short to establish convergence.")
    return warnings


def _check_kind_content(kind: str, content: str) -> None:
    if kind == "image" and not IMAGE_DATA_URL.match(content):
        raise ArtifactError("An image artifact must be a data:image/png|jpeg|webp;base64 URL (use the figures a "
                            "sandbox run saved, or an svg artifact for vector graphics).")


def filename(item: dict) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", str(item.get("title") or "artifact")).strip("-.")[:80] or "artifact"
    kind = item.get("kind") or "text"
    ext = KINDS.get(kind, KINDS["text"])["ext"]
    if kind == "code":
        ext = CODE_EXT.get(str(item.get("language") or "").lower(), "txt")
    if kind == "image" and item.get("content"):
        subtype = str(item["content"])[:30].partition("/")[2].partition(";")[0]
        if subtype in ("jpeg", "webp", "png"):
            ext = subtype
    return base if base.lower().endswith("." + ext) else f"{base}.{ext}"


def _public(row, *, with_content: bool = True) -> dict:
    item = jsonable(as_dict(row) or {})
    kind = item.get("kind") or "text"
    item["mime"] = KINDS.get(kind, KINDS["text"])["mime"]
    item["kind_label"] = KINDS.get(kind, KINDS["text"])["label"]
    item["filename"] = filename(item)
    if with_content:
        data = str(item.get("content") or "").encode("utf-8")
        if kind == "image":
            data, item["mime"] = image_bytes(item["content"])
        item["sha256"] = hashlib.sha256(data).hexdigest()
        item["download_size"] = len(data)
    else:
        item.pop("content", None)
    return item


ANY = object()      # every project (the user's own screens); Pandora passes the chat's project


def create(db, *, user_id: int, chat_id: int | None, project_id: int | None, kind: str, title: str,
           content: str, language: str = "", note: str = "") -> dict:
    ensure_schema(db)
    kind = _kind(kind)
    title = _title(title)
    content = _content(content, kind)
    _check_kind_content(kind, content)
    if chat_id is not None:
        row = db.execute(
            "SELECT COUNT(DISTINCT uid) AS n FROM phonos_agent_artifacts WHERE chat_id = %s AND deleted_at IS NULL",
            (chat_id,),
        ).fetchone()
        if int((as_dict(row) or {}).get("n") or 0) >= MAX_PER_CHAT:
            raise ArtifactError(f"This chat already has {MAX_PER_CHAT} artifacts.")
    uid = "art_" + secrets.token_hex(6)
    db.execute(
        "INSERT INTO phonos_agent_artifacts (uid, version, user_id, chat_id, project_id, kind, title, language, "
        "content, size, note) VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (uid, user_id, chat_id, project_id, kind, title, str(language or "")[:40], content,
         len(content.encode("utf-8")), str(note or "")[:500]),
    )
    db.commit()
    return get(db, user_id, uid) or {}


def update(db, *, user_id: int, uid: str, content: str | None = None, title: str | None = None,
           note: str = "", find: str | None = None, replace: str | None = None, project_id=ANY,
           expected_version: int | None = None) -> dict:
    """Store a new version. Either full ``content`` or a ``find``/``replace`` edit."""
    ensure_schema(db)
    current = get(db, user_id, uid, project_id=project_id)
    if not current:
        raise ArtifactError("Artifact not found.")
    if expected_version is not None and current["version"] != expected_version:
        raise RevisionConflict("A newer version exists. Refresh the artifact before restoring.")
    if current.get("version", 1) >= MAX_VERSIONS:
        raise ArtifactError(f"This artifact reached {MAX_VERSIONS} versions; create a new one.")
    if content is None and find is not None:
        body = str(current.get("content") or "")
        count = body.count(find) if find else 0
        if count == 0:
            raise ArtifactError("'find' does not occur in the current version.")
        if count > 1:
            raise ArtifactError(f"'find' occurs {count} times; make it unique.")
        content = body.replace(find, str(replace or ""), 1)
    if content is None and title is None:
        raise ArtifactError("Pass new content, a find/replace edit or a new title.")
    content = _content(content if content is not None else current.get("content"), current.get("kind") or "")
    _check_kind_content(current.get("kind") or "", content)
    version = int(current.get("version") or 1) + 1
    # Insert only if the base version is still live. The unique index arbitrates concurrent writers.
    cur = db.execute(
        "INSERT INTO phonos_agent_artifacts (uid,version,user_id,chat_id,project_id,kind,title,language,content,size,note) "
        "SELECT uid,%s,user_id,chat_id,project_id,kind,%s,language,%s,%s,%s FROM phonos_agent_artifacts "
        "WHERE uid=%s AND user_id=%s AND version=%s AND deleted_at IS NULL ON CONFLICT(uid,version) DO NOTHING",
        (version, _title(title) if title else current["title"], content, len(content.encode("utf-8")),
         str(note or "")[:500], uid, current["user_id"], version - 1),
    )
    if cur.rowcount != 1:
        db.rollback()
        raise RevisionConflict("The artifact changed. Refresh and retry.")
    db.commit()
    return get(db, user_id, uid, version, project_id=project_id) or {}


def restore(db, user_id: int, uid: str, source: int, expected: int) -> dict:
    if source < 1 or source >= expected:
        raise ArtifactError("Choose an earlier version to restore.")
    previous = get(db, user_id, uid, source)
    if not previous:
        raise ArtifactError("Version not found.")
    return update(db, user_id=user_id, uid=uid, expected_version=expected,
                  content=previous["content"], title=previous["title"], note=f"Restored from v{source}")


def _project_clause(project_id) -> tuple[str, tuple]:
    if project_id is ANY:
        return "", ()
    return (" AND project_id IS NULL", ()) if project_id is None else (" AND project_id = %s", (int(project_id),))


def _owner_clause(user_id: int | None) -> tuple[str, tuple]:
    if user_id is None:
        return "", ()
    return " AND user_id = %s", (user_id,)


def get(db, user_id: int | None, uid: str, version: int | None = None, *, project_id=ANY) -> dict | None:
    ensure_schema(db)
    clause, params = _owner_clause(user_id)
    extra, more = _project_clause(project_id)
    clause, params = clause + extra, params + more
    if version is not None:
        row = db.execute(
            "SELECT * FROM phonos_agent_artifacts WHERE uid = %s AND version = %s AND deleted_at IS NULL" + clause,
            (uid, int(version), *params),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT * FROM phonos_agent_artifacts WHERE uid = %s AND deleted_at IS NULL" + clause +
            " ORDER BY version DESC LIMIT 1",
            (uid, *params),
        ).fetchone()
    if not row:
        return None
    item = _public(row)
    versions = db.execute(
        "SELECT version, size, title, note, created_at FROM phonos_agent_artifacts WHERE uid = %s AND deleted_at IS NULL"
        + clause + " ORDER BY version",
        (uid, *params),
    ).fetchall()
    item["versions"] = [jsonable(v) for v in as_dicts(versions)]
    item["latest_version"] = max((v["version"] for v in item["versions"]), default=item.get("version"))
    return item


# Listing hundreds of revisions should not pull their multi-megabyte bodies into memory.
_LIST_COLUMNS = "a.id,a.uid,a.version,a.user_id,a.chat_id,a.project_id,a.kind,a.title,a.language,a.size,a.note,a.created_at"


def list_for_chat(db, user_id: int, chat_id: int) -> list[dict]:
    ensure_schema(db)
    rows = db.execute(
        f"SELECT {_LIST_COLUMNS} FROM phonos_agent_artifacts a WHERE a.chat_id = %s AND a.user_id = %s AND a.deleted_at IS NULL "
        "AND a.version = (SELECT MAX(b.version) FROM phonos_agent_artifacts b WHERE b.uid = a.uid "
        "AND b.deleted_at IS NULL) ORDER BY a.id DESC",
        (chat_id, user_id),
    ).fetchall()
    return [_public(row, with_content=False) for row in rows]


def list_for_user(db, user_id: int, *, project_id: int | None = None, limit: int = 100) -> list[dict]:
    ensure_schema(db)
    extra, params = "", [user_id]
    if project_id is not None:
        extra = " AND a.project_id = %s"
        params.append(project_id)
    rows = db.execute(
        f"SELECT {_LIST_COLUMNS} FROM phonos_agent_artifacts a WHERE a.user_id = %s AND a.deleted_at IS NULL" + extra +
        " AND a.version = (SELECT MAX(b.version) FROM phonos_agent_artifacts b WHERE b.uid = a.uid "
        "AND b.deleted_at IS NULL) ORDER BY a.id DESC LIMIT %s",
        (*params, max(1, min(int(limit), 500))),
    ).fetchall()
    return [_public(row, with_content=False) for row in rows]


def delete(db, user_id: int, uid: str) -> bool:
    ensure_schema(db)
    cursor = db.execute(
        "UPDATE phonos_agent_artifacts SET deleted_at = CURRENT_TIMESTAMP WHERE uid = %s AND user_id = %s "
        "AND deleted_at IS NULL",
        (uid, user_id),
    )
    db.commit()
    return bool(getattr(cursor, "rowcount", 1))


# Kinds worth looking at right away: shown in the side frame unless the model says otherwise.
VISUAL_KINDS = {"svg", "image", "html", "pdb", "cif", "sdf", "smiles", "mermaid", "trajectory", "simulation"}
DISPLAYS = ("auto", "panel", "inline")


def resolve_display(kind: str, content: str, display: str | None, *, action: str = "created") -> str:
    """``panel`` (open the side frame) or ``inline`` (a card in the chat only).

    The model decides with ``display``; ``auto`` opens visual results and long documents on
    creation and keeps updates where they are (an artifact already in the frame refreshes anyway).
    """
    value = str(display or "auto").lower()
    if value in ("panel", "inline"):
        return value
    if action != "created":
        return "inline"
    if kind in VISUAL_KINDS:
        return "panel"
    if kind in ("markdown", "csv") and len(content or "") >= 1500:
        return "panel"
    return "inline"


def show_payload(item: dict) -> dict:
    """The ``show_artifact`` SSE event: open an existing artifact in the side frame."""
    return {"type": "show_artifact", "uid": item.get("uid"), "version": item.get("version"),
            "kind": item.get("kind"), "title": item.get("title")}


def event_payload(item: dict, *, action: str, display: str | None = None) -> dict:
    """The ``artifact`` SSE event: enough to render a card without a second request."""
    content = str(item.get("content") or "")
    return {
        "type": "artifact",
        "action": action,
        "display": resolve_display(str(item.get("kind") or ""), content, display, action=action),
        "uid": item.get("uid"),
        "version": item.get("version"),
        "kind": item.get("kind"),
        "kind_label": item.get("kind_label"),
        "title": item.get("title"),
        "language": item.get("language"),
        "filename": item.get("filename"),
        "size": item.get("size"),
        # Small artifacts travel inline; the UI fetches large ones on demand.
        "content": content if len(content) <= 64 * 1024 else None,
    }
