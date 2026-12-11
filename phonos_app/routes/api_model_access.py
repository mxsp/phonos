"""Server Settings -> Access: which group of accounts may run which model, and in what order."""
from __future__ import annotations

from flask import jsonify, request, session

from ..app import app
from ..helpers import admin_required, get_db
from ..helpers import model_access as acl
from ..helpers.lab_accounts import get_user_auth_state, record_account_audit
from ..helpers.security import csrf_protect


def _err(message: str, code: int = 400):
    return jsonify({"status": "error", "message": message}), code


def _group_view(group: dict) -> dict:
    return dict(group, builtin=group["id"] in acl.BUILTIN_IDS)


def _audit(db, action: str, group: dict) -> None:
    record_account_audit(db, actor=str(session.get("username") or session.get("user_id") or "admin"), action=action,
                         target_user_id=None,
                         detail={k: group[k] for k in ("id", "name", "default", "members", "rules")})


def _users(db) -> list:
    rows = db.execute("SELECT id, username, legal_name FROM users ORDER BY username").fetchall()
    out = []
    for r in rows:
        state = get_user_auth_state(db, r["id"])
        if state["active"]:
            out.append({"id": int(r["id"]), "username": r["username"], "name": r["legal_name"] or "",
                        "role": state["system_role"], "is_admin": state["is_admin"]})
    return out


@app.route("/api/admin/access", methods=["GET"])
@admin_required
def api_access_overview():
    db = get_db()
    try:
        groups = acl.load_policy(db)
    except acl.PolicyUnreadable as exc:
        return _err(str(exc), 500)
    return jsonify({"status": "success", "groups": [_group_view(g) for g in groups.values()],
                    "models": acl.model_rows(db), "users": _users(db)})


@app.route("/api/admin/access/groups", methods=["POST"])
@admin_required
@csrf_protect
def api_access_group_create():
    db = get_db()
    try:
        group = acl.create_group(db, request.get_json(silent=True) or {})
    except ValueError as exc:
        return _err(str(exc))
    _audit(db, "model_access_group_create", group)
    db.commit()
    return jsonify({"status": "success", "group": _group_view(group)}), 201


@app.route("/api/admin/access/groups/<group_id>", methods=["PUT", "DELETE"])
@admin_required
@csrf_protect
def api_access_group_item(group_id: str):
    db = get_db()
    try:
        if request.method == "DELETE":
            group, action = acl.delete_group(db, group_id), "model_access_group_delete"
        else:
            group = acl.update_group(db, group_id, request.get_json(silent=True) or {})
            action = "model_access_group_update"
    except KeyError:
        return _err("This group no longer exists. Reload the page.", 404)
    except ValueError as exc:
        return _err(str(exc))
    _audit(db, action, group)
    db.commit()
    return jsonify({"status": "success", "group": _group_view(group)})


@app.route("/api/admin/access/check/<int:user_id>", methods=["GET"])
@admin_required
def api_access_check(user_id: int):
    """What one account can run right now, and which group decided."""
    db = get_db()
    if not get_user_auth_state(db, user_id)["exists"]:
        return _err("Unknown user.", 404)
    try:
        access = acl.Access(db, user_id)
    except acl.PolicyUnreadable as exc:
        return _err(str(exc), 500)
    return jsonify({"status": "success",
                    "models": {m["key"]: access.explain(m["key"]) for m in acl.model_rows(db)}})
