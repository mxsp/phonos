#!/usr/bin/env python3
"""
Tests for add-ons: manifest rules, official discovery, custom add-ons, project
installs, scoped ad_ tokens, the add-on API (/api/addons/v1) and the sandboxed
file host. Real Flask app on a throwaway SQLite DB (like test_project_api_v1).

Run:
    python -m pytest -q tests/test_addons.py
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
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
from phonos_app.helpers import addons as A  # noqa: E402
from phonos_app.helpers.addon_manifest import (  # noqa: E402
    ManifestError, safe_relpath, validate_manifest, validate_package,
)

V1 = "/api/addons/v1"
MGR, CONTRIB, VIEWER, OTHER_MGR, OUTSIDER = 1, 2, 3, 4, 5
P1, P2 = 1, 2

INDEX = b"<!doctype html><script src='/addons/sdk/phonos-addon.js'></script><p>hi</p>"


def _manifest(**over):
    m = {"id": "my-tool", "name": "My Tool", "version": "1.0.0", "description": "d",
         "entry": "index.html", "permissions": ["jobs:read", "storage"], "sdk": 1}
    m.update(over)
    return m


class ManifestRulesTest(unittest.TestCase):
    def test_valid_manifest_is_normalised(self):
        m = validate_manifest(_manifest(permissions=["storage", "jobs:read", "storage"]), ["index.html"])
        self.assertEqual(m["permissions"], ["jobs:read", "storage"])  # canonical order, deduped
        self.assertEqual(m["color"], "#6366f1")

    def test_rejections_list_every_problem(self):
        with self.assertRaises(ManifestError) as cm:
            validate_manifest(_manifest(id="Bad ID", version="1", permissions=["root"], color="red"), ["index.html"])
        text = " ".join(cm.exception.errors)
        for word in ("id:", "version:", "permissions:", "color:"):
            self.assertIn(word, text)

    def test_entry_must_exist_and_stay_inside(self):
        with self.assertRaises(ManifestError):
            validate_manifest(_manifest(entry="../index.html"), ["index.html"])
        with self.assertRaises(ManifestError):
            validate_manifest(_manifest(entry="other.html"), ["index.html"])

    def test_safe_relpath(self):
        self.assertEqual(safe_relpath("a/b.js"), "a/b.js")
        for bad in ("../x", "/etc/passwd", "a/../../x", ".env", "a/.git/config", "a\\b", "", "a\x00b"):
            self.assertIsNone(safe_relpath(bad), bad)

    def test_package_file_rules(self):
        files = {"addon.json": json.dumps(_manifest()).encode(), "index.html": INDEX}
        manifest, clean = validate_package(files)
        self.assertEqual(manifest["id"], "my-tool")
        with self.assertRaises(ManifestError):
            validate_package(dict(files, **{"server.py": b"import os"}))
        with self.assertRaises(ManifestError):
            validate_package(dict(files, **{"../evil.js": b""}))
        with self.assertRaises(ManifestError):
            validate_package({"index.html": INDEX})  # no addon.json


class AddonsAppTest(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.custom_dir = tempfile.mkdtemp(prefix="phonos-addons-")
        self.out_dir = tempfile.mkdtemp(prefix="phonos-test-out-")
        app.config.update(
            DATABASE_FILE=self.db_path, TESTING=True, WTF_CSRF_ENABLED=False,
            JOB_OUTPUT_DIR_FALLBACK=self.out_dir, JOB_OUTPUT_DIR=self.out_dir,
            MAIL_DEFAULT_SENDER="noreply@testing.com",
            ADDONS_CUSTOM_DIR=self.custom_dir,
            ADDONS_OFFICIAL_DIR=os.path.join(PROJECT_ROOT, "addons"),
        )
        self._redis_patch = patch("phonos_app.helpers.jobs.get_redis_connection",
                                  side_effect=RuntimeError("no redis in test"))
        self._redis_patch.start()
        self.client = app.test_client()
        with app.app_context():
            init_db()
            self._seed()

    def tearDown(self):
        self._redis_patch.stop()
        app.config.pop("ADDONS_CUSTOM_DIR", None)
        app.config.pop("ADDONS_OFFICIAL_DIR", None)
        os.close(self.db_fd)
        os.unlink(self.db_path)
        shutil.rmtree(self.custom_dir, ignore_errors=True)
        shutil.rmtree(self.out_dir, ignore_errors=True)

    def _seed(self):
        db = get_db()
        for uid, name in ((MGR, "mgr"), (CONTRIB, "contrib"), (VIEWER, "viewer"),
                          (OTHER_MGR, "othermgr"), (OUTSIDER, "outsider")):
            db.execute("INSERT INTO users (id, user_id, username, credits) VALUES (%s, %s, %s, %s)",
                       (uid, f"u-{name}", name, 1000000))
            db.execute("INSERT INTO user_credentials (user_id, email, password) VALUES (%s, %s, %s)",
                       (uid, f"{name}@example.com", b"x"))
        db.execute("INSERT INTO teams (id, name, slug, creator_id) VALUES (1, 'T1', 't1', %s)", (MGR,))
        db.execute("INSERT INTO teams (id, name, slug, creator_id) VALUES (2, 'T2', 't2', %s)", (OTHER_MGR,))
        db.execute("INSERT INTO projects (id, team_id, creator_id, name, description) VALUES (%s, 1, %s, 'Alpha', '')",
                   (P1, MGR))
        db.execute("INSERT INTO projects (id, team_id, creator_id, name, description) VALUES (%s, 2, %s, 'Beta', '')",
                   (P2, OTHER_MGR))
        for pid, uid, role in ((P1, MGR, "Project Manager"), (P1, CONTRIB, "Project Contributor"),
                               (P1, VIEWER, "Project Viewer"), (P1, OTHER_MGR, "Project Manager"),
                               (P2, OTHER_MGR, "Project Manager")):
            db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, %s)",
                       (pid, uid, role))
        db.execute("INSERT INTO jobs (id, job_id, creator_id, project_id, name, model, status) VALUES "
                   "(1, 'job-alpha', %s, %s, 'alpha job', 'type-0', 'completed')", (MGR, P1))
        db.execute("INSERT INTO jobs (id, job_id, creator_id, project_id, name, model, status) VALUES "
                   "(2, 'job-beta', %s, %s, 'beta job', 'type-0', 'completed')", (OTHER_MGR, P2))
        db.commit()

    # -- helpers --------------------------------------------------------------
    def login(self, uid):
        with self.client.session_transaction() as s:
            s.clear()
            s["user_id"] = uid

    def install(self, uid, ref, project=P1, source="official", permissions=None):
        self.login(uid)
        body = {"source": source, "ref": ref}
        if permissions is not None:
            body["permissions"] = permissions
        return self.client.post(f"/api/projects/{project}/addons", json=body)

    def token_for(self, uid, installation_id):
        self.login(uid)
        r = self.client.post("/api/addons/session", json={"installation_id": installation_id})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def bearer(self, token):
        return {"Authorization": f"Bearer {token}"}

    def installed(self, ref, uid=MGR, **kw):
        r = self.install(uid, ref, **kw)
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        return r.get_json()["installation"]

    # -- gallery / official ---------------------------------------------------
    def test_gallery_lists_official_addons(self):
        self.login(MGR)
        r = self.client.get("/api/addons")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        refs = {a["ref"] for a in body["official"]}
        self.assertTrue({"job-board", "project-notes", "sequence-launcher"} <= refs)
        self.assertEqual({p["id"] for p in body["projects"]}, {P1})
        self.assertIn("storage", body["permissions"])

    def test_gallery_requires_login(self):
        r = self.client.get("/api/addons")
        self.assertIn(r.status_code, (302, 401))

    # -- installing -----------------------------------------------------------
    def test_only_project_managers_install(self):
        self.assertEqual(self.install(CONTRIB, "job-board").status_code, 403)
        self.assertEqual(self.install(OUTSIDER, "job-board").status_code, 403)
        self.assertEqual(self.install(MGR, "no-such-addon").status_code, 404)
        inst = self.installed("job-board")
        self.assertEqual(inst["permissions"], ["jobs:read"])
        # Members see it; the installation shows up in their gallery.
        self.login(VIEWER)
        self.assertEqual([i["id"] for i in self.client.get("/api/addons").get_json()["installations"]], [inst["id"]])

    def test_granted_permissions_are_a_subset_of_requested(self):
        inst = self.installed("sequence-launcher", permissions=["models:read", "files:write"])
        self.assertEqual(inst["permissions"], ["models:read"])

    def test_outsider_cannot_mint_token(self):
        inst = self.installed("job-board")
        self.login(OUTSIDER)
        r = self.client.post("/api/addons/session", json={"installation_id": inst["id"]})
        self.assertEqual(r.status_code, 403)

    # -- tokens & API ---------------------------------------------------------
    def test_context_and_scoped_access(self):
        inst = self.installed("job-board")
        t = self.token_for(CONTRIB, inst["id"])
        self.assertTrue(t["token"].startswith("ad_"))
        h = self.bearer(t["token"])
        ctx = self.client.get(f"{V1}/context", headers=h).get_json()
        self.assertEqual(ctx["project"]["id"], P1)
        self.assertEqual(ctx["user"]["username"], "contrib")
        self.assertEqual(ctx["permissions"], ["jobs:read"])

        jobs = self.client.get(f"{V1}/jobs", headers=h).get_json()["jobs"]
        self.assertEqual([j["job_id"] for j in jobs], ["job-alpha"])
        # Not granted:
        r = self.client.post(f"{V1}/jobs", headers=h, json={"model": "esmfold", "sequence": "MKT"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.get_json()["error"], "missing_permission")
        self.assertEqual(self.client.get(f"{V1}/files", headers=h).status_code, 403)
        self.assertEqual(self.client.get(f"{V1}/storage", headers=h).status_code, 403)

    def test_addon_answers_are_never_browser_cached(self):
        # Two add-ons share URLs like /context; a cached answer would leak one's data into the other.
        inst = self.installed("job-board")
        h = self.bearer(self.token_for(MGR, inst["id"])["token"])
        for url, headers in ((f"{V1}/context", h), (f"{V1}/jobs", h), ("/api/addons", None),
                             (f"/api/projects/{P1}/addons", None)):
            if headers is None:
                self.login(MGR)
            r = self.client.get(url, headers=headers or {})
            self.assertEqual(r.status_code, 200, url)
            self.assertEqual(r.headers.get("Cache-Control"), "no-store", url)

    def test_project_isolation(self):
        inst = self.installed("job-board")
        h = self.bearer(self.token_for(MGR, inst["id"])["token"])
        self.assertEqual(self.client.get(f"{V1}/jobs/job-beta", headers=h).status_code, 404)
        self.assertEqual(self.client.get(f"{V1}/jobs/job-alpha", headers=h).status_code, 200)

    def test_session_cookie_never_authenticates_the_addon_api(self):
        self.installed("job-board")
        self.login(MGR)
        self.assertEqual(self.client.get(f"{V1}/context").status_code, 401)
        self.assertEqual(self.client.get(f"{V1}/jobs", headers={"Authorization": "Bearer pj_x"}).status_code, 401)
        self.assertEqual(self.client.get(f"{V1}/jobs", headers={"Authorization": "Bearer ad_nope"}).status_code, 401)

    def test_token_hash_only_is_stored(self):
        inst = self.installed("job-board")
        tok = self.token_for(MGR, inst["id"])["token"]
        with app.app_context():
            rows = get_db().execute("SELECT token_hash FROM addon_tokens").fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(tok not in r["token_hash"] for r in rows))

    def test_access_is_rechecked_on_each_call(self):
        inst = self.installed("job-board")
        h = self.bearer(self.token_for(CONTRIB, inst["id"])["token"])
        self.assertEqual(self.client.get(f"{V1}/context", headers=h).status_code, 200)
        with app.app_context():
            db = get_db()
            db.execute("DELETE FROM project_assignments WHERE project_id = %s AND user_id = %s", (P1, CONTRIB))
            db.commit()
        self.assertEqual(self.client.get(f"{V1}/context", headers=h).status_code, 401)

    def test_uninstall_revokes_tokens(self):
        inst = self.installed("job-board")
        h = self.bearer(self.token_for(MGR, inst["id"])["token"])
        self.login(CONTRIB)
        self.assertEqual(self.client.delete(f"/api/projects/{P1}/addons/{inst['id']}").status_code, 403)
        self.login(MGR)
        self.assertEqual(self.client.delete(f"/api/projects/{P1}/addons/{inst['id']}").status_code, 200)
        self.assertEqual(self.client.get(f"{V1}/context", headers=h).status_code, 401)

    def test_viewers_never_get_write_scopes(self):
        inst = self.installed("project-notes")
        tv = self.token_for(VIEWER, inst["id"])
        self.assertNotIn("storage", tv["scopes"])
        tc = self.token_for(CONTRIB, inst["id"])
        self.assertIn("storage", tc["scopes"])

        hc, hv = self.bearer(tc["token"]), self.bearer(tv["token"])
        r = self.client.put(f"{V1}/storage/notes", headers=hc, json={"value": [{"t": "hello"}]})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        # Viewers read the add-on's data but cannot change it.
        self.assertEqual(self.client.get(f"{V1}/storage/notes", headers=hv).get_json()["value"], [{"t": "hello"}])
        self.assertEqual(self.client.put(f"{V1}/storage/notes", headers=hv, json={"value": 1}).status_code, 403)
        self.assertEqual(self.client.delete(f"{V1}/storage/notes", headers=hv).status_code, 403)
        self.assertEqual([k["key"] for k in self.client.get(f"{V1}/storage", headers=hv).get_json()["keys"]], ["notes"])
        self.assertEqual(self.client.delete(f"{V1}/storage/notes", headers=hc).status_code, 200)
        self.assertEqual(self.client.get(f"{V1}/storage/notes", headers=hc).status_code, 404)

    def test_storage_is_per_installation(self):
        a = self.installed("project-notes")
        b = self.installed("project-notes", uid=OTHER_MGR, project=P2)
        ha = self.bearer(self.token_for(MGR, a["id"])["token"])
        hb = self.bearer(self.token_for(OTHER_MGR, b["id"])["token"])
        self.client.put(f"{V1}/storage/k", headers=ha, json={"value": "alpha"})
        self.assertEqual(self.client.get(f"{V1}/storage/k", headers=hb).status_code, 404)

    def test_storage_value_limit(self):
        inst = self.installed("project-notes")
        h = self.bearer(self.token_for(MGR, inst["id"])["token"])
        big = "x" * (A.STORAGE_MAX_VALUE_BYTES + 10)
        self.assertEqual(self.client.put(f"{V1}/storage/big", headers=h, json={"value": big}).status_code, 400)

    def test_submit_job_with_jobs_write(self):
        inst = self.installed("sequence-launcher")
        h = self.bearer(self.token_for(CONTRIB, inst["id"])["token"])
        models = self.client.get(f"{V1}/models", headers=h).get_json()["models"]
        self.assertTrue(models)
        r = self.client.post(f"{V1}/jobs", headers=h,
                             json={"model": "esmfold", "sequence": ">x\nMKFLILLFNILCLFPVLAADNHGV", "name": "addon-job"})
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        job_id = r.get_json()["job"]["job_id"]
        with app.app_context():
            row = get_db().execute("SELECT project_id, creator_id FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
        self.assertEqual((row["project_id"], row["creator_id"]), (P1, CONTRIB))
        # The viewer's token for the same install has no jobs:write.
        hv = self.bearer(self.token_for(VIEWER, inst["id"])["token"])
        self.assertEqual(self.client.post(f"{V1}/jobs", headers=hv, json={"model": "esmfold", "sequence": "MKT"}).status_code, 403)

    def test_rate_limit(self):
        inst = self.installed("job-board")
        h = self.bearer(self.token_for(MGR, inst["id"])["token"])
        with patch.object(A, "RATE_LIMIT_PER_MINUTE", 3):
            codes = [self.client.get(f"{V1}/context", headers=h).status_code for _ in range(4)]
        self.assertEqual(codes, [200, 200, 200, 429])

    # -- custom add-ons -------------------------------------------------------
    def _create_custom(self, uid=MGR, manifest=None, files=None):
        self.login(uid)
        return self.client.post("/api/addons/custom", json={
            "manifest": manifest or _manifest(),
            "files": files or {"index.html": INDEX.decode()},
        })

    def test_create_install_run_custom_addon(self):
        r = self._create_custom()
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        addon = r.get_json()["addon"]
        slug = addon["ref"]
        self.assertEqual(len(slug), 32)
        self.assertTrue(os.path.isfile(os.path.join(self.custom_dir, slug, "index.html")))

        # Same id twice for the same owner is refused.
        self.assertEqual(self._create_custom().status_code, 400)
        # Another user may reuse the id.
        self.assertEqual(self._create_custom(uid=OTHER_MGR).status_code, 201)

        # Only its owner installs it, even if someone else manages the project.
        self.assertEqual(self.install(OTHER_MGR, slug, source="custom").status_code, 403)
        inst = self.installed(slug, source="custom")
        h = self.bearer(self.token_for(VIEWER, inst["id"])["token"])
        self.assertEqual(self.client.get(f"{V1}/jobs", headers=h).status_code, 200)

        # Served sandboxed.
        page = self.client.get(addon["entry_url"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("sandbox allow-scripts", page.headers["Content-Security-Policy"])

    def test_custom_validation_errors_are_reported(self):
        r = self._create_custom(manifest=_manifest(id="BAD", permissions=["admin"]))
        self.assertEqual(r.status_code, 400)
        self.assertTrue(len(r.get_json()["errors"]) >= 2)
        r = self._create_custom(files={"index.html": "x", "run.sh": "rm -rf /"})
        self.assertEqual(r.status_code, 400)

    def test_update_withdraws_dropped_permissions(self):
        slug = self._create_custom().get_json()["addon"]["ref"]
        inst = self.installed(slug, source="custom")
        self.assertEqual(inst["permissions"], ["jobs:read", "storage"])
        self.login(MGR)
        r = self.client.put(f"/api/addons/custom/{slug}", json={
            "manifest": _manifest(permissions=["storage"], version="1.1.0"),
            "files": {"index.html": "<p>v2</p>"}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        with app.app_context():
            self.assertEqual(A.get_installation(inst["id"])["permissions"], ["storage"])
        # Others cannot edit it.
        self.login(OTHER_MGR)
        self.assertEqual(self.client.put(f"/api/addons/custom/{slug}", json={
            "manifest": _manifest(), "files": {"index.html": "x"}}).status_code, 404)

    def test_zip_upload_export_and_delete(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("zipped/addon.json", json.dumps(_manifest(id="zipped", icon="icon.svg")))
            zf.writestr("zipped/index.html", INDEX)
            zf.writestr("zipped/icon.svg", "<svg xmlns='http://www.w3.org/2000/svg'/>")
            zf.writestr("zipped/.DS_Store", "junk")
        self.login(MGR)
        r = self.client.post("/api/addons/custom/upload",
                             data={"file": (io.BytesIO(buf.getvalue()), "zipped.zip")},
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        addon = r.get_json()["addon"]
        self.assertTrue(addon["icon_url"].endswith("/icon.svg"))

        exp = self.client.get(f"/api/addons/custom/{addon['ref']}/export")
        self.assertEqual(exp.status_code, 200)
        names = zipfile.ZipFile(io.BytesIO(exp.data)).namelist()
        self.assertIn("zipped/addon.json", names)
        self.assertNotIn("zipped/.DS_Store", names)

        inst = self.installed(addon["ref"], source="custom")
        self.login(OTHER_MGR)
        self.assertEqual(self.client.delete(f"/api/addons/custom/{addon['ref']}").status_code, 404)
        self.login(MGR)
        self.assertEqual(self.client.delete(f"/api/addons/custom/{addon['ref']}").status_code, 200)
        with app.app_context():
            self.assertIsNone(A.get_installation(inst["id"]))
        self.assertFalse(os.path.exists(os.path.join(self.custom_dir, addon["ref"])))

    def test_bad_zip(self):
        self.login(MGR)
        r = self.client.post("/api/addons/custom/upload", data={"file": (io.BytesIO(b"not a zip"), "x.zip")},
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)

    def test_template_endpoint(self):
        self.login(MGR)
        body = self.client.get("/api/addons/template").get_json()
        self.assertIn("index.html", body["files"])
        self.assertEqual(body["manifest"]["sdk"], 1)

    # -- file host --------------------------------------------------------------
    def test_official_files_are_sandboxed(self):
        r = self.client.get("/addons/run/official/job-board/index.html")
        self.assertEqual(r.status_code, 200)
        csp = r.headers["Content-Security-Policy"]
        self.assertTrue(csp.startswith("sandbox allow-scripts"))
        self.assertNotIn("allow-same-origin", csp)
        self.assertIn("connect-src 'none'", csp)
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r.headers["Referrer-Policy"], "no-referrer")

    def test_file_host_rejects_traversal_and_unknowns(self):
        for url in ("/addons/run/official/job-board/../../config.py",
                    "/addons/run/official/job-board/%2e%2e/%2e%2e/config.py",
                    "/addons/run/official/job-board/..%2f..%2fconfig.py",
                    "/addons/run/official/nope/index.html",
                    "/addons/run/custom/../../etc/passwd",
                    "/addons/run/custom/0123/index.html",
                    "/addons/run/elsewhere/job-board/index.html"):
            self.assertEqual(self.client.get(url).status_code, 404, url)
        with app.app_context():
            self.assertIsNone(A.addon_file_path("official", "job-board", "../../config.py"))
            self.assertIsNone(A.addon_file_path("official", "../phonos_app", "app.py"))
            self.assertIsNotNone(A.addon_file_path("official", "job-board", "index.html"))

    def test_dashboard_sidebar_has_add_ons_entry(self):
        self.login(MGR)
        r = self.client.get("/dashboard")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn('id="addons-nav-section"', html)
        self.assertIn('class="nav-item nav-item-addons-add" data-view="addons"', html)
        self.assertIn("js/addons.js", html)
        self.assertIn("css/addons.css", html)

    def test_sdk_is_served(self):
        r = self.client.get("/addons/sdk/phonos-addon.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"window", r.data)


    # -- SegmentNT Studio -----------------------------------------------------
    def _segmentnt_headers(self, uid=MGR):
        inst = self.installed("segmentnt-studio")
        return self.bearer(self.token_for(uid, inst["id"])["token"])

    def test_segmentnt_status_is_offline_without_a_deployment(self):
        h = self._segmentnt_headers()
        with patch("phonos_app.helpers.segmentnt_addon.endpoint_url", return_value=""):
            r = self.client.get(f"{V1}/segmentnt/status", headers=h)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["state"], "offline")

    def test_segmentnt_start_rejects_bad_input_and_viewers(self):
        inst = self.installed("segmentnt-studio")
        h = self.bearer(self.token_for(MGR, inst["id"])["token"])
        for body in ({}, {"sequence": "ACGNT"}, {"sequence": "ACGT", "threshold": 2},
                     {"sequence": "ACGT", "min_length": "x"}):
            r = self.client.post(f"{V1}/segmentnt/start", headers=h, json=body)
            self.assertEqual(r.status_code, 400, (body, r.get_data(as_text=True)))
        with patch("phonos_app.helpers.segmentnt_addon.endpoint_url", return_value=""):
            r = self.client.post(f"{V1}/segmentnt/start", headers=h, json={"sequence": "ACGT"})
        self.assertEqual(r.status_code, 503)  # valid input, nothing deployed
        hv = self.bearer(self.token_for(VIEWER, inst["id"])["token"])  # viewers never get jobs:write
        self.assertEqual(self.client.post(f"{V1}/segmentnt/start", headers=hv, json={"sequence": "ACGT"}).status_code, 403)

    def test_segmentnt_run_is_saved_as_a_job_and_polled(self):
        from phonos_app.helpers import segmentnt_addon as SGA

        h = self._segmentnt_headers()
        fake = {"model": "segment_nt", "length": 8, "padded_nt": 16, "features": ["exon"], "threshold": 0.5, "min_length": 1,
                "segment_count": 1, "segments": [{"feature": "exon", "start": 3, "end": 5, "length": 3, "score": 0.9, "max_score": 0.95}],
                "tracks": {"exon": [0, 0, 0.9, 0.9, 0.95, 0, 0, 0]}}

        class Inline:  # run the worker on the calling thread so the test is deterministic
            class Thread:
                def __init__(self, target=None, **kw):
                    self.target = target

                def start(self):
                    self.target()

        sent = {}

        def fake_call(url, body):
            sent.update(body)
            return dict(fake)

        with patch.object(SGA, "endpoint_url", return_value="http://127.0.0.1:9" + SGA.API_PATH), \
                patch.object(SGA, "call_container", side_effect=fake_call), \
                patch.object(SGA, "_real_threading", return_value=Inline):
            r = self.client.post(f"{V1}/segmentnt/start", headers=h,
                                 json={"sequence": ">x\nacgtacgu", "threshold": "0.6", "min_length": 2, "job_name": "my run"})
            self.assertEqual(r.status_code, 202, r.get_data(as_text=True))
            job_id = r.get_json()["job_id"]
        self.assertEqual((sent["sequence"], sent["threshold"], sent["min_length"]), ("ACGTACGT", 0.6, 2))
        st = self.client.get(f"{V1}/segmentnt/run/{job_id}", headers=h).get_json()
        self.assertEqual(st["status"], "completed", st)
        self.assertEqual(st["result"]["segments"][0]["feature"], "exon")
        with app.app_context():
            row = get_db().execute("SELECT model, status, name, project_id FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
        self.assertEqual((row["model"], row["status"], row["name"], row["project_id"]), ("segmentnt", "completed", "my run", P1))
        # Another project's run is not visible through this installation.
        self.assertEqual(self.client.get(f"{V1}/segmentnt/run/job-beta", headers=h).status_code, 404)

    def test_segmentnt_failed_run_reports_the_error(self):
        from phonos_app.helpers import segmentnt_addon as SGA

        h = self._segmentnt_headers()

        class Inline:
            class Thread:
                def __init__(self, target=None, **kw):
                    self.target = target

                def start(self):
                    self.target()

        with patch.object(SGA, "endpoint_url", return_value="http://127.0.0.1:9" + SGA.API_PATH), \
                patch.object(SGA, "call_container", side_effect=SGA.SegmentNTError("Sequence too long (max 12000 bases on this server).", 400)), \
                patch.object(SGA, "_real_threading", return_value=Inline):
            job_id = self.client.post(f"{V1}/segmentnt/start", headers=h, json={"sequence": "ACGT"}).get_json()["job_id"]
        st = self.client.get(f"{V1}/segmentnt/run/{job_id}", headers=h).get_json()
        self.assertEqual(st["status"], "failed")
        self.assertIn("too long", st["error"])

    def test_segmentnt_exports(self):
        from phonos_app.helpers import segmentnt_addon as SGA

        res = {"segments": [{"feature": "exon", "start": 3, "end": 5, "length": 3, "score": 0.9, "max_score": 0.95}]}
        self.assertEqual(SGA.segments_bed(res, "my seq!"), "my_seq\t2\t5\texon\t900\t.\n")  # 1-based inclusive -> 0-based half-open
        self.assertEqual(SGA.segments_csv(res).splitlines()[1], "exon,3,5,3,0.9,0.95")
        self.assertEqual(SGA.clean_request({"sequence": ">r1\nac gt\n>r2\nTTTT"})["sequence"], "ACGT")  # first FASTA record

if __name__ == "__main__":
    unittest.main()
