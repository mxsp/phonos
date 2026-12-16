"""Tests for the reworked notifications popup API, markup, and localization."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.helpers.notifications import ensure_notifications_table  # noqa: E402
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401


def _seed_notifications(app, user_id: int, items: list[dict]) -> list[int]:
    ids = []
    with app.app_context():
        db = get_db()
        ensure_notifications_table(db)
        db.execute("DELETE FROM notifications WHERE user_id = %s", (user_id,))
        db.execute("UPDATE users SET notifications_last_cleared = NULL WHERE id = %s", (user_id,))
        for item in items:
            meta = json.dumps(item["metadata"]) if item.get("metadata") is not None else None
            cur = db.execute(
                "INSERT INTO notifications (user_id, title, message, category, related_job_id, is_read, created_at, metadata) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    user_id,
                    item["title"],
                    item["message"],
                    item.get("category", "system"),
                    item.get("related_job_id"),
                    1 if item.get("is_read") else 0,
                    item.get("created_at") or datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                    meta,
                ),
            )
            ids.append(cur.lastrowid)
        db.commit()
    return ids


def test_notifications_pagination_and_iso_timestamps(flask_app):  # noqa: F811
    now = datetime.utcnow()
    _seed_notifications(
        flask_app,
        1,
        [
            {
                "title": f"Job Completed #{i}",
                "message": f"Protein run {i} finished.",
                "category": "job",
                "related_job_id": f"job-{i}",
                "is_read": i % 2 == 0,
                "created_at": (now - timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S"),
            }
            for i in range(5)
        ],
    )

    client = _client(flask_app, 1)
    first = client.get("/api/notifications?limit=2&offset=0").get_json()
    assert len(first["notifications"]) == 2
    assert first["total_count"] == 5
    assert first["unread_count"] == 2
    assert first["has_more"] is True
    assert first["notifications"][0]["title"] == "Job Completed #0"
    assert first["notifications"][0]["created_at"].endswith("Z")

    second = client.get("/api/notifications?limit=2&offset=2").get_json()
    assert len(second["notifications"]) == 2
    assert second["has_more"] is True
    assert second["notifications"][0]["title"] == "Job Completed #2"

    third = client.get("/api/notifications?limit=2&offset=4").get_json()
    assert len(third["notifications"]) == 1
    assert third["has_more"] is False


def test_mark_read_toggle_unread_and_respects_cutoff(flask_app):  # noqa: F811
    now = datetime.utcnow()
    ids = _seed_notifications(
        flask_app,
        1,
        [
            {
                "title": "Recent unread",
                "message": "Visible notification",
                "category": "system",
                "is_read": False,
                "created_at": (now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"),
            },
            {
                "title": "Ancient unread",
                "message": "Outside 30-day window",
                "category": "system",
                "is_read": False,
                "created_at": (now - timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S"),
            },
        ],
    )

    client = _client(flask_app, 1)
    initial = client.get("/api/notifications").get_json()
    assert initial["unread_count"] == 1
    assert [n["title"] for n in initial["notifications"]] == ["Recent unread"]

    # Mark recent read -> unread_count must be 0 (not counting 45-day-old row!)
    res = client.post("/api/notifications/mark_read", json={"ids": [ids[0]], "is_read": True})
    assert res.status_code == 200
    assert res.get_json()["unread_count"] == 0

    # Toggle back to unread
    res_unread = client.post("/api/notifications/mark_read", json={"ids": [ids[0]], "is_read": False})
    assert res_unread.status_code == 200
    assert res_unread.get_json()["unread_count"] == 1

    # Mark all read
    res_all = client.post("/api/notifications/mark_read", json={"all": True})
    assert res_all.status_code == 200
    assert res_all.get_json()["unread_count"] == 0


def test_delete_single_notification_is_user_scoped(flask_app):  # noqa: F811
    admin_ids = _seed_notifications(
        flask_app,
        1,
        [
            {"title": "Admin Note 1", "message": "One", "is_read": False},
            {"title": "Admin Note 2", "message": "Two", "is_read": False},
        ],
    )
    user_ids = _seed_notifications(
        flask_app,
        2,
        [{"title": "User Note", "message": "Private", "is_read": False}],
    )

    # User 2 cannot delete Admin's notification
    res_other = _client(flask_app, 2).delete(f"/api/notifications/{admin_ids[0]}")
    assert res_other.status_code == 200
    assert res_other.get_json()["unread_count"] == 1

    # Admin still sees both notifications
    admin_client = _client(flask_app, 1)
    assert len(admin_client.get("/api/notifications").get_json()["notifications"]) == 2

    # Admin deletes one of their own notifications
    res_own = admin_client.delete(f"/api/notifications/{admin_ids[0]}")
    assert res_own.status_code == 200
    assert res_own.get_json()["unread_count"] == 1
    remaining = admin_client.get("/api/notifications").get_json()["notifications"]
    assert [n["id"] for n in remaining] == [admin_ids[1]]

    # User 2's notification is untouched
    assert [n["id"] for n in _client(flask_app, 2).get("/api/notifications").get_json()["notifications"]] == user_ids


def test_clear_notifications_resets_unread_count(flask_app):  # noqa: F811
    past = (datetime.utcnow() - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    _seed_notifications(
        flask_app,
        1,
        [{"title": "Before clear", "message": "Will clear", "is_read": False, "created_at": past}],
    )

    client = _client(flask_app, 1)
    assert client.get("/api/notifications").get_json()["unread_count"] == 1

    res = client.post("/api/notifications/clear")
    assert res.status_code == 200
    assert res.get_json()["unread_count"] == 0

    after = client.get("/api/notifications").get_json()
    assert after["notifications"] == []
    assert after["unread_count"] == 0
    assert after["total_count"] == 0


def test_invitation_status_enrichment(flask_app):  # noqa: F811
    with flask_app.app_context():
        db = get_db()
        cur = db.execute(
            "INSERT INTO projects (name, creator_id) VALUES (%s, %s)",
            ("Enriched Project", 1),
        )
        project_id = cur.lastrowid
        inv_cur = db.execute(
            "INSERT INTO invitations (project_id, inviter_id, invitee_email, role, token, status) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (project_id, 1, "user@test.local", "collaborator", "tok-proj-123", "pending"),
        )
        inv_id = inv_cur.lastrowid
        db.commit()

    _seed_notifications(
        flask_app,
        2,
        [
            {
                "title": "Project invitation",
                "message": "admin invited you to join Enriched Project.",
                "category": "project",
                "metadata": {"invitation_id": inv_id, "invitation_token": "tok-proj-123", "project_id": project_id},
            }
        ],
    )

    client = _client(flask_app, 2)
    items = client.get("/api/notifications").get_json()["notifications"]
    assert len(items) == 1
    assert items[0]["invitation_status"] == "pending"

    with flask_app.app_context():
        db = get_db()
        db.execute("UPDATE invitations SET status = %s WHERE id = %s", ("accepted", inv_id))
        db.commit()

    items_after = client.get("/api/notifications").get_json()["notifications"]
    assert items_after[0]["invitation_status"] == "accepted"


def test_dashboard_markup_and_locales_for_notifications_popup():
    dash = open(os.path.join(ROOT, "templates/dashboard.html"), encoding="utf-8").read()
    assert 'id="notifications-backdrop"' in dash
    assert 'id="notifications-sidebar" class="notifications-sidebar notifications-popup hidden"' in dash
    assert 'id="notifications-prefs-btn"' in dash
    assert 'id="notif-desktop-toggle"' in dash
    assert 'id="clear-notifications-btn"' in dash
    assert 'data-filter="unread"' in dash
    assert 'data-filter="jobs"' in dash
    # Ensure notifications-sidebar.css loads as a normal stylesheet after brutalist.css
    brutalist_pos = dash.index("css/brutalist.css")
    notif_css_pos = dash.index("css/notifications-sidebar.css")
    assert notif_css_pos > brutalist_pos
    assert 'rel="preload" href="{{ url_for(\'static\', filename=\'css/notifications-sidebar.css\') }}"' not in dash

    en = json.load(open(os.path.join(ROOT, "static/locales/en.json"), encoding="utf-8"))
    de = json.load(open(os.path.join(ROOT, "static/locales/de.json"), encoding="utf-8"))
    assert set(en["notifications"].keys()) == set(de["notifications"].keys())
    assert len(en["notifications"]) >= 30
