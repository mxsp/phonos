"""Project-scoped Phase 4 biological data workbench API endpoints."""
from flask import Blueprint, jsonify, request, session

from ..helpers import intelligence, research, workbenches
from ..helpers.auth import login_required
from ..helpers.database import get_db
from ..helpers.security import csrf_protect

workbench_bp = Blueprint("workbenches", __name__)


@workbench_bp.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@workbench_bp.errorhandler(workbenches.WorkbenchError)
def handle_error(exc):
    get_db().rollback()
    return jsonify(error=str(exc)), exc.status


@workbench_bp.route("/api/projects/<int:project_id>/workbenches", methods=["GET", "POST"])
@workbench_bp.route("/api/projects/<int:project_id>/workbenches/<record_id>", methods=["GET", "PUT"])
@login_required
@csrf_protect
def project_workbenches(project_id, record_id=None):
    db = get_db()
    uid = session["user_id"]
    if request.method == "GET":
        writable = workbenches.access(db, uid, project_id)
        if record_id:
            return jsonify(history=workbenches.history(db, project_id, record_id))
        wb = request.args.get("workbench") or None
        return jsonify(
            records=workbenches.list_records(db, project_id, wb),
            catalog=workbenches.WORKBENCHES,
            states=workbenches.STATES,
            resources=research.resources(db, project_id),
            writable=writable,
        )
    if (request.content_length or 0) > 8 * 1024 * 1024:
        raise workbenches.WorkbenchError("Request too large.", 413)
    record = workbenches.save(db, uid, project_id, request.get_json(silent=True), record_id)
    intelligence.record_activity(
        db,
        project_id,
        category="workbench",
        action="workbench_save",
        status="saved",
        actor_id=uid,
        details={
            "workbench": record["workbench"],
            "record_id": record["id"],
            "revision": record["revision"],
            "title": record["title"],
        },
    )
    db.commit()
    return jsonify(record=record), 200 if record_id else 201


@workbench_bp.get("/api/projects/<int:project_id>/workbenches/<record_id>/payload")
@login_required
def get_workbench_payload(project_id, record_id):
    db = get_db()
    workbenches.access(db, session["user_id"], project_id)
    rev = request.args.get("revision", type=int)
    return jsonify(payload=workbenches.get_payload(db, project_id, record_id, rev))


@workbench_bp.post("/api/workbenches/chemistry/descriptors")
@login_required
@csrf_protect
def chemistry_descriptors():
    data = request.get_json(silent=True) or {}
    smiles = data.get("smiles")
    if isinstance(smiles, list):
        if len(smiles) > 100:
            raise workbenches.WorkbenchError("Compute up to 100 compounds per request.")
        results = []
        for s in smiles:
            try:
                results.append(workbenches.compute_chemistry_descriptors(s))
            except workbenches.WorkbenchError as exc:
                results.append({"smiles": str(s), "error": str(exc)})
        return jsonify(descriptors=results)
    return jsonify(descriptor=workbenches.compute_chemistry_descriptors(smiles))
