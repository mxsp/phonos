"""Approval gates for tools that act outside the reversible workspace.

When the model asks to run a command in the user's Phonos Shell container, the
turn pauses: the runner emits an ``approval`` event, the chat shows a card with
the exact command, and the turn continues only after the user clicks Approve or
Deny (``POST /api/agent/approvals/<id>``).  The decision can arrive on another
Gunicorn worker, so it is mirrored in Redis like the cancel flags; without Redis
an in-process dict is used.
"""

from __future__ import annotations

import secrets
import threading

from .locks import redis_client

PREFIX = "phonos_agent:approval:"
TTL = 1800
DECISIONS = ("approve", "deny")

_MEMORY: dict[str, str] = {}
_LOCK = threading.Lock()


def _put(approval_id: str, value: str) -> None:
    client = redis_client()
    if client is not None:
        try:
            client.set(PREFIX + approval_id, value, ex=TTL)
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        _MEMORY[approval_id] = value


def _get(approval_id: str) -> str | None:
    client = redis_client()
    if client is not None:
        try:
            raw = client.get(PREFIX + approval_id)
            if raw is not None:
                return raw.decode() if isinstance(raw, bytes) else str(raw)
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        return _MEMORY.get(approval_id)


def create(chat_id: int) -> str:
    """Register a pending approval for ``chat_id`` and return its id."""
    approval_id = secrets.token_urlsafe(12)
    _put(approval_id, f"pending:{int(chat_id)}")
    return approval_id


def decide(approval_id: str, chat_id: int, decision: str) -> bool:
    """Record a decision; ``False`` when the id is unknown, for another chat or already decided."""
    decision = str(decision or "").lower()
    if decision not in DECISIONS:
        return False
    current = _get(str(approval_id or ""))
    if current != f"pending:{int(chat_id)}":
        return False
    _put(approval_id, f"{decision}:{int(chat_id)}")
    return True


def poll(approval_id: str) -> str | None:
    """``approve`` / ``deny`` once decided, else ``None``."""
    current = _get(approval_id) or ""
    head = current.split(":", 1)[0]
    return head if head in DECISIONS else None


def discard(approval_id: str) -> None:
    client = redis_client()
    if client is not None:
        try:
            client.delete(PREFIX + approval_id)
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        _MEMORY.pop(approval_id, None)
