"""FyreFly Cloud task 57: ledger and overhead sharing, markup, keys v2 (accounts, scopes, monthly budgets, rotation,
networks, rate limit, migration), API v1 (error codes, cost headers, usage, requests, idempotency, price), the pool's
bookings and monthly cap, the LAN console API, and the client's per-user costs and limits.

    .venv/bin/python -m pytest tests/test_ffc_costs.py -q
"""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import cloud_pool as cp  # noqa: E402
from phonos_app.helpers import ffc_ledger as led  # noqa: E402
from phonos_app.helpers import fyrefly_cloud_client as fcc  # noqa: E402
from phonos_app.helpers import fyrefly_keys as fk  # noqa: E402
from tests.test_cloud_pool import (_finish_deploy, _ready_vm, _tick, clear_ledger, pool)  # noqa: E402,F401
from tests.test_cloud_workers import capp  # noqa: E402,F401
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401
from tests.test_fyrefly_cloud import fapp  # noqa: E402,F401
from tests.test_remote_workers import app, data_dir  # noqa: E402,F401

LAN = {"REMOTE_ADDR": "192.168.178.24"}


def _db():
    from phonos_app.helpers.database import get_db

    return get_db()


@pytest.fixture()
def capp_clean(fapp):  # noqa: F811
    with fapp.app_context():
        clear_ledger(_db())
    yield fapp
    with fapp.app_context():
        clear_ledger(_db())


# --------------------------------------------------------------------------- ledger: overhead and markup
def _session(db, sid="vm-1", cost=1.0, models=("boltz2",), created=None):
    created = created or time.time() - 600
    led.vm_opened(db, {"id": sid, "region": "uk-south2", "platform": "gpu-rtx6000", "gpu": "RTX PRO 6000",
                       "price_per_hour": 1.8, "models": list(models), "created": created})
    led.vm_accrue(db, {"id": sid, "models": list(models)}, cost, 600, "idle", time.time())
    return created


def test_overhead_is_spread_by_gpu_seconds_with_markup(capp_clean):
    with capp_clean.app_context():
        db = _db()
        acc = led.create_account(db, {"name": "Lab Weber", "markup_pct": 20, "monthly_budget_usd": 100})
        ta, ka = fk.create_key(db, "A", 0, account_id=acc["id"])
        tb, kb = fk.create_key(db, "B", 0, account_id=acc["id"])
        created = _session(db)
        now = time.time()
        r1 = led.record_run(db, rid="r1", key=ka, model="boltz2", vm_session="vm-1", started=now - 200, ended=now - 100,
                            price_per_hour=7.2, status=200)  # 100 s at 7.2 $/h = 0.20
        led.record_run(db, rid="r2", key=kb, model="boltz2", vm_session="vm-1", started=now - 50, ended=now,
                       price_per_hour=7.2, status=200)  # 50 s = 0.10
        assert r1["cost_usd"] == pytest.approx(0.2) and r1["billed_usd"] == pytest.approx(0.24)
        led.vm_closed(db, {"id": "vm-1"}, "idle", now)
        usage = led.usage_rows(db)
        oh = {u["key_id"]: u for u in usage if u["kind"] == "overhead"}
        assert oh[ka["id"]]["cost_usd"] == pytest.approx(0.7 * 2 / 3, abs=1e-4)
        assert oh[kb["id"]]["billed_usd"] == pytest.approx(0.7 / 3 * 1.2, abs=1e-4)
        assert led.allocate_overhead(db, "vm-1") == {}  # only once
        rep = led.cost_report(db, led.month_of(now))
        t = rep["totals"]
        assert t["cost_usd"] == pytest.approx(1.0) and t["request_cost_usd"] == pytest.approx(0.3)
        assert t["overhead_allocated_usd"] == pytest.approx(0.7, abs=1e-4) and t["overhead_unallocated_usd"] == 0
        assert t["billed_usd"] == pytest.approx(1.2, abs=1e-4) and t["margin_usd"] == pytest.approx(0.2, abs=1e-4)
        assert rep["by_account"][0]["name"] == "Lab Weber" and rep["sessions"][0]["phases"]["idle"] == 600
        assert created


def test_warm_only_keys_share_the_overhead_and_nobody_means_fyrefly_pays(capp_clean):
    with capp_clean.app_context():
        db = _db()
        _, kc = fk.create_key(db, "C", 10)
        _session(db, "vm-2", cost=0.5)
        led.record_demand(db, "boltz2", kc["id"])
        led.vm_closed(db, {"id": "vm-2"}, "idle", time.time())
        assert fk.get_key(db, kc["id"])["spent_usd"] == pytest.approx(0.5)
        _session(db, "vm-3", cost=0.4, models=("cellgemma",))
        led.vm_closed(db, {"id": "vm-3"}, "idle", time.time())
        t = led.cost_report(db)["totals"]
        assert t["overhead_unallocated_usd"] == pytest.approx(0.4) and t["billed_usd"] == pytest.approx(0.5)


def test_alerts_fire_once_per_level(capp_clean):
    with capp_clean.app_context():
        db = _db()
        _, k = fk.create_key(db, "Alerty", 10)
        fk.add_spend(db, k["id"], 8.5)
        led.check_key_alerts(db, k["id"])
        led.check_key_alerts(db, k["id"])
        levels = sorted(a["level"] for a in led.alerts(db))
        assert levels == [80]
        led.ack_alert(db, led.alerts(db)[0]["id"])
        assert led.alerts(db) == []


# --------------------------------------------------------------------------- keys v2
def test_keys_v2_scopes_networks_monthly_budget_rotation_rate(capp_clean, monkeypatch):
    with capp_clean.app_context():
        db = _db()
        with pytest.raises(ValueError, match="budget"):
            fk.create_key(db, "no limit", 0)
        token, rec = fk.create_key(db, "LAN only", 0, monthly_budget_usd=5, scopes=["read"],
                                   allowed_cidrs="192.168.178.0/24", rate_per_min=2)
        assert rec["scopes"] == ["read"] and rec["allowed_cidrs"] == ["192.168.178.0/24"]
        h = "Bearer " + token
        assert fk.verify(db, h, ip="192.168.178.30", scope="read")["id"] == rec["id"]
        with pytest.raises(fk.KeyError_) as e:
            fk.verify(db, h, ip="10.1.2.3")
        assert e.value.code == "ip_not_allowed" and e.value.http == 403
        with pytest.raises(fk.KeyError_) as e:
            fk.verify(db, h, ip="192.168.178.30", scope="run")
        assert e.value.code == "scope_missing"
        fk.check_rate(rec)
        fk.check_rate(rec)
        with pytest.raises(fk.KeyError_) as e:
            fk.check_rate(rec)
        assert e.value.code == "rate_limited" and e.value.retry_after
        led.record_run(db, rid="m1", key=rec, model="boltz2", vm_session=None, started=time.time() - 3600,
                       ended=time.time(), price_per_hour=6, status=200)
        with pytest.raises(fk.KeyError_) as e:
            fk.check_budget(fk.get_key(db, rec["id"]), db)
        assert e.value.code == "monthly_budget_exhausted"
        with pytest.raises(ValueError):
            fk.update_key(db, rec["id"], {"allowed_cidrs": "not-a-net"})
        fk.update_key(db, rec["id"], {"monthly_budget_usd": 50, "scopes": ["run", "read"]})
        new_token, new = fk.rotate_key(db, rec["id"], grace_hours=1)
        assert new["monthly_budget_usd"] == 50 and new["allowed_cidrs"] == ["192.168.178.0/24"]
        assert fk.verify(db, h, ip="192.168.178.30")["id"] == rec["id"]  # grace period
        assert fk.status_of(db, fk.get_key(db, rec["id"])) == "rotating"
        real = time.time
        monkeypatch.setattr(fk, "_now", lambda: real() + 7200)
        with pytest.raises(fk.KeyError_) as e:
            fk.verify(db, h, ip="192.168.178.30")
        assert e.value.code == "key_replaced"
        assert fk.verify(db, "Bearer " + new_token, ip="192.168.178.30")["id"] == new["id"]
        with pytest.raises(ValueError):
            fk.rotate_key(db, rec["id"])


def test_account_budget_blocks_all_its_keys(capp_clean):
    with capp_clean.app_context():
        db = _db()
        acc = led.create_account(db, {"name": "Small lab", "monthly_budget_usd": 1})
        _, k1 = fk.create_key(db, "k1", 0, account_id=acc["id"])
        _, k2 = fk.create_key(db, "k2", 0, account_id=acc["id"])
        led.record_run(db, rid="a1", key=k1, model="boltz2", vm_session=None, started=time.time() - 3600,
                       ended=time.time(), price_per_hour=1.5, status=200)
        with pytest.raises(fk.KeyError_) as e:
            fk.check_budget(k2, db)
        assert e.value.code == "account_budget_exhausted"


def test_old_json_keys_are_migrated_once(capp_clean):
    from phonos_app.helpers.lab_accounts import set_lab_setting

    with capp_clean.app_context():
        db = _db()
        token = "ffc_0a1b2c3d_" + "s" * 43
        old = {"0a1b2c3d": {"id": "0a1b2c3d", "name": "max demo", "hash": fk._sha(token), "created": 1.0,  # noqa: SLF001
                            "revoked": None, "budget_usd": 25, "spent_usd": 1.1, "max_concurrent": 2,
                            "allowed_models": [], "expires": 0, "last_used": None, "requests": 3}}
        set_lab_setting(db, fk.KEYS_KEY, json.dumps(old))
        set_lab_setting(db, fk.MIGRATED_KEY, "")
        db.commit()
        assert fk.migrate(db) == 1 and fk.migrate(db) == 0
        rec = fk.verify(db, "Bearer " + token)
        assert rec["account_id"] == led.DEFAULT_ACCOUNT and rec["spent_usd"] == 1.1 and rec["scopes"] == ["read", "run"]
        set_lab_setting(db, fk.KEYS_KEY, "{}")
        db.commit()


# --------------------------------------------------------------------------- API v1
class _Model(BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self):  # noqa: N802
        type(self).calls += 1
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        time.sleep(0.05)
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def model_srv():
    _Model.calls = 0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/biology/ipd/proteinmpnn/predict"
    srv.shutdown()


def test_api_v1_cost_headers_usage_requests_idempotency(capp_clean, model_srv, monkeypatch):
    monkeypatch.setattr(cp, "request_model", lambda db, mid, *a: {"state": "ready", "url": model_srv,
                                                              "vm": {"id": "vm-9", "price_per_hour": 3.6, "region": "eu-north1"}})
    with capp_clean.app_context():
        cp.save_settings(_db(), {"enabled": True})
        acc = led.create_account(_db(), {"name": "Markup lab", "markup_pct": 50})
        token, rec = fk.create_key(_db(), "api", 10, account_id=acc["id"])
    c = _client(capp_clean, None)
    h = {"Authorization": "Bearer " + token, "X-FFC-Client-Tag": "u7/p3", "Idempotency-Key": "abc-1"}
    url = "/api/cloud/v1/run/proteinmpnn/biology/ipd/proteinmpnn/predict"
    r = c.post(url, headers=h, json={"seq": "M"})
    assert r.status_code == 200 and r.get_json() == {"ok": True}
    assert float(r.headers["X-FFC-Cost-USD"]) > 0 and r.headers["X-FFC-Region"] == "eu-north1"
    again = c.post(url, headers=h, json={"seq": "M"})
    assert again.status_code == 200 and again.headers["X-FFC-Request-Id"] == r.headers["X-FFC-Request-Id"]
    assert _Model.calls == 1
    use = c.get("/api/cloud/v1/usage?group_by=tag", headers=h).get_json()
    assert use["total"]["requests"] == 1 and use["groups"][0]["tag"] == "u7/p3"
    assert use["total"]["cost_usd"] == pytest.approx(float(r.headers["X-FFC-Cost-USD"]), abs=1e-6)
    reqs = c.get("/api/cloud/v1/requests", headers=h).get_json()["requests"]
    assert reqs[0]["id"] == r.headers["X-FFC-Request-Id"] and reqs[0]["client_tag"] == "u7/p3"
    with capp_clean.app_context():
        row = led.usage_rows(_db(), key_id=rec["id"])[0]
        assert row["billed_usd"] == pytest.approx(row["cost_usd"] * 1.5, abs=2e-6) and row["vm_session"] == "vm-9"
    bad = c.get("/api/cloud/v1/account", headers={"Authorization": "Bearer ffc_00000000_" + "x" * 40}).get_json()
    assert bad["error"]["code"] == "key_invalid"
    assert c.get("/api/cloud/v1/usage?from=2026-13-01", headers=h).status_code == 400
    spec = c.get("/api/cloud/v1/openapi.json").get_json()
    assert spec["openapi"].startswith("3.1") and "/usage" in spec["paths"]
    assert b"FyreFly Cloud API" in c.get("/api/cloud/docs").data


def test_price_endpoint_includes_markup(capp_clean, monkeypatch):
    monkeypatch.setattr(cp, "offers_preview", lambda db, mid: [{"price_per_hour": 2.0, "gpu": "H100", "region": "eu-north1"}])
    with capp_clean.app_context():
        cp.save_settings(_db(), {"enabled": True, "min_compute_capability": 0})
        acc = led.create_account(_db(), {"name": "x", "markup_pct": 25})
        token, _ = fk.create_key(_db(), "p", 5, account_id=acc["id"])
    r = _client(capp_clean, None).get("/api/cloud/v1/models/proteinmpnn/price", headers={"Authorization": "Bearer " + token})
    j = r.get_json()
    assert r.status_code == 200 and j["price_per_hour"] == 2.5 and j["source"] == "cheapest offer now"


# --------------------------------------------------------------------------- the pool books into the ledger
def test_pool_books_phases_and_closes_the_session(pool, monkeypatch):  # noqa: F811
    monkeypatch.setattr(led, "_now", lambda: pool["clock"]["t"])
    _ready_vm(pool)
    with pool["app"].app_context():
        s = led._row(_db().execute("SELECT * FROM ffc_vm_sessions").fetchone())  # noqa: SLF001
        ph = json.loads(s["phases"])
        assert s["id"] == "computeinstance-1" and s["ready_at"] and ph.get("booting") and ph.get("deploying")
        assert s["cost_usd"] > 0
    _tick(pool, 65, advance=5)  # idle 5 min → deleted
    with pool["app"].app_context():
        s = led._row(_db().execute("SELECT * FROM ffc_vm_sessions").fetchone())  # noqa: SLF001
        assert s["ended"] and s["end_reason"] == "idle" and s["allocated"] is not None
        assert json.loads(s["phases"]).get("idle", 0) >= 290
        assert led.month_cost(_db()) == pytest.approx(s["cost_usd"], rel=1e-6)


def test_monthly_cap_stops_renting(pool, monkeypatch):  # noqa: F811
    monkeypatch.setattr(led, "_now", lambda: pool["clock"]["t"])
    with pool["app"].app_context():
        db = _db()
        cp.save_settings(db, {"monthly_cap_usd": 5})
        led.vm_opened(db, {"id": "old", "models": [], "created": pool["clock"]["t"] - 100})
        led.vm_accrue(db, {"id": "old", "models": []}, 6.0, 100, "idle", pool["clock"]["t"])
        assert "month" in cp.cap_problem(db)
        assert cp.request_model(db, "boltz2")["state"] == "error"
    _tick(pool, 3)
    assert pool["driver"].launched == []


# --------------------------------------------------------------------------- console API
def test_console_api_accounts_keys_costs_csv_reconcile(capp_clean):
    a = _client(capp_clean, 1)
    acc = a.post("/api/admin/fyrefly-cloud/accounts", json={"name": "Uni Halle", "markup_pct": 15},
                 environ_base=LAN).get_json()["account"]
    k = a.post("/api/admin/fyrefly-cloud/keys", json={"name": "Halle 1", "account_id": acc["id"], "monthly_budget_usd": 30,
                                                       "allowed_cidrs": "192.168.178.0/24", "scopes": ["run", "read"]},
               environ_base=LAN).get_json()
    assert k["key"].startswith("ffc_") and k["record"]["account_id"] == acc["id"]
    kid = k["record"]["id"]
    p = a.patch(f"/api/admin/fyrefly-cloud/keys/{kid}", json={"rate_per_min": 30, "notes": "Prof. X"}, environ_base=LAN)
    assert p.status_code == 200 and p.get_json()["record"]["rate_per_min"] == 30
    rot = a.post(f"/api/admin/fyrefly-cloud/keys/{kid}/rotate", json={"grace_hours": 2}, environ_base=LAN).get_json()
    assert rot["key"] != k["key"] and rot["record"]["id"] != kid
    with capp_clean.app_context():
        _session(_db(), "vm-c", cost=0.8)
    month = led.month_of(time.time())
    rep = a.get(f"/api/admin/fyrefly-cloud/costs?month={month}", environ_base=LAN).get_json()
    assert rep["totals"]["cost_usd"] == pytest.approx(0.8) and rep["caps"]["daily_cap_usd"] > 0
    assert a.get("/api/admin/fyrefly-cloud/costs?month=2026-13", environ_base=LAN).status_code == 400
    csv_r = a.get(f"/api/admin/fyrefly-cloud/costs.csv?month={month}", environ_base=LAN)
    assert csv_r.status_code == 200 and csv_r.data.startswith(b"ended_utc,kind")
    rc = a.put("/api/admin/fyrefly-cloud/reconcile", json={"month": month, "nebius_billed_usd": 1.0}, environ_base=LAN)
    assert rc.status_code == 200
    rep = a.get(f"/api/admin/fyrefly-cloud/costs?month={month}", environ_base=LAN).get_json()
    assert rep["reconcile"]["delta_usd"] == pytest.approx(0.2)
    overview = a.get("/api/admin/fyrefly-cloud", environ_base=LAN).get_json()
    assert {x["name"] for x in overview["accounts"]} >= {"Uni Halle", "FyreFly (internal)"}
    assert k["key"] not in json.dumps(overview) and "hash" not in json.dumps(overview["keys"])
    assert a.get(f"/api/admin/fyrefly-cloud/keys/{kid}/usage", environ_base=LAN).status_code == 200
    # LAN-only and admin-only
    assert a.get("/api/admin/fyrefly-cloud/costs", environ_base={"REMOTE_ADDR": "203.0.113.5"}).status_code == 403
    assert _client(capp_clean, 2).get("/api/admin/fyrefly-cloud/costs", environ_base=LAN).status_code == 403
    assert a.get("/fyrefly-cloud/console", environ_base=LAN).status_code == 200
    assert a.get("/fyrefly-cloud/console", headers={"CF-Ray": "x"}).status_code == 403


# --------------------------------------------------------------------------- client cost management
def test_client_books_calls_and_enforces_user_limits(capp_clean, monkeypatch):
    with capp_clean.app_context():
        db = _db()
        fcc.save_limits(db, {"default_user_monthly_usd": 1.0, "users": {"2": 5}})
    who = {"user_id": 1, "project_id": 1, "job_id": "j1"}
    fcc._book("boltz2", who, 200, {"X-FFC-Cost-USD": "0.6", "X-FFC-GPU-Seconds": "300", "X-FFC-Request-Id": "rq1"})  # noqa: SLF001
    assert fcc._limit_problem(who) == ""  # noqa: SLF001
    fcc._book("boltz2", who, 200, {"X-FFC-Cost-USD": "0.5", "X-FFC-GPU-Seconds": "250", "X-FFC-Request-Id": "rq2"})  # noqa: SLF001
    assert "limit" in fcc._limit_problem(who)  # noqa: SLF001
    assert fcc._limit_problem({"user_id": 2}) == ""  # noqa: SLF001 - own higher limit
    fcc._book("cellgemma", {}, 200, {"X-FFC-Cost-USD": "0.2", "X-FFC-Request-Id": "rq3"})  # noqa: SLF001
    a = _client(capp_clean, 1)
    rep = a.get(f"/api/admin/fyrefly-cloud/connection/usage?month={led.month_of(time.time())}").get_json()
    assert rep["total_usd"] == pytest.approx(1.3) and rep["calls"] == 3
    users = {u["name"]: u for u in rep["by_user"]}
    assert users["unattributed"]["cost_usd"] == pytest.approx(0.2)
    top = rep["by_user"][0]
    assert top["cost_usd"] == pytest.approx(1.1) and top["limit_usd"] == 1.0 and top["used_pct"] == 110.0
    assert a.put("/api/admin/fyrefly-cloud/connection/limits", json={"users": {"x": 1}}).status_code == 400
    ok = a.put("/api/admin/fyrefly-cloud/connection/limits", json={"default_user_monthly_usd": 0}).get_json()
    assert ok["limits"]["default_user_monthly_usd"] == 0
    assert fcc._limit_problem(who) == ""  # noqa: SLF001
    with capp_clean.app_context():
        _db().execute("DELETE FROM ffc_client_usage")
        fcc.save_limits(_db(), {"default_user_monthly_usd": 0, "users": {}})
        _db().commit()


# --------------------------------------------------------------------------- market, allow-lists, machines, TTFR
def test_allow_lists_limit_offers_and_market_explains(pool, monkeypatch):  # noqa: F811
    from phonos_app.helpers import nebius_cloud as nc
    from tests.test_cloud_pool import PRICES

    monkeypatch.setattr(nc, "configured_regions", lambda: ["eu-north1", "eu-south1", "uk-south1", "eu-west2"])
    with pool["app"].app_context():
        db = _db()
        with pytest.raises(ValueError):
            cp.save_settings(db, {"allowed_platforms": ["gpu-nope"]})
        cp.save_settings(db, {"allowed_platforms": ["gpu-h100-sxm"], "allowed_regions": ["eu-north1"]})
        offers = cp.offers_preview(db, "boltz2")
        assert {(o["platform"], o["region"]) for o in offers} == {("gpu-h100-sxm", "eu-north1")}
        m = nc.market(max_price=3.0, excluded_prefixes=["us-"], platforms=["gpu-h100-sxm"], allowed_regions=["eu-north1"],
                      spot_prices=dict(PRICES))
        rows = {(r["region"], r["platform"]): r for r in m["rows"]}
        assert rows[("eu-north1", "gpu-h100-sxm")]["usable"]
        assert "GPU switched off" in rows[("eu-north1", "gpu-l40s-a")]["why_not"]
        assert "region excluded" in rows[("us-central1", "gpu-l40s-a")]["why_not"]
        assert "above max" in rows[("eu-west2", "gpu-b300-sxm")]["why_not"]
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(pool, 1)
    assert pool["driver"].launched[0]["offer"]["platform"] == "gpu-h100-sxm"


def test_machines_lists_nebius_vms_and_flags_orphans(pool):  # noqa: F811
    drv = pool["driver"]
    drv.describe_vms = lambda: [
        {"id": "computeinstance-aaaaaa1", "name": "hand-made", "region": "eu-north1", "state": "running", "pool": False, "mine": False},
        {"id": "computeinstance-bbbbbb2", "name": "phonos-pool-x", "region": "eu-north1", "state": "running", "pool": True, "mine": True}]
    a = _client(pool["app"], 1)
    r = a.get("/api/admin/fyrefly-cloud/machines?fresh=1", environ_base=LAN).get_json()
    by = {v["id"]: v for v in r["nebius"]}
    assert by["computeinstance-bbbbbb2"]["orphan"] and not by["computeinstance-aaaaaa1"]["orphan"]
    assert a.delete("/api/admin/fyrefly-cloud/machines/computeinstance-aaaaaa1", environ_base=LAN).status_code == 403
    assert a.delete("/api/admin/fyrefly-cloud/machines/computeinstance-bbbbbb2", environ_base=LAN).status_code == 200
    assert "computeinstance-bbbbbb2" in drv.deleted
    assert a.delete("/api/admin/fyrefly-cloud/machines/not-an-id", environ_base=LAN).status_code == 400


def test_ttfr_stats_per_model(capp_clean):
    with capp_clean.app_context():
        db = _db()
        _, k = fk.create_key(db, "t", 5)
        t0 = time.time() - 1000
        led.vm_opened(db, {"id": "vm-t", "gpu": "H100", "region": "eu-north1", "price_per_hour": 2, "models": ["boltz2"], "created": t0})
        for p, sec in (("booting", 60), ("setting_up", 90), ("deploying", 300)):
            led.vm_accrue(db, {"id": "vm-t", "models": ["boltz2"]}, 0.01, sec, p, time.time())
        led.vm_ready(db, "vm-t", t0 + 450)
        led.record_run(db, rid="t1", key=k, model="boltz2", vm_session="vm-t", started=t0 + 450, ended=t0 + 500,
                       price_per_hour=2, status=200)
        s = led.ttfr_stats(db)
        row = s["models"][0]
        assert row["model"] == "boltz2" and row["ready_s"] == 450 and row["first_response_s"] == 500
        assert row["deploying_s"] == 300
    r = _client(capp_clean, 1).get("/api/admin/fyrefly-cloud/ttfr", environ_base=LAN)
    assert r.status_code == 200 and r.get_json()["models"]


def test_b_class_needs_its_own_cap_and_caps_are_validated(pool, monkeypatch):  # noqa: F811
    from phonos_app.helpers import nebius_cloud as nc

    prices = {("eu-west2", "gpu-b300-sxm"): 5.2, ("eu-north1", "gpu-h100-sxm"): 2.9}
    offers = nc.rank_offers(150, max_price=3.0, excluded_prefixes=[], regions=["eu-west2", "eu-north1"], spot_prices=prices)
    assert offers == []  # 150 GB needs a B300, which is above $3
    offers = nc.rank_offers(150, max_price=3.0, excluded_prefixes=[], regions=["eu-west2", "eu-north1"],
                            spot_prices=prices, price_caps={"gpu-b300-sxm": 6.0})
    assert [o["platform"] for o in offers] == ["gpu-b300-sxm"]
    with pool["app"].app_context():
        db = _db()
        assert cp.settings(db)["max_price_by_platform"]["gpu-b300-sxm"] == 6.0  # default lets B-class in
        with pytest.raises(ValueError):
            cp.save_settings(db, {"max_price_by_platform": {"gpu-b300-sxm": 99}})
        with pytest.raises(ValueError):
            cp.save_settings(db, {"max_request_minutes": 0})
        cp.save_settings(db, {"max_price_by_platform": {"gpu-h100-sxm": 2.5}, "max_request_minutes": 20})
        st = cp.settings(db)
        assert st["max_price_by_platform"] == {"gpu-h100-sxm": 2.5} and st["max_request_minutes"] == 20


class _SlowModel(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        time.sleep(1.5)
        try:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
        except OSError:
            pass

    def log_message(self, *a):
        pass


def test_requests_are_cut_off_at_the_max_execution_time(capp_clean, monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowModel)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/predict"
    monkeypatch.setattr(cp, "request_model", lambda db, mid, *a: {"state": "ready", "url": url, "vm": {"id": "vm-x", "price_per_hour": 3.6}})
    monkeypatch.setattr(fk, "max_request_seconds", lambda rec, pool_minutes: 0.5)  # instead of minutes
    try:
        with capp_clean.app_context():
            cp.save_settings(_db(), {"enabled": True})
            token, rec = fk.create_key(_db(), "slowpoke", 10, max_request_minutes=5)
            assert fk.get_key(_db(), rec["id"])["max_request_minutes"] == 5
        r = _client(capp_clean, None).post("/api/cloud/v1/run/proteinmpnn/predict", headers={"Authorization": "Bearer " + token}, json={})
        assert r.status_code == 504 and r.get_json()["error"]["code"] == "execution_time_exceeded"
        assert float(r.headers["X-FFC-Cost-USD"]) > 0  # the GPU time used is still charged
    finally:
        srv.shutdown()


def test_key_limit_lowers_the_pool_limit():
    assert fk.max_request_seconds({"max_request_minutes": 0}, 60) == 3600
    assert fk.max_request_seconds({"max_request_minutes": 10}, 60) == 600
    assert fk.max_request_seconds({"max_request_minutes": 90}, 60) == 3600


# --------------------------------------------------------------------------- round 3: smooth use for testers
def test_warm_schedule_validation_and_window():
    import datetime as dt
    from zoneinfo import ZoneInfo

    with pytest.raises(ValueError):
        cp._clean_schedule({"start": "18:00", "end": "09:00"})  # noqa: SLF001
    with pytest.raises(ValueError):
        cp._clean_schedule({"tz": "Mars/Base"})  # noqa: SLF001
    sched = cp._clean_schedule({"enabled": True, "days": [0], "start": "09:00", "end": "18:00", "tz": "Europe/Berlin"})  # noqa: SLF001
    st = {"warm_schedule": sched, "warm_models": ["boltz2"]}
    monday_10 = dt.datetime(2026, 12, 14, 10, 0, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
    monday_19 = dt.datetime(2026, 12, 14, 19, 0, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
    tuesday_10 = dt.datetime(2026, 12, 15, 10, 0, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
    assert cp.warm_now(st, monday_10) == ["boltz2"]
    assert cp.warm_now(st, monday_19) == [] and cp.warm_now(st, tuesday_10) == []


def test_warm_hours_rent_and_keep_the_gpu(pool, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cp, "warm_now", lambda st, now: ["boltz2"])
    _tick(pool, 5)
    assert len(pool["driver"].launched) == 1  # rented without any request
    _finish_deploy(pool, "boltz2")
    _tick(pool, 60, advance=10)  # 10 minutes without a job
    assert pool["driver"].deleted == []
    monkeypatch.setattr(cp, "warm_now", lambda st, now: [])
    _tick(pool, 30, advance=10)
    assert pool["driver"].deleted == ["computeinstance-1"]  # window closed → idle delete


def test_model_group_rents_one_gpu_for_all(pool):  # noqa: F811
    with pool["app"].app_context():
        db = _db()
        cp.save_settings(db, {"model_groups": [["boltz2", "proteinmpnn", "esm2"]]})
        assert cp.settings(db)["model_groups"] == [["boltz2", "proteinmpnn", "esm2"]]
        cp.request_model(db, "proteinmpnn")
    _tick(pool, 1)
    assert len(pool["driver"].launched) == 1
    with pool["app"].app_context():
        vm = cp.vms(_db())["computeinstance-1"]
        assert set(vm["models"]) == {"boltz2", "proteinmpnn", "esm2"}
        # 16 + 4 + 4 GB / 0.9 → the 48 GB L40S is the cheapest that fits
        assert pool["driver"].launched[0]["offer"]["vram_gb"] >= 27


def test_fair_queue_serves_the_least_recently_served_user_first():
    from phonos_app.routes import api_fyrefly_cloud as gw

    gw._QUEUE.clear()  # noqa: SLF001
    assert gw._queue_try("m", "a1ticket", "alice", 1) == (True, 0)  # noqa: SLF001
    assert gw._queue_try("m", "a2ticket", "alice", 1)[0] is False  # noqa: SLF001
    assert gw._queue_try("m", "a3ticket", "alice", 1)[0] is False  # noqa: SLF001
    ok, pos = gw._queue_try("m", "b1ticket", "bob", 1)  # noqa: SLF001
    assert not ok and pos == 1  # bob was never served: ahead of alice's batch
    gw._queue_done("m")  # noqa: SLF001
    assert gw._queue_try("m", "a2ticket", "alice", 1)[0] is False  # noqa: SLF001
    assert gw._queue_try("m", "b1ticket", "bob", 1) == (True, 0)  # noqa: SLF001
    gw._queue_done("m")  # noqa: SLF001
    assert gw._queue_try("m", "a2ticket", "alice", 1) == (True, 0)  # noqa: SLF001
    assert gw._queue_try("m", "", "x", 1)[0] is False  # no ticket while others wait: no jumping the queue  # noqa: SLF001
    gw._QUEUE.clear()  # noqa: SLF001


def test_opening_the_page_of_an_on_job_model_rents_no_gpu(fapp, monkeypatch):  # noqa: F811
    """Owner 2026-12-13: "Start: when a job is submitted" must not boot a GPU because its page was opened."""
    sent = []
    monkeypatch.setattr(fcc, "connected", lambda db: True)
    monkeypatch.setattr(fcc, "cloud_models", lambda db: ["omegafold", "boltz2"])
    monkeypatch.setattr(fcc, "only_on_job", lambda db: {"omegafold"})
    monkeypatch.setattr(fcc, "settings", lambda db: {"url": "https://relay.test"})
    monkeypatch.setattr(fcc, "_key", lambda db: "ffc_x")
    monkeypatch.setattr(fcc, "_call", lambda url, key, path, method="GET", timeout=20: sent.append(path) or {})
    fcc._PREWARM.clear()  # noqa: SLF001
    with fapp.app_context():
        assert fcc.prewarm_from_page(_db(), {"route": "omegafold", "title": "OmegaFold"}) == []
        assert fcc.prewarm_from_page(_db(), {"route": "boltz2"}) == ["boltz2"]
    fcc._PREWARM.clear()  # noqa: SLF001


def test_only_on_job_lists_dynamic_and_on_demand_cloud_models(fapp, monkeypatch):  # noqa: F811
    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import ondemand

    monkeypatch.setattr(br, "settings", lambda db: {"fyrefly": {"esm2": {"mode": "dynamic"}, "boltz2": {"mode": "deployed"}}})
    monkeypatch.setattr(ondemand, "settings", lambda db: {"models": {"omegafold": {"target": "fyrefly-cloud"},
                                                                     "chemberta": {"target": "local"}}})
    with fapp.app_context():
        assert fcc.only_on_job(_db()) == {"esm2", "omegafold"}


def test_opening_a_cloud_models_page_warms_it(fapp, monkeypatch):  # noqa: F811
    sent = []
    monkeypatch.setattr(fcc, "connected", lambda db: True)
    monkeypatch.setattr(fcc, "cloud_models", lambda db: ["boltz2"])
    monkeypatch.setattr(fcc, "settings", lambda db: {"url": "https://relay.test"})
    monkeypatch.setattr(fcc, "_key", lambda db: "ffc_x")
    monkeypatch.setattr(fcc, "_call", lambda url, key, path, method="GET", timeout=20: sent.append(path) or {})
    fcc._PREWARM.clear()  # noqa: SLF001
    with fapp.app_context():
        assert fcc.prewarm_from_page(_db(), {"route": "boltz2", "title": "Boltz-2 structure"}) == ["boltz2"]
        assert fcc.prewarm_from_page(_db(), {"route": "boltz2"}) == []  # at most once a minute
        assert fcc.prewarm_from_page(_db(), {"route": "evo2"}) == []
    for _ in range(20):
        if sent:
            break
        time.sleep(0.05)
    assert sent == ["/api/cloud/v1/models/boltz2/warm"]


# --------------------------------------------------------------------------- round 4: autostart rights
def test_no_start_header_never_rents(capp_clean, monkeypatch):
    with capp_clean.app_context():
        cp.save_settings(_db(), {"enabled": True})
        token, _ = fk.create_key(_db(), "nostart", 5)
    asked = []
    monkeypatch.setattr(cp, "request_model", lambda db, mid, *a: asked.append(mid) or {"state": "starting", "stage": "queued"})
    c = _client(capp_clean, None)
    h = {"Authorization": "Bearer " + token, "X-FFC-No-Start": "1"}
    r = c.post("/api/cloud/v1/run/proteinmpnn/predict", headers=h, json={})
    assert r.status_code == 409 and r.get_json()["error"]["code"] == "gpu_not_running" and asked == []
    r = c.post("/api/cloud/v1/models/proteinmpnn/warm", headers=h)
    assert r.status_code == 409 and asked == []
    monkeypatch.setattr(cp, "peek_model", lambda db, mid, *a: {"state": "starting", "stage": "booting"})
    r = c.post("/api/cloud/v1/run/proteinmpnn/predict", headers=h, json={})
    assert r.status_code == 503 and asked == []  # someone else started it: wait for it, still no rent
    del h["X-FFC-No-Start"]
    c.post("/api/cloud/v1/models/proteinmpnn/warm", headers=h)
    assert asked == ["proteinmpnn"]


def test_autostart_rules_order(fapp):  # noqa: F811
    with fapp.app_context():
        db = _db()
        assert fcc.may_autostart(db, 5, "boltz2") is True  # default allows
        fcc.save_autostart(db, {"default": False, "users": {"5": True}, "models": {"evo2": False}})
        assert fcc.may_autostart(db, 5, "boltz2") is True and fcc.may_autostart(db, 6, "boltz2") is False
        assert fcc.may_autostart(db, 5, "evo2") is False  # model off beats the user
        with pytest.raises(ValueError):
            fcc.save_autostart(db, {"users": {"x": True}})
        fcc.save_autostart(db, {"default": True, "users": {}, "models": {}})


def test_submitted_jobs_start_their_gpu_if_the_user_may(fapp, monkeypatch):  # noqa: F811
    warmed = []
    monkeypatch.setattr(fcc, "connected", lambda db: True)
    monkeypatch.setattr(fcc, "cloud_models", lambda db: ["proteinmpnn"])
    monkeypatch.setattr(fcc, "prewarm", lambda db, mid: warmed.append(mid) or True)
    fcc._SEEN_JOBS.clear()  # noqa: SLF001
    with fapp.app_context():
        db = _db()
        db.execute("DELETE FROM jobs WHERE job_id IN ('ffcj1', 'ffcj2')")
        uid = db.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()["id"]
        prow = db.execute("SELECT id FROM projects WHERE creator_id = %s ORDER BY id LIMIT 1", (uid,)).fetchone()
        if not prow:
            db.execute("INSERT INTO projects (name, description, creator_id) VALUES (%s, %s, %s)", ("ffc test", "", uid))
            prow = db.execute("SELECT id FROM projects WHERE creator_id = %s ORDER BY id LIMIT 1", (uid,)).fetchone()
        pid = prow["id"]
        db.execute("INSERT INTO jobs (job_id, project_id, creator_id, model, status) VALUES (%s, %s, %s, %s, %s)",
                   ("ffcj1", pid, uid, "proteinmpnn", "queued"))
        db.commit()
        fcc.save_autostart(db, {"default": False, "users": {}, "models": {}})
    assert fcc.jobs_tick(fapp) == [] and warmed == []  # user may not start one
    fcc._SEEN_JOBS.clear()  # noqa: SLF001
    with fapp.app_context():
        fcc.save_autostart(_db(), {"users": {str(uid): True}})
    assert fcc.jobs_tick(fapp) == ["proteinmpnn"]
    assert fcc.jobs_tick(fapp) == []  # each job once
    with fapp.app_context():
        _db().execute("DELETE FROM jobs WHERE job_id = 'ffcj1'")
        fcc.save_autostart(_db(), {"default": True, "users": {}, "models": {}})
        _db().commit()


# --------------------------------------------------------------------------- round 5: backends + dynamic/deployed
def test_hold_keeps_a_deployed_gpu_for_its_keep_time(pool):  # noqa: F811
    with pool["app"].app_context():
        db = _db()
        cp.save_settings(db, {"max_keep_minutes": 20})
        assert cp.set_hold(db, "boltz2", "k1", 999)["idle_minutes"] == 20  # capped by the relay admin
        cp.set_hold(db, "boltz2", "k1", 10)
    _ready_vm(pool)
    _tick(pool, 60, advance=5)  # 5 idle minutes: the pool default (3) would have deleted it
    assert pool["driver"].deleted == []
    _tick(pool, 70, advance=5)  # past 10 minutes idle
    assert pool["driver"].deleted == ["computeinstance-1"]
    with pool["app"].app_context():
        assert cp.release_hold(_db(), "boltz2", "other-key") is False
        assert cp.release_hold(_db(), "boltz2", "k1") is True


def test_hold_endpoint(capp_clean):
    with capp_clean.app_context():
        token, rec = fk.create_key(_db(), "holder", 5)
    c = _client(capp_clean, None)
    h = {"Authorization": "Bearer " + token}
    r = c.put("/api/cloud/v1/models/boltz2/hold", headers=h, json={"keep_minutes": 15})
    assert r.status_code == 200 and r.get_json()["keep_minutes"] == 15
    with capp_clean.app_context():
        assert cp.holds(_db())["default|boltz2"]["key_id"] == rec["id"]
    assert c.delete("/api/cloud/v1/models/boltz2/hold", headers=h).get_json()["released"] is True
    assert c.put("/api/cloud/v1/models/boltz2/hold", headers=h, json={"keep_minutes": "x"}).status_code == 400


def test_router_order_pins_and_dynamic_routing(fapp, monkeypatch):  # noqa: F811
    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import model_deploy as dep

    monkeypatch.setattr(fcc, "connected", lambda db: True)
    monkeypatch.setattr(br, "_nvidia_ok", lambda db: True)
    monkeypatch.setattr(br, "fyrefly_url", lambda db, mid: "http://127.0.0.1:47999/biology/ipd/proteinmpnn/predict")
    with fapp.app_context():
        db = _db()
        assert br.backends(db, "proteinmpnn") == {"nvidia": None}  # not on FyreFly, nothing local
        br.save_settings(db, {"fyrefly": {"proteinmpnn": {"mode": "dynamic"}}})
        assert br.choose(db, "proteinmpnn") == "fyrefly"
        st = br.apply(db)
        assert st["proteinmpnn"]["using"] == "fyrefly"
        assert br._current_override(db, CATALOG("proteinmpnn")).startswith("http://127.0.0.1:47999")  # noqa: SLF001
        assert "proteinmpnn" in fcc.cloud_models(db)  # so a submitted job boots its GPU
        # a local deployment wins
        dep._save_deployment(db, "proteinmpnn", {"target": "local", "status": "running", "url": "http://127.0.0.1:47123/x"})  # noqa: SLF001
        assert br.apply(db)["proteinmpnn"]["using"] == "local"
        assert br._current_override(db, CATALOG("proteinmpnn")) == "http://127.0.0.1:47123/x"  # noqa: SLF001
        # pinned to NVIDIA: no override, the built-in default URL
        br.save_settings(db, {"choice": {"proteinmpnn": "nvidia"}})
        assert br.apply(db)["proteinmpnn"]["using"] == "nvidia"
        assert br._current_override(db, CATALOG("proteinmpnn")) is None  # noqa: SLF001
        with pytest.raises(ValueError):
            br.save_settings(db, {"fyrefly": {"proteinmpnn": {"mode": "always"}}})
        br.save_settings(db, {"choice": {"proteinmpnn": "auto"}, "fyrefly": {"proteinmpnn": {"mode": "off"}}})
        dep._save_deployment(db, "proteinmpnn", None)  # noqa: SLF001
        dep.stop_using(db, "proteinmpnn")


def CATALOG(mid):  # noqa: N802
    from phonos_app.helpers.model_catalog import CATALOG_BY_ID

    return CATALOG_BY_ID[mid]


def test_default_provider_routes_offered_models_and_skips_alphagenome(fapp, monkeypatch):  # noqa: F811
    from phonos_app.helpers import backend_router as br

    monkeypatch.setattr(fcc, "connected", lambda db: True)
    monkeypatch.setattr(br, "_nvidia_ok", lambda db: True)
    monkeypatch.setattr(br, "offered", lambda db, refresh=False: ["proteinmpnn", "alphagenome"])
    monkeypatch.setattr(br, "fyrefly_url", lambda db, mid: "http://127.0.0.1:47998/x")
    with fapp.app_context():
        db = _db()
        assert br.settings(db)["default_provider"] == "auto"
        assert br.choose(db, "proteinmpnn") == "fyrefly"  # no local: FyreFly before NVIDIA
        assert "alphagenome" not in br.managed_models(db) and br.choose(db, "alphagenome") == "nvidia"
        br.save_settings(db, {"default_provider": "nvidia"})
        assert br.choose(db, "proteinmpnn") == "nvidia" and "proteinmpnn" not in br.managed_models(db)
        br.save_settings(db, {"default_provider": "fyrefly"})
        assert br.choose(db, "proteinmpnn") == "fyrefly"
        with pytest.raises(ValueError):
            br.save_settings(db, {"default_provider": "cheapest"})
        br.save_settings(db, {"default_provider": "auto"})


# --------------------------------------------------------------------------- round 7: contingents + loading bar
def test_gpu_hour_contingents_block_and_report(capp_clean):
    with capp_clean.app_context():
        db = _db()
        fcc.save_limits(db, {"default_user_monthly_gpu_hours": 1, "users_gpu_hours": {"2": 5}})
        with pytest.raises(ValueError):
            fcc.save_limits(db, {"users_gpu_hours": {"x": 1}})
    who = {"user_id": 1, "project_id": 1}
    fcc._book("boltz2", who, 200, {"X-FFC-Cost-USD": "0.1", "X-FFC-GPU-Seconds": "3000", "X-FFC-Request-Id": "h1"})  # noqa: SLF001
    assert fcc._limit_problem(who) == ""  # noqa: SLF001 - 0.83 h of 1 h
    fcc._book("boltz2", who, 200, {"X-FFC-Cost-USD": "0.1", "X-FFC-GPU-Seconds": "900", "X-FFC-Request-Id": "h2"})  # noqa: SLF001
    assert "contingent" in fcc._limit_problem(who)  # noqa: SLF001 - 1.08 h
    assert fcc._limit_problem({"user_id": 2}) == ""  # noqa: SLF001 - own 5 h
    with capp_clean.app_context():
        u = fcc.user_contingent(_db(), 1)
        assert u["gpu_hours_limit"] == 1 and u["gpu_hours_used"] == pytest.approx(3900 / 3600, abs=1e-3)
        rep = fcc.usage_report(_db(), led.month_of(time.time()))
        me = next(x for x in rep["by_user"] if x["id"] == 1)
        assert me["gpu_hours_limit"] == 1 and me["gpu_hours_pct"] > 100
        _db().execute("DELETE FROM ffc_client_usage")
        fcc.save_limits(_db(), {"default_user_monthly_gpu_hours": 0, "users_gpu_hours": {}})
        _db().commit()


def test_cold_start_progress_for_the_loading_bar(pool, monkeypatch):  # noqa: F811
    monkeypatch.setattr(led, "_now", lambda: pool["clock"]["t"])
    with pool["app"].app_context():
        r = cp.request_model(_db(), "boltz2")
        assert r["progress"]["stage"] == "queued" and r["progress"]["pct"] == 0 and r["progress"]["eta_s"] == 600
    _tick(pool, 1)
    pool["clock"]["t"] += 120
    with pool["app"].app_context():
        p = cp.request_model(_db(), "boltz2")["progress"]
        assert p["label"] in ("Starting the GPU", "Setting up the GPU") and 5 <= p["pct"] <= 45 and p["eta_s"] <= 480


def test_job_progress_is_written_and_cleared(fapp):  # noqa: F811
    with fapp.app_context():
        db = _db()
        uid = db.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()["id"]
        prow = db.execute("SELECT id FROM projects WHERE creator_id = %s ORDER BY id LIMIT 1", (uid,)).fetchone()
        if not prow:
            db.execute("INSERT INTO projects (name, description, creator_id) VALUES (%s, %s, %s)", ("ffc p", "", uid))
            prow = db.execute("SELECT id FROM projects WHERE creator_id = %s ORDER BY id LIMIT 1", (uid,)).fetchone()
        db.execute("DELETE FROM jobs WHERE job_id = 'ffc-prog'")
        db.execute("INSERT INTO jobs (job_id, project_id, creator_id, model, status) VALUES ('ffc-prog', %s, %s, 'type-9', 'processing')",
                   (prow["id"], uid))
        db.commit()
    fcc._job_progress("ffc-prog", {"status": "starting", "progress": {"stage": "setting_up", "label": "Setting up the GPU", "pct": 30, "eta_s": 300}})  # noqa: SLF001
    with fapp.app_context():
        row = _db().execute("SELECT progress, message FROM jobs WHERE job_id = 'ffc-prog'").fetchone()
        p = json.loads(row["progress"])
        assert p["pct"] == 30 and p["kind"] == "gpu" and "Setting up the GPU" in row["message"] and "5 min" in row["message"]
    fcc._job_progress("ffc-prog", None)  # noqa: SLF001
    with fapp.app_context():
        assert _db().execute("SELECT progress FROM jobs WHERE job_id = 'ffc-prog'").fetchone()["progress"] is None
        _db().execute("DELETE FROM jobs WHERE job_id = 'ffc-prog'")
        _db().commit()
