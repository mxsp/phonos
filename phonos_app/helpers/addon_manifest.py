"""
Add-on manifest rules: the one place that says what an ``addon.json`` may contain.

Pure Python with no Flask/DB imports, so the server (``phonos_app.helpers.addons``)
and the add-on SDK's command-line tool (``packages/addon-sdk/phonos_addon.py``)
validate add-ons exactly the same way.

A manifest looks like::

    {
      "id": "job-board",
      "name": "Job Board",
      "version": "1.0.0",
      "description": "Live board of the project's jobs.",
      "author": "Phonos",
      "entry": "index.html",
      "icon": "icon.svg",
      "color": "#22d3ee",
      "permissions": ["jobs:read"],
      "sdk": 1
    }
"""
from __future__ import annotations

import json
import posixpath
import re
from typing import Any, Dict, Iterable, List, Tuple

SDK_VERSION = 1

# Scope -> what the user is told when installing. ``context`` (who am I, which
# project) is always available and needs no permission.
PERMISSIONS: Dict[str, str] = {
    "project:read": "Read the project's details and member list",
    "jobs:read": "List the project's jobs and read their status and results",
    "jobs:write": "Submit and cancel jobs in the project (uses the caller's credits)",
    "files:read": "List and download the project's files",
    "files:write": "Upload files into the project",
    "models:read": "List the models this server can run",
    "storage": "Keep its own data for this project",
    "network": "Contact servers outside Phonos from its page",
}
# Scopes that change project data: only members who may edit the project get them.
WRITE_PERMISSIONS = frozenset({"jobs:write", "files:write", "storage"})

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

# Files an add-on may ship (served with a sandbox CSP, never executed server-side).
ALLOWED_EXTENSIONS = frozenset({
    ".html", ".htm", ".js", ".mjs", ".css", ".json", ".map", ".svg", ".png", ".jpg",
    ".jpeg", ".gif", ".webp", ".ico", ".txt", ".md", ".woff", ".woff2", ".ttf",
    ".wasm", ".csv", ".pdb", ".cif", ".fasta",
})
MAX_FILES = 200
MAX_TOTAL_BYTES = 5 * 1024 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024

_LIMITS = {"name": 60, "description": 300, "author": 80}


class ManifestError(ValueError):
    """The manifest or the add-on's files break a rule; ``errors`` lists every problem."""

    def __init__(self, errors: List[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def safe_relpath(path: str) -> str | None:
    """Normalise an add-on-relative path; None if it escapes the add-on or is odd."""
    if not isinstance(path, str) or not path or "\x00" in path or "\\" in path or path.startswith("/"):
        return None
    norm = posixpath.normpath(path)
    if norm in (".", "") or norm.startswith("../") or norm == ".." or posixpath.isabs(norm):
        return None
    if any(part.startswith(".") for part in norm.split("/")):
        return None  # no dotfiles / hidden dirs
    return norm


def validate_manifest(raw: Any, files: Iterable[str] | None = None) -> Dict[str, Any]:
    """Return a cleaned manifest or raise :class:`ManifestError` with every problem found.

    ``files`` (add-on-relative paths), when given, lets the check confirm that
    ``entry`` and ``icon`` exist.
    """
    errors: List[str] = []
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except ValueError as e:
            raise ManifestError([f"addon.json is not valid JSON: {e}"])
    if not isinstance(raw, dict):
        raise ManifestError(["addon.json must be a JSON object"])

    out: Dict[str, Any] = {}

    aid = raw.get("id")
    if not isinstance(aid, str) or not ID_RE.match(aid):
        errors.append("id: 2-48 characters, lowercase letters, digits and '-', starting with a letter or digit")
    else:
        out["id"] = aid

    for field, limit in _LIMITS.items():
        val = raw.get(field, "")
        if val is None:
            val = ""
        if not isinstance(val, str):
            errors.append(f"{field}: must be text")
            continue
        val = val.replace("\x00", "").strip()
        if field == "name" and not val:
            errors.append("name: required")
        if len(val) > limit:
            errors.append(f"{field}: at most {limit} characters")
        out[field] = val[:limit]

    version = raw.get("version", "1.0.0")
    if not isinstance(version, str) or not VERSION_RE.match(version):
        errors.append("version: use MAJOR.MINOR.PATCH, e.g. 1.0.0")
    else:
        out["version"] = version

    entry = safe_relpath(raw.get("entry", "index.html") or "index.html")
    if not entry or posixpath.splitext(entry)[1].lower() not in (".html", ".htm"):
        errors.append("entry: a relative path to an .html file inside the add-on")
    else:
        out["entry"] = entry

    icon = raw.get("icon")
    if icon:
        icon_path = safe_relpath(icon)
        if not icon_path or posixpath.splitext(icon_path)[1].lower() not in (".svg", ".png", ".webp", ".jpg", ".jpeg"):
            errors.append("icon: a relative path to an .svg/.png/.webp/.jpg file inside the add-on")
        else:
            out["icon"] = icon_path
    else:
        out["icon"] = None

    color = raw.get("color") or "#6366f1"
    if not isinstance(color, str) or not COLOR_RE.match(color):
        errors.append("color: a hex colour like #22d3ee")
    else:
        out["color"] = color.lower()

    perms = raw.get("permissions", [])
    if not isinstance(perms, list) or not all(isinstance(p, str) for p in perms):
        errors.append("permissions: a list of permission names")
    else:
        unknown = sorted({p for p in perms if p not in PERMISSIONS})
        if unknown:
            errors.append(f"permissions: unknown {', '.join(unknown)} (allowed: {', '.join(PERMISSIONS)})")
        out["permissions"] = [p for p in PERMISSIONS if p in perms]  # canonical order, deduped

    sdk = raw.get("sdk", SDK_VERSION)
    if sdk != SDK_VERSION:
        errors.append(f"sdk: this server supports add-on SDK version {SDK_VERSION}")
    out["sdk"] = SDK_VERSION

    if files is not None:
        present = set(files)
        if out.get("entry") and out["entry"] not in present:
            errors.append(f"entry: {out['entry']} is not among the add-on's files")
        if out.get("icon") and out["icon"] not in present:
            errors.append(f"icon: {out['icon']} is not among the add-on's files")

    if errors:
        raise ManifestError(errors)
    return out


def validate_files(files: Dict[str, bytes]) -> Dict[str, bytes]:
    """Check an add-on's files (path -> bytes); returns them with normalised paths."""
    errors: List[str] = []
    clean: Dict[str, bytes] = {}
    total = 0
    if len(files) > MAX_FILES:
        errors.append(f"at most {MAX_FILES} files")
    for path, data in files.items():
        rel = safe_relpath(path)
        if not rel:
            errors.append(f"{path!r}: not a safe relative path")
            continue
        ext = posixpath.splitext(rel)[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            errors.append(f"{rel}: file type {ext or '(none)'} is not allowed")
            continue
        if len(data) > MAX_FILE_BYTES:
            errors.append(f"{rel}: larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
            continue
        total += len(data)
        clean[rel] = data
    if total > MAX_TOTAL_BYTES:
        errors.append(f"add-on is larger than {MAX_TOTAL_BYTES // (1024 * 1024)} MB in total")
    if "addon.json" not in clean:
        errors.append("addon.json is missing")
    if errors:
        raise ManifestError(errors)
    return clean


def validate_package(files: Dict[str, bytes]) -> Tuple[Dict[str, Any], Dict[str, bytes]]:
    """Validate a whole add-on (its files, including addon.json): (manifest, files)."""
    clean = validate_files(files)
    manifest = validate_manifest(clean["addon.json"].decode("utf-8", "replace"), clean.keys())
    return manifest, clean
