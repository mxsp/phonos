"""FyreFly Cloud GPU: API keys, the relay's public gateway and LAN-only admin, and the client connection/deploy.

    .venv/bin/python -m pytest tests/test_fyrefly_cloud.py -q
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import cloud_pool as cp  # noqa: E402
from phonos_app.helpers import fyrefly_cloud_client as fcc  # noqa: E402
from phonos_app.helpers import fyrefly_keys as fk  # noqa: E402
from phonos_app.helpers import model_deploy as dep  # noqa: E402
from tests.test_cloud_pool import _reset_pool  # noqa: E402
from tests.test_cloud_workers import capp  # noqa: E402,F401
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401
from tests.test_remote_workers import app, data_dir  # noqa: E402,F401


@pytest.fixture()
def fapp(capp):  # noqa: F811
    from phonos_app.helpers.database import get_db
    from phonos_app.helpers.lab_accounts import set_lab_setting

    def clear():
        with capp.app_context():
            db = get_db()
            for k, v in ((fk.KEYS_KEY, "{}"), (fcc.SETTINGS_KEY, "{}"), ("model_deployments", "{}")):
                set_lab_setting(db, k, v)
            db.commit()
    clear()
    _reset_pool(capp)
    yield capp
    for mid in list(fcc._FWD):  # noqa: SLF001
        fcc._stop_forwarder(mid)  # noqa: SLF001
    clear()
    _reset_pool(capp)


def _db():
    from phonos_app.helpers.database import get_db

    return get_db()


def test_keys_lifecycle(fapp):
    with fapp.app_context():
        db = _db()
        token, rec = fk.create_key(db, "Lab Müller", 25)
        assert token.startswith(f"ffc_{rec['id']}_") and "hash" in rec and token not in str(fk.keys(db))
        assert fk.verify(db, "Bearer " + token)["id"] == rec["id"]
        flipped = token[:-1] + ("A" if token[-1] != "A" else "B")
        for bad in ("", "Bearer nope", "Bearer ffc_00000000_" + "x" * 40, "Bearer " + flipped):
            with pytest.raises(fk.KeyError_):
                fk.verify(db, bad)
        fk.charge(db, rec["id"], 30)
        with pytest.raises(fk.KeyError_, match="budget"):
            fk.check_budget(fk.verify(db, token))
        fk.update_budget(db, rec["id"], 50)
        fk.check_budget(fk.verify(db, token))
        fk.revoke_key(db, rec["id"])
        with pytest.raises(fk.KeyError_, match="revoked"):
            fk.verify(db, token)
        with pytest.raises(ValueError):
            fk.create_key(db, "", 5)
        with pytest.raises(ValueError):
            fk.create_key(db, "x", 0)


def test_gateway_needs_a_key_and_reports_states(fapp, monkeypatch):
    anon = _client(fapp, None)
    assert anon.get("/api/cloud/v1/hello").get_json()["service"] == "fyrefly-cloud"
    assert anon.get("/api/cloud/v1/account").status_code == 401
    with fapp.app_context():
        token, rec = fk.create_key(_db(), "test", 10, allowed_models=["proteinmpnn"])
    h = {"Authorization": "Bearer " + token}
    acc = anon.get("/api/cloud/v1/account", headers=h).get_json()
    assert acc["key"]["name"] == "test" and "hash" not in acc["key"]
    # pool off → 503
    assert anon.post("/api/cloud/v1/models/proteinmpnn/warm", headers=h).status_code == 503
    with fapp.app_context():
        cp.save_settings(_db(), {"enabled": True})
    assert anon.post("/api/cloud/v1/models/esm2/warm", headers=h).status_code == 403  # not allowed for this key
    r = anon.post("/api/cloud/v1/models/proteinmpnn/warm", headers=h)
    assert r.status_code == 200 and r.get_json()["state"] == "starting"
    run = anon.post("/api/cloud/v1/run/proteinmpnn/biology/ipd/proteinmpnn/predict", headers=h, json={})
    assert run.status_code == 503 and run.headers["Retry-After"] == "10"
    assert anon.post("/api/cloud/v1/run/proteinmpnn/../../etc", headers=h).status_code in (400, 404)


def test_admin_is_lan_only(fapp):
    admin = _client(fapp, 1)
    assert admin.get("/api/admin/fyrefly-cloud", environ_base={"REMOTE_ADDR": "192.168.178.24"}).status_code == 200
    assert admin.get("/api/admin/fyrefly-cloud", environ_base={"REMOTE_ADDR": "203.0.113.9"}).status_code == 403
    # through the Cloudflare tunnel the socket address is loopback: the CF header still marks it public
    assert admin.get("/api/admin/fyrefly-cloud", headers={"CF-Connecting-IP": "203.0.113.9"},
                     environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code == 403
    assert admin.get("/api/admin/fyrefly-cloud", headers={"X-Forwarded-For": "8.8.8.8"},
                     environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code == 403
    assert _client(fapp, 2).get("/api/admin/fyrefly-cloud").status_code == 403
    r = admin.post("/api/admin/fyrefly-cloud/keys", json={"name": "Lab A", "budget_usd": 15},
                   environ_base={"REMOTE_ADDR": "192.168.178.24"}).get_json()
    assert r["key"].startswith("ffc_") and r["record"]["status"] == "active"
    listed = admin.get("/api/admin/fyrefly-cloud", environ_base={"REMOTE_ADDR": "127.0.0.1"}).get_json()
    assert r["key"] not in str(listed) and listed["keys"][0]["prefix"].endswith("_…")
    assert admin.post("/api/admin/fyrefly-cloud/keys", json={"name": "x", "budget_usd": 5},
                      headers={"CF-Ray": "abc"}).status_code == 403


def test_client_connect_deploy_and_remove(fapp, monkeypatch):
    calls = []

    def fake_call(url, key, path, method="GET", timeout=20):
        calls.append((url, path, method))
        if path.endswith("/account"):
            return {"status": "success", "key": {"name": "Lab A", "budget_usd": 20, "spent_usd": 1.5},
                    "pool": True, "max_price_per_hour": 3.0}
        return {"status": "success", "state": "starting", "stage": "renting a GPU"}

    monkeypatch.setattr(fcc, "_call", fake_call)
    admin = _client(fapp, 1)
    bad = admin.put("/api/admin/fyrefly-cloud/connection", json={"url": "https://cloud.fyreflysystems.de", "key": "nope"})
    assert bad.status_code == 400
    key = "ffc_0123abcd_" + "k" * 43
    ok = admin.put("/api/admin/fyrefly-cloud/connection", json={"url": "https://cloud.fyreflysystems.de", "key": key}).get_json()
    assert ok["connected"] and ok["account"]["name"] == "Lab A" and key not in str(ok)
    with fapp.app_context():
        assert fcc._key(_db()) == key  # noqa: SLF001 - sealed when Phonos has a data-encryption key, else plain
        lib_targets = [t["id"] for t in [fcc.virtual_target(_db())] if t]
    assert lib_targets == ["fyrefly-cloud"]
    with fapp.app_context():
        jid = dep.start_deploy(fapp, _db(), "proteinmpnn", "fyrefly-cloud", expose_lan=False, use_gpu=None, port=None,
                               actor_id=1)
        d = dep.list_deployments(_db())["proteinmpnn"]
    assert dep.get_job(jid)["state"] == "done" and d["target"] == "fyrefly-cloud" and d["url"].startswith("http://127.0.0.1:")
    assert ("https://cloud.fyreflysystems.de", "/api/cloud/v1/models/proteinmpnn/warm", "POST") in calls
    from phonos_app.helpers import model_location as ml
    assert ml.resolve_custom_run_location(d["url"])["label"] == "FyreFly Cloud GPU"
    with fapp.app_context():
        assert "Removed from FyreFly Cloud" in dep.container_action(_db(), "proteinmpnn", "remove")
        assert "proteinmpnn" not in dep.list_deployments(_db())
