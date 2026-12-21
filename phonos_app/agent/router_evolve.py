"""HTTP routes for AutoEvolve and the graph's change log (roadmap 62).

Registered on the Pandora blueprint (``router.agent_bp``): same opt-in gate, login and CSRF rules.
Reading needs project access; switching the level, budgets, pause and "run now" need a project owner or
manager (or a server administrator); accepting or rejecting proposals needs write access.
"""

from __future__ import annotations

from flask import current_app, request

from ..helpers import get_db, login_required
from ..helpers.security import csrf_protect
from . import evolve, graph, project_scope
from .router import _error, _json, _user, agent_bp


def _body() -> dict:
    """The JSON body as an object; anything else (a list, a string, no JSON) counts as empty."""
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def _project(db, user, *, write: bool = False, manage: bool = False):
    payload = _body() if request.is_json else {}
    value = request.args.get("project") or payload.get("project_id")
    if value in (None, "", "0", "null"):
        raise project_scope.ScopeError("Choose a project.")
    scope = project_scope.resolve(db, user, value)
    if (write or manage) and not scope.writable:
        raise project_scope.ScopeError("This project is read-only for you.")
    if manage and not can_manage(user, scope):
        raise project_scope.ScopeError("Only a project owner or manager can change AutoEvolve.")
    return scope


def can_manage(user: dict, scope) -> bool:
    role = str(getattr(scope, "role", "") or "").lower()
    return bool(user.get("is_admin")) or "owner" in role or "manager" in role


@agent_bp.route("/api/agent/evolve", methods=["GET"])
@login_required
def evolve_overview():
    db = get_db()
    user = _user(db)
    try:
        scope = _project(db, user)
        data = evolve.overview(db, scope.project_id, since_log=int(request.args.get("since") or 0))
    except (project_scope.ScopeError, evolve.EvolveError, graph.GraphError, ValueError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", **data, "can_manage": can_manage(user, scope),
                  "can_write": bool(scope.writable)})


@agent_bp.route("/api/agent/evolve", methods=["PUT"])
@login_required
@csrf_protect
def evolve_save():
    db = get_db()
    user = _user(db)
    payload = _body()
    try:
        scope = _project(db, user, manage=True)
        state = evolve.save(db, scope.project_id, user, payload)
    except (project_scope.ScopeError, evolve.EvolveError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "state": state})


@agent_bp.route("/api/agent/evolve/pause", methods=["POST"])
@login_required
@csrf_protect
def evolve_pause():
    db = get_db()
    user = _user(db)
    payload = _body()
    try:
        scope = _project(db, user, manage=True)
        state = evolve.set_paused(db, scope.project_id, payload.get("paused") is not False, user)
    except (project_scope.ScopeError, evolve.EvolveError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "state": state})


@agent_bp.route("/api/agent/evolve/run", methods=["POST"])
@login_required
@csrf_protect
def evolve_run_now():
    """Run one part now: ``{"what": "episode" | "watch" | "digest" | "sweep"}``."""
    db = get_db()
    user = _user(db)
    payload = _body()
    what = str(payload.get("what") or "").strip().lower()
    try:
        scope = _project(db, user, manage=True)
        state = evolve.get_state(db, scope.project_id)
        if what == "episode":
            # the same checks as the scheduler (paused, kill switch, budgets); quiet hours do not apply to a person
            result = {"state": evolve.start_episode(current_app._get_current_object(), db, scope.project_id, manual=True)}
        elif what == "watch":
            if state["level"] == "off":
                raise evolve.EvolveError("Switch AutoEvolve on first.")
            if evolve.kill_switch_on():
                raise evolve.EvolveError("AutoEvolve is switched off on this server (PHONOS_AUTOEVOLVE=0).")
            result = evolve.run_watch(db, scope.project_id, user_id=int(state["owner_user_id"] or user["id"]),
                                      manual=True)
        elif what == "digest":
            if state["level"] == "off" and not state["owner_user_id"]:
                raise evolve.EvolveError("Switch AutoEvolve on first.")
            result = evolve.write_digest(db, scope.project_id)
        elif what == "sweep":
            result = evolve.sweep_project(db, scope.project_id, str(payload.get("since") or "1970-01-01 00:00:00"))
        else:
            return _error("what must be episode, watch, digest or sweep.", 400)
    except (project_scope.ScopeError, evolve.EvolveError, graph.GraphError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "what": what, "result": result})


@agent_bp.route("/api/agent/evolve/events", methods=["GET"])
@login_required
def evolve_events():
    db = get_db()
    user = _user(db)
    try:
        scope = _project(db, user)
        events = evolve.list_events(db, scope.project_id, after_id=int(request.args.get("after") or 0),
                                    limit=int(request.args.get("limit") or 40), kind=request.args.get("kind") or "")
    except (project_scope.ScopeError, ValueError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "events": events})


@agent_bp.route("/api/agent/evolve/proposals", methods=["GET"])
@login_required
def evolve_proposals():
    db = get_db()
    user = _user(db)
    try:
        scope = _project(db, user)
        items = evolve.list_proposals(db, scope.project_id, status=request.args.get("status") or "open",
                                      limit=int(request.args.get("limit") or 50))
    except (project_scope.ScopeError, ValueError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "proposals": items})


@agent_bp.route("/api/agent/evolve/proposals/<int:proposal_id>", methods=["POST"])
@login_required
@csrf_protect
def evolve_decide(proposal_id: int):
    db = get_db()
    user = _user(db)
    decision = str(_body().get("decision") or "").lower()
    if decision not in ("accept", "reject"):
        return _error("decision must be accept or reject.", 400)
    try:
        scope = _project(db, user, write=True)
        item = evolve.decide(db, scope.project_id, proposal_id, accept=decision == "accept", user=user)
    except (project_scope.ScopeError, evolve.EvolveError, graph.GraphError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "proposal": item, "graph_changed": True})


@agent_bp.route("/api/agent/graph/history", methods=["GET"])
@login_required
def graph_history():
    """The graph's change log: ``?after=<id>`` (what changed since), ``?key=`` (one node), ``?source=``."""
    db = get_db()
    user = _user(db)
    try:
        scope = _project(db, user)
        key = graph.scope_key(project_id=scope.project_id, user_id=user["id"])
        data = graph.history(db, key, after_id=int(request.args.get("after") or 0),
                             before_id=int(request.args.get("before") or 0), key=request.args.get("key") or "",
                             source=request.args.get("source") or "", limit=int(request.args.get("limit") or 100))
        if request.args.get("summary") in ("1", "true"):
            data["summary"] = graph.changes_summary(db, key, after_id=int(request.args.get("after") or 0))
    except (project_scope.ScopeError, graph.GraphError, ValueError) as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", **data})
