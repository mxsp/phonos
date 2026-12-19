"""Tool-call hygiene for the Pandora loop.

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
import math
import re
import uuid

_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_TRAILING_COMMA = re.compile(r",\s*([}\]])")
_PREFIXES = ("functions.", "function.", "default_api:", "default_api.", "tools.", "tool.", "tool:", "call:", "mcp.", "pandora.")

TEXT_CALL = re.compile(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|$)", re.DOTALL | re.IGNORECASE)
_FENCED_JSON = re.compile(r"```(?:json|tool_call)?\s*(\{.*?\})\s*```", re.DOTALL)

# Other ways models write tool calls as text (native mode included). Each pattern yields the
# call body; "json" bodies hold {"name", "arguments"} (or a list of them), "named" bodies are the
# arguments of the tool named in group 1 (JSON or <parameter=…> lines), "xml" bodies hold
# <parameter name="…"> elements.
_S, _SI = re.DOTALL, re.DOTALL | re.IGNORECASE
_TEXT_PATTERNS = [
    (re.compile(r"<(tool_call|toolcall|tool_calls|function_call)>\s*(.*?)\s*(?:</\1>|$)", _SI), "json", 2),
    (re.compile(r"<function=([\w.:-]+)>\s*(.*?)\s*(?:</function>|$)", _S), "named", 2),
    (re.compile(r"<[｜|]DSML[｜|]invoke\s+name=[\"']([\w.:-]+)[\"'][^>]*>(.*?)(?:</[｜|]DSML[｜|]invoke>|$)", _SI),
     "dsml", 2),
    (re.compile(r"<invoke\s+name=[\"']([\w.:-]+)[\"']\s*>(.*?)(?:</invoke>|$)", _SI), "xml", 2),
    (re.compile(r"\[TOOL_CALLS\]\s*(.*?)\s*(?=\[TOOL_CALLS\]|$)", _S), "mistral", 1),
    (re.compile(r"<\|tool_call_begin\|>\s*([\w.:-]+?)(?::\d+)?\s*<\|tool_call_argument_begin\|>\s*(.*?)\s*"
                r"(?:<\|tool_call_end\|>|$)", _S), "named", 2),
    (re.compile(r"<｜tool▁call▁begin｜>\s*(?:function)?\s*<｜tool▁sep｜>\s*([\w.:-]+)\s*(.*?)\s*"
                r"(?:<｜tool▁call▁end｜>|$)", _S), "named", 2),
]
# Wrappers left behind once the calls are cut out.
_WRAPPERS = re.compile(
    r"</?function_calls>|</?[｜|]DSML[｜|]function_calls>|<\|tool_calls_section_(?:begin|end)\|>|"
    r"<｜tool▁calls▁(?:begin|end)｜>", re.IGNORECASE)
TEXT_CALL_MARKERS = ("<tool_call", "<toolcall", "<function_call", "<function=", "<invoke ", "[TOOL_CALLS]",
                     "<|tool_call", "<｜tool▁call", "<｜DSML｜", "<|DSML|")
_PARAM_EQ = re.compile(r"<parameter=([\w.-]+)>\s*(.*?)\s*(?:</parameter>|(?=<parameter=)|$)", _S)
_PARAM_NAME = re.compile(r"<parameter\s+name=[\"']([\w.-]+)[\"']\s*>(.*?)</parameter>", _SI)
_DSML_PARAM = re.compile(
    r"<[｜|]DSML[｜|]parameter\s+name=[\"']([\w.-]+)[\"']([^>]*)>(.*?)</[｜|]DSML[｜|]parameter>", _SI)
_DSML_STRING_ATTR = re.compile(r'\bstring\s*=\s*["\']true["\']', re.IGNORECASE)


def has_text_call(content: str) -> bool:
    """Whether ``content`` contains something written like a text tool call."""
    return bool(content) and any(marker in content for marker in TEXT_CALL_MARKERS)


def _param_value(raw: str):
    text = raw.strip()
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def _dsml_arguments(body: str) -> dict | str:
    body = (body or "").strip()
    if not body:
        return {}
    params = _DSML_PARAM.findall(body)
    if params:
        out = {}
        for name, attrs, value in params:
            if _DSML_STRING_ATTR.search(attrs or ""):
                out[name] = value.strip("\r\n") if "\n" in value else value.strip()
            else:
                out[name] = _param_value(value)
        return out
    parsed = _named_arguments(body)
    return parsed if parsed is not None else body


def _named_arguments(body: str) -> dict | None:
    body = (body or "").strip()
    if not body:
        return {}
    params = _PARAM_EQ.findall(body) or _PARAM_NAME.findall(body)
    if params:
        return {name: _param_value(value) for name, value in params}
    try:
        return parse_arguments(body)
    except ArgumentError:
        return None


class ArgumentError(ValueError):
    """The arguments could not be read as a JSON object."""


def _repair_json(text: str) -> str:
    """Remove structural trailing commas and escape control characters in JSON strings.

    Models frequently emit multi-line Markdown, HTML, or code inside JSON string
    values without escaping newlines; escaping only inside quoted strings rescues
    otherwise valid tool calls without altering structural whitespace.
    """
    out: list[str] = []
    in_str = False
    escaped = False
    for index, ch in enumerate(text):
        if not in_str:
            if ch == "," and _TRAILING_COMMA.match(text, index):
                continue
            if ch == '"':
                in_str = True
            out.append(ch)
            continue
        if escaped:
            out.append(ch)
            escaped = False
        elif ch == "\\":
            out.append(ch)
            escaped = True
        elif ch == '"':
            in_str = False
            out.append(ch)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        else:
            out.append(ch)
    return "".join(out)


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
        repaired = _repair_json(candidate)
        if repaired != candidate:
            candidates.append(repaired)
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
    if value.endswith("()"):
        value = value[:-2].strip()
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


def _in_enum(value, choices: list) -> bool:
    return any(c == value and isinstance(c, bool) == isinstance(value, bool) for c in choices)


def _coerce_enum(value, choices: list):
    """Map an off-by-type or off-by-case value onto a choice in ``choices``, or return ``None``."""
    if isinstance(value, str):
        choice = _closest_enum(value, choices)
        if choice is not None:
            return choice
        cleaned = value.replace(",", "").replace("_", "").strip()
        low = value.strip().lower()
        for c in choices:
            if isinstance(c, bool) and low in ("true", "false") and c is (low == "true"):
                return c
            if isinstance(c, int) and not isinstance(c, bool):
                try:
                    if int(cleaned) == c:
                        return c
                except ValueError:
                    try:
                        num = float(cleaned)
                        if math.isfinite(num) and num.is_integer() and int(num) == c:
                            return c
                    except (TypeError, ValueError, OverflowError):
                        pass
            elif isinstance(c, float):
                try:
                    num = float(cleaned)
                    if math.isfinite(num) and num == c:
                        return c
                except (TypeError, ValueError, OverflowError):
                    pass
        return None
    if isinstance(value, bool):
        wanted = "true" if value else "false"
        for c in choices:
            if isinstance(c, str) and c.lower() == wanted:
                return c
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, float) and value.is_integer():
            as_int = int(value)
            for c in choices:
                if isinstance(c, int) and not isinstance(c, bool) and c == as_int:
                    return c
                if isinstance(c, str) and c == str(as_int):
                    return c
        for c in choices:
            if isinstance(c, str) and c == str(value):
                return c
    return None


def validate(arguments: dict, schema: dict | None) -> tuple[dict, list[str]]:
    """Coerce obvious type slips and report missing/invalid parameters."""
    if not isinstance(schema, dict):
        return arguments, []
    props = schema.get("properties") or {}
    problems: list[str] = []
    fixed = dict(arguments)
    # Misspelled or differently cased parameter names ("Query", "smile", "pdbid"):
    # rename to the schema's name when the match is clear and the name is free.
    for key in list(fixed):
        if key in props or not props:
            continue
        target = _closest_param(key, props, fixed)
        if target:
            fixed[target] = fixed.pop(key)
    for key in schema.get("required") or []:
        if key not in fixed or fixed[key] in (None, ""):
            problems.append(f"missing required parameter '{key}'")
    for key, value in list(fixed.items()):
        spec = props.get(key)
        if not isinstance(spec, dict):
            continue
        expected = spec.get("type")
        if isinstance(expected, list):
            continue
        enum_choices = spec.get("enum") if isinstance(spec.get("enum"), list) else None
        if enum_choices is not None and value is not None and not _in_enum(value, enum_choices):
            # Fix clear slips ("Date" → "date", "cited_by_count" → "cited", "2" → 2); anything else is
            # left to type validation below or to the tool, which may accept aliases itself.
            choice = _coerce_enum(value, enum_choices)
            if choice is not None:
                fixed[key] = choice
                continue
        py = _TYPES.get(expected or "")
        if py is None or value is None:
            continue
        if expected in ("integer", "number") and isinstance(value, bool):
            problems.append(f"'{key}' must be a {expected}")
            continue
        if expected in ("integer", "number") and isinstance(value, float) and not math.isfinite(value):
            problems.append(f"'{key}' must be a finite {expected}")
            continue
        if isinstance(value, py):
            continue
        # common slips: numbers / booleans as strings, grouped numbers, a single item for an array
        if expected == "integer":
            if isinstance(value, str):
                cleaned = value.replace(",", "").replace("_", "").strip()
                try:
                    fixed[key] = int(cleaned)
                    continue
                except ValueError:
                    try:
                        num = float(cleaned)
                        if math.isfinite(num) and num.is_integer():
                            fixed[key] = int(num)
                            continue
                    except (TypeError, ValueError, OverflowError):
                        pass
            elif isinstance(value, float):
                if math.isfinite(value) and value.is_integer():
                    fixed[key] = int(value)
                    continue
        if expected == "number" and isinstance(value, str):
            cleaned = value.replace(",", "").replace("_", "").strip()
            try:
                num = float(cleaned)
                if math.isfinite(num):
                    fixed[key] = num
                    continue
            except (TypeError, ValueError, OverflowError):
                pass
        if expected == "boolean" and isinstance(value, str):
            low_b = value.strip().lower()
            if low_b in ("true", "yes", "1", "on"):
                fixed[key] = True
                continue
            if low_b in ("false", "no", "0", "off"):
                fixed[key] = False
                continue
        if expected == "string" and not isinstance(value, bool) and isinstance(value, (int, float)):
            if not isinstance(value, float) or math.isfinite(value):
                fixed[key] = str(value)
                continue
        if expected == "array" and not isinstance(value, bool) and isinstance(value, (str, int, float, dict)):
            if isinstance(value, str) and value.strip().startswith("["):
                arr_raw = _repair_json(value.strip())
                try:
                    parsed = json.loads(arr_raw)
                    if isinstance(parsed, list):
                        fixed[key] = parsed
                        continue
                except ValueError:
                    pass
            fixed[key] = [value]
            continue
        if expected == "object" and isinstance(value, str) and "{" in value:
            # A nested object sent as a JSON string ("params": "{\"seed\": 1}", fenced, or trailing comma).
            try:
                fixed[key] = parse_arguments(value)
                continue
            except ArgumentError:
                pass
        problems.append(f"'{key}' must be of type {expected}")
    return fixed, problems


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def _closest_param(key: str, props: dict, present: dict) -> str | None:
    free = [p for p in props if p not in present]
    if not free:
        return None
    norm = _norm(key)
    exact = [p for p in free if _norm(p) == norm]
    if len(exact) == 1:
        return exact[0]
    # singular/plural and a few letters off ("smile" → "smiles", "accesion" → "accession")
    close = difflib.get_close_matches(key.lower(), [p.lower() for p in free], n=2, cutoff=0.82)
    if len(close) == 1:
        return next(p for p in free if p.lower() == close[0])
    return None


def _closest_enum(value: str, choices: list):
    norm = _norm(value)
    if not norm:
        return None
    by_norm = {_norm(c): c for c in choices if isinstance(c, str)}
    if norm in by_norm:
        return by_norm[norm]
    starts = [c for n, c in by_norm.items() if n.startswith(norm) or norm.startswith(n)]
    if len(starts) == 1:
        return starts[0]
    close = difflib.get_close_matches(norm, list(by_norm), n=2, cutoff=0.8)
    return by_norm[close[0]] if len(close) == 1 else None


_ANNOUNCE = re.compile(
    r"\b(let me|let's|i'?ll|i will|i'?m going to|i am going to|i'?m now|now i|next,? i|"
    r"i need to|lass mich|ich werde|ich schaue|als nächstes)\b", re.IGNORECASE)
_NOT_ANNOUNCE = re.compile(
    r"\b(let me know|if you('d| would) like|would you like|do you want|shall i|should i|want me to|"
    r"sag mir|möchtest du|soll ich)\b", re.IGNORECASE)


def announces_action(content: str) -> bool:
    """True when a reply ends by announcing a next step ("Let me check the schema:") instead of
    answering: the model meant to call a tool but stopped. Questions to the user do not count."""
    tail = re.sub(r"[\s*_`>#-]+$", "", str(content or ""))[-300:]
    if not tail or tail.endswith("?"):
        return False
    last = re.split(r"(?<=[.!?])\s+|\n+", tail)[-1]
    if _NOT_ANNOUNCE.search(last):
        return False
    return tail.endswith(":") or tail.endswith("…") or tail.endswith("...") or bool(_ANNOUNCE.search(last))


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
    """Find tool calls written as text; return ``(content_without_calls, tool_calls)``.

    Understands ``<tool_call>{…}</tool_call>`` (the text protocol) plus the formats models
    emit on their own: Llama ``<function=name>{…}</function>``, Qwen ``<parameter=…>`` lines,
    ``<invoke name="…">`` XML, Mistral ``[TOOL_CALLS]``, Kimi and DeepSeek special tokens.
    Only names that resolve to registered tools count, so ordinary JSON in an answer is left
    alone. ``allow_fenced`` also accepts a fenced JSON object; otherwise one is accepted only
    when it ends the reply.
    """
    if not content:
        return content, []
    calls: list[dict] = []
    spans: list[tuple[int, int]] = []

    def add(name: str, args, span) -> bool:
        name = normalize_name(name or "", known)
        if name not in known:
            return False
        if isinstance(args, str):
            try:
                serialized = json.dumps(parse_arguments(args))
            except ArgumentError:
                # Keep malformed raw args so runner reports invalid_args instead of running with {}.
                serialized = args
        elif isinstance(args, dict):
            serialized = json.dumps(args)
        elif args is None:
            serialized = "{}"
        else:
            serialized = json.dumps(args)
        calls.append({
            "id": "call_" + uuid.uuid4().hex[:12],
            "type": "function",
            "function": {"name": name, "arguments": serialized},
        })
        spans.append(span)
        return True

    def take_json(data, span) -> bool:
        items = data if isinstance(data, list) else [data]
        found = False
        for item in items:
            if not isinstance(item, dict):
                continue
            fn = item.get("function") if isinstance(item.get("function"), dict) else None
            name = (fn or {}).get("name") or item.get("name") or item.get("tool") or (
                item.get("function") if isinstance(item.get("function"), str) else "")
            args = (fn or {}).get("arguments", item.get("arguments", item.get("parameters", item.get("args", {}))))
            found = add(str(name or ""), args, span) or found
        return found

    def json_body(body: str):
        body = _FENCE.sub("", body or "").strip()
        try:
            return json.loads(_repair_json(body))
        except (TypeError, ValueError):
            pass
        try:
            return parse_arguments(body)
        except ArgumentError:
            return None

    for pattern, kind, group in _TEXT_PATTERNS:
        for match in pattern.finditer(content):
            if any(start <= match.start() < end for start, end in spans):
                continue
            body = match.group(group)
            if kind == "json":
                data = json_body(body)
                if data is not None:
                    take_json(data, match.span())
            elif kind == "named":
                args = _named_arguments(body)
                add(match.group(1), args if args is not None else body, match.span())
            elif kind == "dsml":
                args = _dsml_arguments(body)
                add(match.group(1), args, match.span())
            elif kind == "xml":
                args = {name: _param_value(value) for name, value in _PARAM_NAME.findall(body)}
                add(match.group(1), args, match.span())
            elif kind == "mistral":
                head, sep, rest = body.partition("[ARGS]")
                if sep:  # name[ARGS]{…}
                    add(head.strip(), rest, match.span())
                else:
                    data = json_body(body)
                    if data is not None:
                        take_json(data, match.span())
    if not calls:
        for match in _FENCED_JSON.finditer(content):
            if allow_fenced or not content[match.end():].strip():
                data = json_body(match.group(1))
                if isinstance(data, dict) and ("arguments" in data or "parameters" in data):
                    take_json(data, match.span())
    if not calls:
        return content, []
    cleaned = content
    # Patterns are grouped by syntax, but execution follows the source order.
    # A JSON array owns one span regardless of how many calls it contains.
    calls = [call for _, call in sorted(zip(spans, calls), key=lambda pair: pair[0])]
    for start, end in sorted(set(spans), reverse=True):
        cleaned = cleaned[:start] + cleaned[end:]
    return _WRAPPERS.sub("", cleaned).strip(), calls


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
    """Holds back streamed text from the start of a text tool call (any of ``TEXT_CALL_MARKERS``).

    ``feed`` returns the text that is safe to show now; ``flush`` returns what is
    left once the stream ended (``""`` when the rest was a tool call).
    """

    TAGS = TEXT_CALL_MARKERS + ("<function_calls>",)

    def __init__(self) -> None:
        self._buffer = ""
        self._hidden = False

    def feed(self, text: str) -> str:
        if self._hidden:
            self._buffer += text
            return ""
        self._buffer += text
        found = [i for i in (self._buffer.find(tag) for tag in self.TAGS) if i >= 0]
        if found:
            index = min(found)
            visible, self._buffer = self._buffer[:index], self._buffer[index:]
            self._hidden = True
            return visible
        # keep a possible partial tag at the end
        keep = 0
        longest = max(len(tag) for tag in self.TAGS)
        for size in range(min(longest - 1, len(self._buffer)), 0, -1):
            tail = self._buffer[-size:]
            if any(tag.startswith(tail) for tag in self.TAGS):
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
