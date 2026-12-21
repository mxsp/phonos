"""Project-scoped Phase 5 Pandora Intelligence API endpoints."""
from flask import Blueprint, jsonify, request, session

from ..helpers import intelligence
from ..helpers.auth import login_required
from ..helpers.database import get_db
from ..helpers.security import csrf_protect

intelligence_bp = Blueprint(
    "intelligence",
    __name__,
    url_prefix="/api/projects/<int:project_id>/intelligence",
)


@intelligence_bp.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@intelligence_bp.errorhandler(intelligence.IntelligenceError)
def handle_error(exc):
    get_db().rollback()
    return jsonify(error=str(exc)), exc.status


@intelligence_bp.get("/overview")
@login_required
def overview(project_id):
    db = get_db()
    writable = intelligence.access(db, session["user_id"], project_id)
    return jsonify(
        writable=writable,
        memory_kinds=intelligence.MEMORY_KINDS,
        memory_statuses=intelligence.MEMORY_STATUSES,
        claim_stances=intelligence.CLAIM_STANCES,
        memory=intelligence.list_memory(db, project_id),
        experiments=intelligence.summarize_experiments(db, project_id),
        quality=intelligence.audit_data_quality(db, project_id),
        contradictions=intelligence.detect_contradictions(db, project_id),
        reproducibility=intelligence.check_reproducibility(db, project_id),
        activity=intelligence.unified_activity_history(db, project_id, limit=50),
    )


@intelligence_bp.route("/memory", methods=["GET", "POST"])
@intelligence_bp.route("/memory/<memory_id>", methods=["GET", "PUT"])
@login_required
@csrf_protect
def project_memory(project_id, memory_id=None):
    db = get_db()
    uid = session["user_id"]
    if request.method == "GET":
        writable = intelligence.access(db, uid, project_id)
        if memory_id:
            return jsonify(history=intelligence.memory_history(db, project_id, memory_id))
        return jsonify(
            items=intelligence.list_memory(
                db,
                project_id,
                kind=request.args.get("kind") or None,
                status=request.args.get("status") or None,
                query=request.args.get("q") or "",
            ),
            writable=writable,
        )
    item = intelligence.save_memory(db, uid, project_id, request.get_json(silent=True), memory_id)
    db.commit()
    return jsonify(item=item), 200 if memory_id else 201


@intelligence_bp.get("/summaries")
@login_required
def experiment_summaries(project_id):
    db = get_db()
    intelligence.access(db, session["user_id"], project_id)
    return jsonify(intelligence.summarize_experiments(db, project_id, request.args.get("experiment_id") or None))


@intelligence_bp.post("/compare")
@login_required
@csrf_protect
def compare(project_id):
    db = get_db()
    intelligence.access(db, session["user_id"], project_id)
    data = request.get_json(silent=True) or {}
    return jsonify(
        intelligence.compare_experiments(
            db, project_id, data.get("record_ids") or [], column=data.get("column", 1)
        )
    )


@intelligence_bp.post("/stats")
@login_required
@csrf_protect
def stats_assist(project_id):
    db = get_db()
    intelligence.access(db, session["user_id"], project_id)
    data = request.get_json(silent=True) or {}
    return jsonify(
        intelligence.statistical_assistant(
            db,
            project_id,
            record_id=str(data.get("record_id") or ""),
            test_type=str(data.get("test_type") or "descriptive"),
            column=data.get("column", 1),
            group_column=data.get("group_column"),
            second_column=data.get("second_column"),
            second_record_id=data.get("second_record_id"),
        )
    )


@intelligence_bp.post("/chart")
@login_required
@csrf_protect
def chart_generate(project_id):
    db = get_db()
    intelligence.access(db, session["user_id"], project_id)
    data = request.get_json(silent=True) or {}
    return jsonify(
        intelligence.generate_chart_spec(
            db,
            project_id,
            record_id=str(data.get("record_id") or ""),
            chart_type=str(data.get("chart_type") or "line"),
            x_column=data.get("x_column", 1),
            y_column=data.get("y_column", 2),
            title=data.get("title"),
        )
    )


@intelligence_bp.get("/audit")
@login_required
def audit(project_id):
    db = get_db()
    intelligence.access(db, session["user_id"], project_id)
    return jsonify(
        quality=intelligence.audit_data_quality(db, project_id, request.args.get("record_id") or None),
        contradictions=intelligence.detect_contradictions(db, project_id),
        reproducibility=intelligence.check_reproducibility(db, project_id),
    )


@intelligence_bp.post("/report")
@login_required
@csrf_protect
def report(project_id):
    db = get_db()
    uid = session["user_id"]
    intelligence.access(db, uid, project_id)
    data = request.get_json(silent=True) or {}
    result = intelligence.build_intelligence_report(db, project_id, title=data.get("title"))
    intelligence.record_activity(
        db,
        project_id,
        category="intelligence",
        action="report_generated",
        status="completed",
        actor_id=uid,
        details={"title": result["title"], "metrics": result["metrics"]},
    )
    db.commit()
    return jsonify(result)


@intelligence_bp.get("/activity")
@login_required
def activity(project_id):
    db = get_db()
    intelligence.access(db, session["user_id"], project_id)
    return jsonify(
        events=intelligence.unified_activity_history(
            db,
            project_id,
            category=request.args.get("category") or None,
            limit=request.args.get("limit", type=int) or 80,
        )
    )
