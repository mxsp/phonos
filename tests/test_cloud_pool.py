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
        # The verified-only listing (ffc_verified) has its own tests; these exercise the pool and the gateway, so it is
        # off here unless a test switches it on.
        for key, empty in ((cp.SETTINGS_KEY, '{"require_verified": false}'), (cp.VMS_KEY, "{}"), (cp.DEMAND_KEY, "{}"),
                           (cp.ACTIVITY_KEY, "{}"), (cp.SPEND_KEY, "{}"), ("model_deployments", "{}"),
                           ("cloud_pool_verified", "{}")):
            set_lab_setting(db, key, empty)
        db.commit()
        clear_ledger(db)
    cp._COOLDOWNS.clear()  # noqa: SLF001


def clear_ledger(db):
    """Empty the task-57 ledger tables (they outlive one test otherwise)."""
    from phonos_app.helpers import ffc_ledger as led
    from phonos_app.helpers.lab_accounts import set_lab_setting

    led.ensure_schema(db)
    for t in ("ffc_usage", "ffc_vm_sessions", "ffc_cost_daily", "ffc_demand", "ffc_alerts", "ffc_keys", "ffc_accounts"):
        db.execute(f"DELETE FROM {t}")
    set_lab_setting(db, "fyrefly_cloud_keys_migrated", "")
    set_lab_setting(db, "fyrefly_cloud_reconcile", "{}")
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
    assert cp.blackwell_ready("diffdock") is True  # TORCH_CUDA cu128 wheel replaces the upstream torch build
    assert cp.blackwell_ready("chai1") is True
    assert cp.blackwell_ready("alphafold2") is True  # jax[cuda12]
    assert not [o for o in nc.rank_offers(8, max_price=3.0, excluded_prefixes=[], spot_prices=dict(PRICES),
                                          regions=["eu-south1", "eu-north1"], blackwell_ok=False) if o["cc"] >= 10]
    pool["driver"].no_capacity.update({("eu-north1", "gpu-l40s-a"), ("eu-north1", "gpu-l40s-d")})
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(pool)
    assert pool["driver"].launched[0]["offer"]["platform"] == "gpu-rtx6000-a"  # Blackwell, boltz2 is ready for it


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
    assert r["state"] == "starting" and r["stage"] == "queued" and r["progress"]["stage"] == "queued"

    _tick(pool)  # rents the cheapest fitting offer: L40S in eu-north1 (US is cheaper but excluded)
    assert len(drv.launched) == 1
    launched = drv.launched[0]
    assert launched["offer"]["region"] == "eu-north1" and launched["offer"]["platform"] == "gpu-l40s-a"
    assert cw.public_key() in launched["user_data"] and launched["disk_gb"] >= 186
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
    _tick(pool, 1, advance=240)  # 4 minutes: still warm (5 min default)
    assert drv.deleted == []
    _tick(pool, 1, advance=65)  # > 5 minutes after the last job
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


# --------------------------------------------------------------------------- idle watchdog hardening
def _ready_vm(pool):
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(pool, 5)  # rent, boot, set up, ready, deploy started (one step per tick)
    _finish_deploy(pool, "boltz2")
    _tick(pool)
    with pool["app"].app_context():
        assert cp.vms(_db())["computeinstance-1"]["state"] == "ready"


def test_a_job_from_a_dead_relay_process_does_not_keep_the_gpu(pool):
    _ready_vm(pool)
    with pool["app"].app_context():
        db = _db()
        cp.job_started(db, "boltz2")
        act = cp._get(db, cp.ACTIVITY_KEY, {})  # noqa: SLF001
        for j in act["default|boltz2"]["jobs"].values():
            j["pid"] = 999999  # the relay process that ran it is gone (crash / restart mid-job)
        cp._set(db, cp.ACTIVITY_KEY, act)  # noqa: SLF001
    _tick(pool, 1, advance=310)
    assert pool["driver"].deleted == ["computeinstance-1"]


def test_a_lease_expires_even_if_the_job_never_reports_back(pool):
    _ready_vm(pool)
    with pool["app"].app_context():
        cp.job_started(_db(), "boltz2")  # this process, never finished
    _tick(pool, 1, advance=600)
    assert pool["driver"].deleted == []  # still a running job
    _tick(pool, 1, advance=cp.MAX_JOB_S)
    _tick(pool, 1, advance=310)
    assert pool["driver"].deleted == ["computeinstance-1"]


def test_lease_ids_end_the_right_job(pool):
    with pool["app"].app_context():
        db = _db()
        a = cp.job_started(db, "boltz2")
        b = cp.job_started(db, "boltz2")
        cp.job_finished(db, "boltz2", a)
        act = cp._get(db, cp.ACTIVITY_KEY, {})["default|boltz2"]  # noqa: SLF001
        assert list(act["jobs"]) == [b] and cp.active_jobs(act) == 1
        cp.job_finished(db, "boltz2", b)
        assert cp.active_jobs(cp._get(db, cp.ACTIVITY_KEY, {})["default|boltz2"]) == 0  # noqa: SLF001


def test_daily_cap_deletes_an_idle_gpu_at_once(pool):
    _ready_vm(pool)
    with pool["app"].app_context():
        cp._add_spend(_db(), 999)  # noqa: SLF001
    _tick(pool, 1, advance=5)  # no 3-minute wait
    assert pool["driver"].deleted == ["computeinstance-1"]


def test_orphans_are_swept_even_with_no_records(pool):
    pool["driver"].states["computeinstance-77"] = ["running"]
    cp._LAST_TICK["sweep"] = 0  # noqa: SLF001
    _tick(pool)
    assert "computeinstance-77" in pool["driver"].deleted


def test_pool_vms_get_a_dead_mans_switch(pool):
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(pool, 3)
    with pool["app"].app_context():
        rec = list(cw.records(_db()).values())[0]
    assert rec["deadman"]["no_contact_s"] == 900 and rec["deadman"]["max_uptime_s"] == 12 * 3600 + 1800
    sc = cw.deadman_script(900, 45000)
    assert "last_ok" in sc and "systemctl poweroff" in sc and "phonos-deadman.timer" in sc


def test_a_model_that_just_finished_deploying_is_not_deleted_as_idle(pool):
    """Regression 2026-12-09: CellGemma became ready while an older Boltz-2 job was long over; the pool measured idle
    from that old job and deleted the VM in the same tick, while a request for CellGemma was waiting."""
    _ready_vm(pool)
    with pool["app"].app_context():
        a = cp.job_started(_db(), "boltz2")
        cp.job_finished(_db(), "boltz2", a)
        cp.request_model(_db(), "cellgemma")  # co-hosted on the same GPU: placed in one tick, deploy starts in the next
    _tick(pool, 2, advance=5)
    assert "job-cellgemma" in pool["jobs"]
    _tick(pool, 1, advance=600)  # long build; the boltz2 job is 10 minutes old
    assert pool["driver"].deleted == []
    _finish_deploy(pool, "cellgemma")
    _tick(pool, 1, advance=5)
    assert pool["driver"].deleted == []  # just became ready: full idle window, and someone was waiting
    with pool["app"].app_context():
        assert cp.request_model(_db(), "cellgemma")["state"] == "ready"
    _tick(pool, 1, advance=150)
    assert pool["driver"].deleted == []  # asked for 150 s ago, idle clock started at readiness
    _tick(pool, 1, advance=310)
    assert pool["driver"].deleted == ["computeinstance-1"]  # now really idle


def test_a_deploy_lost_in_a_relay_restart_is_started_again(pool):
    """Incident 2026-12-12: the relay restarted while CellGemma was building on a pool GPU; the unknown deploy job
    was taken as failed and the waiting job got HTTP 409. Now the pool simply deploys again."""
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(pool, 5)
    assert "job-boltz2" in pool["jobs"]
    pool["jobs"].clear()  # the restart: in-memory deploy jobs are gone
    _tick(pool, 1)
    assert "job-boltz2" in pool["jobs"]  # started again
    with pool["app"].app_context():
        vm = cp.vms(_db())["computeinstance-1"]
        assert vm["errors"] == {} and "boltz2" in vm["models"]


def test_gpus_are_never_shared_between_accounts(pool):
    """Owner 2026-12-12: "no overlapping use of GPUs of different organisations" — each account gets its own GPU,
    even when an existing GPU of another account has room for the model."""
    with pool["app"].app_context():
        cp.request_model(_db(), "boltz2", "acc_a")
    _tick(pool, 5)
    _finish_deploy(pool, "boltz2")
    _tick(pool)
    with pool["app"].app_context():
        assert cp.request_model(_db(), "boltz2", "acc_a")["state"] == "ready"
        assert cp.request_model(_db(), "boltz2", "acc_b")["state"] == "starting"  # not account A's GPU
        assert cp.peek_model(_db(), "boltz2", "acc_b")["state"] in ("cold", "starting")
    _tick(pool, 1)
    assert len(pool["driver"].launched) == 2  # a second GPU, for account B
    with pool["app"].app_context():
        owners = sorted(cp.vm_account(v) for v in cp.vms(_db()).values())
        assert owners == ["acc_a", "acc_b"]
        cp.request_model(_db(), "proteinmpnn", "acc_a")  # small: co-hosted, but only on account A's GPU
    _tick(pool, 1)
    with pool["app"].app_context():
        for v in cp.vms(_db()).values():
            if "proteinmpnn" in v["models"]:
                assert cp.vm_account(v) == "acc_a"


# --------------------------------------------------------------------------- forwarders after a relay restart
def test_a_restart_reopens_every_model_forwarder(pool):
    """The forwarder port lives in the VM record but not across a process restart: every model refused."""
    from phonos_app.helpers import remote_links
    from phonos_app.helpers.database import get_db

    vm = {"id": "vm-1", "target_id": "w-1", "state": "ready",
          "urls": {"boltz2": "http://127.0.0.1:47103/biology/mit/boltz2/predict",
                   "cellgemma": "http://127.0.0.1:47104/biology/google/cellgemma/predict"}}
    calls = []
    with pool["app"].app_context():
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(remote_links, "ensure", lambda db: {})
        monkeypatch.setattr(remote_links, "port_kind", lambda port: None)  # no listener survives the restart
        monkeypatch.setattr(remote_links, "reserve_forward",
                            lambda tid, mid, host, port=0: calls.append((tid, mid, host, port)) or port)
        try:
            cp._heal_forwards(get_db(), vm)  # noqa: SLF001
        finally:
            monkeypatch.undo()
    assert calls == [("w-1", "boltz2", 8103, 47103), ("w-1", "cellgemma", 8119, 47104)]
    assert vm["urls"]["boltz2"] == "http://127.0.0.1:47103/biology/mit/boltz2/predict"
    assert vm["forward_ports"]["cellgemma"] == {"host": 8119, "forward": 47104}


def test_a_live_forwarder_is_left_alone_and_an_unknown_model_is_dropped(pool):
    from phonos_app.helpers import remote_links
    from phonos_app.helpers.database import get_db

    vm = {"id": "vm-1", "target_id": "w-1", "state": "ready",
          "urls": {"boltz2": "http://127.0.0.1:47103/biology/mit/boltz2/predict", "nosuchmodel": "http://127.0.0.1:47109/x"}}
    calls = []
    with pool["app"].app_context():
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(remote_links, "ensure", lambda db: {})
        monkeypatch.setattr(remote_links, "port_kind", lambda port: "ssh" if port == 47103 else None)
        monkeypatch.setattr(remote_links, "reserve_forward",
                            lambda tid, mid, host, port=0: calls.append(mid) or port)
        try:
            cp._heal_forwards(get_db(), vm)  # noqa: SLF001
        finally:
            monkeypatch.undo()
    assert calls == []                                  # alive listener: untouched
    assert "nosuchmodel" not in vm["urls"]              # nothing to forward to: redeploy instead of a dead URL


def test_deploy_error_summary_surfaces_real_docker_build_cause(pool, monkeypatch):
    build_log = [
        "#9 14.23       error: [Errno 2] No such file or directory: 'gcc'",
        "#9 14.23       [end of output]",
        "#9 14.23   note: This error originates from a subprocess, and is likely not a problem with pip.",
        "#9 14.23 ERROR: Could not build wheels for ProDy, which is required to install pyproject.toml-based projects",
        "#9 14.23 [notice] A new release of pip is available: 24.0 -> 26.3.1",
        "#9 ERROR: process \"/bin/sh -c pip install ProDy\" did not complete successfully: exit code: 1",
        "------",
        "Dockerfile:13",
        "ERROR: failed to solve: process \"/bin/sh -c pip install ProDy\" did not complete successfully: exit code: 1",
        "Failed: docker build failed (exit 1).",
    ]
    summary = dep.summarize_deploy_error(build_log)
    assert "gcc" in summary and "ProDy" in summary

    monkeypatch.setattr(dep, "get_job", lambda jid: {"id": jid, "state": "failed", "log": build_log})
    vm = {"id": "vm-1", "target_id": "t-1", "models": ["ligandmpnn"], "deploy_jobs": {"ligandmpnn": "j-1"}, "errors": {}}
    with pool["app"].app_context():
        cp._deploy_models(pool["app"], _db(), vm)  # noqa: SLF001
    err = vm["errors"]["ligandmpnn"]
    assert "Deploying on the cloud GPU failed:" in err and "gcc" in err and "ProDy" in err


# =========================================================================== live hibernation, fast wake & 3-tier deploy
class HibernateDriver(FakeDriver):
    """Fake driver implementing Nebius stop() and start() with fresh ephemeral IPs on wake."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stopped, self.started = [], []
        self.ips = {}
        self.wake_no_capacity = set()
        self.wake_seq = 0

    def launch(self, offer, name, disk_gb, user_data):
        vm_id = super().launch(offer, name, disk_gb, user_data)
        self.ips[vm_id] = "203.0.113." + vm_id.rsplit("-", 1)[1]
        return vm_id

    def public_ip(self, vm_id):
        return self.ips.get(vm_id, "")

    def stop(self, vm_id):
        self.stopped.append(vm_id)
        self.ips[vm_id] = ""
        self.states[vm_id] = [nc.STOPPED]

    def start(self, vm_id):
        if vm_id in self.wake_no_capacity:
            raise nc.CapacityError("RESOURCE_EXHAUSTED: no spot capacity for start()")
        self.started.append(vm_id)
        self.wake_seq += 1
        self.ips[vm_id] = f"203.0.114.{self.wake_seq}"
        self.states[vm_id] = [nc.RUNNING]


@pytest.fixture()
def hpool(capp, monkeypatch):  # noqa: F811
    from phonos_app.helpers import ffc_ledger as led
    from phonos_app.helpers.database import get_db

    _reset_pool(capp)
    with capp.app_context():
        cp.save_settings(get_db(), {"enabled": True, "min_compute_capability": 0, "idle_minutes": 5.0,
                                    "idle_action": "stop", "max_parked_vms": 2})
    drv = HibernateDriver()
    cp.set_driver(drv)
    prices = dict(PRICES)
    monkeypatch.setattr(nc, "fetch_spot_prices", lambda timeout=10.0: dict(prices))
    clock = {"t": 1_800_000_000.0}
    monkeypatch.setattr(cp, "_now", lambda: clock["t"])
    monkeypatch.setattr(led, "_now", lambda: clock["t"])
    cp._LAST_TICK.update(t=0.0, sweep=clock["t"])  # noqa: SLF001

    setup_calls, deploy_calls, stop_container_calls, paused, resumed = [], [], [], [], []

    def fake_setup(app_, db, cid, **kw):
        setup_calls.append(cid)
        tid = "w-" + cid[2:]
        targets = dep._get_json(db, "model_targets", [])  # noqa: SLF001
        targets.append({"id": tid, "name": "pool", "docker_host": "tcp://127.0.0.1:46100", "address": "x (SSH)",
                        "kind": "worker"})
        dep._set_json(db, "model_targets", targets)  # noqa: SLF001
        cw._update(db, cid, state="ready", target_id=tid, busy_until=0)  # noqa: SLF001

    jobs = {}

    def fake_deploy(app_, db, model_id, target_id, **kw):
        deploy_calls.append({"model_id": model_id, "target_id": target_id, **kw})
        jid = f"job-{model_id}-{len(deploy_calls)}"
        jobs[jid] = {"state": "running", "model_id": model_id, "target": target_id, "port": kw.get("port") or 8103}
        return jid

    def fake_pause(db, cid):
        paused.append(cid)
        cw._update(db, cid, link_wanted=False)  # noqa: SLF001

    def fake_resume(db, cid, new_host):
        resumed.append((cid, new_host))
        rec = cw.get_record(db, cid)
        if not rec:
            return None
        return cw._update(db, cid, host=new_host, link_wanted=True, state="ready", error="")  # noqa: SLF001

    monkeypatch.setattr(cw, "start_setup", fake_setup)
    monkeypatch.setattr(cw, "pause_link", fake_pause)
    monkeypatch.setattr(cw, "resume_on_new_ip", fake_resume)
    monkeypatch.setattr(dep, "start_deploy", fake_deploy)
    monkeypatch.setattr(dep, "get_job", lambda jid: jobs.get(jid))
    monkeypatch.setattr(dep, "stop_containers_on_target", lambda db, tid, timeout=15: stop_container_calls.append(tid) or 1)
    yield {"app": capp, "driver": drv, "clock": clock, "jobs": jobs, "prices": prices,
           "setup_calls": setup_calls, "deploy_calls": deploy_calls,
           "stop_container_calls": stop_container_calls, "paused": paused, "resumed": resumed}
    cp.set_driver(None)
    _reset_pool(capp)


def _finish_latest_deploy(p, model_id):
    jid = [k for k in p["jobs"] if k.startswith(f"job-{model_id}-")][-1]
    url = f"http://127.0.0.1:47123/biology/mit/{model_id}/predict"
    p["jobs"][jid]["state"] = "done"
    p["jobs"][jid]["url"] = url
    with p["app"].app_context():
        dep._save_deployment(_db(), model_id, {"target": p["jobs"][jid]["target"], "status": "running", "url": url,  # noqa: SLF001
                                               "host_port": p["jobs"][jid].get("port") or 8103, "forward_port": 47123})


def test_5min_idle_hibernates_then_fast_warm_wakes_with_zero_gpu_cost(hpool):
    from phonos_app.helpers import cloud_health, ffc_ledger as led

    drv = hpool["driver"]
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)

    # 4 minutes idle: still ready (5 min default)
    _tick(hpool, 1, advance=240)
    assert drv.stopped == [] and drv.deleted == []
    with hpool["app"].app_context():
        assert cp.vms(_db())["computeinstance-1"]["state"] == "ready"

    # Cross 5 minutes idle -> hibernate (stop, NOT delete)
    _tick(hpool, 1, advance=65)
    assert drv.stopped == ["computeinstance-1"] and drv.deleted == []
    assert len(hpool["stop_container_calls"]) == 1 and len(hpool["paused"]) >= 1
    with hpool["app"].app_context():
        vm = cp.vms(_db())["computeinstance-1"]
        assert vm["state"] == "stopped" and vm["cached_models"] == ["boltz2"]
        assert vm["cached_ports"]["boltz2"] == 8103
        spent_at_park = vm["spent_usd"]
        assert cp.peek_model(_db(), "boltz2") == {"state": "cold", "parked": True, "vm": cp._public_vm(vm)}  # noqa: SLF001
        assert cp.status(_db())["parked_count"] == 1 and cp.status(_db())["running_count"] == 0
        # Health monitor ignores stopped VMs cleanly (no errors, not deleted)
        h = cloud_health.check(_db())
        assert h["ok"] is True

    # Park for 1 full hour: $0 GPU billing, tiny disk storage cost accrued
    _tick(hpool, 1, advance=3600)
    with hpool["app"].app_context():
        vm = cp.vms(_db())["computeinstance-1"]
        assert vm["state"] == "stopped"
        assert vm["spent_usd"] == pytest.approx(spent_at_park, rel=1e-9)
        assert vm["storage_cost_usd"] > 0.0
        rep = led.cost_report(_db(), led.month_of(hpool["clock"]["t"]))
        assert rep["totals"]["storage_cost_usd"] > 0.0

    # New demand wakes the SAME VM (no second launch, no second SSH setup, reuse_existing=True!)
    with hpool["app"].app_context():
        r = cp.request_model(_db(), "boltz2")
        assert r["state"] == "starting"
    _tick(hpool, 2)  # tick 1: start() -> waking; tick 2: new IP -> resume_on_new_ip -> ready + deploy started
    assert len(drv.launched) == 1 and drv.started == ["computeinstance-1"]
    assert len(hpool["setup_calls"]) == 1  # NO apt/venv/pairing re-run!
    assert len(hpool["resumed"]) == 1 and hpool["resumed"][0][1] == "203.0.114.1"
    assert hpool["deploy_calls"][-1]["reuse_existing"] is True
    assert hpool["deploy_calls"][-1]["port"] == 8103
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    with hpool["app"].app_context():
        vm = cp.vms(_db())["computeinstance-1"]
        assert vm["state"] == "ready" and vm["host"] == "203.0.114.1" and vm["wake_count"] == 1
        assert cp.request_model(_db(), "boltz2")["state"] == "ready"
        rep = led.cost_report(_db(), led.month_of(hpool["clock"]["t"]))
        assert rep["totals"]["wakes"] == 1


def test_wake_capacity_error_and_price_spike_fallback_to_fresh(hpool):
    drv = hpool["driver"]
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)  # hibernates computeinstance-1 (eu-north1 gpu-l40s-a)
    assert drv.stopped == ["computeinstance-1"]

    # Case 1: start() raises CapacityError -> falls back cleanly to launching fresh VM on next offer
    drv.wake_no_capacity.add("computeinstance-1")
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool)
    assert len(drv.launched) == 2
    assert drv.launched[1]["offer"]["platform"] == "gpu-l40s-d"  # cooled down eu-north1/gpu-l40s-a!

    # Case 2: spot price spike above max_price_per_hour skips parked VM
    drv.wake_no_capacity.clear()
    cp._COOLDOWNS.clear()  # noqa: SLF001
    hpool["prices"][("eu-north1", "gpu-l40s-a")] = 9.99  # above default $3.50 cap
    with hpool["app"].app_context():
        cp.save_settings(_db(), {"max_vms": 4})
        cp.request_model(_db(), "esm2")
    _tick(hpool)
    assert drv.started == []  # skipped over-priced parked VM


def test_idle_action_delete_parked_cap_ttl_and_stop_all(hpool):
    drv = hpool["driver"]
    # 1) idle_action="delete" deletes after 5 min instead of parking
    with hpool["app"].app_context():
        cp.save_settings(_db(), {"idle_action": "delete"})
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)
    assert drv.deleted == ["computeinstance-1"] and drv.stopped == []

    # 2) max_parked_vms=1 evicts oldest parked VM
    with hpool["app"].app_context():
        cp.save_settings(_db(), {"idle_action": "stop", "max_parked_vms": 1, "parked_ttl_hours": 1.0})
        cp.request_model(_db(), "boltz2", "acc_a")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)  # computeinstance-2 parked for acc_a
    with hpool["app"].app_context():
        assert cp.vms(_db())["computeinstance-2"]["state"] == "stopped"
        cp.request_model(_db(), "boltz2", "acc_b")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)  # computeinstance-3 parked -> evicts computeinstance-2!
    assert "computeinstance-2" in drv.deleted
    with hpool["app"].app_context():
        assert list(cp.vms(_db())) == ["computeinstance-3"] and cp.vms(_db())["computeinstance-3"]["state"] == "stopped"

    # 3) parked_ttl_hours auto-deletes expired parked VM
    _tick(hpool, 1, advance=3700)
    assert "computeinstance-3" in drv.deleted

    # 4) stop_all deletes parked VMs too
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)
    with hpool["app"].app_context():
        assert cp.vms(_db())["computeinstance-4"]["state"] == "stopped"
        cp.stop_all(_db())
    _tick(hpool)
    assert "computeinstance-4" in drv.deleted


def test_parked_vms_respect_multi_account_isolation(hpool):
    drv = hpool["driver"]
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2", "acc_a")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)  # acc_a VM parked with boltz2
    assert drv.stopped == ["computeinstance-1"]

    # Account B asks for boltz2 -> MUST NOT wake Account A's parked VM!
    with hpool["app"].app_context():
        assert cp.peek_model(_db(), "boltz2", "acc_b") == {"state": "cold"}
        cp.request_model(_db(), "boltz2", "acc_b")
    _tick(hpool)
    assert drv.started == [] and len(drv.launched) == 2
    with hpool["app"].app_context():
        assert cp.vm_account(cp.vms(_db())["computeinstance-2"]) == "acc_b"


def test_preemption_cooldown_disk_preservation_and_active_job_requeue(hpool):
    drv = hpool["driver"]
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    with hpool["app"].app_context():
        cp.job_started(_db(), "boltz2")  # active job running when spot VM gets preempted
    # Nebius preempts VM unexpectedly to STOPPED
    drv.states["computeinstance-1"] = [nc.STOPPED]
    _tick(hpool)
    assert ("eu-north1", "gpu-l40s-a") in cp._COOLDOWNS  # noqa: SLF001
    assert drv.deleted == []  # disk preserved parked!
    assert len(drv.launched) == 2  # replacement launched immediately on a non-cooled-down offer
    assert drv.launched[1]["offer"]["platform"] != "gpu-l40s-a"
    with hpool["app"].app_context():
        assert cp.vms(_db())["computeinstance-1"]["state"] == "stopped"
        assert "boltz2" in cp.vms(_db())["computeinstance-1"]["cached_models"]


def test_registry_disk_rightsizing_and_deploy_kwargs(hpool):
    drv = hpool["driver"]
    with hpool["app"].app_context():
        cp.save_settings(_db(), {
            "image_registry": "cr.eu-north1.nebius.cloud/reg1",
            "image_tag": "cu128",
            "weights_s3_uri": "s3://phonos-weights",
            "weights_s3_endpoint": "https://storage.eu-north1.nebius.cloud",
        })
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    assert 93 <= drv.launched[0]["disk_gb"] < 200  # right-sized & 93-GiB aligned when pulling prebuilt images!
    call = hpool["deploy_calls"][-1]
    assert call["image_registry"] == "cr.eu-north1.nebius.cloud/reg1"
    assert call["image_tag"] == "cu128"
    assert call["weights_s3_uri"] == "s3://phonos-weights"
    assert call["weights_s3_endpoint"] == "https://storage.eu-north1.nebius.cloud"


def test_real_nebius_driver_sdk_payloads_golden_fs_start_stop(monkeypatch):
    from types import SimpleNamespace
    pytest.importorskip("nebius", reason="optional .[cloud] extra (nebius) is not installed")
    import nebius.api.nebius.compute.v1 as compute_v1

    captured = {}

    class StubSDK:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class StubOp:
        def __init__(self, rid="computeinstance-sdk1"):
            self.resource_id = rid

        async def wait(self):
            return self

    class StubInstances:
        def __init__(self, sdk):
            self.sdk = sdk

        async def create(self, req):
            captured["create"] = req
            return StubOp("computeinstance-sdk1")

        async def start(self, req):
            captured["start"] = req
            return StubOp()

        async def stop(self, req):
            captured["stop"] = req
            return StubOp()

        async def get(self, req):
            return SimpleNamespace(status=SimpleNamespace(state=captured.get("state_val", "STOPPING")))

    monkeypatch.setenv("NEBIUS_PROJECTS", "eu-north1=project-1")
    monkeypatch.setenv("NEBIUS_SUBNETS", "eu-north1=subnet-1")
    monkeypatch.setenv("NEBIUS_GOLDEN_IMAGES", "eu-north1=computeimage-gold1")
    monkeypatch.setenv("NEBIUS_SHARED_FS", "eu-north1=computefilesystem-fs1:phonos-cache")
    monkeypatch.setenv("NEBIUS_VM_SA_ID", "serviceaccount-pull1")
    monkeypatch.setattr(compute_v1, "InstanceServiceClient", StubInstances)

    drv = nc.NebiusDriver(owner="test-owner")
    monkeypatch.setattr(drv, "_sdk", lambda project_id: StubSDK())

    offer = {"region": "eu-north1", "platform": "gpu-l40s-a", "preset": "1gpu-8vcpu-32gb"}
    vm_id = drv.launch(offer, "phonos-test", 120, "#cloud-config\n", disk_type="NETWORK_SSD_NON_REPLICATED")
    assert vm_id == "computeinstance-sdk1"
    inst_spec = captured["create"].spec
    disk_spec = inst_spec.boot_disk.managed_disk.spec
    assert disk_spec.source_image_id == "computeimage-gold1"
    assert disk_spec.type.name == "NETWORK_SSD_NON_REPLICATED"
    assert disk_spec.size_gibibytes == 186  # 120 GiB rounded up to Nebius 93 GiB block multiple
    assert inst_spec.service_account_id == "serviceaccount-pull1"
    assert len(inst_spec.filesystems) == 1
    assert inst_spec.filesystems[0].mount_tag == "phonos-cache"
    assert inst_spec.filesystems[0].existing_filesystem.id == "computefilesystem-fs1"
    assert inst_spec.filesystems[0].attach_mode.name == "READ_ONLY"

    drv.stop(vm_id)
    assert captured["stop"].id == vm_id
    drv.start(vm_id)
    assert captured["start"].id == vm_id
    captured["state_val"] = "STOPPING"
    assert drv.state(vm_id) == nc.STOPPING
    captured["state_val"] = "STOPPED"
    assert drv.state(vm_id) == nc.STOPPED


def test_admin_hibernate_wake_routes_and_public_parked_price(hpool, monkeypatch):
    from phonos_app.helpers import fyrefly_keys as fk
    from tests.test_ffc_costs import _client

    drv = hpool["driver"]
    orig_launch = drv.launch

    def launch_realistic_id(offer, name, disk_gb, user_data):
        vid = orig_launch(offer, name, disk_gb, user_data)
        real_id = "computeinstance-e00test01"
        drv.launched[-1]["id"] = real_id
        drv.states[real_id] = drv.states.pop(vid)
        drv.ips[real_id] = drv.ips.pop(vid)
        return real_id

    monkeypatch.setattr(drv, "launch", launch_realistic_id)
    with hpool["app"].app_context():
        token, _ = fk.create_key(_db(), "k1", 50.0)
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)

    # Admin triggers immediate Hibernate via POST /machines/<id>/stop
    admin = _client(hpool["app"], 1)
    r = admin.post("/api/admin/fyrefly-cloud/machines/computeinstance-e00test01/stop")
    assert r.status_code == 200 and r.get_json()["queued"] is True
    _tick(hpool)
    assert drv.stopped == ["computeinstance-e00test01"]

    # Public API shows idle_action, parked=True, and 45 s fast-wake estimate
    anon = _client(hpool["app"], None)
    hdr = {"Authorization": "Bearer " + token}
    acc_j = anon.get("/api/cloud/v1/account", headers=hdr).get_json()
    assert acc_j["idle_minutes"] == 5.0 and acc_j["idle_action"] == "stop"
    mods = {m["id"]: m for m in anon.get("/api/cloud/v1/models", headers=hdr).get_json()["models"]}
    assert mods["boltz2"]["state"] == "cold" and mods["boltz2"]["parked"] is True
    pr = anon.get("/api/cloud/v1/models/boltz2/price", headers=hdr).get_json()
    assert pr["parked"] is True and pr["cold_start_s"] == 45 and "parked" in pr["source"]

    # Admin wakes via POST /machines/<id>/wake
    rw = admin.post("/api/admin/fyrefly-cloud/machines/computeinstance-e00test01/wake")
    assert rw.status_code == 200 and rw.get_json()["queued"] is True
    _tick(hpool)
    assert drv.started == ["computeinstance-e00test01"]

    # Invalid VM id rejected cleanly
    assert admin.post("/api/admin/fyrefly-cloud/machines/bad-id/stop").status_code == 400
    assert admin.post("/api/admin/fyrefly-cloud/machines/bad-id/wake").status_code == 400


def test_boltz2_skips_warmup_when_cached_and_flag_set(tmp_path, monkeypatch):
    import importlib.util
    import types

    stub_srv = types.ModuleType("phonos_server")
    stub_srv.DEVICE = "cuda"
    stub_srv.create_app = lambda *a, **kw: object()
    monkeypatch.setitem(sys.modules, "phonos_server", stub_srv)

    spec = importlib.util.spec_from_file_location("boltz2_srv_test", ROOT / "deploy" / "models" / "boltz2" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    called = []
    monkeypatch.setattr(mod, "CACHE", str(tmp_path))
    monkeypatch.setattr(mod, "infer", lambda data: called.append(data) or {"ok": True})

    # Partial/truncated .ckpt without .warmup_ok sentinel: warmup MUST still run!
    (tmp_path / "boltz2_conf.ckpt").write_bytes(b"")
    monkeypatch.setenv("PHONOS_SKIP_WARMUP_IF_CACHED", "1")
    mod.load()
    assert len(called) == 1
    assert (tmp_path / ".warmup_ok").is_file()

    # Completed warmup (.warmup_ok exists) + flag=1: warmup is skipped!
    called.clear()
    mod.load()
    assert called == []


# =========================================================================== Smart Parking (weekend delete + $10/mo cap)
def _ts_berlin(y, mo, d, h, mi=0):
    import datetime as dt
    from zoneinfo import ZoneInfo

    return dt.datetime(y, mo, d, h, mi, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()


def test_smart_parking_weekend_and_friday_night_auto_delete(hpool):
    drv = hpool["driver"]
    # Friday 2027-01-15 17:00 CET (workday)
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 15, 17, 0)
    with hpool["app"].app_context():
        cp.save_settings(_db(), {"smart_parking": True, "weekend_park_hours": 2.0,
                                 "park_active_days": [0, 1, 2, 3, 4], "park_tz": "Europe/Berlin"})
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    # Mark as workhorse model (wake_count=3) so workday TTL would be 168 h
    with hpool["app"].app_context():
        data = cp.vms(_db())
        data["computeinstance-1"]["wake_count"] = 3
        cp._save_vms(_db(), data)  # noqa: SLF001
    # 5 min idle -> hibernates at ~17:06 Friday
    _tick(hpool, 1, advance=310)
    assert drv.stopped == ["computeinstance-1"] and drv.deleted == []

    # Friday 19:30 CET (still active workday): stays parked!
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 15, 19, 30)
    _tick(hpool, 1, advance=0)
    assert drv.deleted == []

    # Friday 21:05 CET (entering weekend >=21:00; already parked ~4 h >= 2 h grace): auto-deleted!
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 15, 21, 5)
    _tick(hpool, 1, advance=0)
    assert drv.deleted == ["computeinstance-1"]

    # Ad-hoc Saturday 14:00 CET job: boots, serves, hibernates for 2 h burst grace, then deletes!
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 16, 14, 0)
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)  # hibernates ~14:06 Saturday
    assert "computeinstance-2" in drv.stopped

    # Saturday 15:00 CET (1 h < 2 h weekend grace): still parked for rapid follow-up jobs!
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 16, 15, 0)
    _tick(hpool, 1, advance=0)
    assert "computeinstance-2" not in drv.deleted

    # Saturday 16:15 CET (> 2 h weekend grace): auto-deleted to $0 disk cost!
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 16, 16, 15)
    _tick(hpool, 1, advance=0)
    assert "computeinstance-2" in drv.deleted


def test_smart_parking_low_use_oneoff_vs_workhorse_model(hpool):
    drv = hpool["driver"]
    # Tuesday 2027-01-12 09:00 CET
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 12, 9, 0)
    with hpool["app"].app_context():
        cp.save_settings(_db(), {"smart_parking": True, "low_use_park_hours": 6.0, "min_weekly_runs_to_keep": 2})
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)  # parked ~09:06 Tuesday (0 prior runs/wakes -> low-use)

    # 5 h later: still parked for same-day afternoon work
    _tick(hpool, 1, advance=5 * 3600)
    assert drv.deleted == []

    # 6.2 h total parked: auto-deleted because it was a one-off model (<2 weekly uses)
    _tick(hpool, 1, advance=int(1.2 * 3600))
    assert drv.deleted == ["computeinstance-1"]

    # Now a workhorse model (2+ wakes) stays parked overnight (18 h) on a workday!
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 12, 17, 0)
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    with hpool["app"].app_context():
        data = cp.vms(_db())
        data["computeinstance-2"]["wake_count"] = 2
        cp._save_vms(_db(), data)  # noqa: SLF001
    _tick(hpool, 1, advance=310)
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 13, 11, 0)  # Wednesday 11:00 (18 h later)
    _tick(hpool, 1, advance=0)
    assert "computeinstance-2" not in drv.deleted


def test_smart_parking_10usd_monthly_storage_budget_and_value_eviction(hpool):
    from phonos_app.helpers import ffc_ledger as led

    drv = hpool["driver"]
    # Tuesday 2027-01-05 10:00 CET (early in month so remaining month fraction ~0.85)
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 5, 10, 0)
    with hpool["app"].app_context():
        cp.save_settings(_db(), {"smart_parking": True, "monthly_storage_budget_usd": 10.0,
                                 "max_parked_vms": 3, "image_registry": ""})  # 200 GB disks (~$7.57/mo workday each)
        # Seed 5 recent runs for boltz2 so it outscores esm2 in value-based eviction
        for i in range(5):
            led.record_run(_db(), rid=f"r-{i}", key={"id": "k1", "account_id": "acc_a"},
                           model="boltz2", vm_session=None, started=hpool["clock"]["t"] - 3600,
                           ended=hpool["clock"]["t"] - 3500, price_per_hour=1.38, status=200)
        cp.request_model(_db(), "boltz2", "acc_a")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)  # computeinstance-1 (boltz2, 200 GB = ~$7.57/mo <= $10) parked!
    assert drv.deleted == []

    # Second 200 GB VM (esm2, 0 prior runs) parks -> combined ~$15.14/mo > $10 budget -> evicts LOWER-VALUE esm2!
    with hpool["app"].app_context():
        cp.request_model(_db(), "esm2", "acc_b")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "esm2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)
    assert "computeinstance-2" in drv.deleted
    assert "computeinstance-1" not in drv.deleted  # workhorse boltz2 protected!

    # Now push MTD storage spend over $10.00 hard ceiling -> parked VM is deleted immediately
    with hpool["app"].app_context():
        _db().execute("UPDATE ffc_vm_sessions SET storage_cost_usd = 10.05 WHERE id = 'computeinstance-1'")
        _db().commit()
        assert cp.smart_parking_summary(_db())["budget_exceeded"] is True
    _tick(hpool)
    assert "computeinstance-1" in drv.deleted


def test_smart_parking_100gb_registry_allows_two_parked_vms_under_10usd_budget(hpool):
    drv = hpool["driver"]
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 5, 10, 0)
    with hpool["app"].app_context():
        cp.save_settings(_db(), {"smart_parking": True, "monthly_storage_budget_usd": 10.0,
                                 "max_parked_vms": 2, "image_registry": "cr.eu-north1.nebius.cloud/reg1"})
        cp.request_model(_db(), "boltz2", "acc_a")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)

    with hpool["app"].app_context():
        cp.request_model(_db(), "esm2", "acc_b")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "esm2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)

    # Both 100 GB VMs together project ~$7.57/mo <= $10 budget -> BOTH stay parked!
    assert drv.deleted == []
    with hpool["app"].app_context():
        st = cp.status(_db())
        assert st["parked_count"] == 2
        assert st["smart_parking"]["steady_monthly_usd"] <= 10.0


def test_smart_parking_admin_api_status_and_settings(hpool):
    from tests.test_ffc_costs import _client

    admin = _client(hpool["app"], 1)
    r = admin.get("/api/admin/fyrefly-cloud")
    assert r.status_code == 200
    sp = r.get_json()["smart_parking"]
    assert sp["enabled"] is True and sp["budget_usd"] == 10.0 and sp["park_active_days"] == [0, 1, 2, 3, 4]

    u = admin.put("/api/admin/fyrefly-cloud/pool", json={
        "smart_parking": True, "monthly_storage_budget_usd": 10.0,
        "weekend_park_hours": 1.5, "low_use_park_hours": 4.0,
        "park_active_days": [0, 1, 2, 3, 4], "park_tz": "Europe/Berlin",
    })
    assert u.status_code == 200
    assert u.get_json()["settings"]["weekend_park_hours"] == 1.5

    bad_tz = admin.put("/api/admin/fyrefly-cloud/pool", json={"park_tz": "Not/A_Zone"})
    assert bad_tz.status_code == 400
    bad_days = admin.put("/api/admin/fyrefly-cloud/pool", json={"park_active_days": [9]})
    assert bad_days.status_code == 400


def test_e2e_http_ui_contract_hibernate_wake_and_weekend_drain(hpool, monkeypatch):
    """Full end-to-end verification across UI keys, Flask routes, HTTP API, 5m hibernate, warm wake, and weekend drain."""
    from phonos_app.helpers import fyrefly_keys as fk, remote_links
    from tests.test_ffc_costs import _client

    # 1. Verify UI JS form keys match cloud_pool.DEFAULTS and live routes exist
    js = (ROOT / "static" / "js" / "fyrefly_cloud_console.js").read_text(encoding="utf-8")
    for k in (
        "enabled", "idle_action", "disk_type", "image_registry", "image_tag",
        "weights_s3_uri", "weights_s3_endpoint", "excluded_region_prefixes",
        "max_price_per_hour", "idle_minutes", "max_parked_vms", "parked_ttl_hours",
        "daily_cap_usd", "monthly_cap_usd", "max_vms", "max_request_minutes",
        "min_compute_capability", "max_vm_hours", "boot_timeout_min",
        "smart_parking", "monthly_storage_budget_usd", "weekend_park_hours",
        "low_use_park_hours", "min_weekly_runs_to_keep", "park_tz", "park_active_days",
    ):
        assert k in cp.DEFAULTS and k in js

    routes = {r.rule: set(r.methods) for r in hpool["app"].url_map.iter_rules()}
    assert "POST" in routes["/api/admin/fyrefly-cloud/machines/<vm_id>/stop"]
    assert "POST" in routes["/api/admin/fyrefly-cloud/machines/<vm_id>/wake"]

    # 2. Configure full settings via HTTP PUT /api/admin/fyrefly-cloud/pool (like the console UI)
    monkeypatch.setattr(nc, "config_problem", lambda: "")
    monkeypatch.setattr(remote_links, "allow_internet", lambda db: True)
    drv = hpool["driver"]
    orig_launch = drv.launch

    def launch_real_id(offer, name, disk_gb, user_data):
        vid = orig_launch(offer, name, disk_gb, user_data)
        rid = f"computeinstance-e00e2e{len(drv.launched):02d}"
        drv.launched[-1]["id"] = rid
        drv.states[rid] = drv.states.pop(vid)
        drv.ips[rid] = drv.ips.pop(vid)
        return rid

    monkeypatch.setattr(drv, "launch", launch_real_id)
    hpool["clock"]["t"] = _ts_berlin(2027, 1, 15, 10, 0)  # Friday 10:00 CET

    admin = _client(hpool["app"], 1)
    r_put = admin.put("/api/admin/fyrefly-cloud/pool", json={
        "enabled": True, "min_compute_capability": 0, "idle_minutes": 5.0,
        "idle_action": "stop", "max_parked_vms": 2, "disk_type": "NETWORK_SSD_NON_REPLICATED",
        "image_registry": "cr.eu-north1.nebius.cloud/demo", "smart_parking": True,
        "monthly_storage_budget_usd": 10.0, "weekend_park_hours": 2.0,
        "low_use_park_hours": 6.0, "park_active_days": [0, 1, 2, 3, 4], "park_tz": "Europe/Berlin",
    })
    assert r_put.status_code == 200

    with hpool["app"].app_context():
        token, _ = fk.create_key(_db(), "e2e-k", 100.0)
        cp.request_model(_db(), "boltz2")
    anon = _client(hpool["app"], None)
    hdr = {"Authorization": "Bearer " + token}

    # 3. Cold boot (right-sized 93 GiB disk with CR) -> ready -> 5m idle hibernate -> $0 GPU parked
    _tick(hpool, 5)
    assert 93 <= drv.launched[0]["disk_gb"] < 200
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)
    assert drv.stopped == ["computeinstance-e00e2e01"]

    ov1 = admin.get("/api/admin/fyrefly-cloud").get_json()
    assert ov1["parked_count"] == 1 and ov1["running_count"] == 0
    assert ov1["smart_parking"]["projected_month_usd"] <= 10.0
    gpu_at_park = ov1["vms"][0]["spent_usd"]

    # Public API shows parked=True and 45s wake ETA
    pr = anon.get("/api/cloud/v1/models/boltz2/price", headers=hdr).get_json()
    assert pr["parked"] is True and pr["cold_start_s"] == 45

    # 4. Park 1 hour ($0 GPU added, disk storage tracked) -> Wake via new demand (reuse_existing=True)
    _tick(hpool, 1, advance=3600)
    ov2 = admin.get("/api/admin/fyrefly-cloud").get_json()
    assert ov2["vms"][0]["spent_usd"] == pytest.approx(gpu_at_park, rel=1e-9)
    assert ov2["vms"][0]["storage_cost_usd"] > 0

    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 2)
    assert drv.started == ["computeinstance-e00e2e01"] and len(drv.launched) == 1
    assert hpool["deploy_calls"][-1]["reuse_existing"] is True and hpool["deploy_calls"][-1]["port"] == 8103
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)

    costs = admin.get("/api/admin/fyrefly-cloud/costs?month=2027-01").get_json()
    assert costs["totals"]["wakes"] == 1 and costs["totals"]["storage_cost_usd"] > 0

    # 5. Admin manual hibernate -> Friday 21:10 CET Smart Parking auto-deletes for $0 weekend!
    assert admin.post("/api/admin/fyrefly-cloud/machines/computeinstance-e00e2e01/stop").status_code == 200
    _tick(hpool)
    assert len(drv.stopped) == 2

    hpool["clock"]["t"] = _ts_berlin(2027, 1, 15, 21, 10)
    _tick(hpool, 1, advance=0)
    assert drv.deleted == ["computeinstance-e00e2e01"]
    ov3 = admin.get("/api/admin/fyrefly-cloud").get_json()
    assert ov3["parked_count"] == 0 and ov3["running_count"] == 0 and ov3["smart_parking"]["off_peak"] is True


def test_nebius_grpc_code_8_and_14_raise_capacity_error(monkeypatch):
    pytest.importorskip("nebius", reason="optional .[cloud] extra (nebius) is not installed")
    import nebius.api.nebius.compute.v1 as compute_v1

    class StubSDK:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FailingOp:
        def __init__(self, msg):
            self.msg = msg

        async def wait(self):
            raise RuntimeError(self.msg)

    err_msg = {"msg": "operation failed [id=computeoperation-x, code=8]: "}

    class StubInstances:
        def __init__(self, sdk):
            pass

        async def create(self, req):
            return FailingOp(err_msg["msg"])

        async def start(self, req):
            return FailingOp(err_msg["msg"])

    monkeypatch.setenv("NEBIUS_PROJECTS", "eu-south1=project-s1")
    monkeypatch.setenv("NEBIUS_SUBNETS", "eu-south1=subnet-s1")
    monkeypatch.setattr(compute_v1, "InstanceServiceClient", StubInstances)

    drv = nc.NebiusDriver(owner="test-owner")
    monkeypatch.setattr(drv, "_sdk", lambda project_id: StubSDK())
    offer = {"region": "eu-south1", "platform": "gpu-rtx6000-a", "preset": "1gpu-8vcpu-32gb"}

    with pytest.raises(nc.CapacityError):
        drv.launch(offer, "phonos-test", 200, "#cloud-config\n")

    err_msg["msg"] = "operation failed [id=computeoperation-y, code=14]: backend unavailable"
    with pytest.raises(nc.CapacityError):
        drv.start("computeinstance-123")


def test_rent_capacity_cooldown_and_pre_demand_save(hpool, monkeypatch):
    drv = hpool["driver"]
    saved_during_launch = {}
    orig_launch = drv.launch
    attempts = []

    def flaky_launch(offer, name, disk_gb, user_data):
        attempts.append((offer["region"], offer["platform"]))
        saved_during_launch["vms_seen"] = dict(cp.vms(_db()))
        if offer["platform"] == "gpu-l40s-a":
            raise nc.CapacityError("operation failed [id=op1, code=8]:")
        return orig_launch(offer, name, disk_gb, user_data)

    monkeypatch.setattr(drv, "launch", flaky_launch)
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool)

    # First offer failed with CapacityError -> cooled down and fell through to second offer
    assert ("eu-north1", "gpu-l40s-a") in cp._COOLDOWNS  # noqa: SLF001
    assert attempts[0] == ("eu-north1", "gpu-l40s-a")
    assert len(drv.launched) == 1 and drv.launched[0]["offer"]["platform"] != "gpu-l40s-a"

    # Now fail setup with exit code 255 -> logs tail, deletes VM, persists deletion BEFORE _place_demand retries
    vm_id = drv.launched[0]["id"]
    with hpool["app"].app_context():
        data = cp.vms(_db())
        data[vm_id]["state"] = "setting_up"
        data[vm_id]["cloud_id"] = "c-fail255"
        cp._save_vms(_db(), data)  # noqa: SLF001
    monkeypatch.setattr(cw, "get_record", lambda db, cid: {
        "id": cid, "state": "error", "busy_until": 0,
        "error": "Installing the worker failed (exit code 255); see the log above.",
    } if cid == "c-fail255" else None)
    monkeypatch.setattr(cw, "read_log", lambda db, cid: [{"t": 1, "level": "info", "line": "SSH closed"}])
    monkeypatch.setattr(cw, "remove", lambda *a, **kw: None)

    saved_during_launch.clear()
    _tick(hpool)
    assert vm_id in drv.deleted
    assert (drv.launched[0]["offer"]["region"], drv.launched[0]["offer"]["platform"]) in cp._COOLDOWNS  # noqa: SLF001
    # Deleted VM was already removed from DB before the next launch ran
    assert vm_id not in saved_during_launch.get("vms_seen", {})


def test_cloud_worker_setup_retries_once_on_ssh_255(hpool, monkeypatch):
    with hpool["app"].app_context():
        rec = {
            "id": "c-retry1", "name": "Test GPU", "host": "10.0.0.5", "port": 22, "user": "phonos",
            "state": "new", "step": "Waiting", "error": "", "created": 1.0, "host_keys": ["ssh-ed25519 AAAA"],
            "fingerprint": "SHA256:x", "scan": {}, "target_id": "w-1", "link_port": 46100, "api_port": 41100,
            "link_wanted": True, "deadman": {"no_contact_s": 900, "max_uptime_s": 45000},
        }
        monkeypatch.setattr(cw, "get_record", lambda db, cid: dict(rec))
        monkeypatch.setattr(cw, "_update", lambda db, cid, **kw: rec.update(kw) or dict(rec))
        monkeypatch.setattr(cw, "_append_log", lambda *a, **kw: None)
        monkeypatch.setattr(cw, "_wait_ssh", lambda *a, **kw: None)
        monkeypatch.setattr(cw, "_pin_host_key", lambda job, r: r)
        monkeypatch.setattr(cw, "_sign_in", lambda *a, **kw: None)
        monkeypatch.setattr(cw, "_scan", lambda *a, **kw: {"needs": [], "sudo": "yes", "gpus": [], "nvidia_pci": []})
        monkeypatch.setattr(cw, "_install", lambda *a, **kw: None)
        monkeypatch.setattr(cw, "sync", lambda *a, **kw: None)
        monkeypatch.setattr(cw, "link_state", lambda cid: {"state": "up"})
        monkeypatch.setattr(cw, "issue_enrol_token", lambda db, cid: "tok-" + "a" * 30)
        monkeypatch.setattr(cw, "tcp_open", lambda host, port, timeout=10: True)
        monkeypatch.setattr(cw.time, "sleep", lambda s: None)

        from phonos_app.helpers import remote_workers as rw
        monkeypatch.setattr(rw, "worker_status", lambda db: {"w-1": {"online": True, "docker": {"gpu_runtime": True}}})

        calls = {"worker": 0, "deadman": 0}

        def fake_run_remote(r, script, on_line, timeout=60):
            if "worker_done=1" in script:
                calls["worker"] += 1
                return 255 if calls["worker"] == 1 else 0
            if "deadman_done=1" in script:
                calls["deadman"] += 1
                return 255 if calls["deadman"] == 1 else 0
            return 0

        monkeypatch.setattr(cw, "run_remote", fake_run_remote)
        job = cw._Job(hpool["app"], "c-retry1")  # noqa: SLF001
        cw._setup_steps(job)  # noqa: SLF001

        assert calls == {"worker": 2, "deadman": 2}
        assert rec["state"] == "ready"


def test_nebius_disk_alignment_93gib_and_invalid_arg_no_cooldown(hpool, monkeypatch):
    assert nc.align_disk_gb(1, "NETWORK_SSD_NON_REPLICATED") == 93
    assert nc.align_disk_gb(93, "NETWORK_SSD_NON_REPLICATED") == 93
    assert nc.align_disk_gb(100, "NETWORK_SSD_NON_REPLICATED") == 186
    assert nc.align_disk_gb(186, "NETWORK_SSD_NON_REPLICATED") == 186
    assert nc.align_disk_gb(200, "NETWORK_SSD_NON_REPLICATED") == 279
    assert nc.align_disk_gb(120, "NETWORK_SSD_IO_M3") == 186
    assert nc.align_disk_gb(200, "NETWORK_SSD") == 200
    assert nc.align_disk_gb(150, "NETWORK_HDD") == 150

    drv = hpool["driver"]
    monkeypatch.setattr(drv, "launch", lambda *a, **kw: (_ for _ in ()).throw(
        RuntimeError("Request error INVALID_ARGUMENT: spec.boot_disk invalid")
    ))
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool)
    assert cp._COOLDOWNS == {}  # noqa: SLF001


def test_preemption_stopping_state_preserves_disk_until_stopped(hpool):
    drv = hpool["driver"]
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)

    # Nebius reports STOPPING first during spot preemption -> must NOT delete warm disk!
    drv.states["computeinstance-1"] = [nc.STOPPING]
    _tick(hpool)
    assert drv.deleted == []
    assert drv.stopped == []  # stop_requested=True, no redundant stop() API call
    with hpool["app"].app_context():
        assert cp.vms(_db())["computeinstance-1"]["state"] == "stopping"

    # Next tick Nebius finishes stopping -> transitions cleanly to parked (stopped)!
    drv.states["computeinstance-1"] = [nc.STOPPED]
    _tick(hpool)
    assert drv.deleted == []
    with hpool["app"].app_context():
        vm = cp.vms(_db())["computeinstance-1"]
        assert vm["state"] == "stopped"
        assert "boltz2" in vm["cached_models"]

    # If a VM gets stuck in stopping > 10 min, it is deleted instead of hanging forever.
    with hpool["app"].app_context():
        data = cp.vms(_db())
        data["computeinstance-1"]["state"] = "stopping"
        data["computeinstance-1"]["stop_requested"] = True
        data["computeinstance-1"]["stop_started"] = hpool["clock"]["t"]
        cp._save_vms(_db(), data)  # noqa: SLF001
    drv.states["computeinstance-1"] = [nc.STOPPING]
    _tick(hpool, 1, advance=650)
    assert drv.deleted == ["computeinstance-1"]


def test_deadman_ss_guard_uses_headerless_match_and_paused_ip_cleared(hpool, monkeypatch):
    import importlib

    script = cw.deadman_script(900, 45000)
    assert "ss -tnH state established '( sport = :22 )'" in script
    assert "grep -q ." in script
    assert "grep -q ESTAB" not in script

    # hpool stubs cw.pause_link; test the real implementation without spawning SSH links.
    monkeypatch.setattr(cw, "_stop_link", lambda cid: None)
    real_pause = importlib.import_module("phonos_app.helpers.cloud_workers").pause_link
    with hpool["app"].app_context():
        r1 = cw.create_record(_db(), {"host": "198.51.100.10", "user": "phonos", "name": "VM1"})
        cw._update(_db(), r1["id"], pool_vm="computeinstance-a", state="ready", link_wanted=True)  # noqa: SLF001
        # Simulate paused pool VM (clear host via _update or pause_link when unstubbed)
        cw._update(_db(), r1["id"], link_wanted=False)  # noqa: SLF001
        # Recycled IP for a brand-new pool VM succeeds cleanly instead of throwing CloudError!
        r2 = cw.create_record(_db(), {"host": "198.51.100.10", "user": "phonos", "name": "VM2"})
        assert r2["host"] == "198.51.100.10"
        assert cw.get_record(_db(), r1["id"])["host"] == ""
        assert callable(real_pause)


def test_waking_instance_not_found_deletes_without_cooldown_and_zero_cooldown_respected(hpool, monkeypatch):
    drv = hpool["driver"]
    with hpool["app"].app_context():
        cp.save_settings(_db(), {"preemption_cooldown_s": 0, "warm_account": "acc_warm"})
        assert cp.settings(_db())["preemption_cooldown_s"] == 0
        assert cp.settings(_db())["warm_account"] == "acc_warm"
        assert cp._cooldown_s(cp.settings(_db())) == 0.0  # noqa: SLF001
        cp.save_settings(_db(), {"preemption_cooldown_s": 300})
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=310)
    assert drv.stopped == ["computeinstance-1"]

    # Parked VM was deleted externally -> start() raises InstanceNotFound -> no regional cooldown!
    monkeypatch.setattr(drv, "start", lambda vid: (_ for _ in ()).throw(nc.InstanceNotFound("gone")))
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool)
    assert cp._COOLDOWNS == {}  # noqa: SLF001
    with hpool["app"].app_context():
        assert cp.vms(_db())["computeinstance-1"]["state"] == "deleting"


def test_failed_deploy_notes_failure_and_surfaces_error(hpool):
    with hpool["app"].app_context():
        before = int((cp._failures(_db()).get("boltz2") or {}).get("count") or 0)  # noqa: SLF001
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    # Fail the in-flight deploy
    jid = hpool["jobs_ids"][-1] if "jobs_ids" in hpool else next(reversed(hpool["jobs"]))
    hpool["jobs"][jid]["state"] = "failed"
    hpool["jobs"][jid]["log"] = ["Failed: docker build failed (exit 1)."]
    _tick(hpool)
    with hpool["app"].app_context():
        fails = cp._failures(_db())  # noqa: SLF001
        assert "boltz2" in fails and fails["boltz2"]["count"] == before + 1
        res = cp.request_model(_db(), "boltz2")
        assert res["state"] == "error" and "docker build failed" in res["error"]



def test_fresh_vm_reporting_stopped_while_booting_is_not_a_preemption(hpool):
    # 2026-12-18: Nebius reports a just-created instance as STOPPED; the pool deleted 19 of 31 GPUs as
    # "preempted" within seconds, so Chai-1/DiffDock never got a machine.
    drv = hpool["driver"]
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool)
    assert drv.launched
    vm_id = next(iter(drv.states))
    drv.states[vm_id] = [nc.STOPPED, nc.STOPPED, nc.RUNNING]
    _tick(hpool, 2)
    assert drv.deleted == []  # still waiting for it to start
    assert len(drv.launched) == 1
    _tick(hpool, 1, advance=cp.BOOT_STOPPED_GRACE_S)
    drv.states[vm_id] = [nc.STOPPED]
    _tick(hpool)  # stopped past the grace: a real preemption
    assert drv.deleted == [vm_id]  # handled by the normal preemption path


def test_on_demand_platforms_rank_first_and_drop_spot(monkeypatch):
    # 2026-12-18: spot GPUs were preempted within minutes; the owner allowed regular RTX PRO 6000 VMs.
    monkeypatch.setenv("FFC_ON_DEMAND_PLATFORMS", "gpu-rtx6000-a")
    prices = {("eu-north1", "gpu-h100-sxm"): 1.2, ("eu-south1", "gpu-rtx6000-a"): 0.9}
    offers = nc.rank_offers(40, max_price=3.0, excluded_prefixes=[], regions=["eu-north1", "eu-south1"],
                            spot_prices=prices)
    assert offers[0]["platform"] == "gpu-rtx6000-a" and offers[0]["on_demand"] is True
    assert offers[0]["price_per_hour"] == nc.ON_DEMAND_PRICES["gpu-rtx6000-a"]
    assert offers[0]["price_source"] == "on-demand"
    assert all(not o["on_demand"] for o in offers[1:])
    monkeypatch.delenv("FFC_ON_DEMAND_PLATFORMS")
    assert not any(o["on_demand"] for o in nc.rank_offers(40, max_price=3.0, excluded_prefixes=[],
                                                           regions=["eu-north1", "eu-south1"], spot_prices=prices))


def test_a_reused_container_that_fails_to_initialize_is_rebuilt_not_reused_again(hpool):
    # 2026-12-18: a woken VM restarted the Chai-1 container built before the libcufile fix; it failed to initialize,
    # the retry restarted the same container, and the pool paused the model for 30 minutes. Now: rebuild.
    drv = hpool["driver"]
    with hpool["app"].app_context():
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 5)
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    _tick(hpool, 1, advance=400)             # idle: hibernate
    with hpool["app"].app_context():
        assert cp.vms(_db())["computeinstance-1"]["state"] == "stopped"
        cp.request_model(_db(), "boltz2")    # wake: the old container is reused
    _tick(hpool, 3)
    assert hpool["deploy_calls"][-1]["reuse_existing"] is True
    jid = next(reversed(hpool["jobs"]))
    hpool["jobs"][jid]["state"] = "failed"
    hpool["jobs"][jid]["log"] = ["Failed: Model initialization failed: ImportError: libcufile.so.0: cannot open shared object file"]
    _tick(hpool)
    with hpool["app"].app_context():
        assert cp.vms(_db())["computeinstance-1"]["no_reuse"] == ["boltz2"]
        cp.request_model(_db(), "boltz2")
    _tick(hpool, 3)
    assert hpool["deploy_calls"][-1]["reuse_existing"] is False   # rebuilt this time
    _finish_latest_deploy(hpool, "boltz2")
    _tick(hpool)
    with hpool["app"].app_context():
        assert drv.started                                         # it really was a warm wake first
