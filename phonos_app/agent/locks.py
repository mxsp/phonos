"""Cross-worker chat locks and cancellation flags.

Gunicorn runs up to three eventlet workers.  A local ``threading.Event`` only
stops the run that happens to live in the same process, so the active lock and
the cancel flag are mirrored in Redis when it is available.  If Redis is not
reachable (tests, a degraded host) the code falls back to the in-process dict;
nothing about the assistant becomes unavailable.
"""

from __future__ import annotations

from contextlib import contextmanager
import secrets
import threading
import time

from ..helpers import process_claims

ACTIVE_PREFIX = "phonos_agent:active:"
CANCEL_PREFIX = "phonos_agent:cancel:"
ACTIVE_TTL = 900
CANCEL_TTL = 900


def redis_client():
    try:
        from ..app import get_redis_connection

        client = get_redis_connection(binary_mode=True)
        if client is None:
            return None
        ping = getattr(client, "ping", None)
        if callable(ping):
            try:
                if not ping():
                    return None
            except Exception:
                return None
        return client
    except Exception:
        return None


class TurnEvent(threading.Event):
    """The unique lease belongs to this turn even when its thread changes."""

    def __init__(self, owner: str = ""):
        super().__init__()
        self.owner = owner
        self.confirmed = time.monotonic()


def acquire(chat_id: int) -> TurnEvent | None:
    client = redis_client()
    if client is None or not callable(getattr(client, "eval", None)):
        # In-memory Redis is already covered by the router's local mutex.
        return TurnEvent()
    owner = process_claims.owner_token() + "|" + secrets.token_hex(16)
    try:
        if client.set(ACTIVE_PREFIX + str(chat_id), owner, nx=True, ex=ACTIVE_TTL):
            return TurnEvent(owner)
    except Exception:
        # SET may have succeeded despite a lost response. Never start a second
        # worker on an ambiguous acquisition.
        return None
    return None


def current_owner(chat_id: int) -> str:
    client = redis_client()
    if client is not None:
        try:
            value = client.get(ACTIVE_PREFIX + str(chat_id))
            return value.decode() if isinstance(value, bytes) else str(value or "")
        except Exception:
            pass
    return ""


def is_active(chat_id: int) -> bool:
    return bool(current_owner(chat_id))


_RELEASE = """
if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('del', KEYS[1], KEYS[2])
"""
_RENEW = """
if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('expire', KEYS[1], ARGV[2])
"""
_CANCEL = """
if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('set', KEYS[2], ARGV[1], 'EX', ARGV[2])
return 1
"""


def _owned_update(chat_id: int, owner: str, script: str) -> bool | None:
    if not owner:
        return None
    client = redis_client()
    if client is None:
        return None
    try:
        return bool(client.eval(script, 2, ACTIVE_PREFIX + str(chat_id), CANCEL_PREFIX + str(chat_id),
                                owner, ACTIVE_TTL if script == _RENEW else CANCEL_TTL))
    except Exception:
        return None


def release(chat_id: int, owner: str) -> None:
    _owned_update(chat_id, owner, _RELEASE)


def release_abandoned(chat_id: int) -> bool:
    owner = current_owner(chat_id)
    if owner and (owner == "1" or not process_claims.owner_alive(owner.partition("|")[0])):
        return bool(_owned_update(chat_id, owner, _RELEASE))
    return False


def cancel(chat_id: int, owner: str) -> bool:
    return bool(_owned_update(chat_id, owner, _CANCEL))


def is_cancelled(chat_id: int, owner: str) -> bool:
    if not owner:
        return False
    client = redis_client()
    if client is None:
        return False
    try:
        value = client.get(CANCEL_PREFIX + str(chat_id))
        return value in (owner, owner.encode(), "1", b"1")
    except Exception:
        return False


class CancelToken:
    """``threading.Event`` plus a throttled Redis check for cross-worker stops."""

    def __init__(self, chat_id: int, event: TurnEvent):
        self.chat_id = chat_id
        self.event = event
        self.owner = getattr(event, "owner", "")
        self._last_check = 0.0

    @contextmanager
    def heartbeat(self, app):
        """Keep renewing during blocking provider calls. No extra thread for local turns."""
        if not self.owner:
            yield
            return
        finished = threading.Event()

        def renew():
            with app.app_context():
                while not finished.wait(max(0.1, ACTIVE_TTL / 8)):
                    if self.is_set():
                        return

        thread = threading.Thread(target=renew, name=f"pandora-lease-{self.chat_id}", daemon=True)
        thread.start()
        try:
            yield
        finally:
            finished.set()
            thread.join(timeout=0.5)

    def is_set(self) -> bool:
        if self.event.is_set():
            return True
        now = time.monotonic()
        if now - self._last_check < 0.5:
            return False
        self._last_check = now
        if self.owner and now - self.event.confirmed >= ACTIVE_TTL / 4:
            renewed = _owned_update(self.chat_id, self.owner, _RENEW)
            if renewed:
                self.event.confirmed = now
            elif renewed is False or now - self.event.confirmed >= ACTIVE_TTL:
                self.event.set()
                return True
        if is_cancelled(self.chat_id, self.owner):
            self.event.set()
            return True
        return False

    def set(self) -> None:
        self.event.set()
        cancel(self.chat_id, self.owner)
