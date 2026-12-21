"""
Add-ons: the dashboard's add-on gallery, installation into projects, the
sandboxed file host, and the add-on API (``/api/addons/v1``).

Session routes (the dashboard, signed-in user):
    GET    /api/addons                              gallery: official, mine, installed, my projects
    GET    /api/addons/custom/<slug>                a custom add-on's manifest + text files (owner)
    POST   /api/addons/custom                       create from the editor  {manifest, files: {path: text}}
    PUT    /api/addons/custom/<slug>                replace from the editor
    POST   /api/addons/custom/upload                create (or replace, form field slug) from a .zip
    GET    /api/addons/custom/<slug>/export         download as .zip (owner)
    DELETE /api/addons/custom/<slug>                delete (owner; removes its installs)
    GET    /api/projects/<pid>/addons               installs in a project (members)
    POST   /api/projects/<pid>/addons               install {source, ref, permissions} (Project Manager)
    DELETE /api/projects/<pid>/addons/<iid>         uninstall (Project Manager)
    POST   /api/addons/session                      mint a short-lived ad_ token {installation_id}

Files:
    GET /addons/run/<official|custom>/<ref>/<path>  add-on files, sandboxed by CSP
    GET /addons/sdk/phonos-addon.js                 the add-on SDK

Add-on API (``Authorization: Bearer ad_...`` only; the session cookie is ignored):
    GET  /context                     who, which project, granted scopes
    GET  /project, /members           project:read
    GET  /models                      models:read
    GET  /jobs, /jobs/<id>, /jobs/<id>/status, /jobs/<id>/output   jobs:read
    POST /jobs, /jobs/<id>/cancel     jobs:write
    GET  /files, /files/<id>/download files:read
    POST /files/upload                files:write
    GET  /storage, /storage/<key>     storage (read: every member)
    PUT/DELETE /storage/<key>         storage (members who may edit)
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import uuid as _uuid
from functools import wraps

from flask import Response, jsonify, request, send_file, session
from werkzeug.utils import secure_filename

from ..app import app
from ..helpers.auth import login_required
from ..helpers.security import csrf_protect
from ..helpers.database import get_db
from ..helpers import addons as A
from ..helpers.addon_manifest import ManifestError, PERMISSIONS, WRITE_PERMISSIONS, SDK_VERSION

logger = logging.getLogger(__name__)

API_PREFIX = "/api/addons/v1"
_TEXT_EXTS = {".html", ".htm", ".js", ".mjs", ".css", ".json", ".svg", ".txt", ".md", ".csv", ".map"}


_PROJECT_ADDONS_RE = re.compile(r"^/api/projects/\d+/addons(?:/|$)")


@app.after_request
def _addons_no_store(response):
    """Add-on answers are per token/user and change on every install: never let the browser cache them.

    The global hook in app.py marks JSON GETs under /api/ ``private, max-age=30`` and varies
    only on Accept-Encoding, so without this a second add-on would get the first one's
    cached /context, and storage reads would go stale. That hook keeps a ``no-store``.
    """
    path = request.path
    if path.startswith("/api/addons") or _PROJECT_ADDONS_RE.match(path):
        response.headers["Cache-Control"] = "no-store"
    return response


def _err(error, status, message=None, **extra):
    body = {"status": "error", "error": error}
    if message:
        body["message"] = message
    body.update(extra)
    return jsonify(body), status


def _manifest_err(e: ManifestError):
    return _err("invalid_addon", 400, "; ".join(e.errors), errors=e.errors)


# ---------------------------------------------------------------------------
# Gallery
# ---------------------------------------------------------------------------
@app.route("/api/addons", methods=["GET"])
@login_required
def addons_gallery():
    user_id = session["user_id"]
    A.ensure_tables()
    projects = A.user_projects(user_id)
    installs = A.list_installations([p["id"] for p in projects])
    return jsonify({
        "status": "success",
        "sdk_version": SDK_VERSION,
        "permissions": PERMISSIONS,
        "write_permissions": sorted(WRITE_PERMISSIONS),
        "official": A.list_official(),
        "custom": A.list_custom_for_user(user_id),
        "installations": installs,
        "projects": projects,
        "user_id": user_id,
    })


@app.route("/api/addons/template", methods=["GET"])
@login_required
def addons_template():
    """The SDK's starter add-on, which the in-app editor starts from."""
    root = os.path.join(os.path.dirname(A.sdk_path()), "template")
    files, manifest = {}, None
    for rel in A._read_dir_files(root):
        with open(os.path.join(root, *rel.split("/")), "rb") as fh:
            data = fh.read()
        if rel == "addon.json":
            manifest = json.loads(data.decode("utf-8"))
        elif os.path.splitext(rel)[1].lower() in _TEXT_EXTS:
            files[rel] = data.decode("utf-8", "replace")
    if manifest is None:
        return _err("template_missing", 500, "The add-on SDK template is missing on this server.")
    return jsonify({"status": "success", "manifest": manifest, "files": files})


# ---------------------------------------------------------------------------
# Custom add-ons
# ---------------------------------------------------------------------------
def _own_custom(slug):
    addon = A.resolve_addon(A.SOURCE_CUSTOM, slug)
    if not addon or addon.get("owner_id") != session["user_id"]:
        return None
    return addon


@app.route("/api/addons/custom/<slug>", methods=["GET"])
@login_required
def addons_custom_get(slug):
    addon = _own_custom(slug)
    if not addon:
        return _err("not_found", 404)
    files = {}
    for rel, data in A.read_custom_files(slug).items():
        if os.path.splitext(rel)[1].lower() in _TEXT_EXTS and rel != "addon.json":
            files[rel] = data.decode("utf-8", "replace")
    return jsonify({"status": "success", "addon": addon, "files": files})


def _editor_payload():
    data = request.get_json(silent=True) or {}
    manifest = data.get("manifest")
    if not isinstance(manifest, dict):
        raise ManifestError(["manifest: required (an object)"])
    return manifest, A.encode_text_files(data.get("files") or {})


@app.route("/api/addons/custom", methods=["POST"])
@login_required
@csrf_protect
def addons_custom_create():
    try:
        manifest, files = _editor_payload()
        addon = A.save_custom(session["user_id"], files, manifest_override=manifest)
    except ManifestError as e:
        return _manifest_err(e)
    return jsonify({"status": "success", "addon": addon}), 201


@app.route("/api/addons/custom/<slug>", methods=["PUT"])
@login_required
@csrf_protect
def addons_custom_update(slug):
    if not _own_custom(slug):
        return _err("not_found", 404)
    try:
        manifest, files = _editor_payload()
        # Keep binary assets (icons, images) the editor doesn't show.
        existing = A.read_custom_files(slug)
        merged = {rel: data for rel, data in existing.items()
                  if os.path.splitext(rel)[1].lower() not in _TEXT_EXTS}
        merged.update(files)
        addon = A.save_custom(session["user_id"], merged, slug=slug, manifest_override=manifest)
    except ManifestError as e:
        return _manifest_err(e)
    except PermissionError:
        return _err("forbidden", 403)
    return jsonify({"status": "success", "addon": addon})


@app.route("/api/addons/custom/upload", methods=["POST"])
@login_required
@csrf_protect
def addons_custom_upload():
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return _err("no_file", 400, "Choose a .zip file (multipart field 'file')")
    slug = (request.form.get("slug") or "").strip() or None
    if slug and not _own_custom(slug):
        return _err("not_found", 404)
    try:
        files = A.files_from_zip(upload.read())
        addon = A.save_custom(session["user_id"], files, slug=slug)
    except ManifestError as e:
        return _manifest_err(e)
    except PermissionError:
        return _err("forbidden", 403)
    return jsonify({"status": "success", "addon": addon}), (200 if slug else 201)


@app.route("/api/addons/custom/<slug>/export", methods=["GET"])
@login_required
def addons_custom_export(slug):
    addon = _own_custom(slug)
    if not addon:
        return _err("not_found", 404)
    aid = addon["manifest"]["id"]
    blob = A.files_to_zip(A.read_custom_files(slug), aid)
    return Response(blob, mimetype="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{aid}-{addon["manifest"]["version"]}.zip"'})


@app.route("/api/addons/custom/<slug>", methods=["DELETE"])
@login_required
@csrf_protect
def addons_custom_delete(slug):
    if not A.delete_custom(session["user_id"], slug):
        return _err("not_found", 404)
    return jsonify({"status": "success"})


# ---------------------------------------------------------------------------
# Installation into projects
# ---------------------------------------------------------------------------
@app.route("/api/projects/<int:project_id>/addons", methods=["GET"])
@login_required
def addons_project_list(project_id):
    if not A.project_role(session["user_id"], project_id):
        return _err("forbidden", 403, "You are not a member of this project.")
    return jsonify({"status": "success", "installations": A.list_installations([project_id]),
                    "can_manage": A.can_manage_project(session["user_id"], project_id)})


@app.route("/api/projects/<int:project_id>/addons", methods=["POST"])
@login_required
@csrf_protect
def addons_project_install(project_id):
    user_id = session["user_id"]
    if not A.can_manage_project(user_id, project_id):
        return _err("forbidden", 403, "Only Project Managers can install add-ons into a project.")
    data = request.get_json(silent=True) or {}
    source, ref = data.get("source"), data.get("ref")
    if source not in A.SOURCES or not isinstance(ref, str) or not ref:
        return _err("invalid_request", 400, "Give 'source' (official or custom) and 'ref'.")
    permissions = data.get("permissions")
    if permissions is not None and (not isinstance(permissions, list)
                                    or not all(isinstance(p, str) for p in permissions)):
        return _err("invalid_request", 400, "'permissions' must be a list of permission names.")
    try:
        inst = A.install(user_id, project_id, source, ref, permissions)
    except LookupError:
        return _err("not_found", 404, "Add-on not found.")
    except PermissionError as e:
        return _err("forbidden", 403, str(e))
    return jsonify({"status": "success", "installation": inst}), 201


@app.route("/api/projects/<int:project_id>/addons/<int:installation_id>", methods=["DELETE"])
@login_required
@csrf_protect
def addons_project_uninstall(project_id, installation_id):
    if not A.can_manage_project(session["user_id"], project_id):
        return _err("forbidden", 403, "Only Project Managers can remove add-ons from a project.")
    if not A.uninstall(project_id, installation_id):
        return _err("not_found", 404)
    return jsonify({"status": "success"})


@app.route("/api/addons/session", methods=["POST"])
@login_required
@csrf_protect
def addons_session():
    data = request.get_json(silent=True) or {}
    try:
        installation_id = int(data.get("installation_id"))
    except (TypeError, ValueError):
        return _err("invalid_request", 400, "installation_id is required")
    try:
        minted = A.mint_token(session["user_id"], installation_id)
    except LookupError:
        return _err("not_found", 404, "This add-on is not installed.")
    except PermissionError as e:
        return _err("forbidden", 403, str(e))
    return jsonify({"status": "success", **minted})


# ---------------------------------------------------------------------------
# Files (sandboxed)
# ---------------------------------------------------------------------------
def _sandbox_csp(network: bool) -> str:
    origin = request.host_url.rstrip("/")
    ext = " https:" if network else ""
    return "; ".join([
        "sandbox allow-scripts allow-forms allow-modals allow-popups allow-downloads",
        f"default-src {origin}{ext}",
        f"script-src {origin} 'unsafe-inline' 'unsafe-eval' 'wasm-unsafe-eval'{ext}",
        f"style-src {origin} 'unsafe-inline'{ext}",
        f"img-src {origin} data: blob:{ext}",
        f"font-src {origin} data:{ext}",
        f"media-src {origin} data: blob:{ext}",
        "worker-src blob:",
        "connect-src " + ("https:" if network else "'none'"),
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'self'",
    ])


@app.route("/addons/run/<source>/<ref>/<path:rel>", methods=["GET"])
def addons_serve_file(source, ref, rel):
    addon = A.resolve_addon(source, ref)
    path = A.addon_file_path(source, ref, rel) if addon else None
    if not path:
        return Response("Not found", status=404, mimetype="text/plain")
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    if path.endswith(".mjs"):
        mime = "text/javascript"
    resp = send_file(path, mimetype=mime, max_age=0)
    resp.headers["Content-Security-Policy"] = _sandbox_csp("network" in addon["manifest"]["permissions"])
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cross-Origin-Resource-Policy"] = "cross-origin"  # the sandboxed page has an opaque origin
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/addons/sdk/phonos-addon.js", methods=["GET"])
def addons_sdk_js():
    path = A.sdk_path()
    if not os.path.isfile(path):
        return Response("// add-on SDK missing", status=404, mimetype="text/javascript")
    resp = send_file(path, mimetype="text/javascript", max_age=0)
    resp.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


# ---------------------------------------------------------------------------
# Add-on API v1
# ---------------------------------------------------------------------------
def require_addon_token(scope=None):
    """Authenticate an ``ad_`` token (never the session), rate-limit it, check ``scope``."""
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            auth = request.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return _err("missing_authorization", 401, "Send the add-on token as: Authorization: Bearer ad_...")
            ctx = A.verify_token(auth[len("Bearer "):].strip())
            if not ctx:
                return _err("invalid_token", 401, "The add-on token is invalid or expired, or access was withdrawn.")
            if not A.check_rate_limit(ctx["token_id"]):
                return _err("rate_limit_exceeded", 429,
                            f"At most {A.RATE_LIMIT_PER_MINUTE} requests per minute.")
            if scope and scope not in ctx["scopes"]:
                return _err("missing_permission", 403,
                            f"This add-on does not have the '{scope}' permission here.", permission=scope)
            request.addon_ctx = ctx
            return f(*args, **kwargs)
        return wrapper
    return decorator


def _ctx():
    return request.addon_ctx


@app.route(f"{API_PREFIX}/context", methods=["GET"])
@require_addon_token()
def addon_api_context():
    ctx = _ctx()
    db = get_db()
    user = db.execute("SELECT id, username FROM users WHERE id = %s", (ctx["user_id"],)).fetchone()
    project = db.execute("SELECT id, name FROM projects WHERE id = %s", (ctx["project_id"],)).fetchone()
    addon = ctx["installation"]["addon"]
    return jsonify({
        "status": "success",
        "sdk_version": SDK_VERSION,
        "addon": {"source": addon["source"], "ref": addon["ref"], "id": addon["manifest"]["id"],
                  "name": addon["manifest"]["name"], "version": addon["manifest"]["version"]},
        "installation_id": ctx["installation_id"],
        "user": {"id": user["id"], "username": user["username"]} if user else {"id": ctx["user_id"]},
        "project": {"id": project["id"], "name": project["name"]} if project else {"id": ctx["project_id"]},
        "role": ctx["role"],
        "permissions": ctx["scopes"],
    })


@app.route(f"{API_PREFIX}/project", methods=["GET"])
@require_addon_token("project:read")
def addon_api_project():
    db = get_db()
    p = db.execute(
        """
        SELECT p.id, p.name, p.description, p.is_private, p.is_archived, p.created_at, p.updated_at,
               (SELECT COUNT(*) FROM jobs WHERE project_id = p.id) AS job_count,
               (SELECT COUNT(*) FROM files WHERE project_id = p.id) AS file_count,
               (SELECT COUNT(*) FROM project_assignments WHERE project_id = p.id) AS member_count
        FROM projects p WHERE p.id = %s
        """,
        (_ctx()["project_id"],),
    ).fetchone()
    if not p:
        return _err("project_not_found", 404)
    return jsonify({"status": "success", "project": {
        "id": p["id"], "name": p["name"], "description": p["description"],
        "is_private": bool(p["is_private"]), "is_archived": bool(p["is_archived"]),
        "job_count": p["job_count"], "file_count": p["file_count"], "member_count": p["member_count"],
        "created_at": A._iso(p["created_at"]), "updated_at": A._iso(p["updated_at"]),
    }})


@app.route(f"{API_PREFIX}/members", methods=["GET"])
@require_addon_token("project:read")
def addon_api_members():
    rows = get_db().execute(
        """
        SELECT u.id, u.username, pa.role, pa.created_at AS joined_at
        FROM project_assignments pa JOIN users u ON pa.user_id = u.id
        WHERE pa.project_id = %s ORDER BY pa.created_at
        """,
        (_ctx()["project_id"],),
    ).fetchall()
    return jsonify({"status": "success", "members": [
        {"user_id": r["id"], "username": r["username"], "role": r["role"], "joined_at": A._iso(r["joined_at"])}
        for r in rows]})


@app.route(f"{API_PREFIX}/models", methods=["GET"])
@require_addon_token("models:read")
def addon_api_models():
    from config import Config
    from ..helpers.model_access import filter_models
    allowed = filter_models(get_db(), _ctx()["user_id"], [dict(m) for m in Config.get_available_models()])
    models = [{
        "id": m.get("id"), "name": m.get("name"), "short_name": m.get("short_name"),
        "description": m.get("description"), "task": m.get("task"),
        "input_modes": m.get("input_modes"), "output_extension": m.get("output_extension"),
        "parameters": m.get("custom_fields", []),
    } for m in allowed]
    return jsonify({"status": "success", "models": models})


def _job_dict(r):
    from ..helpers.models import get_supported_model_name
    d = {
        "job_id": r["job_id"], "name": r["name"], "model": r["model"],
        "model_name": get_supported_model_name(r["model"], short=True),
        "status": r["status"], "execution_time": r["execution_time"],
        "created_at": A._iso(r["created_at"]), "updated_at": A._iso(r["updated_at"]),
    }
    return d


@app.route(f"{API_PREFIX}/jobs", methods=["GET"])
@require_addon_token("jobs:read")
def addon_api_list_jobs():
    db = get_db()
    limit = max(1, min(request.args.get("limit", 50, type=int), 200))
    offset = max(0, request.args.get("offset", 0, type=int))
    where, params = "project_id = %s", [_ctx()["project_id"]]
    status = request.args.get("status")
    if status:
        where += " AND status = %s"
        params.append(status)
    total = db.execute(f"SELECT COUNT(*) AS c FROM jobs WHERE {where}", tuple(params)).fetchone()["c"]
    rows = db.execute(
        f"SELECT job_id, name, model, status, execution_time, created_at, updated_at FROM jobs "
        f"WHERE {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
        tuple(params + [limit, offset]),
    ).fetchall()
    return jsonify({"status": "success", "jobs": [_job_dict(r) for r in rows],
                    "pagination": {"total": total, "limit": limit, "offset": offset,
                                   "has_more": offset + limit < total}})


def _load_job(job_id):
    return get_db().execute(
        "SELECT j.*, p.team_id FROM jobs j LEFT JOIN projects p ON p.id = j.project_id "
        "WHERE j.job_id = %s AND j.project_id = %s",
        (job_id, _ctx()["project_id"]),
    ).fetchone()


@app.route(f"{API_PREFIX}/jobs", methods=["POST"])
@require_addon_token("jobs:write")
def addon_api_submit_job():
    from .api_project_v1 import _resolve_model, _clean_sequence
    from ..helpers.jobs import submit_job_helper
    ctx = _ctx()
    data = request.get_json(silent=True) or {}
    if not data.get("model"):
        return _err("missing_model", 400, "Field 'model' is required")
    if not data.get("sequence"):
        return _err("missing_sequence", 400, "Field 'sequence' is required")
    model_type = _resolve_model(data["model"])
    if not model_type:
        return _err("invalid_model", 400, f"Unknown model '{data['model']}'. See GET {API_PREFIX}/models")
    params = data.get("params") or {}
    if not isinstance(params, dict):
        return _err("invalid_params", 400, "'params' must be an object")
    name = data.get("name")
    result = submit_job_helper(user_id=ctx["user_id"], project_id=ctx["project_id"], model_type=model_type,
                               sequence=_clean_sequence(str(data["sequence"])), name=name, custom_params=params)
    if result.get("code") == "model_access_denied":
        return _err("model_access_denied", 403, result["message"])
    if result.get("status") != "success":
        return _err("submit_failed", 400, result.get("message", "Job submission failed"))
    return jsonify({"status": "success", "job": {"job_id": result["job_id"], "model": model_type, "name": name,
                                                 "status": "queued", "project_id": ctx["project_id"]}}), 201


@app.route(f"{API_PREFIX}/jobs/<job_id>", methods=["GET"])
@require_addon_token("jobs:read")
def addon_api_get_job(job_id):
    job = _load_job(job_id)
    if not job:
        return _err("job_not_found", 404)
    d = _job_dict(job)
    d.update({"project_id": job["project_id"], "has_output": bool(job["output_file"]),
              "output_file_name": job["output_display_name"]})
    return jsonify({"status": "success", "job": d})


@app.route(f"{API_PREFIX}/jobs/<job_id>/status", methods=["GET"])
@require_addon_token("jobs:read")
def addon_api_job_status(job_id):
    job = _load_job(job_id)
    if not job:
        return _err("job_not_found", 404)
    return jsonify({"status": "success", "job_id": job["job_id"], "job_status": job["status"],
                    "execution_time": job["execution_time"]})


@app.route(f"{API_PREFIX}/jobs/<job_id>/output", methods=["GET"])
@require_addon_token("jobs:read")
def addon_api_job_output(job_id):
    from ..helpers.paths import get_safe_project_path, is_path_within
    job = _load_job(job_id)
    if not job:
        return _err("job_not_found", 404)
    out_path = job["output_file"]
    if not out_path or not os.path.exists(out_path):
        return _err("no_output", 404, "No output file available for this job")
    project_path = get_safe_project_path(job["project_id"], job["team_id"]) if job["team_id"] is not None else None
    if not project_path or not is_path_within(out_path, project_path):
        return _err("forbidden_path", 403, "Output file path is not allowed")
    return send_file(out_path, as_attachment=True, download_name=job["output_display_name"] or f"{job_id}.out")


@app.route(f"{API_PREFIX}/jobs/<job_id>/cancel", methods=["POST"])
@require_addon_token("jobs:write")
def addon_api_cancel_job(job_id):
    job = _load_job(job_id)
    if not job:
        return _err("job_not_found", 404)
    if job["status"] in ("completed", "failed", "cancelled"):
        return _err("cannot_cancel", 400, f"Cannot cancel a job with status '{job['status']}'")
    db = get_db()
    db.execute("UPDATE jobs SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP "
               "WHERE job_id = %s AND project_id = %s", (job_id, _ctx()["project_id"]))
    db.commit()
    return jsonify({"status": "success", "job_id": job_id})


@app.route(f"{API_PREFIX}/files", methods=["GET"])
@require_addon_token("files:read")
def addon_api_list_files():
    from .api_project_v1 import _file_type
    rows = get_db().execute(
        "SELECT id, name, size, created_at FROM files WHERE project_id = %s ORDER BY created_at DESC",
        (_ctx()["project_id"],),
    ).fetchall()
    return jsonify({"status": "success", "files": [
        {"id": r["id"], "name": r["name"], "type": _file_type(r["name"]), "size": r["size"],
         "created_at": A._iso(r["created_at"])} for r in rows]})


@app.route(f"{API_PREFIX}/files/<int:file_id>/download", methods=["GET"])
@require_addon_token("files:read")
def addon_api_download_file(file_id):
    from ..helpers.paths import get_project_storage_roots, is_path_within_any
    f = get_db().execute(
        "SELECT f.name, f.path, f.project_id, f.creator_id, p.team_id FROM files f "
        "JOIN projects p ON p.id = f.project_id WHERE f.id = %s AND f.project_id = %s",
        (file_id, _ctx()["project_id"]),
    ).fetchone()
    if not f:
        return _err("file_not_found", 404)
    if not f["path"] or not os.path.exists(f["path"]):
        return _err("file_missing", 404, "File no longer exists on disk")
    from config import Config
    roots = list(get_project_storage_roots(f["project_id"], f["team_id"], f["creator_id"]) or [])
    roots.append(os.path.join(Config.UPLOAD_FOLDER, str(f["creator_id"]), str(f["project_id"])))
    if not is_path_within_any(f["path"], roots):
        return _err("forbidden_path", 403, "File path is not allowed")
    return send_file(f["path"], as_attachment=True, download_name=f["name"])


@app.route(f"{API_PREFIX}/files/upload", methods=["POST"])
@require_addon_token("files:write")
def addon_api_upload_file():
    from config import Config
    from .api_project_v1 import _file_type
    ctx = _ctx()
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return _err("no_file", 400, "No file provided (multipart field 'file')")
    filename = secure_filename(upload.filename) or "upload.bin"
    display = (request.form.get("name") or filename).replace("\x00", "").strip()[:255] or filename
    upload_dir = os.path.join(Config.UPLOAD_FOLDER, str(ctx["user_id"]), str(ctx["project_id"]))
    os.makedirs(upload_dir, exist_ok=True)
    path = os.path.join(upload_dir, f"{_uuid.uuid4()}_{filename}")
    upload.save(path)
    size = os.path.getsize(path)
    db = get_db()
    row = db.execute(
        "INSERT INTO files (project_id, creator_id, name, path, size) VALUES (%s, %s, %s, %s, %s) "
        "RETURNING id, created_at",
        (ctx["project_id"], ctx["user_id"], display, path, size),
    ).fetchone()
    db.commit()
    return jsonify({"status": "success", "file": {
        "id": row["id"], "name": display, "type": _file_type(filename), "size": size,
        "created_at": A._iso(row["created_at"])}}), 201


def _storage_can_write():
    # Every member may read the add-on's data; writing follows the project edit rights.
    return "storage" in _ctx()["scopes"]


def _storage_readable():
    inst = _ctx()["installation"]
    return "storage" in inst["permissions"]


@app.route(f"{API_PREFIX}/storage", methods=["GET"])
@require_addon_token()
def addon_api_storage_list():
    if not _storage_readable():
        return _err("missing_permission", 403, "This add-on does not have the 'storage' permission.",
                    permission="storage")
    return jsonify({"status": "success", "keys": A.storage_list(_ctx()["installation_id"])})


@app.route(f"{API_PREFIX}/storage/<path:key>", methods=["GET", "PUT", "DELETE"])
@require_addon_token()
def addon_api_storage_item(key):
    ctx = _ctx()
    if not _storage_readable():
        return _err("missing_permission", 403, "This add-on does not have the 'storage' permission.",
                    permission="storage")
    try:
        if request.method == "GET":
            item = A.storage_get(ctx["installation_id"], key)
            if item is None:
                return _err("not_found", 404)
            return jsonify({"status": "success", **item})
        if not _storage_can_write():
            return _err("read_only", 403, "Your role in this project can't change the add-on's data.")
        if request.method == "PUT":
            body = request.get_json(silent=True)
            if not isinstance(body, dict) or "value" not in body:
                return _err("invalid_request", 400, "Send JSON {\"value\": ...}")
            A.storage_set(ctx["installation_id"], key, body["value"], ctx["user_id"])
            return jsonify({"status": "success", "key": key})
        if not A.storage_delete(ctx["installation_id"], key):
            return _err("not_found", 404)
        return jsonify({"status": "success", "key": key})
    except A.StorageError as e:
        return _err("invalid_storage", 400, str(e))


# ---------------------------------------------------------------------------
# SegmentNT Studio official add-on endpoints (/api/addons/v1/segmentnt/*)
# ---------------------------------------------------------------------------

@app.route(f"{API_PREFIX}/segmentnt/status", methods=["GET"])
@require_addon_token("models:read")
def addon_api_segmentnt_status():
    from ..helpers import segmentnt_addon as SGA
    return jsonify(SGA.status(get_db()))


@app.route(f"{API_PREFIX}/segmentnt/start", methods=["POST"])
@require_addon_token("jobs:write")
def addon_api_segmentnt_start():
    from ..helpers import segmentnt_addon as SGA, get_safe_project_path
    ctx = _ctx()
    try:
        started = SGA.start(app, get_db(), ctx["project_id"], ctx["user_id"], get_safe_project_path,
                            request.get_json(silent=True) or {})
        return jsonify(started), 202
    except ValueError as exc:
        return _err("invalid_request", 400, str(exc))
    except SGA.SegmentNTError as exc:
        return _err("model_access_denied" if exc.status == 403 else "segmentnt_error", exc.status, str(exc))


@app.route(f"{API_PREFIX}/segmentnt/run/<job_id>", methods=["GET"])
@require_addon_token("models:read")
def addon_api_segmentnt_run(job_id: str):
    from ..helpers import segmentnt_addon as SGA
    try:
        return jsonify(SGA.run_status(get_db(), _ctx()["project_id"], job_id))
    except ValueError as exc:
        return _err("not_found", 404, str(exc))


# ---------------------------------------------------------------------------
# CellGemma Live official add-on endpoints (/api/addons/v1/cellgemma/*)
# ---------------------------------------------------------------------------

@app.route(f"{API_PREFIX}/cellgemma/bootstrap", methods=["GET"])
@require_addon_token("models:read")
def addon_api_cellgemma_bootstrap():
    from ..helpers import cellgemma_addon as CGA
    return jsonify(CGA.bootstrap_payload(get_db()))


@app.route(f"{API_PREFIX}/cellgemma/molecule", methods=["GET"])
@require_addon_token("models:read")
def addon_api_cellgemma_molecule():
    from ..helpers import cellgemma_addon as CGA
    smiles = (request.args.get("smiles") or "").strip()
    if not smiles or len(smiles) > 2000:
        return _err("invalid_request", 400, "Provide a valid SMILES string.")
    return jsonify(CGA.molecule_3d(smiles))


@app.route(f"{API_PREFIX}/cellgemma/gene_graph", methods=["GET"])
@require_addon_token("models:read")
def addon_api_cellgemma_gene_graph():
    from ..helpers import cellgemma_addon as CGA
    gene = (request.args.get("gene") or "MYC").strip()[:80]
    kind = "cytokine" if (request.args.get("kind") or "").strip().lower() == "cytokine" else "crispr"
    return jsonify(CGA.gene_graph(gene, get_db(), kind))


@app.route(f"{API_PREFIX}/cellgemma/prompt", methods=["POST"])
@require_addon_token("models:read")
def addon_api_cellgemma_prompt():
    from ..helpers import cellgemma_addon as CGA
    try:
        return jsonify(CGA.prompt_preview(request.get_json(silent=True) or {}, get_db()))
    except ValueError as exc:
        return _err("invalid_request", 400, str(exc))


@app.route(f"{API_PREFIX}/cellgemma/start", methods=["POST"])
@require_addon_token("jobs:write")
def addon_api_cellgemma_start():
    from ..helpers import cellgemma_addon as CGA, get_safe_project_path
    from . import api_cellgemma as CG
    ctx = _ctx()
    body = request.get_json(silent=True) or {}
    try:
        started = CGA.start_run_for_addon(
            app, get_db(), ctx["project_id"], ctx["user_id"], get_safe_project_path, body,
        )
        return jsonify(started), 202
    except ValueError as exc:
        return _err("invalid_request", 400, str(exc))
    except CG.CellGemmaError as exc:
        return _err("cellgemma_error", exc.status, str(exc))


@app.route(f"{API_PREFIX}/cellgemma/run/<job_id>", methods=["GET"])
@require_addon_token("models:read")
def addon_api_cellgemma_run_status(job_id: str):
    from ..helpers import cellgemma_addon as CGA
    ctx = _ctx()
    try:
        return jsonify(CGA.get_run_status(get_db(), ctx["project_id"], job_id))
    except ValueError as exc:
        return _err("not_found", 404, str(exc))


@app.route(f"{API_PREFIX}/cellgemma/runs", methods=["GET"])
@require_addon_token("models:read")
def addon_api_cellgemma_runs():
    from ..helpers import cellgemma_addon as CGA
    ctx = _ctx()
    return jsonify({"runs": CGA.list_project_runs(get_db(), ctx["project_id"])})


@app.route(f"{API_PREFIX}/cellgemma/predict", methods=["POST"])
@require_addon_token("jobs:write")
def addon_api_cellgemma_predict():
    from ..helpers import cellgemma_addon as CGA, get_safe_project_path
    from . import api_cellgemma as CG
    body = request.get_json(silent=True) or {}
    db = get_db()
    from ..helpers.model_access import denied_message

    denied = denied_message(db, _ctx().get("user_id"), "cellgemma")
    if denied:
        return _err("model_access_denied", 403, denied)
    try:
        result = CGA.predict_for_addon(db, body)
    except ValueError as exc:
        return _err("invalid_request", 400, str(exc))
    except CG.CellGemmaError as exc:
        return _err("cellgemma_error", exc.status, str(exc))
    ctx = _ctx()
    if body.get("save_to_project", True) and ctx.get("project_id") and ctx.get("user_id"):
        try:
            job_name = f"{result.get('label') or 'CellGemma'} ({result.get('dataset') or 'tahoe'})"
            saved = CGA.save_for_addon(
                db, ctx["project_id"], ctx["user_id"], get_safe_project_path, job_name, result,
            )
            result["saved_job_id"] = saved["job_id"]
            result["saved_view_url"] = saved["view_url"]
        except Exception as exc:  # noqa: BLE001 - prediction still succeeds if auto-save fails
            logger.warning("CellGemma Live auto-save to project %s failed: %s", ctx.get("project_id"), exc)
    return jsonify(result)


@app.route(f"{API_PREFIX}/cellgemma/save", methods=["POST"])
@require_addon_token("jobs:write")
def addon_api_cellgemma_save():
    from ..helpers import cellgemma_addon as CGA, get_safe_project_path
    ctx = _ctx()
    body = request.get_json(silent=True) or {}
    result = body.get("result")
    if not isinstance(result, dict):
        return _err("invalid_request", 400, "Missing result object.")
    try:
        saved = CGA.save_for_addon(
            get_db(), ctx["project_id"], ctx["user_id"], get_safe_project_path,
            str(body.get("job_name") or ""), result,
        )
        return jsonify(saved)
    except ValueError as exc:
        return _err("invalid_request", 400, str(exc))
