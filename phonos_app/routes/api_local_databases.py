"""Model Library -> Database: download public databases into a local container, update and remove them.

Administrators only; every change also needs the CSRF token. Searching them is open to every signed-in user,
through the normal ``/api/databases`` routes with ``source=offline``. The work is done by
:mod:`phonos_app.helpers.local_databases`.
"""
from __future__ import annotations

import logging

from flask import jsonify, request, session

from ..agent.concurrency import offload
from ..app import app
from ..helpers import admin_required, library_storage
from ..helpers import container_manager as cm
from ..helpers import local_databases as local
from ..helpers.security import csrf_protect

logger = logging.getLogger(__name__)


def _err(message: str, code: int = 400):
    return jsonify({"status": "error", "message": message}), code


def _actor() -> str:
    return str(session.get("username") or session.get("user_id") or "")


def _audit(action: str, ref: str = local.NAME, **details) -> None:
    try:
        from ..helpers.audit_log import log_audit_event

        log_audit_event("admin.local_databases", action, result="success", resource_type="local_database",
                        resource_id=ref, details=details or None)
    except Exception as exc:  # noqa: BLE001 - auditing must never break the action
        logger.warning("Local database audit log failed (%s): %s", action, exc)


def _guarded(fn):
    from ..helpers.public_databases import DatabaseUnavailable

    try:
        return fn()
    except local.LocalUnavailable as exc:
        return _err(str(exc), 409)
    except DatabaseUnavailable as exc:
        return _err(str(exc), 502)
    except cm.ContainerNotManaged:
        return _err("No database is installed on this server yet.", 404)
    except library_storage.NotEnoughSpace as exc:
        return _err(str(exc), 507)
    except LookupError as exc:
        return _err(str(exc), 404)
    except ValueError as exc:
        return _err(str(exc), 400)
    except cm.DockerUnavailable as exc:
        return _err(str(exc), 503)
    except cm.DockerError as exc:
        return _err(f"Docker error: {exc}", 502)


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@app.route("/api/admin/local-databases", methods=["GET"])
@admin_required
def api_local_databases_status():
    def run():
        resp = jsonify({"status": "success", **offload(local.status)})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    return _guarded(run)


@app.route("/api/admin/local-databases/<pack_id>", methods=["POST"])
@admin_required
@csrf_protect
def api_local_databases_install(pack_id: str):
    """Download, update or continue one database. The first one also sets the container up."""
    def run():
        result = offload(local.install, pack_id, _actor(), str(_body().get("data_dir") or "").strip())
        _audit("install database", pack_id)
        return jsonify({"status": "success", **result}), 202

    return _guarded(run)


@app.route("/api/admin/local-databases/<pack_id>/cancel", methods=["POST"])
@admin_required
@csrf_protect
def api_local_databases_cancel(pack_id: str):
    return _guarded(lambda: jsonify({"status": "success", "cancelled": offload(local.cancel, pack_id)}))


@app.route("/api/admin/local-databases/<pack_id>", methods=["DELETE"])
@admin_required
@csrf_protect
def api_local_databases_remove(pack_id: str):
    def run():
        offload(local.remove, pack_id)
        _audit("remove database", pack_id)
        return jsonify({"status": "success"})

    return _guarded(run)


@app.route("/api/admin/local-databases/service/<verb>", methods=["POST"])
@admin_required
@csrf_protect
def api_local_databases_service(verb: str):
    def run():
        if verb == "update":
            job_id = offload(local.update_service, _actor())
            _audit("update service")
            return jsonify({"status": "success", "job_id": job_id}), 202
        if verb not in ("start", "stop", "restart"):
            return _err("Unknown action.", 404)
        result = offload(local.service_action, verb)
        _audit(f"{verb} service")
        return jsonify({"status": "success", **result})

    return _guarded(run)


@app.route("/api/admin/local-databases", methods=["DELETE"])
@admin_required
@csrf_protect
def api_local_databases_remove_all():
    def run():
        result = offload(local.remove_all)
        _audit("remove all databases", removed_volumes=result["removed_volumes"])
        return jsonify({"status": "success", **result})

    return _guarded(run)


@app.route("/api/admin/local-databases/structures/<pdb_id>", methods=["PUT"])
@admin_required
@csrf_protect
def api_local_databases_keep(pdb_id: str):
    """Keep offline: fetch one PDB entry now and store its structure files on this server."""
    def run():
        from .api_databases import get_db_manager

        manager = get_db_manager()
        kept, missing = [], None
        for kind in ("pdb", "cif"):  # very large entries exist only as mmCIF
            try:
                content, _name = manager.fetch_file("pdb", pdb_id, kind)
            except LookupError as exc:
                missing = exc
                continue
            offload(local.keep_structure, pdb_id.upper(), kind, content)
            kept.append(kind)
        if not kept:
            raise missing or LookupError("PDB entry not found.")
        _audit("keep structure", pdb_id.upper())
        return jsonify({"status": "success", "id": pdb_id.upper(), "formats": kept})

    return _guarded(run)


@app.route("/api/admin/local-databases/structures/<pdb_id>", methods=["DELETE"])
@admin_required
@csrf_protect
def api_local_databases_unkeep(pdb_id: str):
    def run():
        offload(local.unkeep_structure, pdb_id.upper())
        return jsonify({"status": "success"})

    return _guarded(run)
