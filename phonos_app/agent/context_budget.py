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


ELIDED_MARK = '"elided": true'


def total_size(messages: list[dict]) -> int:
    return sum(_size(m) for m in messages)


def compact_turn(messages: list[dict], budget_chars: int, *, keep_recent: int = 6) -> tuple[list[dict], int]:
    """Shrink a growing tool loop in place of dropping it: ``(messages, elided_count)``.

    Older tool results (all but the newest ``keep_recent``) are replaced, oldest
    first, by a short stub that keeps the tool name, the size and the first few
    hundred characters, until the messages fit ``budget_chars``.  Calls and their
    results stay paired, so the history remains valid for every provider.  This is
    deterministic on purpose: an LLM summary could blur ids and numbers.
    """
    if budget_chars <= 0 or total_size(messages) <= budget_chars:
        return messages, 0
    tool_positions = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    candidates = tool_positions[:-keep_recent] if keep_recent > 0 else tool_positions
    out = list(messages)
    total = total_size(out)
    elided = 0
    for index in candidates:
        if total <= budget_chars:
            break
        message = out[index]
        content = str(message.get("content") or "")
        if ELIDED_MARK in content or len(content) <= 600:
            continue
        stub = json.dumps({
            "elided": True,
            "tool": message.get("_name") or "",
            "chars": len(content),
            "head": content[:300],
            "note": "Older result shortened to fit the context budget. Call the tool again if you need it.",
        }, ensure_ascii=False)
        out[index] = {**message, "content": stub}
        total -= len(content) - len(stub)
        elided += 1
    return out, elided
