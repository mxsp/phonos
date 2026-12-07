"""
Add-ons: official add-ons shipped in ``<repo>/addons/*``, custom add-ons users
build with the add-on SDK, their installation into projects, and the
short-lived tokens that give an add-on scoped access to the internal API
(``/api/addons/v1``).

The model follows projects and project API keys:

* An add-on is *installed into a project* by a Project Manager. The install
  records which of the add-on's requested permissions were granted.
* Every member of that project can then open it. Opening it mints an ``ad_``
  token bound to (installation, user, project) carrying the granted scopes,
  minus the write scopes when the member may not edit the project. Only
  ``sha256(token)`` is stored, like ``project_api_keys``.
* Each API call re-checks that the installation is still enabled, the add-on
  still exists and the user still holds a role in the project.

Add-on code never runs on the server: its files are served with a sandbox CSP
and it talks to Phonos only through the SDK's postMessage bridge, which the
host page forwards to ``/api/addons/v1`` with the token.

Tables (created lazily and idempotently, portable across PostgreSQL/SQLite):
  custom_addons, addon_installations, addon_tokens, addon_api_usage, addon_storage
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import secrets
import shutil
import time
import uuid
import zipfile
from typing import Any, Dict, List, Optional

from .database import get_db, _use_sqlite
from .addon_manifest import (
    ManifestError,
    PERMISSIONS,
    WRITE_PERMISSIONS,
    safe_relpath,
    validate_manifest,
    validate_package,
    MAX_TOTAL_BYTES,
    MAX_FILES,
)

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "ad_"
TOKEN_TTL_SECONDS = 2 * 60 * 60
RATE_LIMIT_PER_MINUTE = 300
STORAGE_MAX_VALUE_BYTES = 256 * 1024
STORAGE_MAX_KEYS = 500
STORAGE_KEY_MAX_LEN = 128

SOURCE_OFFICIAL = "official"
SOURCE_CUSTOM = "custom"
SOURCES = (SOURCE_OFFICIAL, SOURCE_CUSTOM)

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

_ensured = False


# --- Locations ---------------------------------------------------------------
def _app_config(key: str) -> Optional[str]:
    try:
        from flask import current_app
        return current_app.config.get(key)
    except Exception:  # outside an app context
        return None


def official_dir() -> str:
    return _app_config("ADDONS_OFFICIAL_DIR") or os.path.join(_REPO_ROOT, "addons")


def custom_dir() -> str:
    configured = _app_config("ADDONS_CUSTOM_DIR")
    if configured:
        return configured
    from config import Config
    return os.path.join(Config.UPLOAD_FOLDER, "_addons")


def sdk_path() -> str:
    return os.path.join(_REPO_ROOT, "packages", "addon-sdk", "phonos-addon.js")


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


# --- Schema ------------------------------------------------------------------
def _pk_type() -> str:
    return "INTEGER PRIMARY KEY AUTOINCREMENT" if _use_sqlite() else "SERIAL PRIMARY KEY"


def ensure_tables(force: bool = False) -> None:
    """Create the add-on tables if they don't exist (idempotent)."""
    global _ensured
    if _ensured and not force and not _use_sqlite():
        return
    db = get_db()
    pk = _pk_type()
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS custom_addons (
            id {pk},
            slug TEXT UNIQUE NOT NULL,
            addon_id TEXT NOT NULL,
            owner_id INTEGER NOT NULL,
            manifest TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ca_owner_addon ON custom_addons(owner_id, addon_id)")
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS addon_installations (
            id {pk},
            project_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            addon_ref TEXT NOT NULL,
            permissions TEXT NOT NULL,
            installed_by INTEGER NOT NULL,
            enabled INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_unique ON addon_installations(project_id, source, addon_ref)")
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS addon_tokens (
            id {pk},
            token_hash TEXT UNIQUE NOT NULL,
            installation_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            project_id INTEGER NOT NULL,
            scopes TEXT NOT NULL,
            expires_epoch INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_at_install ON addon_tokens(installation_id)")
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS addon_api_usage (
            id {pk},
            token_id INTEGER NOT NULL,
            ts_epoch INTEGER NOT NULL
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_aau_token_time ON addon_api_usage(token_id, ts_epoch)")
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS addon_storage (
            id {pk},
            installation_id INTEGER NOT NULL,
            skey TEXT NOT NULL,
            svalue TEXT,
            updated_by INTEGER,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_as_key ON addon_storage(installation_id, skey)")
    db.commit()
    _ensured = True


# --- Roles -------------------------------------------------------------------
def project_role(user_id: int, project_id: int) -> Optional[str]:
    from .projects import get_project_assignment
    try:
        return get_project_assignment(get_db(), user_id, project_id)
    except Exception as e:
        logger.warning("addons: role lookup failed for user=%s project=%s: %s", user_id, project_id, e)
        return None


def _manager_roles() -> set:
    from config import Config
    return {Config.PROJECT_ROLE_MANAGER, getattr(Config, "PROJECT_ROLE_OWNER", Config.PROJECT_ROLE_MANAGER)}


def _role_can_write(role: Optional[str]) -> bool:
    from config import Config
    return role in _manager_roles() | {Config.PROJECT_ROLE_CONTRIBUTOR}


def _role_can_manage(role: Optional[str]) -> bool:
    return role in _manager_roles()


def can_manage_project(user_id: int, project_id: int) -> bool:
    return _role_can_manage(project_role(user_id, project_id))


def user_projects(user_id: int) -> List[Dict[str, Any]]:
    """The non-archived projects the user can open, with their role in each."""
    db = get_db()
    rows = db.execute(
        """
        SELECT DISTINCT p.id, p.name
        FROM projects p
        LEFT JOIN project_assignments pa ON pa.project_id = p.id AND pa.user_id = %s
        LEFT JOIN team_members tm ON tm.team_id = p.team_id AND tm.user_id = %s
        WHERE (pa.user_id IS NOT NULL OR tm.user_id IS NOT NULL)
          AND (p.is_archived = 0 OR p.is_archived IS NULL)
        ORDER BY p.name
        """,
        (user_id, user_id),
    ).fetchall()
    out = []
    for r in rows:
        role = project_role(user_id, r["id"])
        if not role:
            continue
        out.append({"id": r["id"], "name": r["name"], "role": role,
                    "can_manage": _role_can_manage(role), "can_write": _role_can_write(role)})
    return out


# --- Official add-ons --------------------------------------------------------
def _read_dir_files(root: str) -> List[str]:
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "__pycache__"]
        for fn in filenames:
            rel = os.path.relpath(os.path.join(dirpath, fn), root).replace(os.sep, "/")
            if safe_relpath(rel) == rel:
                files.append(rel)
    return files


def list_official() -> List[Dict[str, Any]]:
    """Every valid ``addons/<id>/addon.json``; folders whose id doesn't match are skipped."""
    root = official_dir()
    out = []
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        folder = os.path.join(root, name)
        mpath = os.path.join(folder, "addon.json")
        if not os.path.isfile(mpath):
            continue
        try:
            with open(mpath, "r", encoding="utf-8") as fh:
                manifest = validate_manifest(fh.read(), _read_dir_files(folder))
        except (OSError, ManifestError) as e:
            logger.warning("addons: skipping official add-on %s: %s", name, e)
            continue
        if manifest["id"] != name:
            logger.warning("addons: skipping %s: folder name must equal its id (%s)", name, manifest["id"])
            continue
        out.append(_describe(SOURCE_OFFICIAL, name, manifest))
    return out


def get_official(addon_id: str) -> Optional[Dict[str, Any]]:
    for a in list_official():
        if a["ref"] == addon_id:
            return a
    return None


def _describe(source: str, ref: str, manifest: Dict[str, Any], **extra) -> Dict[str, Any]:
    base = f"/addons/run/{source}/{ref}/"
    d = {
        "source": source,
        "ref": ref,
        "key": f"{source}:{ref}",
        "manifest": manifest,
        "entry_url": base + manifest["entry"],
        "icon_url": base + manifest["icon"] if manifest.get("icon") else None,
        "permissions_detail": [{"name": p, "description": PERMISSIONS[p]} for p in manifest["permissions"]],
    }
    d.update(extra)
    return d


# --- Custom add-ons ----------------------------------------------------------
def _custom_row_to_desc(row) -> Dict[str, Any]:
    manifest = json.loads(row["manifest"])
    return _describe(SOURCE_CUSTOM, row["slug"], manifest, owner_id=row["owner_id"],
                     created_at=_iso(row["created_at"]), updated_at=_iso(row["updated_at"]))


def get_custom(slug: str) -> Optional[Dict[str, Any]]:
    ensure_tables()
    row = get_db().execute(
        "SELECT slug, owner_id, manifest, created_at, updated_at FROM custom_addons WHERE slug = %s",
        (slug,),
    ).fetchone()
    return _custom_row_to_desc(row) if row else None


def list_custom_for_user(user_id: int) -> List[Dict[str, Any]]:
    """Custom add-ons the user owns."""
    ensure_tables()
    rows = get_db().execute(
        "SELECT slug, owner_id, manifest, created_at, updated_at FROM custom_addons "
        "WHERE owner_id = %s ORDER BY updated_at DESC",
        (user_id,),
    ).fetchall()
    return [_custom_row_to_desc(r) for r in rows]


def _custom_folder(slug: str) -> str:
    if not slug or len(slug) != 32 or not all(c in "0123456789abcdef" for c in slug):
        raise ValueError("bad add-on slug")
    return os.path.join(custom_dir(), slug)


def _write_files(slug: str, files: Dict[str, bytes]) -> None:
    folder = _custom_folder(slug)
    os.makedirs(os.path.dirname(folder), exist_ok=True)
    tmp = folder + ".tmp-" + secrets.token_hex(4)
    os.makedirs(tmp, exist_ok=True)
    try:
        for rel, data in files.items():
            dest = os.path.join(tmp, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(data)
        if os.path.isdir(folder):
            shutil.rmtree(folder)
        os.replace(tmp, folder)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def read_custom_files(slug: str) -> Dict[str, bytes]:
    folder = _custom_folder(slug)
    out = {}
    for rel in _read_dir_files(folder):
        with open(os.path.join(folder, *rel.split("/")), "rb") as fh:
            out[rel] = fh.read()
    return out


def encode_text_files(files: Any) -> Dict[str, bytes]:
    """JSON editor payload ({path: text}) -> {path: bytes}."""
    if not isinstance(files, dict):
        raise ManifestError(["files: an object of path -> file text"])
    out = {}
    for path, content in files.items():
        if not isinstance(content, str):
            raise ManifestError([f"{path}: file content must be text"])
        out[str(path)] = content.encode("utf-8")
    return out


def files_from_zip(blob: bytes) -> Dict[str, bytes]:
    """Read an add-on zip. A single top-level folder (as made by zipping a folder) is stripped."""
    if len(blob) > MAX_TOTAL_BYTES * 2:
        raise ManifestError(["zip is too large"])
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        raise ManifestError(["not a valid .zip file"])
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if len(infos) > MAX_FILES:
        raise ManifestError([f"at most {MAX_FILES} files"])
    names = [i.filename for i in infos]
    prefix = ""
    if names and "addon.json" not in names:
        tops = {n.split("/", 1)[0] for n in names}
        if len(tops) == 1 and f"{next(iter(tops))}/addon.json" in names:
            prefix = next(iter(tops)) + "/"
    out: Dict[str, bytes] = {}
    total = 0
    for info in infos:
        name = info.filename
        if prefix:
            name = name[len(prefix):]
        if name.startswith("__MACOSX/") or name.split("/")[-1].startswith("."):
            continue
        total += info.file_size
        if total > MAX_TOTAL_BYTES:
            raise ManifestError(["add-on is too large once unpacked"])
        out[name] = zf.read(info)
    return out


def files_to_zip(files: Dict[str, bytes], folder: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in sorted(files):
            zf.writestr(f"{folder}/{rel}", files[rel])
    return buf.getvalue()


def save_custom(user_id: int, files: Dict[str, bytes], slug: Optional[str] = None,
                manifest_override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Create (slug None) or replace a custom add-on owned by ``user_id``.

    ``manifest_override``, when given, is written as addon.json (the editor sends
    the manifest separately from the files).
    """
    ensure_tables()
    files = dict(files)
    if manifest_override is not None:
        files["addon.json"] = json.dumps(manifest_override, indent=2).encode("utf-8")
    manifest, clean = validate_package(files)
    clean["addon.json"] = json.dumps(manifest, indent=2).encode("utf-8")
    db = get_db()

    if slug is not None:
        row = db.execute("SELECT owner_id FROM custom_addons WHERE slug = %s", (slug,)).fetchone()
        if not row or row["owner_id"] != user_id:
            raise PermissionError("not your add-on")

    clash = db.execute(
        "SELECT slug FROM custom_addons WHERE owner_id = %s AND addon_id = %s",
        (user_id, manifest["id"]),
    ).fetchone()
    if clash and clash["slug"] != slug:
        raise ManifestError([f"id: you already have an add-on with id '{manifest['id']}'"])

    if slug is None:
        slug = uuid.uuid4().hex
        _write_files(slug, clean)
        db.execute(
            "INSERT INTO custom_addons (slug, addon_id, owner_id, manifest) VALUES (%s, %s, %s, %s)",
            (slug, manifest["id"], user_id, json.dumps(manifest)),
        )
    else:
        _write_files(slug, clean)
        db.execute(
            "UPDATE custom_addons SET addon_id = %s, manifest = %s, updated_at = CURRENT_TIMESTAMP WHERE slug = %s",
            (manifest["id"], json.dumps(manifest), slug),
        )
        # Permissions the new version no longer asks for are withdrawn from installs.
        for inst in db.execute(
            "SELECT id, permissions FROM addon_installations WHERE source = %s AND addon_ref = %s",
            (SOURCE_CUSTOM, slug),
        ).fetchall():
            kept = [p for p in json.loads(inst["permissions"]) if p in manifest["permissions"]]
            db.execute("UPDATE addon_installations SET permissions = %s WHERE id = %s",
                       (json.dumps(kept), inst["id"]))
    db.commit()
    return get_custom(slug)


def delete_custom(user_id: int, slug: str) -> bool:
    ensure_tables()
    db = get_db()
    row = db.execute("SELECT owner_id FROM custom_addons WHERE slug = %s", (slug,)).fetchone()
    if not row or row["owner_id"] != user_id:
        return False
    for inst in db.execute(
        "SELECT id FROM addon_installations WHERE source = %s AND addon_ref = %s", (SOURCE_CUSTOM, slug)
    ).fetchall():
        _delete_installation_rows(db, inst["id"])
    db.execute("DELETE FROM custom_addons WHERE slug = %s", (slug,))
    db.commit()
    shutil.rmtree(_custom_folder(slug), ignore_errors=True)
    return True


def resolve_addon(source: str, ref: str) -> Optional[Dict[str, Any]]:
    if source == SOURCE_OFFICIAL:
        return get_official(ref)
    if source == SOURCE_CUSTOM:
        try:
            _custom_folder(ref)
        except ValueError:
            return None
        return get_custom(ref)
    return None


def addon_file_path(source: str, ref: str, rel: str) -> Optional[str]:
    """Absolute path of an add-on file, or None if it doesn't exist / isn't allowed."""
    rel = safe_relpath(rel)
    if not rel:
        return None
    if source == SOURCE_OFFICIAL:
        if not get_official(ref):
            return None
        root = os.path.join(official_dir(), ref)
    elif source == SOURCE_CUSTOM:
        try:
            root = _custom_folder(ref)
        except ValueError:
            return None
    else:
        return None
    root_real = os.path.realpath(root)
    path = os.path.realpath(os.path.join(root_real, *rel.split("/")))
    if not path.startswith(root_real + os.sep) or not os.path.isfile(path):
        return None
    return path


# --- Installations -----------------------------------------------------------
def _inst_row_to_dict(row, addon: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "source": row["source"],
        "ref": row["addon_ref"],
        "key": f"{row['source']}:{row['addon_ref']}",
        "permissions": json.loads(row["permissions"]),
        "installed_by": row["installed_by"],
        "enabled": bool(row["enabled"]),
        "created_at": _iso(row["created_at"]),
        "addon": addon,
    }


def get_installation(installation_id: int) -> Optional[Dict[str, Any]]:
    ensure_tables()
    row = get_db().execute(
        "SELECT * FROM addon_installations WHERE id = %s", (installation_id,)
    ).fetchone()
    if not row:
        return None
    return _inst_row_to_dict(row, resolve_addon(row["source"], row["addon_ref"]))


def list_installations(project_ids: List[int]) -> List[Dict[str, Any]]:
    ensure_tables()
    if not project_ids:
        return []
    placeholders = ",".join("%s" for _ in project_ids)
    rows = get_db().execute(
        f"SELECT * FROM addon_installations WHERE project_id IN ({placeholders}) ORDER BY created_at, id",
        tuple(project_ids),
    ).fetchall()
    official = {a["ref"]: a for a in list_official()}
    out = []
    for r in rows:
        if r["source"] == SOURCE_OFFICIAL:
            addon = official.get(r["addon_ref"])
        else:
            addon = resolve_addon(r["source"], r["addon_ref"])
        if addon:  # an official add-on removed from the repo simply disappears
            out.append(_inst_row_to_dict(r, addon))
    return out


def install(user_id: int, project_id: int, source: str, ref: str,
            permissions: Optional[List[str]] = None) -> Dict[str, Any]:
    """Install an add-on into a project (caller must already be a Project Manager).

    ``permissions`` defaults to everything the add-on asks for; anything it
    doesn't ask for is ignored. Reinstalling updates the granted permissions.
    """
    ensure_tables()
    addon = resolve_addon(source, ref)
    if not addon:
        raise LookupError("add-on not found")
    if source == SOURCE_CUSTOM and addon.get("owner_id") != user_id:
        raise PermissionError("only the add-on's owner can install a custom add-on")
    requested = addon["manifest"]["permissions"]
    granted = list(requested) if permissions is None else [p for p in requested if p in set(permissions)]
    db = get_db()
    existing = db.execute(
        "SELECT id FROM addon_installations WHERE project_id = %s AND source = %s AND addon_ref = %s",
        (project_id, source, ref),
    ).fetchone()
    if existing:
        db.execute("UPDATE addon_installations SET permissions = %s, enabled = 1 WHERE id = %s",
                   (json.dumps(granted), existing["id"]))
        inst_id = existing["id"]
    else:
        row = db.execute(
            "INSERT INTO addon_installations (project_id, source, addon_ref, permissions, installed_by, enabled) "
            "VALUES (%s, %s, %s, %s, %s, 1) RETURNING id",
            (project_id, source, ref, json.dumps(granted), user_id),
        ).fetchone()
        inst_id = row["id"]
    db.commit()
    return get_installation(inst_id)


def _delete_installation_rows(db, installation_id: int) -> None:
    db.execute("DELETE FROM addon_tokens WHERE installation_id = %s", (installation_id,))
    db.execute("DELETE FROM addon_storage WHERE installation_id = %s", (installation_id,))
    db.execute("DELETE FROM addon_installations WHERE id = %s", (installation_id,))


def uninstall(project_id: int, installation_id: int) -> bool:
    ensure_tables()
    db = get_db()
    row = db.execute(
        "SELECT id FROM addon_installations WHERE id = %s AND project_id = %s", (installation_id, project_id)
    ).fetchone()
    if not row:
        return False
    _delete_installation_rows(db, installation_id)
    db.commit()
    return True


# --- Tokens ------------------------------------------------------------------
def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def effective_scopes(installation: Dict[str, Any], role: Optional[str]) -> List[str]:
    scopes = list(installation["permissions"])
    if not _role_can_write(role):
        scopes = [s for s in scopes if s not in WRITE_PERMISSIONS]
    return scopes


def mint_token(user_id: int, installation_id: int) -> Dict[str, Any]:
    """Issue a short-lived token for a project member to run an installed add-on."""
    inst = get_installation(installation_id)
    if not inst or not inst["enabled"] or not inst["addon"]:
        raise LookupError("add-on installation not found")
    role = project_role(user_id, inst["project_id"])
    if not role:
        raise PermissionError("you are not a member of this project")
    scopes = effective_scopes(inst, role)
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = int(time.time())
    db = get_db()
    db.execute("DELETE FROM addon_tokens WHERE expires_epoch < %s", (now,))
    db.execute(
        "INSERT INTO addon_tokens (token_hash, installation_id, user_id, project_id, scopes, expires_epoch) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (_hash(raw), installation_id, user_id, inst["project_id"], json.dumps(scopes), now + TOKEN_TTL_SECONDS),
    )
    db.commit()
    return {"token": raw, "expires_in": TOKEN_TTL_SECONDS, "scopes": scopes,
            "installation": inst, "role": role}


def verify_token(raw: str) -> Optional[Dict[str, Any]]:
    """Return the auth context of a valid token, re-checking access on every call."""
    if not raw or not raw.startswith(TOKEN_PREFIX):
        return None
    ensure_tables()
    db = get_db()
    row = db.execute(
        "SELECT id, installation_id, user_id, project_id, scopes, expires_epoch FROM addon_tokens "
        "WHERE token_hash = %s",
        (_hash(raw),),
    ).fetchone()
    if not row or row["expires_epoch"] < int(time.time()):
        return None
    inst = get_installation(row["installation_id"])
    if not inst or not inst["enabled"] or not inst["addon"] or inst["project_id"] != row["project_id"]:
        return None
    role = project_role(row["user_id"], row["project_id"])
    if not role:
        return None
    # Never more than the install grants now, nor than the role allows now.
    allowed = set(effective_scopes(inst, role))
    scopes = [s for s in json.loads(row["scopes"]) if s in allowed]
    return {
        "token_id": row["id"],
        "installation_id": inst["id"],
        "installation": inst,
        "user_id": row["user_id"],
        "project_id": row["project_id"],
        "role": role,
        "scopes": scopes,
    }


def check_rate_limit(token_id: int, limit: Optional[int] = None) -> bool:
    """Count this request and return True while the token stays under ``limit``/minute."""
    if limit is None:
        limit = RATE_LIMIT_PER_MINUTE
    db = get_db()
    now = int(time.time())
    db.execute("DELETE FROM addon_api_usage WHERE ts_epoch < %s", (now - 120,))
    row = db.execute(
        "SELECT COUNT(*) AS c FROM addon_api_usage WHERE token_id = %s AND ts_epoch > %s",
        (token_id, now - 60),
    ).fetchone()
    if ((row["c"] if row else 0) or 0) >= limit:
        db.commit()
        return False
    db.execute("INSERT INTO addon_api_usage (token_id, ts_epoch) VALUES (%s, %s)", (token_id, now))
    db.commit()
    return True


# --- Storage -----------------------------------------------------------------
class StorageError(ValueError):
    pass


def _check_key(key: str) -> str:
    if not isinstance(key, str) or not key or len(key) > STORAGE_KEY_MAX_LEN or "\x00" in key:
        raise StorageError(f"keys are 1-{STORAGE_KEY_MAX_LEN} characters")
    return key


def storage_list(installation_id: int) -> List[Dict[str, Any]]:
    rows = get_db().execute(
        "SELECT skey, updated_by, updated_at FROM addon_storage WHERE installation_id = %s ORDER BY skey",
        (installation_id,),
    ).fetchall()
    return [{"key": r["skey"], "updated_by": r["updated_by"], "updated_at": _iso(r["updated_at"])} for r in rows]


def storage_get(installation_id: int, key: str) -> Optional[Dict[str, Any]]:
    row = get_db().execute(
        "SELECT svalue, updated_by, updated_at FROM addon_storage WHERE installation_id = %s AND skey = %s",
        (installation_id, _check_key(key)),
    ).fetchone()
    if not row:
        return None
    return {"key": key, "value": json.loads(row["svalue"]), "updated_by": row["updated_by"],
            "updated_at": _iso(row["updated_at"])}


def storage_set(installation_id: int, key: str, value: Any, user_id: int) -> None:
    _check_key(key)
    encoded = json.dumps(value)
    if len(encoded.encode("utf-8")) > STORAGE_MAX_VALUE_BYTES:
        raise StorageError(f"values are at most {STORAGE_MAX_VALUE_BYTES // 1024} KB of JSON")
    db = get_db()
    exists = db.execute(
        "SELECT id FROM addon_storage WHERE installation_id = %s AND skey = %s", (installation_id, key)
    ).fetchone()
    if exists:
        db.execute(
            "UPDATE addon_storage SET svalue = %s, updated_by = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (encoded, user_id, exists["id"]),
        )
    else:
        count = db.execute(
            "SELECT COUNT(*) AS c FROM addon_storage WHERE installation_id = %s", (installation_id,)
        ).fetchone()["c"]
        if count >= STORAGE_MAX_KEYS:
            raise StorageError(f"at most {STORAGE_MAX_KEYS} keys per add-on and project")
        db.execute(
            "INSERT INTO addon_storage (installation_id, skey, svalue, updated_by) VALUES (%s, %s, %s, %s)",
            (installation_id, key, encoded, user_id),
        )
    db.commit()


def storage_delete(installation_id: int, key: str) -> bool:
    db = get_db()
    row = db.execute(
        "SELECT id FROM addon_storage WHERE installation_id = %s AND skey = %s", (installation_id, _check_key(key))
    ).fetchone()
    if not row:
        return False
    db.execute("DELETE FROM addon_storage WHERE id = %s", (row["id"],))
    db.commit()
    return True
