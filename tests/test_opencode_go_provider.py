"""OpenCode Go as a Copilot endpoint: preset, key lookup and the per-conversation session header."""
from __future__ import annotations

import json
import os

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import llm, providers  # noqa: E402
from phonos_app.agent import settings as agent_settings  # noqa: E402

GO = agent_settings.OPENCODE_GO_BASE


def test_preset_points_at_openai_chat_path():
    preset = next(p for p in agent_settings.PRESETS if p["id"] == "opencode-go")
    assert preset["base_url"] == "https://opencode.ai/inference/go/openai/v1"
    assert preset["models_url"] == "https://opencode.ai/inference/go/v1/models"
    assert preset["key_env"] == "OPENCODE_API_KEY" and not preset.get("keyless")
    assert providers.kind_for(GO) == "openai"
    assert providers.chat_url(GO) == "https://opencode.ai/inference/go/openai/v1/chat/completions"
    assert agent_settings.provider_for_url(GO)["id"] == "opencode-go"
    assert any(p["id"] == "opencode-go" for p in agent_settings.preset_list())


def test_env_key(monkeypatch):
    monkeypatch.delenv("PHONOS_AGENT_API_KEY", raising=False)
    monkeypatch.delenv("AGENT_API_KEY", raising=False)
    monkeypatch.setenv("OPENCODE_API_KEY", "oc_sk_test")
    assert agent_settings.env_key(GO) == "oc_sk_test"
    assert agent_settings.provider_env_key(GO) == "oc_sk_test"


def test_session_header_only_for_opencode():
    headers = providers.auth_headers(GO, "oc_sk_test", session="phonos-agent-7")
    assert headers["Authorization"] == "Bearer oc_sk_test"
    assert headers["x-opencode-session"] == "phonos-agent-7"
    assert headers["User-Agent"].startswith("phonos-copilot/")
    assert "x-opencode-session" not in providers.auth_headers("https://api.openai.com/v1", "sk", session="x")


def test_session_value_is_sanitised_or_generated():
    assert providers.opencode_session("chat 7\r\nX-Evil: 1") == "chat7X-Evil:1"
    first, second = providers.opencode_session(""), providers.opencode_session("")
    assert first.startswith("phonos-") and first != second


def test_stream_sends_conversation_session(monkeypatch):
    seen = []

    def fake_open(request, *, timeout, what="The provider"):
        if request.get_method() == "POST":
            seen.append({k.lower(): v for k, v in request.header_items()})
        raise providers.ProviderHTTPError("stop", 400)

    monkeypatch.setattr(providers, "open_request", fake_open)
    info = {"base_url": GO, "api_key": "oc_sk_test"}
    for _ in range(2):  # the same conversation keeps the same id across calls
        try:
            list(llm.stream_completion(db=None, model="kimi-k3", messages=[{"role": "user", "content": "hi"}],
                                       info=info, session_id="phonos-agent-42"))
        except llm.ProviderError:
            pass
    assert seen and {h["x-opencode-session"] for h in seen} == {"phonos-agent-42"}
    assert "session_id" not in info  # the caller's dict is not mutated


# ---------------------------------------------------------------------------
# Responses-native models
# ---------------------------------------------------------------------------
MODELS = {"data": [
    {"id": "subq-savant-1.4-free", "api": {"responses": {"base_url": GO}}},
    {"id": "iceman-contributor-free", "api": {"chat-completions": {"base_url": GO}}},
    {"id": "both", "api": {"responses": {}, "chat-completions": {}}},
]}


def test_native_api_from_model_list(monkeypatch):
    calls = []
    monkeypatch.setattr(providers, "_OPENCODE_APIS", {})
    monkeypatch.setattr(providers, "get_json", lambda url, headers, **kw: calls.append(url) or MODELS)
    info = {"base_url": GO, "models_url": agent_settings.OPENCODE_GO_MODELS, "api_key": "k"}
    assert providers.opencode_native_api(info, "subq-savant-1.4-free") == "responses"
    assert providers.opencode_native_api(info, "iceman-contributor-free") == "chat-completions"
    assert providers.opencode_native_api(info, "both") == "chat-completions"
    assert providers.opencode_native_api(info, "unknown") == "chat-completions"
    assert calls == [agent_settings.OPENCODE_GO_MODELS]  # cached
    assert providers.responses_url(GO) == "https://opencode.ai/inference/go/openai/v1/responses"


def test_native_api_falls_back_when_list_fails(monkeypatch):
    monkeypatch.setattr(providers, "_OPENCODE_APIS", {})

    def boom(*a, **kw):
        raise providers.ProviderHTTPError("down", 0)

    monkeypatch.setattr(providers, "get_json", boom)
    assert providers.opencode_native_api({"base_url": GO, "api_key": "k"}, "subq-savant-1.4-free") == "chat-completions"


def test_to_responses_converts_tool_loop():
    messages = [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Find aspirin."},
        {"role": "assistant", "content": "Checking.", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "pubchem_compound", "arguments": '{"name": "aspirin"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "_name": "pubchem_compound", "content": '{"ok": true, "cid": 2244}'},
    ]
    instructions, items = llm.to_responses(messages)
    assert instructions == "Be brief."
    assert items == [
        {"role": "user", "content": "Find aspirin."},
        {"role": "assistant", "content": "Checking."},
        {"type": "function_call", "call_id": "call_1", "name": "pubchem_compound", "arguments": '{"name": "aspirin"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": '{"ok": true, "cid": 2244}'},
    ]
    tools = llm.to_responses_tools([{"type": "function", "function": {"name": "x", "parameters": {"type": "object"}}}])
    assert tools == [{"type": "function", "name": "x", "description": "", "parameters": {"type": "object"}}]


class _FakeStream:
    def __init__(self, events):
        self.lines = [f"data: {json.dumps(e)}\n".encode() for e in events]

    def __iter__(self):
        return iter(self.lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_stream_routes_responses_models(monkeypatch):
    monkeypatch.setattr(providers, "_OPENCODE_APIS", {})
    monkeypatch.setattr(providers, "get_json", lambda *a, **kw: MODELS)
    sent = {}
    events = [
        {"type": "response.reasoning_summary_text.delta", "delta": "think"},
        {"type": "response.output_text.delta", "delta": "Hi "},
        {"type": "response.output_item.added", "item": {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "list_models", "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"a":'},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": " 1}"},
        {"type": "response.completed", "response": {"status": "completed", "usage": {
            "input_tokens": 10, "output_tokens": 5, "input_tokens_details": {"cached_tokens": 4},
            "output_tokens_details": {"reasoning_tokens": 2}}}},
    ]

    def fake_post(info, payload, *, timeout, url=""):
        sent.update(url=url, payload=payload, session=info.get("session_id"))
        return _FakeStream(events)

    monkeypatch.setattr(llm, "_post", fake_post)
    out = list(llm.stream_completion(db=None, model="subq-savant-1.4-free", info={"base_url": GO, "api_key": "k"},
                                     messages=[{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}],
                                     tools=[{"type": "function", "function": {"name": "list_models", "parameters": {}}}],
                                     session_id="phonos-agent-1", max_tokens=100))
    assert sent["url"].endswith("/openai/v1/responses") and sent["session"] == "phonos-agent-1"
    assert sent["payload"]["instructions"] == "S" and sent["payload"]["max_output_tokens"] == 100
    assert sent["payload"]["tools"][0]["name"] == "list_models"
    done = out[-1]
    assert [e["type"] for e in out[:-1]] == ["reasoning", "text"]
    assert done["content"] == "Hi " and done["reasoning"] == "think" and done["finish_reason"] == "tool_calls"
    assert done["tool_calls"] == [{"id": "call_9", "type": "function", "function": {"name": "list_models", "arguments": '{"a": 1}'}}]
    assert done["usage"] == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                             "cache_read_tokens": 4, "reasoning_tokens": 2}


def test_chat_models_keep_chat_completions(monkeypatch):
    monkeypatch.setattr(providers, "_OPENCODE_APIS", {})
    monkeypatch.setattr(providers, "get_json", lambda *a, **kw: MODELS)
    urls = []

    def fake_post(info, payload, *, timeout, url=""):
        urls.append(url or providers.chat_url(info["base_url"]))
        return _FakeStream([{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}])

    monkeypatch.setattr(llm, "_post", fake_post)
    out = list(llm.stream_completion(db=None, model="iceman-contributor-free", info={"base_url": GO, "api_key": "k"},
                                     messages=[{"role": "user", "content": "hi"}]))
    assert urls == ["https://opencode.ai/inference/go/openai/v1/chat/completions"] and out[-1]["content"] == "ok"
