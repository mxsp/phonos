"""The Copilot workspace: a private folder per user that the assistant may change.

Everything else Phonos stores (projects, jobs, files) stays read-only for the
model.  Here it can draft scripts, FASTA sets, notes, CSV tables and reports.
Every write is recorded in ``phonos_agent_changes`` with the previous content,
so the user can undo it from the Changes list.  Undo is compare-and-set: it is
refused when the file changed again since, instead of silently overwriting.

The folder is ``<data dir>/agent_workspace/u<user id>``.  For administrators
with the Phonos Shell it is copied into the shell container as
``~/copilot`` before a command runs and copied back afterwards, so the
terminal, the ``phonos`` CLI and the assistant work on the same files.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import tarfile
from datetime import datetime

from .db import as_dict, as_dicts, ensure_schema, jsonable

def _mb_env(name: str, default_mb: int) -> int:
    try:
        value = int(float(os.environ.get(name) or default_mb))
    except ValueError:
        value = default_mb
    return max(1, value) * 1024 * 1024


MAX_WRITE_BYTES = 1024 * 1024          # one file written by the model
# One file uploaded by the user / attached to a message / imported (PHONOS_COPILOT_MAX_UPLOAD_MB).
MAX_UPLOAD_BYTES = _mb_env("PHONOS_COPILOT_MAX_UPLOAD_MB", 512)
# Whole workspace of one user or project folder (PHONOS_COPILOT_WORKSPACE_MB).
MAX_TOTAL_BYTES = _mb_env("PHONOS_COPILOT_WORKSPACE_MB", 4096)
# Files the model reads whole (read/search tools); larger ones are read in parts or searched.
MAX_READ_BYTES = 25 * 1024 * 1024
MAX_FILES = 5000


def size_label(num: int) -> str:
    """``536870912`` -> ``512 MB`` (used in limit messages)."""
    if num >= 1024 ** 3 and num % (1024 ** 3) == 0:
        return f"{num // 1024 ** 3} GB"
    return f"{num / (1024 * 1024):.0f} MB"
MAX_READ_CHARS = 24000
MAX_LOG_TEXT = 1024 * 1024             # larger previous contents are not kept for undo
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv"}
_NAME_OK = re.compile(r"^[^\x00-\x1f<>:\"|?*\\]+$")


class WorkspaceError(Exception):
    """A user-facing workspace failure."""


def _data_dir() -> str:
    base = os.environ.get("PHONOS_DATA_DIR")
    if not base:
        try:
            from production.config import PROJECT_ROOT

            base = os.path.join(PROJECT_ROOT, ".data")
        except Exception:  # noqa: BLE001
            base = os.path.join(os.getcwd(), ".data")
    return base


def _is_scope(owner) -> bool:
    return hasattr(owner, "project_id") and hasattr(owner, "path")


def root(owner) -> str:
    """Workspace folder: ``<project>/copilot`` for a project scope, else the personal folder."""
    if _is_scope(owner):
        path = owner.path
    else:
        path = os.path.join(_data_dir(), "agent_workspace", f"u{int(owner)}")
    os.makedirs(path, exist_ok=True)
    return os.path.realpath(path)


def _uid(owner) -> int:
    return int(owner.user_id) if _is_scope(owner) else int(owner)


def _pid(owner):
    return int(owner.project_id) if _is_scope(owner) else None


def _require_writable(owner) -> None:
    if _is_scope(owner) and not owner.writable:
        raise WorkspaceError("Your role in this project is read-only (viewer); Copilot cannot write files here.")


def _registered(db, owner, full: str) -> int | None:
    if db is None or not _is_scope(owner):
        return None
    from . import project_scope

    return project_scope.register_file(db, owner, full)


def _unregistered(db, owner, full: str) -> None:
    if db is None or not _is_scope(owner):
        return
    from . import project_scope

    project_scope.unregister_file(db, owner, full)


def clean_rel(rel: str | None) -> str:
    """Normalise a workspace-relative path; reject anything that could escape."""
    text = str(rel or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    if not text or text == ".":
        return ""
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise WorkspaceError("Paths may not contain '..'.")
        if not _NAME_OK.match(part) or len(part) > 180:
            raise WorkspaceError(f"Invalid file or folder name: {part[:60]}")
        parts.append(part)
    if len(parts) > 24:
        raise WorkspaceError("The path is nested too deeply.")
    return "/".join(parts)


def resolve(user_id: int, rel: str | None) -> tuple[str, str]:
    """Return ``(absolute path, clean relative path)`` inside the user's workspace."""
    base = root(user_id)
    clean = clean_rel(rel)
    full = os.path.realpath(os.path.join(base, *clean.split("/"))) if clean else base
    if full != base and not full.startswith(base + os.sep):
        raise WorkspaceError("The path leaves the workspace.")
    return full, clean


def _is_text(data: bytes) -> bool:
    if b"\x00" in data[:8192]:
        return False
    try:
        data[:65536].decode("utf-8")
        return True
    except UnicodeDecodeError as exc:
        # A multi-byte character cut at the sample boundary is still text.
        return exc.start >= len(data[:65536]) - 4


def usage(user_id: int) -> dict:
    base = root(user_id)
    total = files = 0
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
                files += 1
            except OSError:
                pass
    return {"bytes": total, "files": files, "limit_bytes": MAX_TOTAL_BYTES, "limit_files": MAX_FILES}


def _check_quota(user_id, extra: int, db=None) -> None:
    if _is_scope(user_id) and db is not None:
        from . import project_scope

        available = project_scope.storage_available(db, user_id.user_id)
        if available is not None and extra > available:
            raise WorkspaceError("Not enough storage left in your Phonos quota for this file.")
    info = usage(user_id)
    if info["bytes"] + max(0, extra) > MAX_TOTAL_BYTES:
        raise WorkspaceError(f"The workspace is full ({size_label(MAX_TOTAL_BYTES)}). Delete files first.")
    if info["files"] >= MAX_FILES:
        raise WorkspaceError("The workspace has too many files (5000). Delete files first.")


def _entry(base: str, full: str) -> dict:
    stat = os.stat(full)
    rel = os.path.relpath(full, base).replace(os.sep, "/")
    is_dir = os.path.isdir(full)
    return {
        "path": rel,
        "name": os.path.basename(full),
        "type": "dir" if is_dir else "file",
        "size": 0 if is_dir else stat.st_size,
        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
    }


def list_dir(user_id: int, rel: str | None = "", *, recursive: bool = False, limit: int = 500) -> dict:
    full, clean = resolve(user_id, rel)
    base = root(user_id)
    if not os.path.exists(full):
        raise WorkspaceError(f"No such folder: {clean or '/'}")
    if not os.path.isdir(full):
        raise WorkspaceError(f"{clean} is a file, not a folder.")
    entries: list[dict] = []
    truncated = False
    if recursive:
        for dirpath, dirnames, filenames in os.walk(full):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in dirnames + sorted(filenames):
                if len(entries) >= limit:
                    truncated = True
                    break
                entries.append(_entry(base, os.path.join(dirpath, name)))
            if truncated:
                break
    else:
        for name in sorted(os.listdir(full), key=lambda n: (not os.path.isdir(os.path.join(full, n)), n.lower())):
            if len(entries) >= limit:
                truncated = True
                break
            entries.append(_entry(base, os.path.join(full, name)))
    return {"path": clean, "entries": entries, "truncated": truncated}


def read_bytes(user_id: int, rel: str) -> tuple[bytes, str]:
    full, clean = resolve(user_id, rel)
    if not clean or not os.path.isfile(full):
        raise WorkspaceError(f"No such file: {clean or '/'}")
    if os.path.getsize(full) > MAX_READ_BYTES:
        raise WorkspaceError(f"The file is larger than {size_label(MAX_READ_BYTES)}, too large to read whole. "
                             "Search it, or read it in a notebook or the shell.")
    with open(full, "rb") as handle:
        return handle.read(), clean


def read_text(user_id: int, rel: str, *, start_line: int | None = None, end_line: int | None = None,
              max_chars: int = MAX_READ_CHARS) -> dict:
    data, clean = read_bytes(user_id, rel)
    if not _is_text(data):
        return {"path": clean, "binary": True, "size": len(data), "content": "",
                "note": "Binary file; its content cannot be shown as text."}
    text = data.decode("utf-8", "replace")
    lines = text.splitlines()
    total = len(lines)
    start = max(1, int(start_line or 1))
    end = min(total, int(end_line or total)) if total else 0
    chunk = "\n".join(lines[start - 1:end]) if total else ""
    truncated = len(chunk) > max_chars
    if truncated:
        chunk = chunk[:max_chars]
    return {
        "path": clean, "binary": False, "size": len(data), "total_lines": total,
        "start_line": start, "end_line": end, "content": chunk, "truncated": truncated,
    }


def _current(full: str) -> tuple[bool, str | None]:
    if not os.path.isfile(full):
        return False, None
    try:
        with open(full, "rb") as handle:
            data = handle.read(MAX_LOG_TEXT + 1)
    except OSError:
        return True, None
    if len(data) > MAX_LOG_TEXT or not _is_text(data):
        return True, None
    return True, data.decode("utf-8", "replace")


def _log(db, user_id: int, chat_id: int | None, tool: str, rel: str,
         before: tuple[bool, str | None], after: tuple[bool, str | None]) -> int | None:
    if db is None:
        return None
    ensure_schema(db)
    cursor = db.execute(
        "INSERT INTO phonos_agent_changes (user_id, project_id, chat_id, tool, path, before_exists, before_text, "
        "after_exists, after_text, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)",
        (_uid(user_id), _pid(user_id), chat_id, tool[:60], rel, 1 if before[0] else 0, before[1],
         1 if after[0] else 0, after[1]),
    )
    db.commit()
    return cursor.lastrowid


def write_text(db, user_id: int, rel: str, content: str, *, chat_id: int | None = None,
               tool: str = "ws_write") -> dict:
    _require_writable(user_id)
    full, clean = resolve(user_id, rel)
    if not clean:
        raise WorkspaceError("A file path is required.")
    if os.path.isdir(full):
        raise WorkspaceError(f"{clean} is a folder.")
    data = str(content if content is not None else "").encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise WorkspaceError("Content is larger than 1 MB; split it into several files.")
    before = _current(full)
    if before[0] and before[1] is None:
        raise WorkspaceError(f"{clean} is binary or too large to overwrite safely.")
    if not before[0]:
        _check_quota(user_id, len(data), db)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    tmp = full + ".copilot-tmp"
    with open(tmp, "wb") as handle:
        handle.write(data)
    os.replace(tmp, full)
    file_id = _registered(db, user_id, full)
    change_id = _log(db, user_id, chat_id, tool, clean, before, (True, data.decode("utf-8")))
    out = {"path": clean, "bytes": len(data), "created": not before[0], "change_id": change_id}
    if file_id is not None:
        out["file_id"] = file_id
    return out


def edit_text(db, user_id: int, rel: str, find: str, replace: str, *, replace_all: bool = False,
              chat_id: int | None = None) -> dict:
    if not find:
        raise WorkspaceError('"find" must not be empty.')
    info = read_text(user_id, rel, max_chars=MAX_WRITE_BYTES * 2)
    if info.get("binary"):
        raise WorkspaceError("Binary files cannot be edited.")
    full, clean = resolve(user_id, rel)
    with open(full, "r", encoding="utf-8", errors="replace", newline="") as handle:
        text = handle.read()
    count = text.count(find)
    if count == 0:
        raise WorkspaceError("The text to replace was not found. Read the file again and copy it exactly.")
    if count > 1 and not replace_all:
        raise WorkspaceError(f"The text occurs {count} times. Add more context or set all=true.")
    updated = text.replace(find, replace if replace is not None else "") if replace_all else \
        text.replace(find, replace if replace is not None else "", 1)
    result = write_text(db, user_id, clean, updated, chat_id=chat_id, tool="ws_edit")
    result["replacements"] = count if replace_all else 1
    return result


def delete(db, user_id: int, rel: str, *, chat_id: int | None = None) -> dict:
    _require_writable(user_id)
    full, clean = resolve(user_id, rel)
    if not clean:
        raise WorkspaceError("The workspace root cannot be deleted.")
    if os.path.isdir(full):
        if any(os.scandir(full)):
            raise WorkspaceError("Only empty folders can be deleted; delete the files first.")
        os.rmdir(full)
        return {"path": clean, "deleted": True, "type": "dir", "change_id": None}
    if not os.path.isfile(full):
        raise WorkspaceError(f"No such file: {clean}")
    before = _current(full)
    os.remove(full)
    _unregistered(db, user_id, full)
    change_id = _log(db, user_id, chat_id, "ws_delete", clean, before, (False, None))
    return {"path": clean, "deleted": True, "type": "file", "change_id": change_id,
            "undoable": before[1] is not None}


def store_bytes(db, user_id: int, rel: str, data: bytes, *, chat_id: int | None = None,
                tool: str = "upload") -> dict:
    """Store uploaded or imported bytes (any format)."""
    _require_writable(user_id)
    full, clean = resolve(user_id, rel)
    if not clean:
        raise WorkspaceError("A file path is required.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise WorkspaceError(f"The file is larger than {size_label(MAX_UPLOAD_BYTES)}.")
    if os.path.isdir(full):
        raise WorkspaceError(f"{clean} is a folder.")
    before = _current(full)
    _check_quota(user_id, len(data), db)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as handle:
        handle.write(data)
    file_id = _registered(db, user_id, full)
    after_text = data.decode("utf-8") if len(data) <= MAX_LOG_TEXT and _is_text(data) else None
    change_id = _log(db, user_id, chat_id, tool, clean, before, (True, after_text))
    out = {"path": clean, "bytes": len(data), "change_id": change_id}
    if file_id is not None:
        out["file_id"] = file_id
    return out


def store_stream(db, user_id, rel: str, stream, *, chat_id: int | None = None, tool: str = "upload",
                 size_hint: int | None = None) -> dict:
    """Store an upload by copying it to disk in chunks (large files never sit in memory whole).

    ``stream`` is a readable binary file object (a werkzeug ``FileStorage.stream``).
    """
    _require_writable(user_id)
    full, clean = resolve(user_id, rel)
    if not clean:
        raise WorkspaceError("A file path is required.")
    if os.path.isdir(full):
        raise WorkspaceError(f"{clean} is a folder.")
    if size_hint is not None and size_hint > MAX_UPLOAD_BYTES:
        raise WorkspaceError(f"The file is larger than {size_label(MAX_UPLOAD_BYTES)}.")
    before = _current(full)
    _check_quota(user_id, int(size_hint or 0), db)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    temp = full + ".part"
    written = 0
    head = b""
    try:
        with open(temp, "wb") as handle:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise WorkspaceError(f"The file is larger than {size_label(MAX_UPLOAD_BYTES)}.")
                if len(head) <= MAX_LOG_TEXT:
                    head += chunk[: MAX_LOG_TEXT + 1 - len(head)]
                handle.write(chunk)
        if size_hint is None:
            _check_quota(user_id, written, db)
        os.replace(temp, full)
    finally:
        if os.path.exists(temp):
            try:
                os.remove(temp)
            except OSError:
                pass
    _registered(db, user_id, full)
    after_text = head.decode("utf-8") if written <= MAX_LOG_TEXT and _is_text(head) else None
    change_id = _log(db, user_id, chat_id, tool, clean, before, (True, after_text))
    return {"path": clean, "bytes": written, "change_id": change_id}


def search(user_id: int, query: str, rel: str | None = "", *, content: bool = True, limit: int = 50,
           regex: bool = False, glob: str = "", context: int = 0, case_sensitive: bool = False) -> dict:
    """Search file names and text content.

    ``regex`` treats the query as a regular expression, ``glob`` limits the files
    (e.g. ``*.py`` or ``data/*.csv``), ``context`` adds that many lines around
    each content hit (max 5).
    """
    import fnmatch
    import re as _re

    query = str(query or "").strip()
    if not query:
        raise WorkspaceError("A search query is required.")
    flags = 0 if case_sensitive else _re.IGNORECASE
    try:
        pattern = _re.compile(query if regex else _re.escape(query), flags)
    except _re.error as exc:
        raise WorkspaceError(f"The regular expression is invalid: {exc}") from exc
    context = max(0, min(int(context or 0), 5))
    limit = max(1, min(int(limit or 50), 200))
    full, clean = resolve(user_id, rel)
    base = root(user_id)
    hits: list[dict] = []
    files_scanned = 0
    for dirpath, dirnames, filenames in os.walk(full):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for name in sorted(filenames):
            if len(hits) >= limit:
                break
            path = os.path.join(dirpath, name)
            rel_path = os.path.relpath(path, base).replace(os.sep, "/")
            if glob and not (fnmatch.fnmatch(rel_path, glob) or fnmatch.fnmatch(name, glob)):
                continue
            files_scanned += 1
            if pattern.search(name):
                hits.append({"path": rel_path, "match": "name"})
                continue
            if not content:
                continue
            try:
                if os.path.getsize(path) > 2 * 1024 * 1024:
                    continue
                with open(path, "rb") as handle:
                    data = handle.read()
            except OSError:
                continue
            if not _is_text(data):
                continue
            lines = data.decode("utf-8", "replace").splitlines()
            for number, line in enumerate(lines, 1):
                if pattern.search(line):
                    hit = {"path": rel_path, "match": "content", "line": number, "text": line.strip()[:240]}
                    if context:
                        lo, hi = max(0, number - 1 - context), min(len(lines), number + context)
                        hit["context"] = [f"{i + 1}: {lines[i][:200]}" for i in range(lo, hi)]
                    hits.append(hit)
                    if len(hits) >= limit:
                        break
    return {"query": query, "path": clean, "hits": hits, "truncated": len(hits) >= limit,
            "files_scanned": files_scanned}


# ---------------------------------------------------------------------------
# change log
# ---------------------------------------------------------------------------
def list_changes(db, user_id: int, *, chat_id: int | None = None, limit: int = 100) -> list[dict]:
    ensure_schema(db)
    sql = ("SELECT id, chat_id, tool, path, before_exists, after_exists, created_at, reverted_at, "
           "CASE WHEN before_text IS NULL THEN 0 ELSE 1 END AS has_before "
           "FROM phonos_agent_changes WHERE ")
    if _is_scope(user_id):
        sql += "project_id = %s"
        params: list = [user_id.project_id]
    else:
        sql += "user_id = %s AND project_id IS NULL"
        params = [user_id]
    if chat_id:
        sql += " AND chat_id = %s"
        params.append(chat_id)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 100), 500)))
    rows = as_dicts(db.execute(sql, tuple(params)).fetchall())
    out = []
    for row in rows:
        item = jsonable(row)
        item["undoable"] = (not row.get("reverted_at")) and (bool(row.get("has_before")) or not row.get("before_exists"))
        out.append(item)
    return out


def _digest(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()


def revert(db, user_id: int, change_id: int) -> dict:
    ensure_schema(db)
    _require_writable(user_id)
    if _is_scope(user_id):
        row = as_dict(db.execute(
            "SELECT * FROM phonos_agent_changes WHERE id = %s AND project_id = %s", (change_id, user_id.project_id)
        ).fetchone())
    else:
        row = as_dict(db.execute(
            "SELECT * FROM phonos_agent_changes WHERE id = %s AND user_id = %s AND project_id IS NULL",
            (change_id, user_id)
        ).fetchone())
    if not row:
        raise WorkspaceError("Change not found.")
    if row.get("reverted_at"):
        raise WorkspaceError("This change was already undone.")
    full, clean = resolve(user_id, row["path"])
    now_exists, now_text = _current(full)
    if bool(row.get("after_exists")) != now_exists or (now_exists and _digest(now_text) != _digest(row.get("after_text"))):
        raise WorkspaceError(f"{clean} changed again after this edit; undo the newer change first.")
    if row.get("before_exists"):
        if row.get("before_text") is None:
            raise WorkspaceError("The previous version was binary or too large to keep; it cannot be restored.")
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="") as handle:
            handle.write(row["before_text"])
        _registered(db, user_id, full)
        action = "restored"
    else:
        if os.path.isfile(full):
            os.remove(full)
        _unregistered(db, user_id, full)
        action = "removed"
    db.execute("UPDATE phonos_agent_changes SET reverted_at = CURRENT_TIMESTAMP WHERE id = %s", (change_id,))
    db.commit()
    return {"path": clean, "action": action, "change_id": change_id}


# ---------------------------------------------------------------------------
# shell container sync (tar in / tar out)
# ---------------------------------------------------------------------------
def pack(user_id: int, prefix: str = "copilot", uid: int = 1000, gid: int = 1000) -> bytes:
    """Tar the workspace under ``prefix/`` with the shell user as owner."""
    base = root(user_id)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        top = tarfile.TarInfo(prefix)
        top.type = tarfile.DIRTYPE
        top.mode = 0o755
        top.uid, top.gid = uid, gid
        tar.addfile(top)
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            rel_dir = os.path.relpath(dirpath, base).replace(os.sep, "/")
            for name in dirnames:
                info = tarfile.TarInfo(f"{prefix}/{rel_dir}/{name}".replace("/./", "/"))
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                info.uid, info.gid = uid, gid
                tar.addfile(info)
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                info = tarfile.TarInfo(f"{prefix}/{rel_dir}/{name}".replace("/./", "/"))
                info.size = os.path.getsize(full)
                info.mode = 0o644
                info.uid, info.gid = uid, gid
                info.mtime = int(os.path.getmtime(full))
                with open(full, "rb") as handle:
                    tar.addfile(info, handle)
    return buffer.getvalue()


def snapshot(user_id: int) -> set[str]:
    """Relative paths of all files currently in the workspace."""
    base = root(user_id)
    out: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            out.add(os.path.relpath(os.path.join(dirpath, name), base).replace(os.sep, "/"))
    return out


def unpack(db, user_id: int, data: bytes, *, prefix: str = "copilot", chat_id: int | None = None,
           pushed: set[str] | None = None, since: int | None = None) -> dict:
    """Copy files back from a container tar; only regular files, logged as changes.

    ``pushed`` is the set of files sent into the container before the command.
    A file from that set that no longer exists in the container was deleted
    there, so it is deleted here too (logged and undoable).  With ``since`` (a container that was not
    emptied first) a file that was neither sent nor written after that time is a leftover of an earlier
    run and stays out: it may have been deleted here, or never belonged here.
    """
    changed: list[str] = []
    skipped: list[str] = []
    deleted: list[str] = []
    seen: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
        for member in tar.getmembers():
            name = member.name.replace("\\", "/")
            if name == prefix or not name.startswith(prefix + "/"):
                continue
            rel = name[len(prefix) + 1:]
            if not member.isfile():
                continue
            try:
                full, clean = resolve(user_id, rel)
            except WorkspaceError:
                skipped.append(rel[:120])
                continue
            if any(part in SKIP_DIRS for part in clean.split("/")):
                continue
            seen.add(clean)
            if since is not None and clean not in (pushed or set()) and int(member.mtime or 0) < since:
                continue
            if member.size > MAX_UPLOAD_BYTES:
                skipped.append(clean)
                continue
            handle = tar.extractfile(member)
            if handle is None:
                continue
            payload = handle.read()
            if os.path.isfile(full):
                with open(full, "rb") as existing:
                    if existing.read() == payload:
                        continue
            elif len(changed) + 1 > 500:
                skipped.append(clean)
                continue
            try:
                store_bytes(db, user_id, clean, payload, chat_id=chat_id, tool="run_command")
                changed.append(clean)
            except WorkspaceError:
                skipped.append(clean)
    for rel in sorted((pushed or set()) - seen):
        try:
            full, clean = resolve(user_id, rel)
            if os.path.isfile(full):
                delete(db, user_id, clean, chat_id=chat_id)
                deleted.append(clean)
        except (WorkspaceError, OSError):
            skipped.append(rel)
    return {"changed": changed, "deleted": deleted, "skipped": skipped}


def wipe(user_id: int) -> None:
    """Remove the whole workspace (used by tests and account cleanup)."""
    shutil.rmtree(root(user_id), ignore_errors=True)
