"""Cross-worker lease tests using an isolated, socket-only Redis process."""
import shutil
import subprocess
import time

import pytest

from phonos_app.agent import locks, router


@pytest.fixture
def isolated_redis(monkeypatch, tmp_path):
    redis = pytest.importorskip("redis")
    server = shutil.which("redis-server")
    if not server:
        pytest.skip("local redis-server unavailable")
    path = str(tmp_path / "r.sock")
    process = subprocess.Popen([server, "--port", "0", "--unixsocket", path, "--save", "",
                                "--appendonly", "no", "--dir", str(tmp_path)])
    try:
        client = redis.Redis(unix_socket_path=path, socket_timeout=1)
        for _ in range(100):
            try:
                if client.ping():
                    break
            except redis.ConnectionError:
                time.sleep(.02)
        assert client.ping()
        monkeypatch.setattr(locks, "redis_client", lambda: client)
        yield client
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_late_release_or_stop_cannot_affect_successor(isolated_redis):
    old = locks.acquire(42)
    assert old.owner and locks.acquire(42) is None
    isolated_redis.delete(locks.ACTIVE_PREFIX + "42")
    new = locks.acquire(42)
    assert new.owner != old.owner
    assert not locks.cancel(42, old.owner)
    assert locks.cancel(42, new.owner)
    locks.release(42, old.owner)
    assert locks.current_owner(42) == new.owner
    assert locks.CancelToken(42, new).is_set()
    old.confirmed -= locks.ACTIVE_TTL
    assert locks.CancelToken(42, old).is_set()
    locks.release(42, new.owner)
    assert not locks.is_active(42)


def test_lease_renewal_and_crash_recovery(isolated_redis, monkeypatch):
    event = locks.acquire(8)
    key = locks.ACTIVE_PREFIX + "8"
    isolated_redis.expire(key, 5)
    event.confirmed -= locks.ACTIVE_TTL / 2
    assert not locks.CancelToken(8, event).is_set()
    assert isolated_redis.ttl(key) > 5
    assert not locks.release_abandoned(8)
    monkeypatch.setattr(locks.process_claims, "owner_alive", lambda _: False)
    assert locks.release_abandoned(8)
    assert not locks.is_active(8)


def test_local_release_checks_identity(monkeypatch):
    monkeypatch.setattr(locks, "redis_client", lambda: None)
    old = router._claim(42)
    router._unclaim(42, old)
    new = router._claim(42)
    try:
        router._unclaim(42, old)
        assert router._claim(42) is None
    finally:
        router._unclaim(42, new)


def test_memory_fallback_can_accept_consecutive_turns(monkeypatch):
    from phonos_app.app import _InMemoryRedis

    memory = _InMemoryRedis()
    monkeypatch.setattr(locks, "redis_client", lambda: memory)
    for _ in range(2):
        turn = router._claim(4242)
        assert turn and not turn.owner
        try:
            assert router._claim(4242) is None
        finally:
            router._unclaim(4242, turn)
        assert not locks.is_active(4242)
