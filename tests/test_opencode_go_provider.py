"""OpenCode Go as a Copilot endpoint: preset, key lookup and the per-conversation session header."""
from __future__ import annotations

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
