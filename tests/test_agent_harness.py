"""Copilot v2: provider adapters, tool-call hygiene, harness prompt and API key vault."""
from __future__ import annotations

import json
import os
import tempfile

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import llm, providers, toolcalls  # noqa: E402


# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------
def test_kind_and_urls():
    assert providers.kind_for("https://api.anthropic.com/v1") == "anthropic"
    assert providers.kind_for("https://api.openai.com/v1") == "openai"
    assert providers.chat_url("https://api.anthropic.com") == "https://api.anthropic.com/v1/messages"
    assert providers.chat_url("https://api.anthropic.com/v1/chat/completions") == "https://api.anthropic.com/v1/messages"
    assert providers.chat_url("http://127.0.0.1:11434/v1") == "http://127.0.0.1:11434/v1/chat/completions"
    assert providers.flavor_for("http://127.0.0.1:11434/v1") == "ollama"
    headers = providers.auth_headers("https://api.anthropic.com/v1", "sk-ant")
    assert headers["x-api-key"] == "sk-ant" and "Authorization" not in headers
    assert providers.auth_headers("https://api.openai.com/v1", "sk")["Authorization"] == "Bearer sk"


def test_model_normalisation_filters_non_chat():
    assert providers.is_chat_model("gpt-4.1-mini")
    assert not providers.is_chat_model("text-embedding-3-small")
    assert not providers.is_chat_model("whisper-1")
    item = providers._norm({"id": "models/gemini-2.5-flash", "displayName": "Gemini 2.5 Flash",
                            "inputTokenLimit": 1048576}, "gemini")
    assert item == {"id": "gemini-2.5-flash", "name": "Gemini 2.5 Flash", "context": 1048576}
    item = providers._norm({"id": "x/y", "context_length": 8000, "supported_parameters": ["temperature"]},
                           "openrouter")
    assert item["tools"] is False and item["context"] == 8000


def test_explain_http_mentions_api_keys():
    text = providers.explain_http(401, json.dumps({"error": {"message": "invalid x-api-key"}}))
    assert "401" in text and "invalid x-api-key" in text and "API keys" in text


# ---------------------------------------------------------------------------
# tool calls
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw, expected", [
    ('{"a": 1}', {"a": 1}),
    ("", {}),
    (None, {}),
    ({"a": 2}, {"a": 2}),
    ('```json\n{"a": 3}\n```', {"a": 3}),
    ('{"a": 4,}', {"a": 4}),
    ('"{\\"a\\": 5}"', {"a": 5}),
    ('Sure: {"a": 6} done', {"a": 6}),
])
def test_parse_arguments_repairs(raw, expected):
    assert toolcalls.parse_arguments(raw) == expected


def test_parse_arguments_rejects_garbage():
    with pytest.raises(toolcalls.ArgumentError):
        toolcalls.parse_arguments("{not json at all")


def test_normalize_and_validate():
    known = {"calculate", "list_projects"}
    assert toolcalls.normalize_name("functions.calculate", known) == "calculate"
    assert toolcalls.normalize_name("default_api:List-Projects", known) == "list_projects"
    assert toolcalls.suggest("calculte", known) == ["calculate"]
    schema = {"type": "object", "properties": {"n": {"type": "integer"}, "flag": {"type": "boolean"},
                                               "ids": {"type": "array"}, "q": {"type": "string"}},
              "required": ["q"]}
    fixed, problems = toolcalls.validate({"n": "3", "flag": "true", "ids": 7}, schema)
    assert fixed["n"] == 3 and fixed["flag"] is True and fixed["ids"] == [7]
    assert problems == ["missing required parameter 'q'"]


def test_validate_repairs_a_nested_object_and_a_grouped_integer():
    schema = {"type": "object", "properties": {"params": {"type": "object"}, "limit": {"type": "integer"}},
              "required": []}
    fixed, problems = toolcalls.validate({"params": '{"seed": 1, "steps": 20}', "limit": "1,000"}, schema)
    assert fixed == {"params": {"seed": 1, "steps": 20}, "limit": 1000} and problems == []


def test_text_protocol_roundtrip_and_stream_filter():
    known = {"calculate"}
    content = 'Working on it. <tool_call>{"name": "calculate", "arguments": {"expression": "1+1"}}</tool_call>'
    cleaned, calls = toolcalls.extract_text_calls(content, known)
    assert cleaned == "Working on it."
    assert calls[0]["function"]["name"] == "calculate"
    assert json.loads(calls[0]["function"]["arguments"]) == {"expression": "1+1"}
    # unknown names are left alone
    assert toolcalls.extract_text_calls('<tool_call>{"name": "rm_rf"}</tool_call>', known)[1] == []

    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": calls},
        {"role": "tool", "tool_call_id": calls[0]["id"], "_name": "calculate", "content": '{"value": 2}'},
    ]
    text = toolcalls.to_text_protocol(history)
    assert "tool_calls" not in text[1] and "<tool_call>" in text[1]["content"]
    assert text[2]["role"] == "user" and '<tool_result name="calculate">' in text[2]["content"]

    stream = toolcalls.StreamFilter()
    shown = "".join(stream.feed(part) for part in ["Hello <to", "ol_call>{\"name\":", "...}</tool_call>"])
    assert shown == "Hello " and stream.flush() == ""
    stream = toolcalls.StreamFilter()
    assert stream.feed("a <b") == "a <b"
    assert stream.feed(" <too") == " " and stream.flush() == "<too"


# ---------------------------------------------------------------------------
# Anthropic conversion
# ---------------------------------------------------------------------------
def test_to_anthropic_merges_results_and_fills_gaps():
    messages = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "checking", "tool_calls": [
            {"id": "call.1", "function": {"name": "a", "arguments": '{"x": 1}'}},
            {"id": "call_2", "function": {"name": "b", "arguments": "{}"}},
            {"id": "call_3", "function": {"name": "c", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call.1", "content": '{"ok": true}'},
        {"role": "tool", "tool_call_id": "call_2", "content": '{"ok": false, "error": "no"}'},
        {"role": "user", "content": "next"},
    ]
    system, out = llm.to_anthropic(messages)
    assert system == "SYS"
    assert [m["role"] for m in out] == ["user", "assistant", "user"]
    blocks = out[1]["content"]
    assert blocks[0] == {"type": "text", "text": "checking"}
    assert blocks[1] == {"type": "tool_use", "id": "call_1", "name": "a", "input": {"x": 1}}
    results = out[2]["content"]
    assert [b.get("tool_use_id") for b in results[:3]] == ["call_1", "call_2", "call_3"]
    assert results[1]["is_error"] is True and results[2]["is_error"] is True  # error + interrupted filler
    assert results[-1] == {"type": "text", "text": "next"}


def test_to_anthropic_replays_raw_blocks():
    raw = [{"type": "thinking", "thinking": "", "signature": "sig"},
           {"type": "tool_use", "id": "toolu_1", "name": "a", "input": {}}]
    messages = [{"role": "user", "content": "q"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "toolu_1", "function": {"name": "a"}}],
                 "_raw": raw},
                {"role": "tool", "tool_call_id": "toolu_1", "content": "{}"}]
    _, out = llm.to_anthropic(messages)
    assert out[1]["content"] == raw


class _FakeResponse:
    def __init__(self, lines):
        self._lines = [line.encode() for line in lines]

    def __iter__(self):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _sse(events):
    return [f"data: {json.dumps(event)}\n" for event in events]


def test_anthropic_stream_parses_text_thinking_and_tool_use(monkeypatch):
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 10}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "S"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hi"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2,
         "content_block": {"type": "tool_use", "id": "toolu_9", "name": "calculate", "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"expr'}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": 'ession": "1"}'}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}},
    ]
    sent = {}

    def fake_post(info, payload, *, timeout):
        sent.update(payload)
        return _FakeResponse(_sse(events))

    monkeypatch.setattr(llm, "_post", fake_post)
    info = {"base_url": "https://api.anthropic.com/v1", "api_key": "k"}
    out = list(llm.stream_completion(db=None, model="claude-opus-5-5", info=info, reasoning_effort="high",
                                     messages=[{"role": "system", "content": "S"}, {"role": "user", "content": "q"}],
                                     tools=[{"type": "function", "function": {"name": "calculate", "parameters": {
                                         "type": "object", "properties": {}}}}]))
    assert sent["system"] == [{"type": "text", "text": "S", "cache_control": {"type": "ephemeral"}}]
    assert sent["output_config"] == {"effort": "high"} and "temperature" not in sent
    assert sent["tools"][0]["input_schema"]["type"] == "object"
    assert [e["text"] for e in out if e["type"] == "reasoning"] == ["hmm"]
    done = out[-1]
    assert done["content"] == "Hi" and done["finish_reason"] == "tool_calls"
    assert json.loads(done["tool_calls"][0]["function"]["arguments"]) == {"expression": "1"}
    assert done["usage"] == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    assert done["raw_blocks"][0] == {"type": "thinking", "thinking": "hmm", "signature": "S"}


def test_openai_stream_drops_rejected_fields_and_flags_tool_support(monkeypatch):
    attempts = []

    def fake_post(info, payload, *, timeout):
        attempts.append(dict(payload))
        if "stream_options" in payload:
            raise llm.ProviderError("HTTP 400. Unknown field stream_options", 400)
        if payload.get("tools"):
            raise llm.ProviderError("HTTP 400. model does not support tools", 400, "tools_unsupported")
        return _FakeResponse(["data: " + json.dumps({"choices": [{"delta": {"content": "ok"}}]}) + "\n",
                              "data: [DONE]\n"])

    monkeypatch.setattr(llm, "_post", fake_post)
    info = {"base_url": "http://127.0.0.1:11434/v1", "keyless": True}
    with pytest.raises(llm.ProviderError) as exc:
        list(llm.stream_completion(db=None, model="m", info=info, messages=[{"role": "user", "content": "q"}],
                                   tools=[{"type": "function", "function": {"name": "x"}}]))
    assert exc.value.code == "tools_unsupported"
    assert "stream_options" in attempts[0] and "stream_options" not in attempts[1]
    out = list(llm.stream_completion(db=None, model="m", info=info, messages=[{"role": "user", "content": "q"}]))
    assert out[-1]["content"] == "ok"


# ---------------------------------------------------------------------------
# app-level: key vault, settings API, harness, runner fallback
# ---------------------------------------------------------------------------
from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402


@pytest.fixture()
def client(monkeypatch, tmp_path, isolated_chat_warmup):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "PHONOS_AGENT_API_KEY", "AGENT_API_KEY",
                "PHONOS_AGENT_BASE_URL", "PHONOS_AGENT_MODEL"):
        monkeypatch.delenv(var, raising=False)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db
    from phonos_app.agent import runner

    agent_db._READY.clear()
    runner._TEXT_MODE.clear()
    with app.app_context():
        init_db()
        db = get_db()
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)", ("hadmin", "hadmin", "free", 100, 1, 10_000_000, 0))
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'hadmin'").fetchone()["id"]
    test_client = app.test_client()
    with test_client.session_transaction() as session:
        session["user_id"] = uid
        session["username"] = "hadmin"
        session["is_admin"] = True
    yield test_client
    try:
        os.unlink(path)
    except OSError:
        pass


def test_key_vault_resolution_and_api(client, monkeypatch):
    assert client.put("/api/agent/settings", json={"base_url": "https://api.openai.com/v1", "model": "gpt-4.1"}).status_code == 200
    settings = client.get("/api/agent/settings").get_json()["settings"]
    assert settings["api_key_source"] == "none" and settings["key_provider"] == "openai"

    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-0000")
    assert client.get("/api/agent/settings").get_json()["settings"]["api_key_source"] == "environment"

    bad = client.put("/api/agent/keys/openai", json={"api_key": "has space"})
    assert bad.status_code == 400
    saved = client.put("/api/agent/keys/openai", json={"api_key": "sk-test-abcd1234"}).get_json()
    assert saved["key"]["stored"] and saved["key"]["stored_hint"] == "…1234"
    assert saved["settings"]["api_key_source"] == "vault"  # the stored key wins over the environment
    keys = client.get("/api/agent/keys").get_json()["keys"]
    assert "sk-test" not in json.dumps(keys)
    with app.app_context():
        from phonos_app.agent import settings as s

        assert s.provider(get_db())["api_key"] == "sk-test-abcd1234"
    client.put("/api/agent/settings", json={"api_key": "sk-endpoint-9999"})
    assert client.get("/api/agent/settings").get_json()["settings"]["api_key_source"] == "database"
    client.delete("/api/agent/keys/openai")
    client.put("/api/agent/settings", json={"clear_api_key": True})
    assert client.get("/api/agent/settings").get_json()["settings"]["api_key_source"] == "environment"


def test_harness_override_and_preview(client):
    data = client.get("/api/agent/harness").get_json()
    assert "agent loop" in data["default"] and data["custom"] == ""
    assert "## Rules (always apply)" in data["preview"]
    client.put("/api/agent/settings", json={"harness_prompt": "You are TestBot. Max {max_steps} steps.",
                                            "max_steps": 7, "tool_mode": "text", "system_prompt": "Be brief."})
    data = client.get("/api/agent/harness").get_json()
    assert data["preview"].startswith("You are TestBot. Max 7 steps.")
    assert "## Operator instruction" in data["preview"] and "Be brief." in data["preview"]
    assert "Tool calling (text protocol)" in data["preview"]
    assert client.put("/api/agent/settings", json={"tool_mode": "magic"}).status_code == 400


def _events(body: str) -> list[dict]:
    return [json.loads(line[5:]) for block in body.split("\n\n") for line in block.splitlines()
            if line.startswith("data:")]


def test_runner_falls_back_to_text_protocol_and_repairs_calls(client, monkeypatch):
    from phonos_app.agent import runner

    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local"})
    seen = []

    def fake_stream(**kwargs):
        seen.append({"tools": bool(kwargs.get("tools")), "system": kwargs["messages"][0]["content"],
                     "last": kwargs["messages"][-1]})
        if kwargs.get("tools"):
            raise llm.ProviderError("does not support tools", 400, "tools_unsupported")
        last = kwargs["messages"][-1]
        if "<tool_result" in str(last.get("content")):
            yield {"type": "text", "text": "Answer: 4"}
            yield {"type": "done", "tool_calls": [], "usage": {}}
        else:
            text = 'Let me check. <tool_call>{"name": "calculate", "arguments": {"expression": "2+2"}}</tool_call>'
            yield {"type": "text", "text": text}
            yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "2+2?"}).get_data(as_text=True))
    kinds = [e["type"] for e in events]
    assert "notice" in kinds and "error" not in kinds
    deltas = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "<tool_call" not in deltas and "Answer: 4" in deltas
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["name"] == "calculate" and result["ok"]
    assert "Tool calling (text protocol)" in seen[-1]["system"]
    assert events[-1]["type"] == "done" and events[-1]["text_tools"] is True

    # Second turn starts directly in text mode (remembered), no failed native attempt.
    seen.clear()
    _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "again"}).get_data(as_text=True))
    assert seen and not seen[0]["tools"]


def test_runner_reports_bad_tool_calls_back_to_model(client, monkeypatch):
    from phonos_app.agent import runner

    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local", "max_steps": 3})
    steps = iter([
        [{"id": "a", "type": "function", "function": {"name": "calculte", "arguments": "{}"}},
         {"id": "b", "type": "function", "function": {"name": "calculate", "arguments": "{oops"}},
         {"id": "c", "type": "function", "function": {"name": "calculate", "arguments": "{}"}}],
    ])
    results = []

    def fake_stream(**kwargs):
        tool_msgs = [m for m in kwargs["messages"] if m.get("role") == "tool"]
        if tool_msgs:
            results.extend(json.loads(m["content"]) for m in tool_msgs)
            yield {"type": "text", "text": "Sorry."}
            yield {"type": "done", "tool_calls": [], "usage": {}}
            return
        yield {"type": "done", "tool_calls": next(steps), "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True)
    errors = [r["error"] for r in results]
    assert "Did you mean: calculate" in errors[0]
    assert "could not be read" in errors[1]
    assert "missing required parameter 'expression'" in errors[2]


def test_runner_wraps_up_at_step_limit(client, monkeypatch):
    from phonos_app.agent import runner

    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local", "max_steps": 2})
    calls = {"n": 0}

    def fake_stream(**kwargs):
        calls["n"] += 1
        if kwargs.get("tool_choice") == "none":
            # The wrap-up step keeps the tool definitions but forbids calls.
            assert kwargs.get("tools")
            assert "step limit" in kwargs["messages"][-1]["content"]
            yield {"type": "text", "text": "Summary so far."}
            yield {"type": "done", "tool_calls": [], "usage": {}}
            return
        yield {"type": "done", "usage": {}, "tool_calls": [
            {"id": f"s{calls['n']}", "type": "function",
             "function": {"name": "calculate", "arguments": json.dumps({"expression": str(calls["n"])})}}]}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    chat_id = client.post("/api/agent/chats", json={"work_mode": "semi"}).get_json()["chat"]["id"]
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "loop"}).get_data(as_text=True))
    # Every step produced something new, so the limit was extended twice (2 → 4 → 6) before the wrap-up.
    assert calls["n"] == 2 * (1 + runner.MAX_EXTENSIONS) + 1
    assert events[-1]["extensions"] == runner.MAX_EXTENSIONS
    assert sum("more steps" in e.get("text", "") for e in events if e["type"] == "notice") == runner.MAX_EXTENSIONS
    assert events[-1]["step_limit"] is True and events[-1]["can_continue"] is True
    assert "Summary so far." in "".join(e["text"] for e in events if e["type"] == "delta")
    # The unfinished work is checkpointed and shown in the next system prompt.
    seen = {}

    def next_stream(**kwargs):
        seen["system"] = kwargs["messages"][0]["content"]
        yield {"type": "text", "text": "ok"}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", next_stream)
    _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "continue"}).get_data(as_text=True))
    assert "Unfinished work from the last turn" in seen["system"]


def test_runner_does_not_extend_a_stuck_loop(client, monkeypatch):
    from phonos_app.agent import runner

    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local", "max_steps": 3})
    calls = {"n": 0}

    def fake_stream(**kwargs):
        calls["n"] += 1
        if kwargs.get("tool_choice") == "none":
            yield {"type": "text", "text": "Stuck."}
            yield {"type": "done", "tool_calls": [], "usage": {}}
            return
        yield {"type": "done", "usage": {}, "tool_calls": [  # the same call every time: no new information
            {"id": f"s{calls['n']}", "type": "function",
             "function": {"name": "calculate", "arguments": json.dumps({"expression": "1+1"})}}]}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    chat_id = client.post("/api/agent/chats", json={"work_mode": "semi"}).get_json()["chat"]["id"]
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "loop"}).get_data(as_text=True))
    assert events[-1]["extensions"] == 0 and events[-1]["step_limit"] is True
    assert calls["n"] == 4


# ---------------------------------------------------------------------------
# following a confirmed bio-model job (e.g. Boltz-2 over NVIDIA NIM)
# ---------------------------------------------------------------------------
class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeDB:
    def __init__(self, logs=()):
        self.logs = list(logs)

    def commit(self):
        pass

    def rollback(self):
        pass

    def execute(self, sql, params=()):
        return _Rows(self.logs)


def _poll(monkeypatch, statuses, logs=()):
    from types import SimpleNamespace

    from phonos_app.agent import bio_tools

    states = iter(statuses)
    monkeypatch.setattr(bio_tools, "_require_job", lambda ctx, ref: {
        "job_id": ref, "status": next(states), "project_id": 1, "model": "type-9"})
    monkeypatch.setattr(bio_tools, "_require_project", lambda ctx, pid: {"id": pid})
    monkeypatch.setattr(bio_tools, "_job_artifacts", lambda project, job: [{"name": "boltz2.cif", "size": 1234}])
    monkeypatch.setattr(bio_tools, "WAIT_INTERVAL_S", 0)
    ctx = SimpleNamespace(db=_FakeDB(logs), extras={})
    return list(bio_tools.poll_job(ctx, {"job_id": "job-1", "timeout_s": 30}))


def test_wait_for_job_follows_a_job_to_completion(monkeypatch):
    items = _poll(monkeypatch, ["submitted", "processing", "completed"])
    assert items[:-1] == [None, None]  # one keep-alive per poll
    result = items[-1]
    assert result["finished"] and not result["failed"]
    assert result["artifacts"] == [{"name": "boltz2.cif", "size": 1234}]
    assert "summarize_job_result" in result["summary"]


def test_wait_for_job_reports_failures_with_the_log(monkeypatch):
    logs = [{"status": "failed", "message": "NVIDIA API key is not configured", "timestamp": "t"}]
    result = _poll(monkeypatch, ["processing", "failed"], logs)[-1]
    assert result["failed"] and not result["finished"]
    assert result["recent_log"][0]["message"] == "NVIDIA API key is not configured"


def test_openai_stream_keeps_gemini_thought_signature(monkeypatch):
    chunk = {"choices": [{"delta": {"role": "assistant", "tool_calls": [{
        "extra_content": {"google": {"thought_signature": "SIG"}},
        "function": {"arguments": "{\"expression\":\"2+2\"}", "name": "calculate"},
        "id": "call_1", "type": "function"}]}, "index": 0}]}

    monkeypatch.setattr(llm, "_post", lambda info, payload, *, timeout: _FakeResponse(
        ["data: " + json.dumps(chunk) + "\n", "data: [DONE]\n"]))
    info = {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "api_key": "k"}
    done = list(llm.stream_completion(db=None, model="gemini-3.5-flash", info=info,
                                      messages=[{"role": "user", "content": "q"}]))[-1]
    call = done["tool_calls"][0]
    assert call["extra_content"] == {"google": {"thought_signature": "SIG"}}
    assert json.loads(call["function"]["arguments"]) == {"expression": "2+2"}


def test_openai_stream_separates_parallel_calls_without_index(monkeypatch):
    """Gemini sends each parallel call in its own chunk with an id but no index."""
    def chunk(call_id, name, args):
        return "data: " + json.dumps({"choices": [{"delta": {"tool_calls": [{
            "id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)},
            "extra_content": {"google": {"thought_signature": "S-" + call_id}}}]}, "index": 0}]}) + "\n"

    lines = [chunk("a", "sequence_analysis", {"sequence": "MKT"}), chunk("b", "propose_job", {"model_id": "type-9"}),
             "data: [DONE]\n"]
    monkeypatch.setattr(llm, "_post", lambda info, payload, *, timeout: _FakeResponse(lines))
    info = {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "api_key": "k"}
    calls = list(llm.stream_completion(db=None, model="gemini-3.5-flash", info=info,
                                       messages=[{"role": "user", "content": "q"}]))[-1]["tool_calls"]
    assert [c["function"]["name"] for c in calls] == ["sequence_analysis", "propose_job"]
    assert json.loads(calls[1]["function"]["arguments"]) == {"model_id": "type-9"}
    assert calls[1]["extra_content"]["google"]["thought_signature"] == "S-b"


# ---------------------------------------------------------------------------
# long-horizon resilience: text tool calls, retries, nudges, recovery
# ---------------------------------------------------------------------------
KNOWN = {"calculate", "list_models", "pubchem_compound"}


@pytest.mark.parametrize("text,name,args", [
    ('<tool_call>{"name": "calculate", "arguments": {"expression": "1+1"}}</tool_call>', "calculate", {"expression": "1+1"}),
    ('Checking.\n<function=calculate>{"expression": "2"}</function>', "calculate", {"expression": "2"}),
    ("<function=pubchem_compound>\n<parameter=name>\naspirin\n</parameter>\n</function>", "pubchem_compound", {"name": "aspirin"}),
    ('<function_calls><invoke name="calculate"><parameter name="expression">3*3</parameter></invoke></function_calls>',
     "calculate", {"expression": "3*3"}),
    ('[TOOL_CALLS] [{"name": "list_models", "arguments": {}}]', "list_models", {}),
    ('[TOOL_CALLS]calculate[ARGS]{"expression": "4"}', "calculate", {"expression": "4"}),
    ('<|tool_calls_section_begin|><|tool_call_begin|>functions.calculate:0<|tool_call_argument_begin|>'
     '{"expression": "5"}<|tool_call_end|><|tool_calls_section_end|>', "calculate", {"expression": "5"}),
    ('<tool_call>[{"type": "function", "function": {"name": "calculate", "arguments": "{\\"expression\\": \\"6\\"}"}}]</tool_call>',
     "calculate", {"expression": "6"}),
    ('Let me compute it.\n```json\n{"name": "calculate", "arguments": {"expression": "7"}}\n```', "calculate", {"expression": "7"}),
])
def test_extract_text_calls_formats(text, name, args):
    assert toolcalls.has_text_call(text) or "```" in text
    content, calls = toolcalls.extract_text_calls(text, KNOWN)
    assert [c["function"]["name"] for c in calls] == [name]
    assert json.loads(calls[0]["function"]["arguments"]) == args
    assert "<" not in content and "[TOOL_CALLS]" not in content


def test_extract_text_calls_ignores_unknown_and_example_json():
    text = 'Example:\n```json\n{"name": "calculate", "arguments": {"expression": "1"}}\n```\nThat is how it looks.'
    assert toolcalls.extract_text_calls(text, KNOWN)[1] == []  # a fenced example mid-answer is not a call
    assert toolcalls.extract_text_calls('<function=rm_rf>{}</function>', KNOWN)[1] == []


def test_stream_filter_hides_other_formats():
    hold = toolcalls.StreamFilter()
    shown = hold.feed("Working on it. <func") + hold.feed('tion=calculate>{"expression": "1"}</function>')
    assert shown == "Working on it. " and hold.flush() == ""


@pytest.mark.parametrize("text,expected", [
    ("Let me check the model schemas:", True),
    ("Now I'll import the PubChem record.", True),
    ("Ich werde jetzt die Struktur laden", True),
    ("Aspirin is CID 2244.", False),
    ("Should I run Boltz-2 next?", False),
    ("Let me know if you want more designs.", False),
    ("", False),
])
def test_announces_action(text, expected):
    assert toolcalls.announces_action(text) is expected


def test_send_yields_retry_events(monkeypatch):
    monkeypatch.setattr(llm, "pause", lambda s: None)
    attempts = {"n": 0}

    def flaky(info, payload, *, timeout):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise llm.ProviderError("busy", 502, "overloaded", http_status=503, headers={"retry-after": "2"})
        return _FakeResponse(_sse([{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]))

    monkeypatch.setattr(llm, "_post", flaky)
    out = list(llm.stream_completion(db=None, model="m", info={"base_url": "http://127.0.0.1:11434/v1", "keyless": True},
                                     messages=[{"role": "user", "content": "q"}]))
    retries = [e for e in out if e["type"] == "retry"]
    assert [r["attempt"] for r in retries] == [1, 2] and retries[0]["wait_s"] == 2.0 and retries[0]["http_status"] == 503
    assert out[-1]["content"] == "ok"


def _scripted(monkeypatch, script):
    from phonos_app.agent import runner

    seen = []

    def fake_stream(**kwargs):
        seen.append([dict(m) for m in kwargs["messages"]])
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            yield from item()
            return
        text, calls = item
        if text:
            yield {"type": "text", "text": text}
        yield {"type": "done", "usage": {}, "tool_calls": calls or [], "finish_reason": "stop"}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    monkeypatch.setattr(runner, "pause", lambda s: None)
    return seen


def _calc(n):
    return [{"id": f"c{n}", "type": "function", "function": {"name": "calculate", "arguments": json.dumps({"expression": f"{n}+1"})}}]


def _run(client, prompt="go"):
    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local", "max_steps": 8})
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    return _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": prompt}).get_data(as_text=True))


def test_runner_nudges_announced_step_without_call(client, monkeypatch):
    seen = _scripted(monkeypatch, [("Let me compute that:", None), ("", _calc(1)), ("The answer is 2.", None)])
    events = _run(client)
    assert any(n["kind"] == "announced_no_call" for e in events if e["type"] == "harness_feedback" for n in e["notes"])
    assert "makes no tool call" in seen[1][-1]["content"]
    assert events[-1]["nudges"] == 1 and [e for e in events if e["type"] == "tool_result"]


def test_runner_retries_an_empty_reply(client, monkeypatch):
    seen = _scripted(monkeypatch, [("", None), ("Done: 2.", None)])
    events = _run(client)
    assert "reply was empty" in seen[1][-1]["content"]
    assert "Done: 2." in "".join(e["text"] for e in events if e["type"] == "delta")


def test_runner_recovers_from_transient_errors(client, monkeypatch):
    busy = llm.ProviderError("The provider answered HTTP 503.", 502, "overloaded", http_status=503)
    _scripted(monkeypatch, [busy, ("", _calc(1)), ("All good.", None)])
    events = _run(client)
    assert [e for e in events if e["type"] == "retry"] and events[-1]["recoveries"] == 1
    assert events[-1]["type"] == "done" and not [e for e in events if e["type"] == "error"]


def test_runner_continues_after_a_dropped_stream(client, monkeypatch):
    def broken():
        yield {"type": "text", "text": "Part one, "}
        err = llm.ProviderError("The provider stream failed: connection reset", 502)
        err.mid_stream = True
        raise err

    seen = _scripted(monkeypatch, [broken, ("part two.", None)])
    events = _run(client)
    assert seen[1][-2] == {"role": "assistant", "content": "Part one, "}
    assert "interrupted by a connection problem" in seen[1][-1]["content"]
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Part one, part two."


def test_runner_does_not_retry_permanent_errors(client, monkeypatch):
    _scripted(monkeypatch, [llm.ProviderError("bad key", 502, "auth", http_status=401)])
    events = _run(client)
    assert events[-1]["type"] == "error" and events[-1]["code"] == "auth"


def test_runner_runs_text_calls_from_native_mode(client, monkeypatch):
    _scripted(monkeypatch, [('Computing.\n<function=calculate>{"expression": "2+2"}</function>', None), ("4.", None)])
    events = _run(client)
    results = [e for e in events if e["type"] == "tool_result"]
    assert results and results[0]["name"] == "calculate" and results[0]["ok"]
    assert "<function=" not in "".join(e["text"] for e in events if e["type"] == "delta")


def test_hindsight_reviewer_advises_the_orchestrator_once(client, monkeypatch):
    """A second model reads the final answer backwards; with "revise" its advice goes back to the orchestrator."""
    from phonos_app.agent import llm, runner

    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local"})
    seen = []

    def orchestrator(**kwargs):
        seen.append(kwargs["messages"][-1]["content"])
        if len(seen) == 1:
            yield {"type": "done", "usage": {}, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "calculate", "arguments": '{"expression": "6*7"}'}}]}
        elif len(seen) == 2:
            yield {"type": "text", "text": "The result is 43."}
            yield {"type": "done", "tool_calls": [], "usage": {}}
        else:
            yield {"type": "text", "text": "Correction: the result is 42."}
            yield {"type": "done", "tool_calls": [], "usage": {}}

    reviews = []

    def reviewer(**kwargs):
        reviews.append(kwargs["messages"][1]["content"])
        verdict = '{"verdict": "revise", "issues": ["Says 43, calculate returned 42."], "advice": "Use 42."}'
        yield {"type": "text", "text": verdict}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}}

    monkeypatch.setattr(runner, "stream_completion", orchestrator)
    monkeypatch.setattr(llm, "stream_completion", reviewer)
    chat_id = client.post("/api/agent/chats", json={"work_mode": "semi"}).get_json()["chat"]["id"]
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "6*7?"}).get_data(as_text=True))
    verdicts = [e for e in events if e["type"] == "hindsight"]
    assert [v["verdict"] for v in verdicts] == ["running", "revise"]     # one review round outside Baller mode
    assert len(reviews) == 1 and "calculate" in reviews[0] and "The result is 43." in reviews[0]
    assert "Hindsight review" in seen[2] and "Says 43" in seen[2]
    assert "Correction: the result is 42." in "".join(e["text"] for e in events if e["type"] == "delta")


def test_hindsight_reviewer_can_be_switched_off(client, monkeypatch):
    from phonos_app.agent import llm, runner

    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                            "hindsight_review": "off"})

    def orchestrator(**kwargs):
        yield {"type": "text", "text": "x" * 400}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    def reviewer(**kwargs):
        raise AssertionError("the reviewer is off")

    monkeypatch.setattr(runner, "stream_completion", orchestrator)
    monkeypatch.setattr(llm, "stream_completion", reviewer)
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "hi"}).get_data(as_text=True))
    assert not [e for e in events if e["type"] == "hindsight"] and "error" not in [e["type"] for e in events]


def test_text_call_order_batch_and_code_literals():
    code = 'print("x,]", "y, }")'
    batch = [{"name": "run_python", "arguments": {"code": code}},
             {"name": "calculate", "arguments": {"expression": "2"}}]
    text = '<function=calculate>{"expression":"1"}</function>\n<tool_call>' + json.dumps(batch) + '</tool_call> tail'
    clean, calls = toolcalls.extract_text_calls(text, {"calculate", "run_python"})
    assert clean == "tail"
    assert [json.loads(c["function"]["arguments"]) for c in calls] == [
        {"expression": "1"}, {"code": code}, {"expression": "2"}]
    assert toolcalls.parse_arguments('{"code":"print([1,])",}')["code"] == "print([1,])"
