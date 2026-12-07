"""Tool-call hygiene for the Copilot loop.

Models get tool calls wrong in a handful of recurring ways; this module turns
each of them into either a repaired call or a clear error the model can act on,
instead of silently running a tool with ``{}``:

* arguments wrapped in code fences, with trailing commas, or as a dict;
* names with a ``functions.`` / ``default_api:`` prefix or the wrong case;
* unknown tools (answered with the closest real names);
* missing required parameters or wrong basic types;
* the same failing call repeated in a loop.

It also implements a *text tool protocol* for models or servers without native
function calling: tools are described in the system prompt and the model writes
``<tool_call>{"name": ..., "arguments": {...}}</tool_call>``.  Qwen, Hermes and
Llama models served by Ollama sometimes emit exactly that even in native mode,
so ``extract_text_calls`` is also used as a fallback there.
"""

from __future__ import annotations

import difflib
import json
import re
import uuid

_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_TRAILING_COMMA = re.compile(r",\s*([}\]])")
_PREFIXES = ("functions.", "function.", "default_api:", "default_api.", "tools.", "tool.")

TEXT_CALL = re.compile(r"<(?:tool_call|function_call)>\s*(.*?)\s*(?:</(?:tool_call|function_call)>|$)", re.DOTALL | re.IGNORECASE)
_MISTRAL_CALLS = re.compile(r"\[TOOL_CALLS\]\s*(\[.*?\])", re.DOTALL)
_FENCED_JSON = re.compile(r"```(?:json|tool_call)?\s*(\{.*?\})\s*```", re.DOTALL)


class ArgumentError(ValueError):
    """The arguments could not be read as a JSON object."""


def parse_arguments(raw) -> dict:
    """Read tool arguments leniently; raise ``ArgumentError`` when hopeless."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        raise ArgumentError(f"arguments must be a JSON object, got {type(raw).__name__}")
    text = raw.strip()
    if not text or text in ("null", "{}"):
        return {}
    candidates = [text]
    unfenced = _FENCE.sub("", text).strip()
    if unfenced != text:
        candidates.append(unfenced)
    first, last = unfenced.find("{"), unfenced.rfind("}")
    if 0 <= first < last:
        candidates.append(unfenced[first:last + 1])
    for candidate in list(candidates):
        candidates.append(_TRAILING_COMMA.sub(r"\1", candidate))
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(value, str):  # double-encoded JSON
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                continue
        if isinstance(value, dict):
            return value
    snippet = text[:200]
    raise ArgumentError(f"arguments are not valid JSON: {snippet}")


def normalize_name(name: str, known) -> str:
    """Map a model-written tool name onto a registered one when unambiguous."""
    value = str(name or "").strip()
    for prefix in _PREFIXES:
        if value.lower().startswith(prefix):
            value = value[len(prefix):]
    if value in known:
        return value
    lowered = {item.lower(): item for item in known}
    candidate = value.lower().replace("-", "_").replace(" ", "_")
    return lowered.get(candidate, value)


def suggest(name: str, known, limit: int = 3) -> list[str]:
    return difflib.get_close_matches(str(name or ""), list(known), n=limit, cutoff=0.5)


_TYPES = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}


def validate(arguments: dict, schema: dict | None) -> tuple[dict, list[str]]:
    """Coerce obvious type slips and report missing/invalid parameters."""
    if not isinstance(schema, dict):
        return arguments, []
    props = schema.get("properties") or {}
    problems: list[str] = []
    fixed = dict(arguments)
    unknown_keys = [k for k in fixed if k not in props] if props else []
    for key in schema.get("required") or []:
        if key not in fixed or fixed[key] in (None, ""):
            hint = ""
            if unknown_keys:
                close = difflib.get_close_matches(key, unknown_keys, n=1, cutoff=0.5)
                if close:
                    hint = f" (did you mean '{key}' instead of '{close[0]}'?)"
            problems.append(f"missing required parameter '{key}'{hint}")
    for key, value in list(fixed.items()):
        spec = props.get(key)
        if not isinstance(spec, dict):
            continue
        expected = spec.get("type")
        if isinstance(expected, list):
            continue
        py = _TYPES.get(expected or "")
        if py is not None and value is not None:
            if expected in ("integer", "number") and isinstance(value, bool):
                problems.append(f"'{key}' must be a {expected}")
                continue
            if not isinstance(value, py):
                coerced = False
                # common slips: numbers / booleans / objects / arrays encoded as strings
                try:
                    if expected == "integer" and isinstance(value, (str, float)) and float(value) == int(float(value)):
                        fixed[key] = int(float(value))
                        coerced = True
                    elif expected == "number" and isinstance(value, str):
                        fixed[key] = float(value)
                        coerced = True
                except (TypeError, ValueError):
                    pass
                if not coerced and expected == "boolean" and isinstance(value, str):
                    low = value.strip().lower()
                    if low in ("true", "yes", "1"):
                        fixed[key] = True
                        coerced = True
                    elif low in ("false", "no", "0"):
                        fixed[key] = False
                        coerced = True
                if not coerced and expected == "string" and isinstance(value, (int, float)):
                    fixed[key] = str(value)
                    coerced = True
                if not coerced and expected == "object" and isinstance(value, str):
                    try:
                        parsed_obj = parse_arguments(value)
                        fixed[key] = parsed_obj
                        coerced = True
                    except ArgumentError:
                        pass
                if not coerced and expected == "array" and isinstance(value, (str, int, float, dict)):
                    if isinstance(value, str) and value.strip().startswith("["):
                        try:
                            parsed = json.loads(value)
                            if isinstance(parsed, list):
                                fixed[key] = parsed
                                coerced = True
                        except ValueError:
                            pass
                    if not coerced:
                        fixed[key] = [value]
                        coerced = True
                if not coerced:
                    problems.append(f"'{key}' must be of type {expected}")
                    continue
        # Validate enum constraint (with case-insensitive coercion for strings)
        enum = spec.get("enum")
        cur_val = fixed.get(key)
        if isinstance(enum, list) and enum and cur_val is not None:
            if cur_val not in enum:
                if isinstance(cur_val, str):
                    by_lower = {str(item).lower(): item for item in enum}
                    matched = by_lower.get(cur_val.strip().lower())
                    if matched is not None:
                        fixed[key] = matched
                    else:
                        problems.append(f"'{key}' must be one of {enum}")
                else:
                    problems.append(f"'{key}' must be one of {enum}")
    return fixed, problems


def call_signature(name: str, arguments: dict) -> str:
    try:
        return name + ":" + json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return name + ":" + repr(arguments)


# ---------------------------------------------------------------------------
# text tool protocol
# ---------------------------------------------------------------------------
def _param_line(name: str, spec: dict, required: bool) -> str:
    kind = spec.get("type") or "any"
    if isinstance(kind, list):
        kind = "|".join(map(str, kind))
    enum = spec.get("enum")
    extra = f" one of {enum}" if isinstance(enum, list) and enum else ""
    desc = str(spec.get("description") or "").strip().replace("\n", " ")[:160]
    return f"    - {name} ({kind}{', required' if required else ''}{extra}){': ' + desc if desc else ''}"


def text_protocol_prompt(tools: list[dict]) -> str:
    lines = [
        "## Tool calling (text protocol)",
        "This endpoint has no native function calling, so you call tools by writing a block exactly like:",
        '<tool_call>{"name": "tool_name", "arguments": {"param": "value"}}</tool_call>',
        "Rules: one JSON object per block; several blocks are allowed for independent calls; write NOTHING "
        "after your last block – stop and wait. Results come back in the next message as "
        "<tool_result name=\"…\">…</tool_result>. When you need no tool, answer normally without any block. "
        "Never invent results.",
        "",
        "Available tools:",
    ]
    for tool in tools:
        fn = tool.get("function") or {}
        name = fn.get("name")
        if not name:
            continue
        desc = str(fn.get("description") or "").strip().replace("\n", " ")[:300]
        lines.append(f"- {name}: {desc}")
        params = fn.get("parameters") or {}
        required = set(params.get("required") or [])
        for pname, spec in (params.get("properties") or {}).items():
            if isinstance(spec, dict):
                lines.append(_param_line(pname, spec, pname in required))
    return "\n".join(lines) + "\n"


def extract_text_calls(content: str, known, *, allow_fenced: bool = False) -> tuple[str, list[dict]]:
    """Find text-protocol tool calls; return ``(content_without_calls, tool_calls)``.

    Only names that resolve to registered tools count, so ordinary JSON in an
    answer is left alone.
    """
    if not content:
        return content, []
    calls: list[dict] = []
    spans: list[tuple[int, int]] = []

    def take(match, body: str) -> None:
        try:
            data = parse_arguments(body)
        except ArgumentError:
            return
        name = normalize_name(data.get("name") or data.get("tool") or data.get("function") or "", known)
        if name not in known:
            return
        args = data.get("arguments", data.get("parameters", data.get("args", {})))
        if isinstance(args, str):
            try:
                args = parse_arguments(args)
            except ArgumentError:
                args = {}
        calls.append({
            "id": "call_" + uuid.uuid4().hex[:12],
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args if isinstance(args, dict) else {})},
        })
        spans.append(match.span())

    for match in TEXT_CALL.finditer(content):
        take(match, match.group(1))
    if not calls and "[TOOL_CALLS]" in content:
        for match in _MISTRAL_CALLS.finditer(content):
            try:
                items = json.loads(_TRAILING_COMMA.sub(r"\1", match.group(1)))
            except ValueError:
                continue
            if not isinstance(items, list):
                continue
            before = len(calls)
            for item in items:
                if isinstance(item, dict):
                    name = normalize_name(item.get("name") or item.get("tool") or item.get("function") or "", known)
                    if name not in known:
                        continue
                    args = item.get("arguments", item.get("parameters", item.get("args", {})))
                    if isinstance(args, str):
                        try:
                            args = parse_arguments(args)
                        except ArgumentError:
                            args = {}
                    calls.append({
                        "id": "call_" + uuid.uuid4().hex[:12],
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args if isinstance(args, dict) else {})},
                    })
            if len(calls) > before:
                spans.append(match.span())
    if not calls and allow_fenced:
        for match in _FENCED_JSON.finditer(content):
            take(match, match.group(1))
    if not calls:
        return content, []
    cleaned = content
    for start, end in sorted(spans, reverse=True):
        cleaned = cleaned[:start] + cleaned[end:]
    return cleaned.strip(), calls


def to_text_protocol(messages: list[dict]) -> list[dict]:
    """Rewrite native tool messages so a model without tool support can read the history."""
    out: list[dict] = []
    for message in messages:
        role = message.get("role")
        if role == "assistant" and message.get("tool_calls"):
            parts = [str(message.get("content") or "").strip()]
            for call in message["tool_calls"]:
                fn = (call or {}).get("function") or {}
                try:
                    args = parse_arguments(fn.get("arguments"))
                except ArgumentError:
                    args = {}
                parts.append("<tool_call>" + json.dumps({"name": fn.get("name"), "arguments": args},
                                                        ensure_ascii=False) + "</tool_call>")
            out.append({"role": "assistant", "content": "\n".join(p for p in parts if p)})
        elif role == "tool":
            name = message.get("_name") or message.get("name") or "tool"
            block = f'<tool_result name="{name}">\n{message.get("content") or ""}\n</tool_result>'
            if out and out[-1]["role"] == "user" and str(out[-1]["content"]).startswith("<tool_result"):
                out[-1] = {"role": "user", "content": out[-1]["content"] + "\n" + block}
            else:
                out.append({"role": "user", "content": block})
        else:
            out.append({k: v for k, v in message.items() if not k.startswith("_") and k != "tool_calls"})
    return out


class StreamFilter:
    """Holds back streamed text from the start of a ``<tool_call>`` or ``<function_call>`` block on.

    ``feed`` returns the text that is safe to show now; ``flush`` returns what is
    left once the stream ended (``""`` when the rest was a tool call).
    """

    TAG = "<tool_call>"
    TAGS = ("<tool_call>", "<function_call>", "[TOOL_CALLS]")

    def __init__(self) -> None:
        self._buffer = ""
        self._hidden = False

    def feed(self, text: str) -> str:
        if self._hidden:
            self._buffer += text
            return ""
        self._buffer += text
        low = self._buffer.lower()
        found = -1
        for tag in self.TAGS:
            idx = low.find(tag.lower())
            if idx >= 0 and (found < 0 or idx < found):
                found = idx
        if found >= 0:
            visible, self._buffer = self._buffer[:found], self._buffer[found:]
            self._hidden = True
            return visible
        # keep a possible partial tag at the end
        keep = 0
        for tag in self.TAGS:
            tag_low = tag.lower()
            for size in range(min(len(tag) - 1, len(self._buffer)), keep, -1):
                if tag_low.startswith(low[-size:]):
                    keep = size
                    break
        visible = self._buffer[: len(self._buffer) - keep]
        self._buffer = self._buffer[len(self._buffer) - keep:]
        return visible

    def flush(self) -> str:
        rest, self._buffer = ("" if self._hidden else self._buffer), ""
        return rest

    def release(self) -> str:
        """Everything still held back (used when the hidden block was not a valid call)."""
        rest, self._buffer, self._hidden = self._buffer, "", False
        return rest
