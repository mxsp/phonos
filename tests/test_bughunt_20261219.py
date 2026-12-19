"""Bughunt :5041, 2026-12-19: disk reserve cap, Redis pools rebound to the managed Redis, audit log without request.

    .venv/bin/python -m pytest tests/test_bughunt_20261219.py -q
"""
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import disk_manager as dm  # noqa: E402

GB = 1024 ** 3


def _mgr(monkeypatch, free_gb, total_gb=468, cfg=None):
    m = dm.DiskManager.__new__(dm.DiskManager)
    m.config = cfg or {"disks": [{"path": "/data/a", "priority": 1, "min_free_percent": 10}]}
    m._disk_cache, m._cache_timestamp, m._cache_ttl_seconds = {}, None, 30
    m._warned = {}
    monkeypatch.setattr(m, "_warn_rate_limited", lambda *a, **k: None, raising=False)
    disk = dm.DiskInfo("/data/a", total_gb * GB, (total_gb - free_gb) * GB, free_gb * GB,
                       100 * (total_gb - free_gb) / total_gb, True, True, 1)
    monkeypatch.setattr(m, "get_all_disks", lambda refresh=False: [disk])
    return m


def test_big_disk_with_18_gb_free_is_usable(monkeypatch):
    m = _mgr(monkeypatch, free_gb=18)
    calls = []
    monkeypatch.setattr(m, "_warn_rate_limited", lambda key, level, msg: calls.append(level))
    assert m.select_disk_for_output() == "/data/a"
    assert "error" not in calls  # no "No disks available" any more


def test_reserve_cap_is_configurable_and_small_disks_keep_the_percentage(monkeypatch):
    cfg = {"max_reserve_gb": 30, "disks": [{"path": "/data/a", "priority": 1, "min_free_percent": 10}]}
    calls = []
    m = _mgr(monkeypatch, free_gb=18, cfg=cfg)
    monkeypatch.setattr(m, "_warn_rate_limited", lambda key, level, msg: calls.append(level))
    m.select_disk_for_output()
    assert "error" in calls  # 18 GB < 30 GB cap
    calls.clear()
    m = _mgr(monkeypatch, free_gb=8, total_gb=100)  # 10 % of 100 GB = 10 GB > 8 GB free
    monkeypatch.setattr(m, "_warn_rate_limited", lambda key, level, msg: calls.append(level))
    m.select_disk_for_output()
    assert "error" in calls


def test_rebind_gives_the_mrs_and_node_pools_the_managed_redis_password(monkeypatch):
    import redis

    from phonos_app import launcher

    rt = types.ModuleType("production.mrs_service.runtime")
    rt._build_redis_pool_kwargs = lambda decode_responses: {"host": "localhost", "port": 6379, "db": 0,
                                                            "decode_responses": decode_responses}
    rt.redis_pool = redis.ConnectionPool(host="localhost", port=6379)
    rt.redis_binary_pool = redis.ConnectionPool(host="localhost", port=6379)
    nu = types.ModuleType("production.node_utils")
    nu._redis_pool_kwargs = {"host": "localhost", "port": 6379, "db": 0}
    nu.redis_pool = redis.ConnectionPool(**nu._redis_pool_kwargs)
    monkeypatch.setitem(sys.modules, "production.mrs_service.runtime", rt)
    monkeypatch.setitem(sys.modules, "production.node_utils", nu)
    monkeypatch.setenv("REDIS_HOST", "127.0.0.1")
    monkeypatch.setenv("REDIS_PORT", "6382")
    monkeypatch.setenv("REDIS_PASSWORD", "s3cret")
    launcher._rebind_production_pools()
    for pool in (rt.redis_pool, rt.redis_binary_pool, nu.redis_pool):
        kw = pool.connection_kwargs
        assert (kw["host"], kw["port"], kw["password"]) == ("127.0.0.1", 6382, "s3cret")
    assert rt.redis_pool.connection_kwargs["decode_responses"] is True
    assert rt.redis_binary_pool.connection_kwargs["decode_responses"] is False


def test_audit_log_outside_a_request_does_not_touch_request_or_session(monkeypatch):
    from phonos_app.helpers import audit_log

    rows = []

    class DB:
        def execute(self, sql, params=()):
            rows.append(params)

        def commit(self):
            pass

    monkeypatch.setattr(audit_log, "ensure_audit_log_table", lambda: None)
    monkeypatch.setattr(audit_log, "get_db", lambda: DB())
    errors = []
    monkeypatch.setattr("logging.Logger.error", lambda self, msg, *a, **k: errors.append(msg))
    audit_log.log_audit_event("admin.fyrefly_cloud", "tick", result="success")
    assert not errors and rows and rows[0][1] is None and rows[0][3] is None
