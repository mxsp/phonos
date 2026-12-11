"""Server Settings -> Access: which group of accounts may run which model (helpers/model_access.py).

    .venv/bin/python -m pytest tests/test_model_access.py -q
"""
from __future__ import annotations

import json
import os
import re
from unittest.mock import patch

from tests.test_access_control import ADMIN, CONTRIB, MGR, OUTSIDER, VIEWER, AccessControlBase, app, get_db
from phonos_app.helpers import model_access as acl
from phonos_app.helpers.lab_accounts import get_lab_setting, set_lab_setting

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


class Base(AccessControlBase):
    def setUp(self):
        super().setUp()
        with app.app_context():
            db = get_db()
            get_lab_setting(db, "x")  # creates the role column
            db.execute("UPDATE users SET system_role = 'operator' WHERE id = %s", (CONTRIB,))
            db.commit()

    def rules(self, gid, default="allow", **rules):
        with app.app_context():
            db = get_db()
            out = acl.update_group(db, gid, {"default": default, "rules": {
                k.replace("_", "-"): ({"order": v} if v in acl.ORDER_VALUES else {"access": v}) for k, v in rules.items()}})
            db.commit()
            return out

    def new_group(self, name, members, default="allow", **rules):
        with app.app_context():
            db = get_db()
            gid = acl.create_group(db, {"name": name, "members": members})["id"]
            db.commit()
        self.rules(gid, default, **rules)
        return gid

    def may(self, uid, model):
        with app.app_context():
            return acl.denied_message(get_db(), uid, model) is None


class RuleTests(Base):
    def test_everything_is_open_without_rules(self):
        for uid in (MGR, VIEWER, ADMIN):
            self.assertTrue(self.may(uid, "type-9"))

    def test_a_rule_covers_every_version_of_the_model(self):
        with app.app_context():
            db = get_db()
            set_lab_setting(db, "model_custom_ids", json.dumps({"boltz2": {"id": 7}}))
            db.commit()
        self.rules("everyone", boltz2="block")
        for model in ("type-9", "boltz2", "BOLTZ2", "boltz2-enhanced", "boltz2_enhanced", "user-model-7", "user_model_7", "custom-7"):
            self.assertFalse(self.may(MGR, model), model)
        for model in ("openfold3", "user-model-8", "msa-search"):
            self.assertTrue(self.may(MGR, model), model)

    def test_msa_search_is_its_own_model(self):
        self.rules("everyone", alphafold2="block")
        self.assertFalse(self.may(MGR, "alphafold2-re-multimer"))
        self.assertTrue(self.may(MGR, "msa-search"))

    def test_admins_are_never_blocked(self):
        self.rules("everyone", default="block")
        self.assertFalse(self.may(MGR, "evo2"))
        self.assertTrue(self.may(ADMIN, "evo2"))

    def test_role_beats_everyone_and_custom_group_beats_role(self):
        self.rules("everyone", evo2="block")
        self.rules("role:operator", evo2="allow")
        self.assertTrue(self.may(CONTRIB, "evo2"))
        self.assertFalse(self.may(MGR, "evo2"))
        self.new_group("Students", [CONTRIB], evo2="block")
        self.assertFalse(self.may(CONTRIB, "evo2"))

    def test_only_selected_models(self):
        self.rules("role:operator", default="block", esmfold="allow")
        self.assertTrue(self.may(CONTRIB, "esmfold-re"))
        self.assertFalse(self.may(CONTRIB, "evo2"))
        self.assertFalse(self.may(CONTRIB, "user-model-3"))
        self.assertTrue(self.may(MGR, "evo2"))

    def test_between_two_groups_block_beats_allow_beats_block_the_rest(self):
        self.new_group("A", [MGR], default="block")
        self.new_group("B", [MGR], evo2="allow", openfold3="allow")
        self.assertTrue(self.may(MGR, "evo2"))
        self.assertFalse(self.may(MGR, "type-9"))
        self.new_group("C", [MGR], openfold3="block")
        self.assertFalse(self.may(MGR, "openfold3"))

    def test_order_and_names(self):
        self.rules("everyone", openfold3="first", evo2="last")
        with app.app_context():
            db = get_db()
            models = [{"id": "evo2"}, {"id": "type-9"}, {"id": "openfold3"}]
            out = sorted(acl.filter_models(db, MGR, models), key=acl.order_rank)
            self.assertEqual([m["id"] for m in out], ["openfold3", "type-9", "evo2"])
            self.assertNotIn("access_order", models[0])  # shared catalog dicts are never written to

    def test_damaged_policy_refuses_instead_of_opening(self):
        with app.app_context():
            db = get_db()
            set_lab_setting(db, acl.SETTING_KEY, "{broken")
            db.commit()
        self.assertFalse(self.may(MGR, "evo2"))
        self.assertTrue(self.may(ADMIN, "evo2"))

    def test_flow_steps(self):
        self.rules("everyone", default="block", esmfold="allow")
        with app.app_context():
            db = get_db()
            self.assertIsNone(acl.flow_denied_message(db, MGR, [{"type": "upload"}, {"type": "folding"}, {"type": "notify"}]))
            for kind in ("docking", "evo2", "user-4"):
                self.assertIsNotNone(acl.flow_denied_message(db, MGR, [{"type": kind}]), kind)


class SubmitTests(Base):
    """Every way to start a model refuses a blocked account before any job row exists."""

    def setUp(self):
        super().setUp()
        self.rules("everyone", default="block")
        with app.app_context():
            db = get_db()
            from phonos_app.helpers.custom_endpoint_runner import ensure_byom_schema

            ensure_byom_schema(db)
            db.execute("INSERT INTO user_models (id, model_id, user_id, model_name, model_type, input_schema, output_format, is_active, is_public) "
                       "VALUES (7, 'abcdefgh12345678', %s, 'Mine', 'custom', '[]', 'json', 1, 1)", (MGR,))
            for jid, model in (("failed-1", "evo2"), ("failed-2", "user-model-7"), ("failed-3", "abcdefgh12345678")):
                db.execute("INSERT INTO jobs (job_id, project_id, creator_id, name, model, sequence, status) "
                           "VALUES (%s, 1, %s, 'x', %s, 'ACGT', 'failed')", (jid, MGR, model))
            db.commit()
        self.login(MGR)

    def jobs(self):
        return self.row("SELECT COUNT(*) AS c FROM jobs")["c"]

    def test_web_routes(self):
        before = self.jobs()
        cases = [
            ("/api/projects/1/jobs", {"model": "evo2", "sequence": "ACGTACGT"}),
            ("/api/projects/1/jobs", {"model": "boltz2", "sequence": "MKTAYIAK"}),
            ("/submit_job", {"project_id": 1, "model": "evo2", "sequence": "ACGTACGT"}),
            ("/api/jobs/submit", {"project_id": 1, "model_id": "user-model-7", "job_name": "x", "input": {}}),
            ("/api/user-models/submit-job", {"project_id": 1, "model_id": 7, "job_name": "x", "input": {}}),
            ("/api/agent/jobs", {"draft": {"project_id": 1, "model": "evo2", "sequence": "ACGT"}}),
            ("/api/jobs/failed-1/retry", {}),
            ("/api/jobs/failed-2/retry", {}),
            ("/api/jobs/failed-3/retry", {}),
            ("/api/projects/1/bunches", {"name": "b", "model": "evo2", "items": [{"sequence": "ACGT"}]}),
            ("/api/evo2/generate", {"sequence": "ACGT"}),
            ("/api/boltz2/predict", {"sequence": "MKT"}),
            ("/api/openfold3/predict", {"sequence": "MKT"}),
            ("/api/esmfold-re/predict", {"sequence": "MKT"}),
            ("/api/diffdock-re/predict", {"protein": "x", "ligand": "C"}),
            ("/api/proteinmpnn-re/predict", {"input_pdb": "x"}),
            ("/api/molmim/generate", {"smi": "C"}),
            ("/api/alphafold2-re/predict", {"sequence": "MKT"}),
            ("/api/alphafold2-re-multimer/predict", {"sequences": ["MKT", "MKT"]}),
            ("/api/msa-search/predict", {"sequence": "MKT"}),
            ("/api/alphagenome/predict", {"sequence": "ACGT"}),
            ("/api/rfdiffusion/predict", {"input_pdb": "ATOM"}),
            ("/api/cellgemma/predict", {"kind": "drug"}),
            ("/api/diffdock/submit", {"project_id": 1, "protein": "MKT", "ligand": "C"}),
            ("/api/simplefold/submit", {"project_id": 1, "sequence": "MKT"}),
        ]
        with patch("phonos_app.helpers.inprocess_runner.start") as start, \
                patch.dict(app.config, {"ENABLE_COPILOT": True, "ENABLE_COPILOT_ENV": True}):
            for url, body in cases:
                r = self.client.post(url, json=body)
                text = r.get_data(as_text=True)
                self.assertEqual(r.status_code, 403, (url, r.status_code, text[:200]))
                self.assertIn("not enabled for your account", text, url)
            start.assert_not_called()
        self.assertEqual(self.jobs(), before)

    def test_helpers_behind_the_apis(self):
        from phonos_app.helpers.cellgemma_addon import start_run_for_addon
        from phonos_app.helpers.jobs import submit_job_helper

        before = self.jobs()
        with app.app_context():
            self.assertEqual(submit_job_helper(MGR, 1, "evo2", "ACGT")["code"], "model_access_denied")
            with self.assertRaises(Exception) as caught:
                start_run_for_addon(app, get_db(), 1, MGR, None, {})
            self.assertIn("not enabled", str(caught.exception))
        self.assertEqual(self.jobs(), before)

    def test_external_api(self):
        context = {"user_id": MGR, "key_id": 1, "key_type": "public", "permissions": {}, "rate_limit": 0}
        for name, result in (("verify_unified_api_key", context), ("check_rate_limit", True), ("log_api_request", None)):
            stub = patch(f"phonos_app.routes.api_external_v1.{name}", return_value=result)
            stub.start()
            self.addCleanup(stub.stop)
        head = {"Authorization": "Bearer pk_test"}
        before = self.jobs()
        r = self.client.post("/api/external/v1/jobs", json={"model": "esmfold", "sequence": "MKT", "project_id": 1}, headers=head)
        self.assertEqual((r.status_code, r.get_json()["error"]), (403, "model_access_denied"), r.get_data(as_text=True))
        r = self.client.post("/api/external/v1/jobs/batch", headers=head,
                             json={"project_id": 1, "jobs": [{"model": "esmfold", "sequence": "MKT"}]})
        self.assertIn("not enabled for your account", r.get_json()["errors"][0]["error"])
        self.assertEqual(self.jobs(), before)

    def test_addon_api(self):
        context = {"project_id": 1, "user_id": MGR, "scopes": ["jobs:write", "models:read"]}
        bare = {ep.rsplit(".", 1)[-1]: fn for ep, fn in app.view_functions.items()}
        with patch("phonos_app.routes.api_addons._ctx", return_value=context), \
                patch("phonos_app.helpers.cellgemma_addon.predict_for_addon") as predict:
            for name, body in (("addon_api_cellgemma_predict", {"kind": "drug"}), ("addon_api_cellgemma_start", {"kind": "drug"}),
                               ("addon_api_submit_job", {"model": "evo2", "sequence": "ACGT"})):
                with app.test_request_context(json=body, method="POST"):
                    response, status = bare[name].__wrapped__()
                    self.assertEqual(status, 403, (name, response.get_data(as_text=True)))
                    self.assertIn("not enabled for your account", response.get_data(as_text=True))
            predict.assert_not_called()

    def test_every_job_insert_has_a_check_in_its_file(self):
        """A new way to create jobs has to think about access too."""
        # Imports/forks copy finished jobs, save_for_addon stores a finished result: no model runs there.
        for folder in ("phonos_app/routes", "phonos_app/helpers", "phonos_app/agent"):
            for name in sorted(os.listdir(os.path.join(ROOT, folder))):
                if not name.endswith(".py"):
                    continue
                with open(os.path.join(ROOT, folder, name), encoding="utf-8") as fh:
                    src = fh.read()
                if re.search(r"INSERT\s+INTO\s+jobs\b", src, re.I):
                    self.assertRegex(src, r"denied_message|denied_response|model_access_required", f"{folder}/{name}")

    def test_allowed_again_after_the_rule_is_lifted(self):
        self.rules("everyone")
        r = self.client.post("/api/projects/1/jobs", json={"model": "evo2", "sequence": ""})
        self.assertNotEqual(r.status_code, 403)


class PickerTests(Base):
    def ids(self, url, key=None):
        data = self.client.get(url).get_json()
        return [m["id"] for m in (data[key] if key else data)]

    def test_pickers_drop_blocked_models_and_put_preferred_first(self):
        self.login(MGR)
        self.assertIn("evo2", self.ids("/api/available_models"))
        self.rules("everyone", evo2="block")
        self.assertNotIn("evo2", self.ids("/api/available_models"))
        self.assertNotIn("evo2", self.ids("/api/notebooks/models", "platform_models"))
        self.login(ADMIN)
        self.assertIn("evo2", self.ids("/api/available_models"))

    def test_overview_says_why(self):
        self.rules("everyone", evo2="block")
        self.login(MGR)
        data = self.client.get("/api/models/readiness-summary").get_json()
        row = next(r for rows in data.values() if isinstance(rows, list) for r in rows
                   if isinstance(r, dict) and r.get("id") == "evo2")
        self.assertFalse(row["ready"])
        self.assertIn("lab administrator", row["not_ready_reason"])

    def test_copilot_sees_the_rules(self):
        from phonos_app.agent.model_runs import fleet_rows
        from phonos_app.agent.tools import ToolContext, list_models

        self.rules("everyone", evo2="block", openfold3="first")
        with app.app_context():
            ctx = ToolContext(db=get_db(), user_id=MGR, is_admin=False)
            listed = [m["id"] for m in list_models(ctx, {"source": "builtin"})["models"]]
            self.assertNotIn("evo2", listed)
            self.assertEqual(listed[0], "openfold3")
            rows = {r["model"]["id"]: r for r in fleet_rows(ctx)}
            self.assertFalse(rows["evo2"]["exec"]["ready"])
            self.assertIn("administrator", rows["evo2"]["exec"]["note"])


class AdminApiTests(Base):
    def test_only_admins(self):
        self.login(MGR)
        self.assertEqual(self.client.get("/api/admin/access").status_code, 403)
        self.assertEqual(self.client.put("/api/admin/access/groups/everyone", json={"default": "block"}).status_code, 403)
        self.assertEqual(self.client.post("/api/admin/access/groups", json={"name": "x"}).status_code, 403)
        self.assertEqual(self.client.get(f"/api/admin/access/check/{MGR}").status_code, 403)

    def test_group_lifecycle(self):
        self.login(ADMIN)
        data = self.client.get("/api/admin/access").get_json()
        self.assertEqual([g["id"] for g in data["groups"]], ["everyone", "role:scientist", "role:operator", "role:viewer"])
        keys = [m["key"] for m in data["models"]]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertIn("boltz2", keys)
        self.assertNotIn("type-9", keys)

        g = self.client.post("/api/admin/access/groups", json={"name": " Guest  lab "}).get_json()["group"]
        self.assertEqual(g["name"], "Guest lab")
        self.assertEqual(self.client.post("/api/admin/access/groups", json={"name": "guest LAB"}).status_code, 400)
        url = "/api/admin/access/groups/" + g["id"]
        r = self.client.put(url, json={"members": [OUTSIDER], "default": "block",
                                       "rules": {"esmfold": {"access": "allow", "order": "first"}, "evo2": {}}})
        self.assertEqual(r.get_json()["group"]["rules"], {"esmfold": {"access": "allow", "order": "first"}})
        check = self.client.get(f"/api/admin/access/check/{OUTSIDER}").get_json()["models"]
        self.assertTrue(check["esmfold"]["allowed"])
        self.assertEqual((check["evo2"]["allowed"], check["evo2"]["group"]), (False, "Guest lab"))
        self.assertGreaterEqual(self.row("SELECT COUNT(*) AS c FROM account_audit_log WHERE action LIKE 'model_access%%'")["c"], 2)

        self.assertEqual(self.client.delete(url).status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertTrue(self.may(OUTSIDER, "evo2"))

    def test_bad_input_changes_nothing(self):
        self.login(ADMIN)
        for body in ({"default": "maybe"}, {"rules": []}, {"rules": {"evo2": {"access": "deny"}}},
                     {"rules": {"evo2": {"order": "middle"}}}, {"rules": {"evo2": "block"}}):
            self.assertEqual(self.client.put("/api/admin/access/groups/everyone", json=body).status_code, 400, body)
        g = self.client.post("/api/admin/access/groups", json={"name": "G"}).get_json()["group"]
        self.assertEqual(self.client.put("/api/admin/access/groups/" + g["id"], json={"members": [999]}).status_code, 400)
        self.assertEqual(self.client.delete("/api/admin/access/groups/everyone").status_code, 400)
        self.assertTrue(self.may(MGR, "evo2"))

    def test_deleted_account_leaves_its_groups(self):
        gid = self.new_group("G", [VIEWER, OUTSIDER], evo2="block")
        with app.app_context():
            db = get_db()
            acl.forget_user(db, OUTSIDER)
            self.assertEqual(acl.load_policy(db)[gid]["members"], [VIEWER])
