"""API keys of the scientific databases (Copilot settings → Scientific databases), administrators only.

``GET /api/agent/db-keys`` lists the services and whether a key is set; ``PUT``, ``DELETE`` and
``POST …/test`` store, remove and check one.  Keys go in and never come out (``helpers/service_keys.py``).
"""

from __future__ import annotations

from flask import request

from ..helpers import get_db, login_required, service_keys
from ..helpers.security import csrf_protect
from .router import _error, _json, _require_admin, _user, agent_bp


@agent_bp.before_request
def _fresh_database_keys():
    """Copilot routes that query a database (library, tools) see a key saved in another process within seconds."""
    if request.path.startswith("/api/agent") and request.method != "GET":
        service_keys.refresh()


@agent_bp.route("/api/agent/db-keys", methods=["GET"])
@login_required
def list_database_keys():
    db = get_db()
    denied = _require_admin(_user(db))
    if denied:
        return denied
    return _json({"status": "success", "services": service_keys.status(db)})


@agent_bp.route("/api/agent/db-keys/<service_id>", methods=["PUT", "DELETE"])
@login_required
@csrf_protect
def change_database_key(service_id: str):
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    try:
        if request.method == "DELETE":
            service_keys.delete(db, service_id)
        else:
            service_keys.save(db, user["id"], service_id, (request.get_json(silent=True) or {}).get("key"))
    except service_keys.ServiceKeyError as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "services": service_keys.status(db)})


@agent_bp.route("/api/agent/db-keys/<service_id>/test", methods=["POST"])
@login_required
@csrf_protect
def test_database_key(service_id: str):
    db = get_db()
    denied = _require_admin(_user(db))
    if denied:
        return denied
    try:
        result = service_keys.test(db, service_id, (request.get_json(silent=True) or {}).get("key"))
    except service_keys.ServiceKeyError as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", **result})
