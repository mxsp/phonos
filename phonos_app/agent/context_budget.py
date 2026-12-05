"""Keep the provider history within a character budget.

Long chats eventually exceed what an endpoint accepts.  :func:`compact_history`
drops the oldest whole turns first (a turn starts at a user message), so an
assistant's tool calls and their results always stay together; if the newest
turn alone is still too large, long tool results in it are shortened.
"""

from __future__ import annotations

import json


def _size(message: dict) -> int:
    size = len(str(message.get("content") or ""))
    calls = message.get("tool_calls")
    if calls:
        try:
            size += len(json.dumps(calls, default=str))
        except (TypeError, ValueError):
            size += 200
    return size


def compact_history(messages: list[dict], budget_chars: int) -> tuple[list[dict], int]:
    """Return ``(messages, dropped_count)`` fitting ``budget_chars`` (0 = no limit)."""
    if budget_chars <= 0 or not messages:
        return messages, 0
    total = sum(_size(m) for m in messages)
    if total <= budget_chars:
        return messages, 0
    starts = [i for i, m in enumerate(messages) if m.get("role") == "user"] or [0]
    dropped = 0
    current = messages
    for start in starts[1:]:
        if total <= budget_chars:
            break
        current = messages[start:]
        total = sum(_size(m) for m in current)
        dropped = start
    if total > budget_chars:
        trimmed = []
        excess = total - budget_chars
        for message in current:
            if excess > 0 and message.get("role") == "tool":
                content = str(message.get("content") or "")
                if len(content) > 1200:
                    cut = min(excess, len(content) - 1200)
                    content = content[: len(content) - cut] + "\n… (shortened to fit the context budget)"
                    excess -= cut
                message = {**message, "content": content}
            trimmed.append(message)
        current = trimmed
    return current, dropped
