"""Streaming chat client for Copilot (stdlib only, eventlet friendly).

``stream_completion`` speaks two wire formats (see ``providers.py``):

* OpenAI-compatible ``/chat/completions`` with SSE deltas, tool-call fragments
  accumulated by index;
* Anthropic's native ``/v1/messages`` stream (text, thinking and ``tool_use``
  blocks with ``input_json_delta``).

Both yield the same events:

``{"type": "text", "text": ...}``, ``{"type": "reasoning", "text": ...}`` and a
final ``{"type": "done", "content", "reasoning", "tool_calls", "usage",
"finish_reason", "raw_blocks"}``.  ``tool_calls`` always uses the OpenAI shape;
``raw_blocks`` carries Anthropic's content blocks so a tool loop can replay
thinking blocks unchanged on the next request of the same turn.

Transient failures (HTTP 408/409/429/5xx/529, connection errors) are retried
before any output was streamed.  Errors carry a ``code`` so the runner can react
(``tools_unsupported`` → fall back to the text tool protocol).
"""

from __future__ import annotations

import json
import re
import urllib.request
from collections.abc import Iterator
from typing import Any

from . import providers
from .concurrency import pause
from .settings import provider as provider_config

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
RETRY_DELAYS = (1.5, 4.0)
DEFAULT_MAX_TOKENS = 16384

_TOOLS_UNSUPPORTED = re.compile(
    r"(does not support tools|doesn't support tools|not support(ed)? (for )?(tool|function)|"
    r"tool use is not supported|tools? (are|is) not supported|no endpoints found that support tool|"
    r"function calling is not (enabled|supported)|tool_choice.*not supported|unsupported.*tools|"
    r"tool calling is not (enabled|supported)|does not support function)",
    re.IGNORECASE,
)


class ProviderError(Exception):
    """A readable provider failure."""

    def __init__(self, detail: str, status: int = 502, code: str = ""):
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.code = code


def _code_for(status: int, body: str) -> str:
    text = body or ""
    if _TOOLS_UNSUPPORTED.search(text):
        return "tools_unsupported"
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limit"
    if status == 404:
        return "not_found"
    if re.search(r"context (length|window)|too many tokens|maximum context|prompt is too long", text, re.I):
        return "context"
    return ""


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(str(part.get("text", "")) for part in value if isinstance(part, dict))
    return ""


def _post(info: dict, payload: dict, *, timeout: int):
    """POST with retries for transient failures. Returns the open response."""
    data = json.dumps(payload).encode("utf-8")
    url = providers.chat_url(info["base_url"])
    headers = providers.auth_headers(info["base_url"], info.get("api_key") or "",
                                     keyless=bool(info.get("keyless")), stream=True)
    last: providers.ProviderHTTPError | None = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            return providers.open_request(request, timeout=timeout)
        except providers.ProviderHTTPError as exc:
            last = exc
            if (exc.status in RETRY_STATUS or exc.status == 0) and attempt < len(RETRY_DELAYS):
                pause(RETRY_DELAYS[attempt])
                continue
            break
    assert last is not None
    status = 400 if last.status in (400, 422) else 502
    raise ProviderError(last.detail, status, _code_for(last.status, f"{last.body} {last.detail}")) from last


def _sse_lines(response) -> Iterator[str]:
    total = 0
    for raw in response:
        total += len(raw)
        if total > MAX_RESPONSE_BYTES:
            raise ProviderError("The provider response exceeded the size limit.", 502)
        line = raw.decode("utf-8", "replace").strip()
        if line:
            yield line


def _strip_private(messages: list[dict]) -> list[dict]:
    """Remove adapter-private keys (``_raw``) before sending OpenAI-format messages."""
    out = []
    for message in messages:
        if any(key.startswith("_") for key in message):
            message = {k: v for k, v in message.items() if not k.startswith("_")}
        out.append(message)
    return out


def _call_slot(calls: dict[int, dict], call: dict, position: int) -> int:
    """Which accumulated tool call a streamed fragment belongs to.

    OpenAI-style servers send ``index``. Gemini's OpenAI layer sends none and puts each
    parallel call, complete with its own ``id``, in a separate chunk, so the id decides:
    a new id starts a new call, a fragment without id or index continues the last one.
    """
    index = call.get("index")
    if isinstance(index, int):
        return index
    call_id = str(call.get("id") or "")
    if call_id:
        for key, slot in calls.items():
            if slot.get("id") == call_id:
                return key
        return (max(calls) + 1) if calls else position
    return max(calls) if calls else position


def _is_reasoning_model(model: str) -> bool:
    name = (model or "").lower().split("/")[-1]
    return bool(re.match(r"^(o\d|gpt-5)", name))


class _ThinkSplitter:
    """Split inline ``<think>...</think>`` blocks (Qwen3/DeepSeek-R1/QwQ on Ollama/vLLM) into reasoning events."""

    OPEN = "<think>"
    CLOSE = "</think>"

    def __init__(self) -> None:
        self._in_think = False
        self._buf = ""

    def feed(self, text: str) -> list[tuple[str, str]]:
        self._buf += text
        out: list[tuple[str, str]] = []
        while self._buf:
            if not self._in_think:
                idx = self._buf.find(self.OPEN)
                if idx >= 0:
                    if idx > 0:
                        out.append(("text", self._buf[:idx]))
                    self._buf = self._buf[idx + len(self.OPEN):]
                    self._in_think = True
                    continue
                keep = self._partial_suffix(self._buf, self.OPEN)
                emit = self._buf[:len(self._buf) - keep]
                if emit:
                    out.append(("text", emit))
                self._buf = self._buf[len(self._buf) - keep:]
                break
            else:
                idx = self._buf.find(self.CLOSE)
                if idx >= 0:
                    if idx > 0:
                        out.append(("reasoning", self._buf[:idx]))
                    self._buf = self._buf[idx + len(self.CLOSE):]
                    self._in_think = False
                    continue
                keep = self._partial_suffix(self._buf, self.CLOSE)
                emit = self._buf[:len(self._buf) - keep]
                if emit:
                    out.append(("reasoning", emit))
                self._buf = self._buf[len(self._buf) - keep:]
                break
        return out

    def flush(self) -> list[tuple[str, str]]:
        if not self._buf:
            return []
        kind = "reasoning" if self._in_think else "text"
        rest, self._buf = self._buf, ""
        return [(kind, rest)]

    @staticmethod
    def _partial_suffix(buf: str, tag: str) -> int:
        for size in range(min(len(tag) - 1, len(buf)), 0, -1):
            if tag.startswith(buf[-size:]):
                return size
        return 0


# ---------------------------------------------------------------------------
# OpenAI-compatible
# ---------------------------------------------------------------------------
def _stream_openai(info: dict, *, model, messages, tools, temperature, timeout, reasoning_effort,
                   max_tokens) -> Iterator[dict]:
    reasoning_model = _is_reasoning_model(model)
    payload: dict[str, Any] = {
        "model": model,
        "messages": _strip_private(messages),
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if not reasoning_model:
        payload["temperature"] = max(0.0, min(float(temperature if temperature is not None else 0.2), 2.0))
    if max_tokens is not None:
        limit = max(256, min(int(max_tokens), 128000))
        payload["max_completion_tokens" if reasoning_model else "max_tokens"] = limit
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if reasoning_effort in ("low", "medium", "high"):
        payload["reasoning_effort"] = reasoning_effort

    # Some compatible servers reject optional fields; drop the one they name and retry.
    optional = ("stream_options", "reasoning_effort", "max_completion_tokens", "max_tokens", "temperature", "tool_choice")
    response = None
    for _ in range(len(optional) + 1):
        try:
            response = _post(info, payload, timeout=timeout)
            break
        except ProviderError as exc:
            if exc.code == "tools_unsupported" or exc.status != 400:
                raise
            detail = exc.detail.lower()
            dropped = False
            for field in optional:
                key = field.replace("_effort", "")
                if field in payload and (field in detail or key in detail):
                    payload.pop(field, None)
                    dropped = True
                    break
            if not dropped:
                # Unknown 400: try once with the bare minimum before giving up.
                if any(f in payload for f in optional):
                    for field in optional:
                        payload.pop(field, None)
                    continue
                raise
    assert response is not None

    content: list[str] = []
    reasoning: list[str] = []
    calls: dict[int, dict] = {}
    usage: dict = {}
    finish_reason = ""
    splitter = _ThinkSplitter()
    try:
        with response:
            for line in _sse_lines(response):
                if line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    data = line[5:].strip()
                elif line.startswith("{"):
                    data = line
                else:
                    continue
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("error"):
                    error = chunk["error"]
                    detail = error.get("message") if isinstance(error, dict) else str(error)
                    raise ProviderError(f"The provider reported: {detail}", 502, _code_for(0, str(detail)))
                if chunk.get("usage"):
                    usage = chunk["usage"] or {}
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0] or {}
                delta = choice.get("delta") or {}
                if not delta and choice.get("message"):
                    delta = choice["message"]
                think = _content_text(delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking"))
                if think:
                    reasoning.append(think)
                    yield {"type": "reasoning", "text": think}
                text = _content_text(delta.get("content"))
                if text:
                    for part_kind, part_text in splitter.feed(text):
                        if part_kind == "reasoning":
                            reasoning.append(part_text)
                            yield {"type": "reasoning", "text": part_text}
                        else:
                            content.append(part_text)
                            yield {"type": "text", "text": part_text}
                for position, call in enumerate(delta.get("tool_calls") or []):
                    if not isinstance(call, dict):
                        continue
                    index = _call_slot(calls, call, position)
                    slot = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if call.get("id"):
                        slot["id"] = str(call["id"])
                    if isinstance(call.get("extra_content"), dict):
                        # Gemini 3 sends a thought signature here that must be sent back with the
                        # call on the next request, or the follow-up is rejected (HTTP 400).
                        slot["extra_content"] = call["extra_content"]
                    fn = call.get("function") or {}
                    if fn.get("name"):
                        # Most servers send the name once; a few repeat it in every fragment.
                        name = str(fn["name"])
                        if not slot["name"].endswith(name):
                            slot["name"] += name
                    args = fn.get("arguments")
                    if isinstance(args, dict):  # some servers send parsed objects
                        slot["arguments"] = json.dumps(args)
                    elif args:
                        slot["arguments"] += str(args)
                finish_reason = choice.get("finish_reason") or finish_reason
            for part_kind, part_text in splitter.flush():
                if part_kind == "reasoning":
                    reasoning.append(part_text)
                    yield {"type": "reasoning", "text": part_text}
                else:
                    content.append(part_text)
                    yield {"type": "text", "text": part_text}
    except ProviderError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ProviderError(f"The provider stream failed: {exc}", 502) from exc

    tool_calls = []
    for index in sorted(calls):
        slot = calls[index]
        if not slot["name"]:
            continue
        entry = {
            "id": slot["id"] or f"call_{len(tool_calls) + 1}",
            "type": "function",
            "function": {"name": slot["name"], "arguments": slot["arguments"] or "{}"},
        }
        if slot.get("extra_content"):
            entry["extra_content"] = slot["extra_content"]
        tool_calls.append(entry)
    yield {
        "type": "done",
        "content": "".join(content),
        "reasoning": "".join(reasoning),
        "tool_calls": tool_calls,
        "usage": usage,
        "finish_reason": finish_reason,
        "raw_blocks": None,
    }


# ---------------------------------------------------------------------------
# Anthropic Messages API
# ---------------------------------------------------------------------------
_TOOL_ID = re.compile(r"[^a-zA-Z0-9_-]")


def _tool_id(value: str) -> str:
    return _TOOL_ID.sub("_", str(value or "call"))[:64] or "call"


def _parse_input(arguments) -> dict:
    if isinstance(arguments, dict):
        return arguments
    try:
        value = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def to_anthropic(messages: list[dict]) -> tuple[str, list[dict]]:
    """Convert OpenAI-format chat messages into ``(system, messages)`` for /v1/messages."""
    system_parts: list[str] = []
    out: list[dict] = []
    open_tool_ids: set[str] = set()

    def push(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for message in messages:
        role = message.get("role")
        if role == "system":
            text = _content_text(message.get("content")).strip()
            if text:
                system_parts.append(text)
            continue
        if role == "tool":
            call_id = _tool_id(message.get("tool_call_id") or "")
            text = _content_text(message.get("content")) or "(empty result)"
            if call_id in open_tool_ids:
                open_tool_ids.discard(call_id)
                block = {"type": "tool_result", "tool_use_id": call_id, "content": text}
                try:
                    if json.loads(text).get("ok") is False:
                        block["is_error"] = True
                except (ValueError, AttributeError, TypeError):
                    pass
                push("user", [block])
            else:  # orphaned result: keep the information as plain text
                push("user", [{"type": "text", "text": f"[tool result]\n{text}"}])
            continue
        if role == "assistant":
            raw = message.get("_raw")
            if isinstance(raw, list) and raw:
                blocks = raw
            else:
                blocks = []
                text = _content_text(message.get("content"))
                if text.strip():
                    blocks.append({"type": "text", "text": text})
                for call in message.get("tool_calls") or []:
                    fn = (call or {}).get("function") or {}
                    if not fn.get("name"):
                        continue
                    blocks.append({
                        "type": "tool_use",
                        "id": _tool_id(call.get("id") or ""),
                        "name": str(fn["name"]),
                        "input": _parse_input(fn.get("arguments")),
                    })
            open_tool_ids = {b["id"] for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"}
            push("assistant", blocks)
            continue
        # user (and anything unknown)
        content = message.get("content")
        if isinstance(content, list):
            blocks = [b for b in content if isinstance(b, dict)]
        else:
            text = _content_text(content)
            blocks = [{"type": "text", "text": text}] if text.strip() else []
        push("user", blocks)

    # Any tool_use left without a result would make the request invalid.
    for index, message in enumerate(out):
        if message["role"] != "assistant":
            continue
        ids = [b.get("id") for b in message["content"] if b.get("type") == "tool_use"]
        if not ids:
            continue
        nxt = out[index + 1] if index + 1 < len(out) else None
        answered = {b.get("tool_use_id") for b in (nxt or {}).get("content", []) if b.get("type") == "tool_result"}
        missing = [i for i in ids if i not in answered]
        if missing:
            filler = [{"type": "tool_result", "tool_use_id": i, "content": "No result (interrupted).",
                       "is_error": True} for i in missing]
            if nxt and nxt["role"] == "user":
                nxt["content"] = nxt["content"] + filler
            else:
                out.insert(index + 1, {"role": "user", "content": filler})
    if out and out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "(conversation continues)"}]})
    # tool_result blocks must come first in their user message.
    for message in out:
        if message["role"] == "user":
            message["content"].sort(key=lambda b: 0 if b.get("type") == "tool_result" else 1)
    return "\n\n".join(system_parts), out


def to_anthropic_tools(tools: list[dict] | None) -> list[dict]:
    result = []
    for tool in tools or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not fn or not fn.get("name"):
            continue
        schema = fn.get("parameters") or {"type": "object", "properties": {}}
        if schema.get("type") != "object":
            schema = {"type": "object", "properties": {}}
        result.append({"name": fn["name"], "description": str(fn.get("description") or "")[:4000],
                       "input_schema": schema})
    return result


def _stream_anthropic(info: dict, *, model, messages, tools, timeout, reasoning_effort,
                      max_tokens) -> Iterator[dict]:
    system, converted = to_anthropic(messages)
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": int(max_tokens or DEFAULT_MAX_TOKENS),
        "messages": converted,
        "stream": True,
    }
    if system:
        payload["system"] = system
    anthropic_tools = to_anthropic_tools(tools)
    if anthropic_tools:
        payload["tools"] = anthropic_tools
    if reasoning_effort in ("low", "medium", "high"):
        payload["output_config"] = {"effort": reasoning_effort}
    response = None
    for _ in range(3):
        try:
            response = _post(info, payload, timeout=timeout)
            break
        except ProviderError as exc:
            if exc.status == 400 and "output_config" in payload and re.search(r"effort|output_config", exc.detail, re.I):
                payload.pop("output_config", None)
                continue
            if exc.status == 400 and payload.get("max_tokens", 0) > 8192 and "max_tokens" in exc.detail.lower():
                payload["max_tokens"] = 8192
                continue
            raise
    assert response is not None

    blocks: dict[int, dict] = {}
    partial: dict[int, list[str]] = {}
    usage: dict = {}
    stop_reason = ""
    try:
        with response:
            for line in _sse_lines(response):
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                kind = event.get("type")
                if kind == "message_start":
                    usage.update((event.get("message") or {}).get("usage") or {})
                elif kind == "content_block_start":
                    index = int(event.get("index", len(blocks)))
                    block = dict(event.get("content_block") or {})
                    if block.get("type") == "tool_use":
                        block["input"] = {}
                        partial[index] = []
                    blocks[index] = block
                elif kind == "content_block_delta":
                    index = int(event.get("index", 0))
                    delta = event.get("delta") or {}
                    block = blocks.setdefault(index, {"type": "text", "text": ""})
                    dtype = delta.get("type")
                    if dtype == "text_delta":
                        text = delta.get("text") or ""
                        block["text"] = (block.get("text") or "") + text
                        if text:
                            yield {"type": "text", "text": text}
                    elif dtype == "input_json_delta":
                        partial.setdefault(index, []).append(delta.get("partial_json") or "")
                    elif dtype == "thinking_delta":
                        text = delta.get("thinking") or ""
                        block["thinking"] = (block.get("thinking") or "") + text
                        if text:
                            yield {"type": "reasoning", "text": text}
                    elif dtype == "signature_delta":
                        block["signature"] = (block.get("signature") or "") + (delta.get("signature") or "")
                elif kind == "content_block_stop":
                    index = int(event.get("index", 0))
                    block = blocks.get(index) or {}
                    if block.get("type") == "tool_use":
                        raw = "".join(partial.get(index) or [])
                        block["_arguments"] = raw or "{}"
                        block["input"] = _parse_input(raw or "{}")
                elif kind == "message_delta":
                    stop_reason = (event.get("delta") or {}).get("stop_reason") or stop_reason
                    usage.update(event.get("usage") or {})
                elif kind == "error":
                    error = event.get("error") or {}
                    detail = error.get("message") if isinstance(error, dict) else str(error)
                    status = 529 if (error.get("type") if isinstance(error, dict) else "") == "overloaded_error" else 502
                    raise ProviderError(f"Anthropic reported: {detail}", status, _code_for(status, str(detail)))
    except ProviderError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ProviderError(f"The provider stream failed: {exc}", 502) from exc

    ordered = [blocks[i] for i in sorted(blocks)]
    content = "".join(b.get("text") or "" for b in ordered if b.get("type") == "text")
    reasoning = "".join(b.get("thinking") or "" for b in ordered if b.get("type") == "thinking")
    tool_calls = []
    raw_blocks = []
    for block in ordered:
        btype = block.get("type")
        if btype == "tool_use":
            arguments = block.pop("_arguments", None) or json.dumps(block.get("input") or {})
            tool_calls.append({
                "id": block.get("id") or f"toolu_{len(tool_calls) + 1}",
                "type": "function",
                "function": {"name": block.get("name") or "", "arguments": arguments},
            })
            raw_blocks.append({"type": "tool_use", "id": block.get("id"), "name": block.get("name"),
                               "input": block.get("input") or {}})
        elif btype == "text":
            if block.get("text"):
                raw_blocks.append({"type": "text", "text": block["text"]})
        elif btype in ("thinking", "redacted_thinking"):
            raw_blocks.append({k: v for k, v in block.items() if not k.startswith("_")})
    if stop_reason == "refusal" and not content:
        content = "The model declined to answer this request."
        yield {"type": "text", "text": content}
    prompt_tokens = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0) + \
        int(usage.get("cache_creation_input_tokens") or 0)
    completion_tokens = int(usage.get("output_tokens") or 0)
    normalized = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens}
    finish = {"tool_use": "tool_calls", "end_turn": "stop", "max_tokens": "length",
              "stop_sequence": "stop"}.get(stop_reason, stop_reason)
    yield {
        "type": "done",
        "content": content,
        "reasoning": reasoning,
        "tool_calls": tool_calls,
        "usage": normalized,
        "finish_reason": finish,
        "raw_blocks": raw_blocks,
    }


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------
def stream_completion(
    *,
    db,
    model: str,
    messages: list[dict],
    tools: list[dict] | None = None,
    temperature: float = 0.2,
    timeout_s: int = 180,
    session_id: str = "",  # noqa: ARG001 - kept for callers
    profile_id: str | None = None,
    reasoning_effort: str | None = None,
    max_tokens: int | None = None,
    info: dict | None = None,
) -> Iterator[dict]:
    """Yield ``text`` / ``reasoning`` / ``done`` events from the configured provider.

    ``profile_id`` selects a saved endpoint profile (default: the main endpoint);
    ``info`` may pass already-resolved connection details instead.
    """
    info = info or provider_config(db, profile_id)
    if not info.get("api_key") and not info.get("keyless"):
        raise ProviderError(
            "No API key is configured for this endpoint. Add one in Copilot → Settings → API keys, "
            "or choose a local keyless preset (Ollama / LM Studio / vLLM).",
            400,
            "auth",
        )
    if not (model or "").strip():
        raise ProviderError("No model is selected. Pick one in the composer or in Copilot settings.", 400)
    timeout = max(15, min(int(timeout_s or 180), 900))
    if providers.kind_for(info["base_url"]) == "anthropic":
        yield from _stream_anthropic(info, model=model, messages=messages, tools=tools, timeout=timeout,
                                     reasoning_effort=reasoning_effort, max_tokens=max_tokens)
    else:
        yield from _stream_openai(info, model=model, messages=messages, tools=tools, temperature=temperature,
                                  timeout=timeout, reasoning_effort=reasoning_effort, max_tokens=max_tokens)
