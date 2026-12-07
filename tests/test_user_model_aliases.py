"""Tests for user/custom model alias resolution across helpers and API routes."""
import json
import os
import tempfile
from unittest.mock import patch

import pytest

os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.custom_endpoint_runner import ensure_byom_schema  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.helpers.lab_accounts import set_lab_setting  # noqa: E402
from phonos_app.helpers.models import (  # noqa: E402
    build_user_model_alias_map,
    get_supported_model_name,
    parse_user_model_id,
    resolve_model_identity,
    resolve_user_model_id,
)


@pytest.fixture()
def alias_env():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    with app.app_context():
        init_db()
        db = get_db()
        ensure_byom_schema(db)
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES ('alice', 'alice', 'free', 100, 1, 10000000, 0)"
        )
        db.commit()
        alice_id = db.execute("SELECT id FROM users WHERE username = 'alice'").fetchone()["id"]
        db.execute(
            "INSERT INTO projects (name, description, creator_id, project_type, is_private, is_archived, vote_score) "
            "VALUES ('Fold Project', 'desc', %s, 'public', 0, 0, 0)",
            (alice_id,),
        )
        project_id = db.execute("SELECT id FROM projects WHERE name = 'Fold Project'").fetchone()["id"]
        db.execute(
            "INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, 'Project Manager')",
            (project_id, alice_id),
        )
        cur = db.execute(
            """
            INSERT INTO user_models (model_id, user_id, project_id, model_name, model_type,
                                     worker_endpoint_url, endpoint_mode, is_active, is_public, credit_cost, input_schema)
            VALUES ('OmFgAbCd12345678', %s, %s, 'OmegaFold (self-hosted)', 'custom',
                    'http://127.0.0.1:8128/biology/helixon/omegafold/predict',
                    'direct_http', 1, 1, 15, '[]')
            RETURNING id
            """,
            (alice_id, project_id),
        )
        row = cur.fetchone()
        um_id = row["id"] if hasattr(row, "keys") else row[0]
        set_lab_setting(db, "model_custom_ids", json.dumps({"omegafold": {"id": um_id, "owner": alice_id}}))
        db.commit()

    client = app.test_client()
    with client.session_transaction() as sess:
        sess.update(user_id=alice_id, username="alice", is_admin=True)

    yield {
        "client": client,
        "alice_id": alice_id,
        "project_id": project_id,
        "um_id": um_id,
        "slug": "OmFgAbCd12345678",
        "name": "OmegaFold (self-hosted)",
    }
    os.unlink(path)


def test_parse_user_model_id_variants():
    assert parse_user_model_id("user-model-1") == 1
    assert parse_user_model_id("user_model_42") == 42
    assert parse_user_model_id("custom-7") == 7
    assert parse_user_model_id("CUSTOM_9") == 9
    assert parse_user_model_id("USER-MODEL-12") == 12
    assert parse_user_model_id("type-9") is None
    assert parse_user_model_id("boltz2") is None
    assert parse_user_model_id("user-model-abc") is None
    assert parse_user_model_id("") is None
    assert parse_user_model_id(None) is None


def test_helper_alias_resolution(alias_env):
    um_id = alias_env["um_id"]
    slug = alias_env["slug"]
    expected_canonical = f"user-model-{um_id}"
    expected_name = alias_env["name"]

    with app.app_context():
        db = get_db()
        umap = build_user_model_alias_map(db)

        for alias in (
            f"user-model-{um_id}",
            f"user_model_{um_id}",
            f"custom-{um_id}",
            f"custom_{um_id}",
            f"USER-MODEL-{um_id}",
            slug,
            slug.lower(),
            "omegafold",
            "OmegaFold",
            expected_name.lower(),
        ):
            canonical, display = resolve_model_identity(alias, user_model_map=umap)
            assert canonical == expected_canonical, f"Failed canonical for {alias}: {canonical}"
            assert display == expected_name, f"Failed display for {alias}: {display}"
            assert get_supported_model_name(alias, user_model_map=umap) == expected_name
            assert resolve_user_model_id(db, alias, user_model_map=umap) == um_id

        # Numeric ids and strings also resolve via resolve_user_model_id
        assert resolve_user_model_id(db, um_id) == um_id
        assert resolve_user_model_id(db, str(um_id)) == um_id
        assert resolve_user_model_id(db, True) is None

        # Built-in aliases remain unaffected
        c_boltz, n_boltz = resolve_model_identity("boltz2", user_model_map=umap, short=True)
        assert c_boltz == "type-9"
        assert "boltz" in n_boltz.lower()

        # Deleted / unknown user-model-<id> falls back cleanly instead of leaking raw alias
        c_del, n_del = resolve_model_identity("user_model_999", user_model_map=umap)
        assert c_del == "user-model-999"
        assert n_del == "Custom Model #999"


def test_job_listing_and_detail_resolve_user_model_aliases(alias_env):
    client = alias_env["client"]
    alice_id = alias_env["alice_id"]
    project_id = alias_env["project_id"]
    um_id = alias_env["um_id"]
    slug = alias_env["slug"]
    expected_name = alias_env["name"]

    variants = [
        ("job-alias-1", f"user-model-{um_id}"),
        ("job-alias-2", f"user_model_{um_id}"),
        ("job-alias-3", f"custom-{um_id}"),
        ("job-alias-4", slug),
        ("job-alias-5", "omegafold"),
    ]
    with app.app_context():
        db = get_db()
        for jid, mval in variants:
            db.execute(
                "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status) "
                "VALUES (%s, %s, %s, %s, %s, 'completed')",
                (jid, project_id, alice_id, f"Run {jid}", mval),
            )
        db.commit()

    # /api/jobs/all
    resp_all = client.get("/api/jobs/all")
    assert resp_all.status_code == 200
    all_by_id = {j["job_id"]: j for j in resp_all.get_json()}
    for jid, _ in variants:
        assert all_by_id[jid]["model_name"] == expected_name

    # /api/projects/<id>/jobs
    resp_proj = client.get(f"/api/projects/{project_id}/jobs")
    assert resp_proj.status_code == 200
    proj_payload = resp_proj.get_json()
    proj_jobs = proj_payload["jobs"] if isinstance(proj_payload, dict) else proj_payload
    proj_by_id = {j["job_id"]: j for j in proj_jobs}
    for jid, _ in variants:
        assert proj_by_id[jid]["model_name"] == expected_name

    # /api/public_projects/<id>/jobs
    resp_pub = client.get(f"/api/public_projects/{project_id}/jobs")
    assert resp_pub.status_code == 200
    pub_by_id = {j["job_id"]: j for j in resp_pub.get_json().get("jobs", [])}
    for jid, _ in variants:
        assert pub_by_id[jid]["model_name"] == expected_name

    # /api/jobs/<job_id>
    for jid, _ in variants:
        resp_one = client.get(f"/api/jobs/{jid}")
        assert resp_one.status_code == 200
        assert resp_one.get_json()["model_name"] == expected_name


def test_analytics_usage_merges_user_model_aliases(alias_env):
    client = alias_env["client"]
    alice_id = alias_env["alice_id"]
    project_id = alias_env["project_id"]
    um_id = alias_env["um_id"]
    slug = alias_env["slug"]

    with app.app_context():
        db = get_db()
        for raw_alias in (f"user-model-{um_id}", f"user_model_{um_id}", slug, "omegafold"):
            db.execute(
                "INSERT INTO usage_analytics (user_id, project_id, event_type, credits_used, metadata) "
                "VALUES (%s, %s, 'job_completed', 0, %s)",
                (alice_id, project_id, json.dumps({"model": raw_alias})),
            )
        db.commit()

    resp = client.get("/api/analytics/usage?days=30")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    by_model = resp.get_json()["by_model"]
    omega_entries = [m for m in by_model if m["model"] == f"user-model-{um_id}"]
    assert len(omega_entries) == 1, f"Expected merged bucket, got {by_model}"
    assert omega_entries[0]["model_name"] == alias_env["name"]
    assert omega_entries[0]["job_count"] == 4


@pytest.mark.parametrize("stored_model", ["user_model_{id}", "{slug}", "omegafold"])
def test_retry_handles_user_model_aliases(alias_env, stored_model):
    client = alias_env["client"]
    alice_id = alias_env["alice_id"]
    project_id = alias_env["project_id"]
    um_id = alias_env["um_id"]
    slug = alias_env["slug"]
    model_val = stored_model.format(id=um_id, slug=slug)
    jid = f"retry-alias-{um_id}-{model_val}"

    with app.app_context():
        db = get_db()
        payload = json.dumps({"job_id": jid, "model_id": um_id, "input_data": {"sequence": "MKTAY"}})
        db.execute(
            "INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, message, job_data) "
            "VALUES (%s, %s, %s, 'Retry test', %s, 'failed', 'timeout', %s)",
            (jid, project_id, alice_id, model_val, payload.encode("utf-8")),
        )
        db.commit()

    dispatched = []
    with patch(
        "phonos_app.helpers.custom_endpoint_runner.execute_custom_model_job_async",
        side_effect=lambda **kw: dispatched.append(kw),
    ):
        resp = client.post(f"/api/jobs/{jid}/retry", json={})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert len(dispatched) == 1
    assert dispatched[0]["input_data"] == {"sequence": "MKTAY"}


@pytest.mark.parametrize("submit_alias", ["user-model-{id}", "user_model_{id}", "{slug}", "omegafold"])
def test_submit_user_model_job_accepts_aliases_and_canonicalizes(alias_env, submit_alias):
    client = alias_env["client"]
    project_id = alias_env["project_id"]
    um_id = alias_env["um_id"]
    slug = alias_env["slug"]
    alias_val = submit_alias.format(id=um_id, slug=slug)

    dispatched = []
    with patch(
        "phonos_app.helpers.custom_endpoint_runner.execute_custom_model_job_async",
        side_effect=lambda **kw: dispatched.append(kw),
    ):
        resp = client.post(
            "/api/user-models/submit-job",
            json={
                "model_id": alias_val,
                "job_name": f"Submit {alias_val}",
                "project_id": project_id,
                "input": {"sequence": "ACDEFG"},
            },
        )
    assert resp.status_code == 201, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]
    assert len(dispatched) == 1
    with app.app_context():
        db = get_db()
        row = db.execute("SELECT model FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
        assert row["model"] == f"user-model-{um_id}"


def test_lab_setting_write_keeps_the_callers_uncommitted_rows(alias_env):
    """ensure_lab_accounts_schema must not roll back writes made before it on the same connection.

    It remembers migrated connections by id(); a connection it has not seen used to re-run
    ALTER TABLE, fail on the existing column and roll back, discarding the caller's pending rows
    (which made this file fail at random, depending on whether CPython reused an address).
    """
    from phonos_app.helpers import lab_accounts

    with app.app_context():
        db = get_db()
        lab_accounts._SCHEMA_READY_CONNS.clear()  # a connection the helper has never seen
        db.execute(
            "INSERT INTO projects (name, description, creator_id, project_type, is_private, is_archived, vote_score) "
            "VALUES ('Pending Project', 'desc', %s, 'public', 0, 0, 0)",
            (alias_env["alice_id"],),
        )
        set_lab_setting(db, "some_setting", "1")
        db.commit()
        row = db.execute("SELECT id FROM projects WHERE name = 'Pending Project'").fetchone()
        assert row is not None
