"""Keep the provider history within a character budget and reduce avoidable token overhead.

Long chats eventually exceed what an endpoint accepts.  :func:`compact_history`
drops the oldest whole turns first (a turn starts at a user message), so an
assistant's tool calls and their results always stay together; if the newest
turn alone is still too large, long tool results in it are shortened.
"""

from __future__ import annotations

import json
import re

_WS_RE = re.compile(r"\s+")
_KEEP_KEYS = (
    "ok", "error_kind", "exit_code", "timed_out", "stopped", "truncated", "status", "error", "summary", "id", "job_id", "file_id", "project_id",
    "pdb_id", "pmid", "doi", "accession", "chembl_id", "artifact_uid", "model", "path",
    "lead_id", "entry_key", "node_key", "campaign_id", "evidence_tier", "staging_dir",
)


def helper_sources(payload: dict) -> list[str]:
    """Only keep matches to numbered observations from completed helpers."""
    labels = []
    for row in payload.get("results") or []:
        if not isinstance(row, dict) or not row.get("ok") or row.get("partial"):
            continue
        report = row.get("verification_report")
        sources = report.get("sources") if isinstance(report, dict) else None
        if isinstance(sources, dict):
            labels.extend(label for label, indices in sources.items() if indices)
    return list(dict.fromkeys(labels))


def _is_harness_note(message: dict) -> bool:
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, list):
        text = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    else:
        text = str(content or "")
    return text.startswith("[harness]")


def _size(message: dict) -> int:
    size = len(str(message.get("content") or ""))
    reasoning = message.get("_reasoning")
    if reasoning:
        size += len(str(reasoning))
    calls = message.get("tool_calls")
    if calls:
        try:
            size += len(json.dumps(calls, separators=(",", ":"), default=str))
        except (TypeError, ValueError):
            size += 200
    return size


def tools_size(tools: list[dict] | None) -> int:
    """Serialized size in characters of offered tool schemas."""
    if not tools:
        return 0
    try:
        return len(json.dumps(tools, separators=(",", ":"), default=str))
    except (TypeError, ValueError):
        return len(tools) * 400


def compact_tool_schemas(tools: list[dict] | None) -> list[dict]:
    """Return a lightly compacted copy of OpenAI tool schemas without altering semantics.

    Collapses redundant multi-whitespace runs in descriptions and omits empty optional
    descriptions, cutting per-turn prompt token overhead safely across all providers.
    """
    if not tools:
        return []

    def _clean_schema(obj):
        if not isinstance(obj, dict):
            return obj
        out = {}
        for k, v in obj.items():
            if k == "description" and isinstance(v, str):
                cleaned = _WS_RE.sub(" ", v).strip()
                if cleaned:
                    out[k] = cleaned
            elif k == "properties" and isinstance(v, dict):
                out[k] = {pk: _clean_schema(pv) for pk, pv in v.items()}
            elif k == "items" and isinstance(v, dict):
                out[k] = _clean_schema(v)
            elif k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
                out[k] = [_clean_schema(item) for item in v]
            else:
                out[k] = v
        return out

    compacted: list[dict] = []
    for item in tools:
        if not isinstance(item, dict):
            continue
        fn = item.get("function")
        if not isinstance(fn, dict):
            compacted.append(item)
            continue
        new_fn = dict(fn)
        if isinstance(new_fn.get("description"), str):
            new_fn["description"] = _WS_RE.sub(" ", new_fn["description"]).strip()
        if isinstance(new_fn.get("parameters"), dict):
            new_fn["parameters"] = _clean_schema(new_fn["parameters"])
        compacted.append({**item, "function": new_fn})
    return compacted


def compact_history(messages: list[dict], budget_chars: int) -> tuple[list[dict], int]:
    """Return ``(messages, dropped_count)`` fitting ``budget_chars`` (0 = no limit)."""
    if budget_chars <= 0 or not messages:
        return messages, 0
    total = sum(_size(m) for m in messages)
    if total <= budget_chars:
        return messages, 0
    starts = [i for i, m in enumerate(messages) if m.get("role") == "user" and not _is_harness_note(m)] or [0]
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
_ELIDED_MARK_COMPACT = '"elided":true'


def total_size(messages: list[dict]) -> int:
    return sum(_size(m) for m in messages)


def compact_turn(messages: list[dict], budget_chars: int, *, keep_recent: int = 6) -> tuple[list[dict], int]:
    """Shrink a growing tool loop in place of dropping it: ``(messages, elided_count)``.

    Pass 1 (lossless): re-serialize pretty-printed JSON tool results compactly before eliding.
    Pass 2 (elision): older tool results (all but the newest ``keep_recent``) are replaced,
    oldest first, by a compact stub preserving key scientific identifiers, summary, and head
    until the messages fit ``budget_chars``.  Calls and their results always stay paired.
    """
    if budget_chars <= 0 or total_size(messages) <= budget_chars:
        return messages, 0
    tool_positions = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    out = list(messages)
    total = total_size(out)

    # Pass 1: lossless whitespace compaction on pretty-printed JSON tool payloads.
    for index in tool_positions:
        if total <= budget_chars:
            return out, 0
        message = out[index]
        content = str(message.get("content") or "")
        if len(content) > 800 and ("\n  " in content or '": ' in content):
            try:
                parsed = json.loads(content)
            except (TypeError, ValueError):
                continue
            compact = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"), default=str)
            if len(compact) + 40 < len(content):
                out[index] = {**message, "content": compact}
                total -= len(content) - len(compact)

    if total <= budget_chars:
        return out, 0

    candidates = tool_positions[:-keep_recent] if keep_recent > 0 else tool_positions
    elided = 0
    for index in candidates:
        if total <= budget_chars:
            break
        message = out[index]
        content = str(message.get("content") or "")
        if ELIDED_MARK in content or _ELIDED_MARK_COMPACT in content or len(content) <= 600:
            continue
        preserved: dict = {}
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                if (message.get("_name") or message.get("name")) in {"delegate_task", "delegate_parallel"}:
                    preserved["helper_sources"] = [s for s in helper_sources(parsed) if len(s) <= 120][:16]
                for key in _KEEP_KEYS:
                    val = parsed.get(key)
                    if isinstance(val, (str, int, float, bool)) and val != "":
                        preserved[key] = str(val)[:500] if isinstance(val, str) else val
        except (TypeError, ValueError):
            pass
        stub_obj: dict = {
            "elided": True,
            "tool": message.get("_name") or "",
            "chars": len(content),
            "head": content[:240] if preserved else content[:600],
            "note": "Older result shortened to fit the context budget. Call the tool again if you need it.",
        }
        if preserved.get("summary"):
            stub_obj["summary"] = preserved.pop("summary")
        if preserved:
            stub_obj["keys"] = preserved
        stub = json.dumps(stub_obj, ensure_ascii=False)
        if len(stub) >= len(content):
            continue
        out[index] = {**message, "content": stub}
        total -= len(content) - len(stub)
        elided += 1
    return out, elided
