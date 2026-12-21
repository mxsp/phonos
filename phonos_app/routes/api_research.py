"""Project research and saved worksheet endpoints."""
from flask import Blueprint, jsonify, request, session

from ..helpers import research
from ..helpers.auth import login_required
from ..helpers.database import get_db
from ..helpers.security import csrf_protect

registry = Blueprint("research", __name__, url_prefix="/api/projects/<int:project_id>/research")


@registry.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@registry.errorhandler(research.ResearchError)
def handle_error(exc):
    get_db().rollback()
    return jsonify(error=str(exc)), exc.status


@registry.route("", methods=["GET", "POST"])
@registry.route("/<record_id>", methods=["GET", "PUT"])
@login_required
@csrf_protect
def registry_records(project_id, record_id=None):
    db = get_db()
    uid = session["user_id"]
    if request.method == "GET":
        writable = research.access(db, uid, project_id)
        if record_id:
            return jsonify(history=research.history(db, project_id, record_id))
        return jsonify(records=research.records(db, project_id), resources=research.resources(db, project_id),
                       states=research.STATES, writable=writable)
    if (request.content_length or 0) > 6 * 1024 * 1024:
        raise research.ResearchError("Request too large.", 413)
    record = research.save(db, uid, project_id, request.get_json(silent=True), record_id)
    db.commit()
    return jsonify(record=record), 200 if record_id else 201


@registry.get("/<record_id>/worksheet")
@login_required
def get_worksheet(project_id, record_id):
    db = get_db()
    research.access(db, session["user_id"], project_id)
    return jsonify(worksheet=research.worksheet(db, project_id, record_id))
