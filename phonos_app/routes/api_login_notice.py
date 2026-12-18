"""One-time login popup: an administrator writes a notice, every user sees it once.

Separate from ``system_warnings`` (banners that stay on the dashboard while they are active): a login notice
is a dialog that appears the next time a signed-in user opens the dashboard and is dismissed for good for that
user once they press "Got it". Only one notice is active at a time; publishing a new one retires the old one.
"Show again" clears the seen marks of a notice so everybody gets it once more.

Tables are created on first use (``CREATE TABLE IF NOT EXISTS``, valid on PostgreSQL and SQLite).
"""

from __future__ import annotations

from flask import jsonify, request, session

from ..app import app
from ..helpers import admin_required, get_db, login_required
from ..helpers.security import csrf_protect

LEVELS = ("info", "warning", "error")
MAX_TITLE = 120
MAX_MESSAGE = 2000


def ensure_tables(db) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS login_notices (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            level TEXT NOT NULL DEFAULT 'info',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS login_notice_seen (
            notice_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (notice_id, user_id)
        )
    """)
    db.commit()


def _clean(value, limit: int) -> str:
    return str(value or "").replace("\r\n", "\n").strip()[:limit]


def pending_for(db, user_id: int) -> dict | None:
    """The newest active notice this user has not dismissed yet, or ``None``."""
    ensure_tables(db)
    row = db.execute(
        "SELECT n.id, n.title, n.message, n.level FROM login_notices n "
        "WHERE n.is_active = 1 AND NOT EXISTS ("
        "  SELECT 1 FROM login_notice_seen s WHERE s.notice_id = n.id AND s.user_id = %s) "
        "ORDER BY n.id DESC LIMIT 1",
        (int(user_id),),
    ).fetchone()
    return None if not row else {k: row[k] for k in ("id", "title", "message", "level")}


@app.route("/api/system/login-notice", methods=["GET"])
@login_required
def get_login_notice():
    db = get_db()
    resp = jsonify({"notice": pending_for(db, session["user_id"])})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/system/login-notice/<int:notice_id>/seen", methods=["POST"])
@login_required
@csrf_protect
def mark_login_notice_seen(notice_id: int):
    db = get_db()
    ensure_tables(db)
    exists = db.execute("SELECT 1 FROM login_notices WHERE id = %s", (notice_id,)).fetchone()
    if not exists:
        return jsonify({"status": "error", "message": "Notice not found"}), 404
    db.execute(
        "INSERT INTO login_notice_seen (notice_id, user_id) VALUES (%s, %s) ON CONFLICT (notice_id, user_id) DO NOTHING",
        (notice_id, int(session["user_id"])),
    )
    db.commit()
    return jsonify({"status": "success"})


@app.route("/api/admin/login-notices", methods=["GET"])
@admin_required
def list_login_notices():
    db = get_db()
    ensure_tables(db)
    total = db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
    rows = db.execute(
        "SELECT n.id, n.title, n.message, n.level, n.is_active, n.created_at, "
        "(SELECT COUNT(*) FROM login_notice_seen s WHERE s.notice_id = n.id) AS seen "
        "FROM login_notices n ORDER BY n.id DESC LIMIT 50"
    ).fetchall()
    return jsonify({"users": int(total or 0), "notices": [dict(r) for r in rows]})


@app.route("/api/admin/login-notices", methods=["POST"])
@admin_required
@csrf_protect
def create_login_notice():
    data = request.get_json(silent=True) or {}
    title = _clean(data.get("title"), MAX_TITLE)
    message = _clean(data.get("message"), MAX_MESSAGE)
    level = str(data.get("level") or "info").strip().lower()
    if level not in LEVELS:
        return jsonify({"status": "error", "message": "Invalid level"}), 400
    if not title or not message:
        return jsonify({"status": "error", "message": "Title and message are required"}), 400
    active = 0 if str(data.get("is_active", 1)) in ("0", "False", "false") else 1
    db = get_db()
    ensure_tables(db)
    if active:
        db.execute("UPDATE login_notices SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE is_active = 1")
    db.execute(
        "INSERT INTO login_notices (title, message, level, is_active, created_by) VALUES (%s, %s, %s, %s, %s)",
        (title, message, level, active, int(session["user_id"])),
    )
    db.commit()
    return jsonify({"status": "success", "message": "Login notice created"})


@app.route("/api/admin/login-notices/<int:notice_id>", methods=["PUT"])
@admin_required
@csrf_protect
def update_login_notice(notice_id: int):
    data = request.get_json(silent=True) or {}
    if "is_active" not in data:
        return jsonify({"status": "error", "message": "No fields to update"}), 400
    active = 0 if str(data.get("is_active")) in ("0", "False", "false") else 1
    db = get_db()
    ensure_tables(db)
    if active:  # one active notice at a time
        db.execute("UPDATE login_notices SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE is_active = 1 AND id <> %s",
                   (notice_id,))
    db.execute("UPDATE login_notices SET is_active = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s", (active, notice_id))
    db.commit()
    return jsonify({"status": "success"})


@app.route("/api/admin/login-notices/<int:notice_id>/reset", methods=["POST"])
@admin_required
@csrf_protect
def reset_login_notice(notice_id: int):
    """Show again: forget who has seen this notice."""
    db = get_db()
    ensure_tables(db)
    db.execute("DELETE FROM login_notice_seen WHERE notice_id = %s", (notice_id,))
    db.commit()
    return jsonify({"status": "success"})


@app.route("/api/admin/login-notices/<int:notice_id>", methods=["DELETE"])
@admin_required
@csrf_protect
def delete_login_notice(notice_id: int):
    db = get_db()
    ensure_tables(db)
    db.execute("DELETE FROM login_notice_seen WHERE notice_id = %s", (notice_id,))
    db.execute("DELETE FROM login_notices WHERE id = %s", (notice_id,))
    db.commit()
    return jsonify({"status": "success"})
