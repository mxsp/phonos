"""HTTP routes of the first-time setup dialog (see ``agent/setup.py``)."""

from __future__ import annotations

from flask import request

from ..helpers import get_db, login_required
from ..helpers.security import csrf_protect
from . import settings as agent_settings
from . import setup
from .db import ensure_schema
from .router import _error, _json, _require_admin, _user, agent_bp


@agent_bp.route("/api/agent/setup", methods=["GET"])
@login_required
def setup_status():
    db = get_db()
    ensure_schema(db)
    return _json({"status": "success", "setup": setup.status(db, _user(db))})


@agent_bp.route("/api/agent/setup/detect", methods=["GET"])
@login_required
def setup_detect():
    """Model servers running on this machine (administrators)."""
    denied = _require_admin(_user(get_db()))
    if denied:
        return denied
    return _json({"status": "success", "found": setup.detect()})


@agent_bp.route("/api/agent/setup/connect", methods=["POST"])
@login_required
@csrf_protect
def setup_connect():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    try:
        result = setup.connect(db, user["id"], request.get_json(silent=True) or {})
    except agent_settings.SettingsError as exc:
        return _error(str(exc), 422)
    return _json({"status": "success", **result, "setup": setup.status(db, user)})
