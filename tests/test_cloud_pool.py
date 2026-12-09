"""FyreFly Cloud GPU pool: offers, renting the cheapest fitting spot GPU, setup → deploy → ready, idle delete,
capacity fallback, caps, preemption and the off switch, against a fake Nebius driver.

    .venv/bin/python -m pytest tests/test_cloud_pool.py -q
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import cloud_pool as cp  # noqa: E402
from phonos_app.helpers import cloud_workers as cw  # noqa: E402
from phonos_app.helpers import model_deploy as dep  # noqa: E402
from phonos_app.helpers import nebius_cloud as nc  # noqa: E402
from tests.test_cloud_workers import capp  # noqa: E402,F401
from tests.test_container_manager import flask_app  # noqa: E402,F401
from tests.test_remote_workers import app, data_dir  # noqa: E402,F401

PRICES = {
    ("eu-north1", "gpu-l40s-a"): 0.92, ("eu-north1", "gpu-l40s-d"): 1.30, ("eu-south1", "gpu-rtx6000-a"): 1.45, ("us-central1", "gpu-l40s-a"): 0.50,
    ("eu-north1", "gpu-h100-sxm"): 2.10, ("eu-west2", "gpu-b300-sxm"): 3.40, ("uk-south1", "gpu-h200-sxm"): 2.60,
}


class FakeDriver:
    name = "fake"

    def __init__(self, regions=("eu-north1", "eu-south1", "us-central1", "eu-west2", "uk-south1")):
        self.regions = list(regions)
        self.launched, self.deleted, self.states = [], [], {}
        self.no_capacity = set()
        self.boot_ticks = 1

    def launch(self, offer, name, disk_gb, user_data):
        if (offer["region"], offer["platform"]) in self.no_capacity:
            raise nc.CapacityError("RESOURCE_EXHAUSTED: not enough resources")
        vm_id = f"computeinstance-{len(self.launched) + 1}"
        self.launched.append({"id": vm_id, "offer": offer, "disk_gb": disk_gb, "user_data": user_data})
        self.states[vm_id] = ["starting"] * self.boot_ticks + ["running"]
        return vm_id

    def state(self, vm_id):
        seq = self.states.get(vm_id)
        if not seq:
            return nc.GONE
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def public_ip(self, vm_id):
        return "203.0.113." + vm_id.rsplit("-", 1)[1]

    def delete(self, vm_id):
        self.deleted.append(vm_id)
        self.states.pop(vm_id, None)

    def list_vms(self):
        return list(self.states)


def _reset_pool(app):  # noqa: F811
    from phonos_app.helpers.database import get_db
    from phonos_app.helpers.lab_accounts import set_lab_setting

    with app.app_context():
        db = get_db()
        for key, empty in ((cp.SETTINGS_KEY, "{}"), (cp.VMS_KEY, "{}"), (cp.DEMAND_KEY, "{}"),
                           (cp.ACTIVITY_KEY, "{}"), (cp.SPEND_KEY, "{}"), ("model_deployments", "{}")):
            set_lab_setting(db, key, empty)
        db.commit()


@pytest.fixture()
def pool(capp, monkeypatch):  # noqa: F811
    from phonos_app.helpers.database import get_db

    _reset_pool(capp)
    with capp.app_context():
        cp.save_settings(get_db(), {"enabled": True, "min_compute_capability": 0})  # older tests rank L40S too
    drv = FakeDriver()
    cp.set_driver(drv)
    monkeypatch.setattr(nc, "fetch_spot_prices", lambda timeout=10.0: dict(PRICES))
    clock = {"t": 1_800_000_000.0}
    monkeypatch.setattr(cp, "_now", lambda: clock["t"])
    cp._LAST_TICK.update(t=0.0, sweep=clock["t"])  # noqa: SLF001

    # stand-ins for the SSH setup (task 55, tested on its own) and the model deploy
    def fake_setup(app_, db, cid, **kw):
        tid = "w-" + cid[2:]
        targets = dep._get_json(db, "model_targets", [])  # noqa: SLF001
        targets.append({"id": tid, "name": "pool", "docker_host": "tcp://127.0.0.1:46100", "address": "x (SSH)",
                        "kind": "worker"})
        dep._set_json(db, "model_targets", targets)  # noqa: SLF001
        cw._update(db, cid, state="ready", target_id=tid, busy_until=0)  # noqa: SLF001

    jobs = {}

    def fake_deploy(app_, db, model_id, target_id, **kw):
        jid = f"job-{model_id}"
        jobs[jid] = {"state": "running", "model_id": model_id, "target": target_id}
        return jid

    def fake_get_job(jid):
        return jobs.get(jid)

    monkeypatch.setattr(cw, "start_setup", fake_setup)
    monkeypatch.setattr(dep, "start_deploy", fake_deploy)
    monkeypatch.setattr(dep, "get_job", fake_get_job)
    yield {"app": capp, "driver": drv, "clock": clock, "jobs": jobs}
    cp.set_driver(None)
    _reset_pool(capp)  # nothing left behind for other tests (pool off, no VMs, no demand)


def _db():
    from phonos_app.helpers.database import get_db

    return get_db()


def _tick(p, n=1, advance=5.0):
    for _ in range(n):
        p["clock"]["t"] += advance
        cp.tick(p["app"])


def _finish_deploy(p, model_id):
    """What a finished deploy job leaves behind: job done + a running deployment on the pool VM's target."""
    jid = f"job-{model_id}"
    job = p["jobs"][jid]
    job["state"] = "done"
    with p["app"].app_context():
        dep._save_deployment(_db(), model_id, {"target": job["target"], "status": "running",  # noqa: SLF001
                                               "url": f"http://127.0.0.1:47123/{model_id}/predict"})


# --------------------------------------------------------------------------- offers and eligibility
def test_rank_offers_filters_and_sorts():
    offers = nc.rank_offers(16, max_price=3.0, excluded_prefixes=["us-"], spot_prices=dict(PRICES),
                            regions=["eu-north1", "eu-south1", "us-central1", "eu-west2", "uk-south1"])
    got = [(o["region"], o["platform"], o["price_per_hour"]) for o in offers]
    assert got == [("eu-north1", "gpu-l40s-a", 0.92), ("eu-north1", "gpu-l40s-d", 1.3),
                   ("eu-south1", "gpu-rtx6000-a", 1.45), ("eu-north1", "gpu-h100-sxm", 2.1),
                   ("uk-south1", "gpu-h200-sxm", 2.6)]
    # US excluded, B300 above 3 $/h; a 60 GB model skips the 48 GB L40S
    assert [o["platform"] for o in nc.rank_offers(60, max_price=3.0, excluded_prefixes=["us-"],
                                                  spot_prices=dict(PRICES), regions=["eu-north1", "eu-south1"])] \
        == ["gpu-rtx6000-a", "gpu-h100-sxm"]
    # a region without a configured project is never offered
    assert nc.rank_offers(8, max_price=3.0, excluded_prefixes=[], spot_prices=dict(PRICES), regions=["eu-south1"])[0][
        "region"] == "eu-south1"


def test_min_compute_capability_keeps_l40s_out():
    offers = nc.rank_offers(16, max_price=3.0, excluded_prefixes=["us-"], spot_prices=dict(PRICES),
                            regions=["eu-north1", "eu-south1", "uk-south1"], min_cc=9.0)
    assert offers and all(o["cc"] >= 9.0 for o in offers)
    assert offers[0]["platform"] == "gpu-rtx6000-a"  # cheapest once the L40S are out
    assert cp.DEFAULTS["min_compute_capability"] == 9.0


def test_platforms_missing_from_the_feed_use_list_prices():
    feed = {("uk-south2", "gpu-rtx6000-a"): 1.669, ("eu-north1", "gpu-h100-sxm"): 1.917}  # no L40S, as live
    offers = nc.rank_offers(16, max_price=3.0, excluded_prefixes=["us-"], spot_prices=feed,
                            regions=["eu-north1", "uk-south2"])
    assert [(o["platform"], o["price_source"]) for o in offers][:2] == [("gpu-l40s-a", "list"), ("gpu-l40s-d", "list")]
    assert ("gpu-rtx6000-a", "spot") in [(o["platform"], o["price_source"]) for o in offers]


def test_blackwell_only_for_ready_recipes(pool, monkeypatch):
    assert cp.blackwell_ready("boltz2") is True and cp.blackwell_ready("evo2") is True  # TORCH_CUDA / CUDA 12.8 base
    assert cp.blackwell_ready("diffdock") is False  # third-party image without CUDA 12.8
    assert not [o for o in nc.rank_offers(8, max_price=3.0, excluded_prefixes=[], spot_prices=dict(PRICES),
                                          regions=["eu-south1", "eu-north1"], blackwell_ok=False) if o["cc"] >= 10]
    monkeypatch.setattr(cp, "blackwell_ready", lambda mid: mid != "diffdock")
    pool["driver"].no_capacity.update({("eu-north1", "gpu-l40s-a"), ("eu-north1", "gpu-l40s-d")})
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(pool)
    assert pool["driver"].launched[0]["offer"]["platform"] == "gpu-rtx6000-a"  # Blackwell, boltz2 is ready for it
    with pool["app"].app_context():
        cp.request_model(_db(), "diffdock")  # would fit, but its image cannot use Blackwell: never co-hosted there
    _tick(pool)
    assert len(pool["driver"].launched) == 2 and pool["driver"].launched[1]["offer"]["platform"] == "gpu-h100-sxm"


def test_torch_cuda_choice():
    assert dep.torch_cuda_for(12.0) == "cu128" and dep.torch_cuda_for(10.0) == "cu128"
    assert dep.torch_cuda_for(9.0) == "cu124" and dep.torch_cuda_for(None) == "cu124"


def test_eligibility_and_settings(pool):
    with pool["app"].app_context():
        db = _db()
        assert cp.eligible(db, "alphafold3")["ok"] is False
        assert cp.eligible(db, "boltz2")["ok"] is True
        assert "alphafold3" not in cp.eligible_models(db) and "boltz2" in cp.eligible_models(db)
        with pytest.raises(ValueError):
            cp.save_settings(db, {"max_price_per_hour": 0})
        with pytest.raises(ValueError):
            cp.save_settings(db, {"enabled": "yes"})
        st = cp.save_settings(db, {"idle_minutes": 5, "excluded_region_prefixes": "us-, ca-"})
        assert st["idle_minutes"] == 5 and st["excluded_region_prefixes"] == ["ca-", "us-"]


def test_nebius_config_problem_names_what_is_missing(monkeypatch):
    for k in ("NEBIUS_SA_ID", "NEBIUS_SA_KEY_ID", "NEBIUS_SA_KEY_FILE", "NEBIUS_PROJECTS", "NEBIUS_SUBNETS"):
        monkeypatch.delenv(k, raising=False)
    assert "NEBIUS_SA_ID" in nc.config_problem()
    monkeypatch.setenv("NEBIUS_PROJECTS", "eu-south1=project-a,bad=x")
    monkeypatch.setenv("NEBIUS_SUBNETS", "eu-south1=vpcsubnet-b")
    assert nc.configured_regions() == ["eu-south1"]


# --------------------------------------------------------------------------- the whole life of a pool VM
def test_rent_setup_deploy_ready_then_idle_delete(pool):
    drv = pool["driver"]
    with pool["app"].app_context():
        r = cp.request_model(_db(), "boltz2")
    assert r == {"state": "starting", "stage": "queued"}

    _tick(pool)  # rents the cheapest fitting offer: L40S in eu-north1 (US is cheaper but excluded)
    assert len(drv.launched) == 1
    launched = drv.launched[0]
    assert launched["offer"]["region"] == "eu-north1" and launched["offer"]["platform"] == "gpu-l40s-a"
    assert cw.public_key() in launched["user_data"] and launched["disk_gb"] >= 200
    with pool["app"].app_context():
        assert cp.request_model(_db(), "boltz2")["stage"] == "starting the GPU"

    _tick(pool, 3)  # boots, gets its IP, worker set up → ready (one step per tick)
    with pool["app"].app_context():
        vm = cp.vms(_db())["computeinstance-1"]
        assert vm["state"] == "ready" and vm["host"] == "203.0.113.1" and vm["target_id"]
        rec = cw.get_record(_db(), vm["cloud_id"])
        assert rec["pool_vm"] == "computeinstance-1"
    _tick(pool)  # starts the normal deploy of the model on it
    assert "job-boltz2" in pool["jobs"]
    with pool["app"].app_context():
        assert cp.request_model(_db(), "boltz2")["stage"] == "loading the model"

    _finish_deploy(pool, "boltz2")
    _tick(pool)
    with pool["app"].app_context():
        ready = cp.request_model(_db(), "boltz2")
        assert ready["state"] == "ready" and ready["url"].endswith("/boltz2/predict")
        assert cp.status(_db())["demand"] == []
        cp.job_started(_db(), "boltz2")
    _tick(pool, 1, advance=600)  # a long job: never idle while it runs
    with pool["app"].app_context():
        assert cp.vms(_db())["computeinstance-1"]["state"] == "ready"
        cp.job_finished(_db(), "boltz2")
    _tick(pool, 1, advance=60)
    assert drv.deleted == []
    _tick(pool, 1, advance=125)  # 3 minutes after the last job
    assert drv.deleted == ["computeinstance-1"]
    with pool["app"].app_context():
        db = _db()
        assert cp.vms(db) == {} and "boltz2" not in dep.list_deployments(db)
        assert cw.records(db) == {} and not [t for t in dep.list_targets(db) if t.get("kind") == "worker"]
        assert cp.spend_today(db) > 0


def test_capacity_fallback_and_cohosting(pool):
    drv = pool["driver"]
    drv.no_capacity.update({("eu-north1", "gpu-l40s-a"), ("eu-north1", "gpu-l40s-d")})
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(pool)
    assert drv.launched[0]["offer"]["platform"] == "gpu-rtx6000-a"  # next-cheapest after "no capacity"
    with pool["app"].app_context():
        cp.request_model(_db(), "esm2")  # fits next to boltz2 on the 96 GB GPU, and its recipe is Blackwell-ready
    _tick(pool)
    assert len(drv.launched) == 1
    with pool["app"].app_context():
        assert cp.vms(_db())["computeinstance-1"]["models"] == ["boltz2", "esm2"]


def test_daily_cap_and_max_vms(pool):
    with pool["app"].app_context():
        db = _db()
        cp.save_settings(db, {"max_vms": 1})
        cp.request_model(db, "boltz2")
    _tick(pool)
    pool["driver"].no_capacity.update({("eu-south1", "gpu-rtx6000-a")})
    with pool["app"].app_context():
        cp.request_model(_db(), "evo2")
    _tick(pool)
    assert len(pool["driver"].launched) == 1  # max_vms 1, and evo2 does not fit next to boltz2 on an L40S
    with pool["app"].app_context():
        db = _db()
        cp._add_spend(db, 100.0)  # noqa: SLF001
        cp._set(db, cp.VMS_KEY, {})  # noqa: SLF001
        r = cp.request_model(db, "esm2")
    assert r["state"] == "error" and "cap" in r["error"]


def test_preempted_vm_is_cleaned_up(pool):
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(pool, 3)
    pool["driver"].states["computeinstance-1"] = ["stopped"]
    _tick(pool)
    assert pool["driver"].deleted == ["computeinstance-1"]
    with pool["app"].app_context():
        left = cp.vms(_db())
        assert cw.records(_db()) == {} and "computeinstance-1" not in left
        # the model is still wanted, so a replacement is rented right away (the job is retried, not lost)
        assert [v["models"] for v in left.values()] == [["boltz2"]] and len(pool["driver"].launched) == 2


def test_off_switch_deletes_everything_and_refuses(pool):
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(pool, 3)
    with pool["app"].app_context():
        cp.stop_all(_db())
        assert cp.request_model(_db(), "boltz2")["state"] == "error"
    _tick(pool)
    assert pool["driver"].deleted == ["computeinstance-1"]


def test_boot_timeout_and_orphan_sweep(pool):
    drv = pool["driver"]
    drv.boot_ticks = 10_000  # never becomes ready
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(pool)
    _tick(pool, 1, advance=41 * 60)
    assert drv.deleted == ["computeinstance-1"]
    drv.states["computeinstance-99"] = ["running"]  # labelled VM Phonos has no record of
    cp._LAST_TICK["sweep"] = 0  # noqa: SLF001
    with pool["app"].app_context():
        cp.request_model(_db(), "esm2")
    _tick(pool)
    assert "computeinstance-99" in drv.deleted
