"""FyreFly Cloud auto health: the check that catches "every model is refused" before a user does."""

import pytest

from tests.test_cloud_pool import _db, pool  # noqa: F401,E402  (the pool fixture: fake driver, fake deploy)
from tests.test_cloud_workers import capp  # noqa: F401,E402  (the app fixture the pool fixture needs)
from tests.test_remote_workers import app, data_dir  # noqa: F401,E402  (fixtures capp builds on)
from tests.test_container_manager import _client, flask_app  # noqa: F401,E402


def _vm(**over):
    vm = {"id": "computeinstance-1", "target_id": "w-1", "state": "ready", "models": ["boltz2"],
          "urls": {"boltz2": "http://127.0.0.1:47103/biology/mit/boltz2/predict"}}
    vm.update(over)
    return vm


def _save(db, *vms):
    from phonos_app.helpers import cloud_pool as cp

    cp._set(db, cp.VMS_KEY, {vm["id"]: vm for vm in vms})  # noqa: SLF001


def test_a_dead_model_url_is_reported(pool, monkeypatch):  # noqa: F811
    from phonos_app.helpers import cloud_health as ch

    monkeypatch.setattr(ch, "probe", lambda url, timeout=None: {"ok": False, "error": "Connection refused"})
    with pool["app"].app_context():
        db = _db()
        _save(db, _vm())
        report = ch.check(db)
    assert report["ok"] is False
    assert any("boltz2" in problem and "refused" in problem for problem in report["problems"])


def test_a_healthy_model_is_not_reported(pool, monkeypatch):  # noqa: F811
    from phonos_app.helpers import cloud_health as ch

    monkeypatch.setattr(ch, "probe", lambda url, timeout=None: {"ok": True, "error": ""})
    with pool["app"].app_context():
        _save(_db(), _vm())
        report = ch.check(_db())
    assert report["ok"] is True and report["problems"] == []
    assert report["vms"][0]["urls"]["boltz2"]["ok"] is True


def test_heal_rebuilds_a_url_only_after_three_failed_probes(pool, monkeypatch):  # noqa: F811
    from phonos_app.helpers import cloud_health as ch
    from phonos_app.helpers import cloud_pool as cp

    monkeypatch.setattr(ch, "probe", lambda url, timeout=None: {"ok": False, "error": "Connection refused"})
    monkeypatch.setattr(ch, "_vm_ids", lambda: {"computeinstance-1"})  # Nebius still has the VM
    monkeypatch.setattr(cp, "_heal_forwards", lambda db, vm: None)
    monkeypatch.setattr(ch.remote_links, "ensure", lambda db: {})
    with pool["app"].app_context():
        db = _db()
        _save(db, _vm())
        ch._LAST["vm"] = ch._now()  # skip the slow Nebius listing
        ch.heal(pool["app"], db)
        ch.heal(pool["app"], db)
        assert cp._get(db, cp.VMS_KEY, {})["computeinstance-1"]["urls"], "one failure is not a broken model"
        result = ch.heal(pool["app"], db)
        saved = cp._get(db, cp.VMS_KEY, {})["computeinstance-1"]
    assert not saved["urls"] and not saved.get("forward_ports")
    assert any("URL dropped" in action for action in result["actions"])


def test_heal_reports_a_worker_link_that_is_down(pool, monkeypatch):  # noqa: F811
    from phonos_app.helpers import cloud_health as ch

    monkeypatch.setattr(ch.remote_links, "status",
                        lambda: {"workers": {"w-1": {"link": "ssh", "link_up": False}}, "listeners": {}})
    monkeypatch.setattr(ch, "probe", lambda url, timeout=None: {"ok": True, "error": ""})
    with pool["app"].app_context():
        _save(_db(), _vm())
        report = ch.check(_db())
    assert any("worker link w-1" in problem for problem in report["problems"])


def test_heal_drops_the_record_of_a_vm_nebius_no_longer_has(pool, monkeypatch):  # noqa: F811
    from phonos_app.helpers import cloud_health as ch
    from phonos_app.helpers import cloud_pool as cp

    monkeypatch.setattr(ch, "_vm_ids", lambda: {"some-other-vm"})
    monkeypatch.setattr(ch.remote_links, "ensure", lambda db: {})
    with pool["app"].app_context():
        db = _db()
        _save(db, _vm(urls={}))
        ch._LAST["vm"] = 0.0
        result = ch.heal(pool["app"], db)
        assert cp._get(db, cp.VMS_KEY, {}) == {}
    assert any("gone at Nebius" in action for action in result["actions"])


def test_probe_reads_the_health_path(monkeypatch):
    from phonos_app.helpers import cloud_health as ch

    seen = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None):
        seen["url"] = getattr(request, "full_url", request)
        seen["timeout"] = timeout
        return Response()

    monkeypatch.setattr(ch.urllib.request, "urlopen", fake_urlopen)
    assert ch.probe("http://127.0.0.1:47103/biology/mit/boltz2/predict")["ok"] is True
    assert seen["url"] == "http://127.0.0.1:47103/v1/health/ready"


def test_heal_never_drops_url_while_job_or_deploy_is_running_and_caches_for_fast_restart(pool, monkeypatch):  # noqa: F811
    from phonos_app.helpers import cloud_health as ch
    from phonos_app.helpers import cloud_pool as cp

    monkeypatch.setattr(ch, "probe", lambda url, timeout=None: {"ok": False, "error": "timed out"})
    monkeypatch.setattr(ch, "_vm_ids", lambda: {"computeinstance-1"})
    monkeypatch.setattr(cp, "_heal_forwards", lambda db, vm: None)
    monkeypatch.setattr(ch.remote_links, "ensure", lambda db: {})
    with pool["app"].app_context():
        db = _db()
        _save(db, _vm(forward_ports={"boltz2": {"host": 8103, "forward": 47103}}))
        ch._LAST["vm"] = ch._now()
        jid = cp.job_started(db, "boltz2")
        # Even 5 consecutive timeouts during an active job MUST NOT drop/redeploy the container!
        for _ in range(5):
            ch.heal(pool["app"], db)
        assert cp._get(db, cp.VMS_KEY, {})["computeinstance-1"]["urls"], "active job was killed by health probe!"

        # Once the job finishes (e.g. VM actually rebooted), 3 failed probes drop the URL
        # AND preserve cached_models + cached_ports so recovery uses fast docker start.
        cp.job_finished(db, "boltz2", jid)
        for _ in range(3):
            ch.heal(pool["app"], db)
        saved = cp._get(db, cp.VMS_KEY, {})["computeinstance-1"]
    assert not saved["urls"]
    assert "boltz2" in saved.get("cached_models", [])
    assert (saved.get("cached_ports") or {}).get("boltz2") == 8103


def test_cloud_init_and_deadman_prevent_spurious_mid_job_reboots(capp):  # noqa: F811
    from phonos_app.helpers import cloud_workers as cw

    ci = cw.cloud_init("phonos")
    assert 'Unattended-Upgrade::Automatic-Reboot "false"' in ci
    assert "unattended-upgrades.service" in ci
    assert "NEEDRESTART_MODE=l" in cw._INSTALL_HEAD  # noqa: SLF001
    assert "for _try in 1 2 3" in cw.SCAN_SCRIPT
    dm = cw.deadman_script(900, 45000)
    assert "sport = :22" in dm and "deferring poweroff" in dm
