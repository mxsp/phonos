"""One-time login popup: an admin publishes a notice, each user sees it once.

    .venv/bin/python -m pytest tests/test_login_notice.py -q
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

patch("production.config.Config.DEV_MODE", False).start()
patch("redis.ConnectionPool").start()
patch("production.database.validate_database_config", return_value=True).start()

from production.main import app  # noqa: E402
from production.database import init_db  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402

ADMIN, ALICE, BOB = 1, 2, 3


class LoginNoticeTests(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self._saved = {k: app.config.get(k) for k in ("DATABASE_FILE", "DATABASE_URL", "TESTING")}
        app.config["DATABASE_FILE"] = self.db_path
        app.config["TESTING"] = True
        self.client = app.test_client()
        with app.app_context():
            init_db()
            db = get_db()
            for uid, name, adm in ((ADMIN, "admin", 1), (ALICE, "alice", 0), (BOB, "bob", 0)):
                db.execute("INSERT INTO users (id, user_id, username, credits, is_admin) VALUES (%s,%s,%s,%s,%s)",
                           (uid, f"u-{name}", name, 100, adm))
            db.commit()

    def tearDown(self):
        app.config.update(self._saved)
        os.close(self.db_fd)
        os.unlink(self.db_path)

    def login(self, uid):
        with self.client.session_transaction() as s:
            s.clear()
            s["user_id"] = uid

    def publish(self, title="Maintenance tonight", message="Short downtime at 22:00.", **kw):
        self.login(ADMIN)
        res = self.client.post("/api/admin/login-notices", json={"title": title, "message": message, **kw})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))

    def notice(self, uid):
        self.login(uid)
        return self.client.get("/api/system/login-notice").get_json()["notice"]

    def test_nothing_is_shown_until_an_admin_publishes(self):
        self.assertIsNone(self.notice(ALICE))

    def test_each_user_sees_it_once_and_dismissal_is_per_user(self):
        self.publish()
        first = self.notice(ALICE)
        self.assertEqual(first["title"], "Maintenance tonight")
        self.assertEqual(self.client.post(f"/api/system/login-notice/{first['id']}/seen").status_code, 200)
        self.assertIsNone(self.notice(ALICE))                # Alice dismissed it for good
        self.assertEqual(self.notice(BOB)["id"], first["id"])  # Bob has not seen it yet
        self.assertEqual(self.client.post(f"/api/system/login-notice/{first['id']}/seen").status_code, 200)
        self.assertEqual(self.client.post(f"/api/system/login-notice/{first['id']}/seen").status_code, 200)  # idempotent

    def test_publishing_a_new_one_replaces_the_old_one_and_it_is_shown_again(self):
        self.publish(title="Old")
        old = self.notice(ALICE)
        self.client.post(f"/api/system/login-notice/{old['id']}/seen")
        self.publish(title="New")
        self.assertEqual(self.notice(ALICE)["title"], "New")
        self.assertEqual(self.notice(BOB)["title"], "New")

    def test_show_again_clears_the_seen_marks(self):
        self.publish()
        n = self.notice(ALICE)
        self.client.post(f"/api/system/login-notice/{n['id']}/seen")
        self.assertIsNone(self.notice(ALICE))
        self.login(ADMIN)
        self.assertEqual(self.client.post(f"/api/admin/login-notices/{n['id']}/reset").status_code, 200)
        self.assertEqual(self.notice(ALICE)["id"], n["id"])

    def test_deactivate_hides_it_and_the_admin_list_counts_who_saw_it(self):
        self.publish()
        n = self.notice(ALICE)
        self.client.post(f"/api/system/login-notice/{n['id']}/seen")
        self.login(ADMIN)
        listing = self.client.get("/api/admin/login-notices").get_json()
        self.assertEqual(listing["users"], 3)
        self.assertEqual(listing["notices"][0]["seen"], 1)
        self.assertEqual(self.client.put(f"/api/admin/login-notices/{n['id']}", json={"is_active": 0}).status_code, 200)
        self.assertIsNone(self.notice(BOB))
        self.login(ADMIN)
        self.assertEqual(self.client.delete(f"/api/admin/login-notices/{n['id']}").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/login-notices").get_json()["notices"], [])

    def test_only_admins_manage_notices_and_input_is_checked(self):
        self.login(ALICE)
        self.assertIn(self.client.post("/api/admin/login-notices", json={"title": "x", "message": "y"}).status_code, (401, 403))
        self.assertIn(self.client.get("/api/admin/login-notices").status_code, (401, 403))
        self.login(ADMIN)
        self.assertEqual(self.client.post("/api/admin/login-notices", json={"title": "", "message": "y"}).status_code, 400)
        self.assertEqual(self.client.post("/api/admin/login-notices", json={"title": "x", "message": "y", "level": "bad"}).status_code, 400)
        res = self.client.post("/api/admin/login-notices", json={"title": "t" * 500, "message": "<b>m</b>" * 900})
        self.assertEqual(res.status_code, 200)
        n = self.notice(BOB)
        self.assertLessEqual(len(n["title"]), 120)
        self.assertLessEqual(len(n["message"]), 2000)
        self.assertTrue(n["message"].startswith("<b>"))  # stored as text; the page sets it with textContent

    def test_users_must_be_signed_in(self):
        with self.client.session_transaction() as s:
            s.clear()
        self.assertIn(self.client.get("/api/system/login-notice").status_code, (401, 302, 403))


if __name__ == "__main__":
    unittest.main()
