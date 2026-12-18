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
        from phonos_app.routes import api_fyrefly_cloud as afc

        fcc._FWD_COMPUTE.clear()  # noqa: SLF001
        afc._CPU_STARTING.clear()  # noqa: SLF001
        with capp.app_context():
            db = get_db()
            for k, v in ((fk.KEYS_KEY, "{}"), (fcc.SETTINGS_KEY, "{}"), ("model_deployments", "{}"),
                         ("model_backends", "{}"), ("model_backends_status", "{}"), ("fyrefly_cloud_routes", "{}"),
                         ("fyrefly_cloud_offered", "{}"), ("model_ondemand", "{}")):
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
    sent = []
    monkeypatch.setattr(fcc, "relay_json", lambda db, path, method="GET", body=None, timeout=20: sent.append((path, method, body)) or {})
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
    assert ("https://cloud.fyreflysystems.de", "/api/cloud/v1/models/proteinmpnn/price", "GET") in calls
    assert ("/api/cloud/v1/models/proteinmpnn/warm", "POST", {"keep_minutes": 3}) in sent  # deployed: boots now, kept 3 min
    from phonos_app.helpers import model_location as ml
    assert ml.resolve_custom_run_location(d["url"])["label"] == "FyreFly Cloud GPU"
    with fapp.app_context():
        assert "Removed from FyreFly Cloud" in dep.container_action(_db(), "proteinmpnn", "remove")
        assert "proteinmpnn" not in dep.list_deployments(_db())


def test_start_on_submitted_job_rents_no_gpu_at_deploy(fapp, monkeypatch):
    """Owner 2026-12-13: Nebius booted although "Start: when a job is submitted" was selected."""
    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import ondemand
    from phonos_app.helpers.lab_accounts import set_lab_setting

    monkeypatch.setattr(fcc, "_call", lambda url, key, path, method="GET", timeout=20: (
        {"status": "success", "key": {"name": "Lab A"}, "pool": True} if path.endswith("/account")
        else {"status": "success", "gpu": "H100", "region": "eu-north1", "price_per_hour": 2.0}))
    sent = []
    monkeypatch.setattr(fcc, "relay_json", lambda db, path, method="GET", body=None, timeout=20: sent.append((path, method, body)) or {})
    admin = _client(fapp, 1)
    key = "ffc_0123abcd_" + "k" * 43
    assert admin.put("/api/admin/fyrefly-cloud/connection", json={"url": "https://cloud.fyreflysystems.de", "key": key}).get_json()["connected"]
    try:
        # The deploy dialog sends start="job": dynamic mode, no warm, an old hold is ended.
        r = admin.post("/api/admin/models/proteinmpnn/deploy", json={"target": "fyrefly-cloud", "start": "job"}).get_json()
        assert r["status"] == "success", r
        with fapp.app_context():
            assert br.settings(_db())["fyrefly"]["proteinmpnn"]["mode"] == "dynamic"
        assert not [x for x in sent if x[0].endswith("/warm")]
        assert ("/api/cloud/v1/models/proteinmpnn/hold", "DELETE", None) in sent
        assert "No GPU is started now" in " ".join(dep.get_job(r["job_id"])["log"])

        # A model left in "deployed" switches to dynamic once its start setting says "on a submitted job".
        sent.clear()
        with fapp.app_context():
            db = _db()
            br.set_fyrefly_mode(db, "proteinmpnn", "deployed", 30)
            ondemand.save_settings(db, {"models": {"proteinmpnn": {"target": "fyrefly-cloud", "idle_minutes": 2}}})
            assert br.settings(db)["fyrefly"]["proteinmpnn"]["mode"] == "dynamic"
            # ... and a later redeploy without an explicit choice follows that saved setting.
            dep.start_deploy(fapp, db, "proteinmpnn", "fyrefly-cloud", expose_lan=False, use_gpu=None, port=None, actor_id=1)
            assert br.settings(db)["fyrefly"]["proteinmpnn"]["mode"] == "dynamic"
        assert ("/api/cloud/v1/models/proteinmpnn/hold", "DELETE", None) in sent
        assert not [x for x in sent if x[0].endswith("/warm")]
    finally:
        with fapp.app_context():
            set_lab_setting(_db(), ondemand.SETTINGS_KEY, "{}")
            _db().commit()


def test_deploy_route_reports_relay_refusal_instead_of_500(fapp, monkeypatch):
    """A relay 4xx (e.g. model allowed_models allowlist) is shown to the admin, not hidden as HTTP 500."""
    admin = _client(fapp, 1)

    def refuse(*a, **k):
        raise fcc.RelayError("This model is not enabled on this FyreFly Cloud relay.", 404)

    monkeypatch.setattr(dep, "start_deploy", refuse)
    r = admin.post("/api/admin/models/diffdock/deploy", json={"target": "fyrefly-cloud"})
    assert r.status_code == 400, r.get_data(as_text=True)
    assert r.get_json()["message"] == "This model is not enabled on this FyreFly Cloud relay."

    def unreachable(*a, **k):
        raise fcc.RelayError("FyreFly Cloud is not reachable: timed out", 0)

    monkeypatch.setattr(dep, "start_deploy", unreachable)
    r = admin.post("/api/admin/models/diffdock/deploy", json={"target": "fyrefly-cloud"})
    assert r.status_code == 502
    assert "not reachable" in r.get_json()["message"]


def test_long_calls_answer_202_and_the_result_is_fetched_later(fapp, monkeypatch):
    import threading
    import time as _time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from phonos_app.routes import api_fyrefly_cloud as gw

    class Slow(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            _time.sleep(0.6)
            body = b'{"pdb": "ATOM"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/biology/ipd/proteinmpnn/predict"
    monkeypatch.setattr(gw, "WAIT_S", 0.1)
    monkeypatch.setattr(cp, "request_model", lambda db, mid, *a: {"state": "ready", "url": url,
                                                              "vm": {"price_per_hour": 1.67}})
    with fapp.app_context():
        cp.save_settings(_db(), {"enabled": True})
        token, rec = fk.create_key(_db(), "slow", 10)
        other, _ = fk.create_key(_db(), "other", 10)
    anon = _client(fapp, None)
    h = {"Authorization": "Bearer " + token}
    try:
        first = anon.post("/api/cloud/v1/run/proteinmpnn/biology/ipd/proteinmpnn/predict", headers=h, json={"seq": "M"})
        assert first.status_code == 202 and first.headers["X-FFC-Request-Id"]
        rid = first.headers["X-FFC-Request-Id"]
        assert anon.get(f"/api/cloud/v1/result/{rid}", headers={"Authorization": "Bearer " + other}).status_code == 404
        for _ in range(30):
            res = anon.get(f"/api/cloud/v1/result/{rid}", headers=h)
            if res.status_code != 202:
                break
        assert res.status_code == 200 and res.get_json() == {"pdb": "ATOM"}
        assert anon.get(f"/api/cloud/v1/result/{rid}", headers=h).status_code == 404  # handed out once
        with fapp.app_context():
            assert fk.keys(_db())[rec["id"]]["requests"] == 1 and fk.keys(_db())[rec["id"]]["spent_usd"] > 0
    finally:
        srv.shutdown()


def test_result_poll_is_retried_after_a_network_hiccup(monkeypatch):
    """2026-12-12: one dropped result poll failed a 7-minute CellGemma job (502) although the answer came 54 s later."""
    import urllib.error

    calls = []

    class Ok:
        status = 200
        headers = {}

    def flaky(req, timeout=0):
        calls.append(req.full_url)
        if len(calls) < 3:
            raise urllib.error.URLError(ConnectionResetError("reset by peer"))
        return Ok()
    monkeypatch.setattr(fcc.urllib.request, "urlopen", flaky)
    monkeypatch.setattr(fcc.time, "sleep", lambda s: None)
    r = fcc._fetch_result({"url": "https://relay.test", "key": "ffc_x"}, "rid1")  # noqa: SLF001
    assert r.status == 200 and len(calls) == 3 and calls[0].endswith("/api/cloud/v1/result/rid1")

    def gone(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 404, "gone", {}, None)
    monkeypatch.setattr(fcc.urllib.request, "urlopen", gone)
    with pytest.raises(urllib.error.HTTPError):
        fcc._fetch_result({"url": "https://relay.test", "key": "ffc_x"}, "rid1")  # noqa: SLF001


def test_client_health_states_and_console(fapp, monkeypatch):
    """The console shows only for a valid key: disconnected / valid / invalid (401) / unreachable are told apart."""
    key = "ffc_0123abcd_" + "k" * 43
    answers = {"mode": "valid"}

    def fake_call(url, k, path, method="GET", timeout=20):
        if answers["mode"] == "invalid":
            raise fcc.RelayError("This API key was revoked.", 401)
        if answers["mode"] == "down":
            raise fcc.RelayError("FyreFly Cloud is not reachable: timed out", 0)
        if path.endswith("/account"):
            return {"status": "success", "key": {"name": "Lab A", "budget_usd": 20, "spent_usd": 1.5},
                    "account": {"name": "Lab A GmbH", "monthly_budget_usd": 50, "month_spent_usd": 7.25},
                    "pool": True, "max_price_per_hour": 3.0, "idle_minutes": 3}
        if "/usage" in path:
            return {"status": "success", "total": {"requests": 2, "gpu_seconds": 90, "cost_usd": 0.5},
                    "groups": [{"day": "2026-12-13", "requests": 2, "gpu_seconds": 90, "cost_usd": 0.5}]}
        if path.endswith("/models"):
            return {"status": "success", "models": [{"id": "boltz2", "name": "Boltz-2", "state": "cold", "min_vram_gb": 16}]}
        if "/requests" in path:
            return {"status": "success", "requests": []}
        return {"status": "success"}

    monkeypatch.setattr(fcc, "_call", fake_call)
    with fapp.app_context():
        db = _db()
        assert fcc.health(db)["state"] == "disconnected"
        assert fcc.health(db)["presets"]["foundation"] == "https://stream.fyreflysystems.de"
        fcc.connect(db, "https://192.168.178.38:8448", key)
        h = fcc.health(db)
        assert h["state"] == "valid" and h["account"]["month_spent_usd"] == 7.25 and h["pool"] is True
        assert fcc.public_status(db)["account"]["spent_usd"] == 7.25  # the card's figures follow the relay, not the connect time
        data = fcc.console_data(db, "2026-12")
        assert data["health"]["state"] == "valid" and not data["errors"]
        assert data["models"]["models"][0]["id"] == "boltz2" and data["days"]["total"]["cost_usd"] == 0.5
        answers["mode"] = "invalid"
        assert fcc.health(db)["state"] == "invalid" and key not in str(fcc.health(db))
        assert fcc.console_data(db, "2026-12").keys() >= {"health"} and "models" not in fcc.console_data(db, "2026-12")
        answers["mode"] = "down"
        assert fcc.health(db)["state"] == "unreachable"
    admin = _client(fapp, 1)
    assert admin.get("/api/admin/fyrefly-cloud/connection/health").get_json()["state"] == "unreachable"
    assert admin.get("/api/admin/fyrefly-cloud/connection/console?month=nope").status_code == 400
    assert admin.get("/api/admin/fyrefly-cloud/connection/price/..%2Fx").status_code in (400, 404)


# --------------------------------------------------------------------------- client-side FyreFly models
def test_the_default_keep_time_is_three_minutes(fapp):
    """Owner 2026-12-13: every FyreFly Cloud off switch defaults to 3 minutes of idle."""
    from phonos_app.helpers import backend_router as br
    with fapp.app_context():
        db = _db()
        assert br.settings(db)["default_keep_minutes"] == br.DEFAULT_KEEP_MINUTES == 3
        assert br.keep_minutes(db, "boltz2") == 3
        br.save_settings(db, {"default_keep_minutes": 12})
        assert br.keep_minutes(db, "boltz2") == 12


def test_a_fyrefly_model_is_selectable_before_its_first_job(fapp):
    """A model FyreFly boots on the first job must be a normal card while nothing runs yet."""
    import json
    import time

    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers.lab_accounts import set_lab_setting
    with fapp.app_context():
        db = _db()
        set_lab_setting(db, fcc.SETTINGS_KEY, json.dumps({"url": "https://relay.example", "key": "ffc_test"}))
        set_lab_setting(db, br.OFFERED_KEY, json.dumps({"at": time.time(), "ids": ["cellgemma", "boltz2"]}))
        set_lab_setting(db, br.ROUTES_KEY, json.dumps({"cellgemma": 47108}))
        br.save_settings(db, {"fyrefly": {"boltz2": {"mode": "dynamic"}}})
        models = [{"id": "cellgemma", "available": False, "is_active": False, "greyed_out": True},
                  {"id": "boltz2", "available": False, "is_active": False},
                  {"id": "genmol", "available": False, "is_active": False}]
        out = br.mark_available(db, models)
        assert out[0]["available"] and out[0]["is_active"] and not out[0]["greyed_out"]
        assert out[0]["fyrefly"]["mode"] == "dynamic" and out[0]["fyrefly"]["keep_minutes"] == 3
        assert out[1]["available"] and out[1]["is_active"]
        assert out[2]["available"] is False  # not offered by the relay, not configured: stays as it was
        assert br.cloud_ready(db, "cellgemma") is True   # forwarder route the relay offers
        assert br.cloud_ready(db, "boltz2") is True      # explicit dynamic mode
        assert br.cloud_ready(db, "genmol") is False


def test_cellgemma_is_not_hidden_while_fyrefly_can_boot_its_gpu(fapp, monkeypatch):
    from phonos_app.routes import api_cellgemma as cg
    from phonos_app.helpers import backend_router as br

    monkeypatch.setattr(cg, "endpoint_url", lambda db: "http://127.0.0.1:47108/biology/google/cellgemma/predict")
    monkeypatch.setattr(cg, "server_status", lambda url: {"state": "unreachable"})
    with fapp.app_context():
        db = _db()
        listed = [{"id": "cellgemma"}, {"id": "boltz2"}]
        assert cg.hide_unless_running(db, listed) == [{"id": "boltz2"}]  # nothing running anywhere
        monkeypatch.setattr(br, "cloud_ready", lambda db, mid: mid == "cellgemma")
        assert cg.hide_unless_running(db, listed) == listed  # a GPU boots on the first job


def test_every_offered_model_boots_on_its_first_job(fapp):
    """Owner 2026-12-13: nothing in the Advanced job list may need a manual deploy first."""
    import json
    import time

    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers.lab_accounts import set_lab_setting
    with fapp.app_context():
        db = _db()
        set_lab_setting(db, fcc.SETTINGS_KEY, json.dumps({"url": "https://relay.example", "key": "ffc_test"}))
        set_lab_setting(db, br.OFFERED_KEY,
                        json.dumps({"at": time.time(), "ids": ["boltz2", "cellgemma", "chai1", "gnina"]}))
        br.save_settings(db, {"choice": {"gnina": "local"},
                              "fyrefly": {"cellgemma": {"mode": "deployed", "keep_minutes": 10}}})
        changed = br.boot_on_job(db)
        state = br.settings(db)
    assert set(changed) == {"boltz2", "chai1"}
    assert state["fyrefly"]["boltz2"]["mode"] == "dynamic"
    assert state["fyrefly"]["cellgemma"] == {"mode": "deployed", "keep_minutes": 10}  # explicit mode kept
    assert "gnina" not in state["fyrefly"]                                           # pinned backend kept
    with fapp.app_context():
        assert br.boot_on_job(_db()) == []                       # idempotent
        br.save_settings(_db(), {"auto_dynamic": False})
        br.save_settings(_db(), {"fyrefly": {"chai1": None}})
        assert br.boot_on_job(_db()) == []                       # policy off
        assert br.settings(_db())["auto_dynamic"] is False


def test_library_models_become_public_job_cards(fapp, monkeypatch):
    """GNINA/P2Rank/Chai-1/… are usable from Advanced without a manual deploy: one public card each."""
    import json
    import time

    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import library_cards as lc
    from phonos_app.helpers import model_deploy as dep
    from phonos_app.helpers.lab_accounts import set_lab_setting
    made = []
    with fapp.app_context():
        db = _db()
        set_lab_setting(db, fcc.SETTINGS_KEY, json.dumps({"url": "https://relay.example", "key": "ffc_test"}))
        set_lab_setting(db, br.OFFERED_KEY, json.dumps({"at": time.time(), "ids": ["gnina", "p2rank", "chai1"]}))
        monkeypatch.setattr(lc, "_route_url",
                            lambda db, mid: f"http://127.0.0.1:4710{len(mid)}/biology/x/{mid}" if mid != "chai1" else None)
        monkeypatch.setattr(dep, "_register_custom_model",
                            lambda db, model, url, actor, label="self-hosted":
                            made.append((model["id"], url, label)) or 1)
        cards = lc.sync(db, force=True)
    assert set(cards) == {"gnina", "p2rank"}          # chai1 had no forwarder yet: no dead card
    assert {mid for mid, _url, _label in made} == {"gnina", "p2rank"}
    assert all(label == "FyreFly Cloud GPU" for _mid, _url, label in made)
    assert lc.CARD_MODELS["gnina"].startswith("Docking")


def test_without_a_relay_there_are_no_library_cards(fapp):
    from phonos_app.helpers import library_cards as lc
    with fapp.app_context():
        assert lc.sync(_db(), force=True) == []


def test_omegafold_and_alphafold2_on_fyrefly_gpu_are_not_self_hosted(fapp):
    """OmegaFold and AlphaFold2 running on FyreFly Cloud GPU must be labeled FyreFly Cloud GPU, not self-hosted."""
    import json

    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import model_catalog as mc
    from phonos_app.helpers import model_deploy as dep
    from phonos_app.helpers.lab_accounts import set_lab_setting
    from phonos_app.helpers.user_models import get_user_models

    with fapp.app_context():
        db = _db()
        set_lab_setting(db, fcc.SETTINGS_KEY, json.dumps({"url": "https://relay.example", "key": "ffc_test"}))
        set_lab_setting(db, br.ROUTES_KEY, json.dumps({"omegafold": 47121, "esm2": 47122}))
        db.commit()

        omega = mc.CATALOG_BY_ID.get("omegafold")
        esm2 = mc.CATALOG_BY_ID.get("esm2")
        assert omega and esm2

        # Simulate legacy rows that were previously registered with the default "self-hosted" label
        omega_url = "http://127.0.0.1:47121" + (omega.get("infer_path") or "/predict")
        esm2_url = "http://127.0.0.1:47122" + (esm2.get("infer_path") or "/predict")
        dep._register_custom_model(db, omega, omega_url, actor_id=1, label="self-hosted")
        dep._register_custom_model(db, esm2, esm2_url, actor_id=1, label="self-hosted")

        # Syncing schemas + listing user models must auto-heal stale "(self-hosted)" labels
        models = get_user_models(user_id=1, include_public=True)
        by_lib = {m.get("library_id"): m for m in models if m.get("library_id")}

        for mid in ("omegafold", "esm2"):
            assert mid in by_lib
            row = by_lib[mid]
            assert "(self-hosted)" not in row["model_name"].lower(), (row["model_name"], row["worker_endpoint_url"], row["runs_on"])
            assert "(FyreFly Cloud GPU)" in row["model_name"]
            assert row["runs_on"]["label"] == "FyreFly Cloud GPU"
            assert row["runs_on"]["kind"] == "cloud"
            assert row["is_library_managed"] is True

        # Verify the underlying user_models DB rows themselves were healed (not only in read)
        db_names = {
            r["id"]: r["model_name"]
            for r in db.execute("SELECT id, model_name FROM user_models").fetchall()
        }
        assert "(FyreFly Cloud GPU)" in db_names[by_lib["omegafold"]["id"]]
        assert "(FyreFly Cloud GPU)" in db_names[by_lib["esm2"]["id"]]

        # Re-registering via _register_custom_model with label="FyreFly Cloud GPU" preserves the label
        dep._register_custom_model(db, omega, omega_url, actor_id=1, label="FyreFly Cloud GPU")
        refreshed = [m for m in get_user_models(user_id=1, include_public=True) if m.get("library_id") == "omegafold"]
        assert len(refreshed) == 1
        assert "(FyreFly Cloud GPU)" in refreshed[0]["model_name"]
        assert "(self-hosted)" not in refreshed[0]["model_name"].lower()


def test_agent_model_catalog_separates_hosted_models_from_custom_models(fapp):
    """Hosted FyreFly GPU / library models carry is_library_managed=True so Pandora shows them as normal cards."""
    import json

    from phonos_app.agent import model_tools as mt
    from phonos_app.agent.tools import ToolContext
    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import model_catalog as mc
    from phonos_app.helpers import model_deploy as dep
    from phonos_app.helpers.lab_accounts import set_lab_setting
    from phonos_app.helpers.user_models import create_user_model

    with fapp.app_context():
        db = _db()
        set_lab_setting(db, fcc.SETTINGS_KEY, json.dumps({"url": "https://relay.example", "key": "ffc_test"}))
        set_lab_setting(db, br.ROUTES_KEY, json.dumps({"omegafold": 47125}))
        db.commit()

        omega = mc.CATALOG_BY_ID["omegafold"]
        dep._register_custom_model(
            db, omega, "http://127.0.0.1:47125" + (omega.get("infer_path") or "/predict"),
            actor_id=1, label="FyreFly Cloud GPU",
        )
        create_user_model(
            user_id=1, model_name="My Lab Custom Scorer",
            model_description="Private lab model",
            endpoint_mode="direct_http", worker_endpoint_url="https://lab.example/score",
            input_schema=[{"name": "sequence", "type": "text", "required": True}],
            is_public=True,
        )

        ctx = ToolContext(db=db, user_id=1, is_admin=True)
        rows = mt.accessible_custom_models(ctx, include_inactive=True)
        by_name = {r["model_name"]: r for r in rows}

        omega_row = next(r for r in rows if "OmegaFold" in r["model_name"])
        assert omega_row["is_library_managed"] is True
        assert omega_row["runs_on"]["label"] == "FyreFly Cloud GPU"
        assert "(self-hosted)" not in omega_row["model_name"].lower()

        byom_row = by_name["My Lab Custom Scorer"]
        assert byom_row["is_library_managed"] is False


def test_gpu_cpu_gate_router_and_allowlist(fapp, monkeypatch):
    """Gate routes CPU-designated models to cpu_target_id ($0/h, no Nebius) and enforces allowed_models."""
    with fapp.app_context():
        db = _db()
        token, _rec = fk.create_key(db, "Router test", 50)
        cp.save_settings(db, {
            "enabled": True,
            "cpu_target_id": "w-11223344",
            "cpu_models": ["admet-ai", "p2rank"],
            "cpu_idle_minutes": 10,
            "allowed_models": ["admet-ai", "p2rank", "boltz2"],
            "min_compute_capability": 10.0,
        })
        assert cp.is_cpu_model(db, "admet-ai") is True
        assert cp.is_cpu_model(db, "boltz2") is False
        # Unallowed model rejected
        assert cp.eligible(db, "esm2")["ok"] is False
        # CPU model bypasses strict GPU platform checks (even with empty/high min_cc)
        cp.save_settings(db, {"min_compute_capability": 20.0})
        assert cp.eligible(db, "admet-ai")["ok"] is True
        assert cp.eligible(db, "boltz2")["ok"] is False
        cp.save_settings(db, {"min_compute_capability": 9.0})
        eligible = cp.eligible_models(db)
        assert set(eligible) == {"admet-ai", "boltz2", "p2rank"}

    hdr = {"Authorization": f"Bearer {token}"}
    c = fapp.test_client()
    r_models = c.get("/api/cloud/v1/models", headers=hdr)
    assert r_models.status_code == 200
    by_id = {m["id"]: m for m in r_models.get_json()["models"]}
    assert set(by_id) == {"admet-ai", "p2rank", "boltz2"}
    assert by_id["admet-ai"]["compute"] == "cpu"
    assert by_id["admet-ai"]["label"] == "FyreFly Cloud CPU"
    assert by_id["admet-ai"]["price_per_hour"] == 0.0
    assert by_id["admet-ai"]["min_vram_gb"] == 0
    assert by_id["boltz2"]["compute"] == "gpu"
    assert by_id["boltz2"]["label"] == "FyreFly Cloud GPU"

    r_price = c.get("/api/cloud/v1/models/admet-ai/price", headers=hdr)
    assert r_price.status_code == 200
    pd = r_price.get_json()
    assert pd["compute"] == "cpu" and pd["price_per_hour"] == 0.0 and pd["gpu"] == "CPU" and pd["region"] == "fyrefly-cpu"

    # Calling a CPU model must NOT touch cp.request_model (Nebius GPU pool)
    gpu_calls = []
    monkeypatch.setattr(cp, "request_model", lambda *a, **kw: gpu_calls.append((a, kw)) or {"state": "error"})
    r_run = c.post("/api/cloud/v1/run/admet-ai/biology/swansonk14/admet-ai/predict",
                   json={"smiles": "CCO"}, headers=hdr)
    assert r_run.status_code == 503
    assert r_run.headers.get("Retry-After") == "3"
    rj = r_run.get_json()
    assert rj["status"] == "starting" and rj["compute"] == "cpu"
    assert gpu_calls == []

    # Health probe returns FyreFly Cloud CPU detail without touching GPU pool
    r_probe = c.get("/api/cloud/v1/run/admet-ai/v1/health/ready", headers=hdr)
    assert r_probe.status_code == 503
    assert "FyreFly Cloud CPU" in r_probe.get_json()["progress"]["detail"]
    assert gpu_calls == []

    # Hold on CPU is a benign no-op without setting a GPU hold
    monkeypatch.setattr(cp, "set_hold", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("GPU hold called")))
    assert c.put("/api/cloud/v1/models/admet-ai/hold", json={"keep_minutes": 15}, headers=hdr).status_code == 200
    assert c.delete("/api/cloud/v1/models/admet-ai/hold", headers=hdr).status_code == 200

    # Unallowed model returns 404 on price and 409 on run
    assert c.get("/api/cloud/v1/models/esm2/price", headers=hdr).status_code == 404


def test_cpu_location_label_and_library_cards_deactivation(fapp, monkeypatch):
    """CPU-routed forwarders resolve to FyreFly Cloud CPU; unoffered FyreFly cards are deactivated."""
    import json
    import time

    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import library_cards as lc
    from phonos_app.helpers import model_catalog as mc
    from phonos_app.helpers import model_location as ml
    from phonos_app.helpers import ondemand
    from phonos_app.helpers.lab_accounts import set_lab_setting

    with fapp.app_context():
        db = _db()
        set_lab_setting(db, fcc.SETTINGS_KEY, json.dumps({"url": "https://relay.example", "key": "ffc_test"}))
        set_lab_setting(db, br.ROUTES_KEY, json.dumps({"admet-ai": 47201, "omegafold": 47202, "gnina": 47203}))
        set_lab_setting(db, br.OFFERED_KEY, json.dumps({
            "at": time.time(),
            "ids": ["admet-ai", "omegafold"],
            "compute": {"admet-ai": "cpu", "omegafold": "gpu"},
        }))
        # Seed a stale active GNINA FyreFly card (no longer offered)
        dep._register_custom_model(
            db, mc.CATALOG_BY_ID["gnina"], "http://127.0.0.1:47203/biology/gnina/dock",
            actor_id=1, label="FyreFly Cloud GPU",
        )
        db.commit()

        loc_cpu = ml.resolve_custom_run_location("http://127.0.0.1:47201/biology/swansonk14/admet-ai/predict", "direct_http")
        loc_gpu = ml.resolve_custom_run_location("http://127.0.0.1:47202/biology/helixon/omegafold/predict", "direct_http")
        assert loc_cpu["label"] == "FyreFly Cloud CPU" and loc_cpu["compute"] == "cpu" and loc_cpu["kind"] == "cloud"
        assert loc_gpu["label"] == "FyreFly Cloud GPU" and loc_gpu["kind"] == "cloud"

        monkeypatch.setattr(lc, "_route_url", lambda _db, mid: f"http://127.0.0.1:47201/x" if mid == "admet-ai" else (
            "http://127.0.0.1:47202/x" if mid == "omegafold" else None))
        done = lc.sync(db, force=True)
        assert set(done) == {"admet-ai", "omegafold"}

        rows = {r["model_name"]: r["is_active"] for r in db.execute("SELECT model_name, is_active FROM user_models").fetchall()}
        assert rows.get("ADMET-AI (FyreFly Cloud CPU)") == 1
        assert rows.get("OmegaFold (FyreFly Cloud GPU)") == 1
        assert rows.get("GNINA (FyreFly Cloud GPU)") == 0

        # ondemand preserves use_gpu=False
        ondemand.save_settings(db, {"models": {"admet-ai": {"target": "local", "idle_minutes": 10, "deploy_if_missing": True, "use_gpu": False}}})
        assert ondemand.settings(db)["models"]["admet-ai"]["use_gpu"] is False
