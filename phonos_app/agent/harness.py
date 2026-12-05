"""Tool-calling harness helpers for the Copilot runner.

Small, dependency-free pieces that make a turn more robust against what real
models actually emit:

* :func:`repair_arguments` recovers tool arguments that are almost JSON
  (code fences, trailing commas, single quotes, Python literals) instead of
  silently replacing them with ``{}``;
* :func:`validate_arguments` checks arguments against the tool's JSON schema
  (required keys, primitive types, enums) and coerces harmless mismatches
  such as ``"5"`` for an integer, so the model gets a precise error it can fix;
* :func:`suggest_tools` proposes the closest names for an unknown tool;
* :class:`LoopGuard` stops a model that repeats the identical call;
* :func:`compact_history` keeps the provider history within a character
  budget without breaking assistant/tool pairs.
"""

from __future__ import annotations

import ast
import difflib
import json
import re
from typing import Any, Iterable

_FENCE = re.compile(r"^\s*```(?:json|javascript|js)?\s*(.*?)\s*```\s*$", re.S | re.I)
_TRAILING_COMMA = re.compile(r",\s*([}\]])")


def repair_arguments(raw: Any) -> tuple[dict | None, str]:
    """Return ``(arguments, note)``.

    ``arguments`` is ``None`` when nothing usable could be recovered; ``note``
    says what was repaired (empty when the input was already valid).
    """
    if isinstance(raw, dict):
        return raw, ""
    if raw is None:
        return {}, ""
    if not isinstance(raw, str):
        return None, "arguments were not a JSON object"
    text = raw.strip()
    if not text:
        return {}, ""
    try:
        value = json.loads(text)
        return (value, "") if isinstance(value, dict) else (None, "arguments were not a JSON object")
    except json.JSONDecodeError:
        pass
    candidate = text
    match = _FENCE.match(candidate)
    if match:
        candidate = match.group(1)
    # Some models wrap the object in prose; take the outermost braces.
    start, end = candidate.find("{"), candidate.rfind("}")
    if start != -1 and end > start:
        candidate = candidate[start:end + 1]
    candidate = _TRAILING_COMMA.sub(r"\1", candidate)
    try:
        value = json.loads(candidate)
        if isinstance(value, dict):
            return value, "repaired malformed JSON"
    except json.JSONDecodeError:
        pass
    try:  # single quotes, True/False/None
        value = ast.literal_eval(candidate)
        if isinstance(value, dict):
            return json.loads(json.dumps(value, default=str)), "repaired Python-style arguments"
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        pass
    # A stream cut off mid-object: try closing open brackets.
    closed = _close_brackets(candidate)
    if closed != candidate:
        try:
            value = json.loads(_TRAILING_COMMA.sub(r"\1", closed))
            if isinstance(value, dict):
                return value, "closed truncated JSON"
        except json.JSONDecodeError:
            pass
    return None, "the arguments are not valid JSON"


def _close_brackets(text: str) -> str:
    stack: list[str] = []
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            stack.append("}" if char == "{" else "]")
        elif char in "}]" and stack:
            stack.pop()
    suffix = ('"' if in_string else "") + "".join(reversed(stack))
    return text + suffix


_TYPES = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}


def _coerce(value: Any, kind: str) -> tuple[bool, Any]:
    """Coerce obvious mismatches; return ``(ok, value)``."""
    if kind == "integer":
        if isinstance(value, bool):
            return False, value
        if isinstance(value, int):
            return True, value
        if isinstance(value, float) and value.is_integer():
            return True, int(value)
        if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
            return True, int(value)
        return False, value
    if kind == "number":
        if isinstance(value, bool):
            return False, value
        if isinstance(value, (int, float)):
            return True, value
        if isinstance(value, str):
            try:
                return True, float(value)
            except ValueError:
                return False, value
        return False, value
    if kind == "boolean":
        if isinstance(value, bool):
            return True, value
        if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
            return True, value.strip().lower() in ("true", "1", "yes")
        if isinstance(value, int) and value in (0, 1):
            return True, bool(value)
        return False, value
    if kind == "string":
        if isinstance(value, str):
            return True, value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return True, str(value)
        return False, value
    if kind == "array":
        if isinstance(value, list):
            return True, value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    return True, parsed
            except json.JSONDecodeError:
                pass
            # A single value where a list is expected.
            return True, [value]
        return False, value
    if kind == "object":
        if isinstance(value, dict):
            return True, value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict):
                    return True, parsed
            except json.JSONDecodeError:
                pass
        return False, value
    return True, value


def validate_arguments(schema: dict | None, args: dict, *, check_required: bool = True) -> tuple[dict, list[str]]:
    """Validate ``args`` against a tool's (flat) JSON schema.

    Returns the coerced arguments and a list of human-readable problems. Unknown
    keys are kept (tools ignore them) so this never makes a call stricter than
    the handler itself; nested objects are only type-checked.
    """
    schema = schema or {}
    properties = schema.get("properties") or {}
    errors: list[str] = []
    out = dict(args)
    for key in (schema.get("required") or []) if check_required else []:
        if out.get(key) in (None, ""):
            errors.append(f'"{key}" is required')
    for key, spec in properties.items():
        if key not in out or out[key] is None or not isinstance(spec, dict):
            continue
        kind = spec.get("type")
        if isinstance(kind, list):
            kinds = [k for k in kind if k != "null"]
            kind = kinds[0] if len(kinds) == 1 else None
        if kind in _TYPES:
            ok, value = _coerce(out[key], kind)
            if not ok:
                errors.append(f'"{key}" must be {"an" if kind[0] in "aeiou" else "a"} {kind}')
                continue
            out[key] = value
            if kind == "array" and isinstance(spec.get("items"), dict):
                item_kind = spec["items"].get("type")
                if item_kind in _TYPES and item_kind not in ("array", "object"):
                    coerced = []
                    for item in value:
                        item_ok, item_value = _coerce(item, item_kind)
                        if not item_ok:
                            errors.append(f'"{key}" items must be {item_kind}s')
                            break
                        coerced.append(item_value)
                    else:
                        out[key] = coerced
        enum = spec.get("enum")
        if isinstance(enum, list) and enum and out.get(key) not in enum:
            folded = {str(option).lower(): option for option in enum}
            match = folded.get(str(out.get(key)).strip().lower())
            if match is not None:
                out[key] = match
            else:
                errors.append(f'"{key}" must be one of: {", ".join(map(str, enum[:20]))}')
    return out, errors


def suggest_tools(name: str, names: Iterable[str], limit: int = 3) -> list[str]:
    pool = list(names)
    found = difflib.get_close_matches(str(name or ""), pool, n=limit, cutoff=0.5)
    if not found and name:
        lowered = str(name).lower()
        found = [n for n in pool if lowered in n or n in lowered][:limit]
    return found


class LoopGuard:
    """Detect a model that keeps sending the identical tool call."""

    def __init__(self, limit: int = 3):
        self.limit = max(2, int(limit))
        self.counts: dict[str, int] = {}

    @staticmethod
    def key(name: str, args: dict) -> str:
        try:
            body = json.dumps(args, sort_keys=True, default=str)
        except (TypeError, ValueError):
            body = repr(args)
        return f"{name}:{body}"

    def hit(self, name: str, args: dict) -> bool:
        """Count the call; ``True`` when it reached the repeat limit."""
        key = self.key(name, args)
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key] >= self.limit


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
    """Drop the oldest whole turns until the history fits ``budget_chars``.

    A turn starts at a user message, so assistant tool calls and their results
    always stay together. The newest turn is always kept; long tool results in
    it are shortened instead. Returns ``(messages, dropped_count)``.
    """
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
        removed = messages[:start]
        current = messages[start:]
        total = sum(_size(m) for m in current)
        dropped = len(removed)
    if total > budget_chars:
        # Still too big: shorten tool results, oldest first.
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
