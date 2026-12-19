"""Copilot v3: model calling, long-horizon loop, system feedback and tool packs."""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import context_budget, feedback, llm, providers  # noqa: E402
from tests.test_agent_harness import _events, _FakeResponse, _sse, client  # noqa: E402,F401


# ---------------------------------------------------------------------------
# model calling (llm.py)
# ---------------------------------------------------------------------------
def _capture(monkeypatch, lines):
    sent = {}

    def fake_post(info, payload, *, timeout):
        sent.update(json.loads(json.dumps(payload)))
        return _FakeResponse(lines)

    monkeypatch.setattr(llm, "_post", fake_post)
    return sent


def test_openai_sends_max_tokens_and_tool_choice(monkeypatch):
    sent = _capture(monkeypatch, ['data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}',
                                  "data: [DONE]"])
    info = {"base_url": "https://api.openai.com/v1", "api_key": "k"}
    tools = [{"type": "function", "function": {"name": "calculate", "parameters": {"type": "object"}}}]
    list(llm.stream_completion(db=None, model="gpt-4.1", info=info, max_tokens=1234, tools=tools,
                               tool_choice="none", messages=[{"role": "user", "content": "q"}]))
    assert sent["max_tokens"] == 1234 and sent["tool_choice"] == "none"
    list(llm.stream_completion(db=None, model="o4-mini", info=info, max_tokens=99,
                               messages=[{"role": "user", "content": "q"}]))
    assert sent["max_completion_tokens"] == 99


def test_openai_usage_keeps_cache_and_reasoning_tokens(monkeypatch):
    usage = {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 80},
             "completion_tokens_details": {"reasoning_tokens": 12}}
    _capture(monkeypatch, ['data: {"choices":[{"delta":{"content":"x"},"finish_reason":"stop"}]}',
                           "data: " + json.dumps({"choices": [], "usage": usage}), "data: [DONE]"])
    out = list(llm.stream_completion(db=None, model="m", info={"base_url": "https://x.example/v1", "api_key": "k"},
                                     messages=[{"role": "user", "content": "q"}]))
    assert out[-1]["usage"] == {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                                "cache_read_tokens": 80, "reasoning_tokens": 12}


def test_openai_flags_tool_call_cut_off_at_length(monkeypatch):
    chunk = {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {
        "name": "ws_write", "arguments": '{"path": "a.py", "content": "print('}}]}, "finish_reason": "length"}]}
    _capture(monkeypatch, ["data: " + json.dumps(chunk), "data: [DONE]"])
    out = list(llm.stream_completion(db=None, model="m", info={"base_url": "https://x.example/v1", "api_key": "k"},
                                     messages=[{"role": "user", "content": "q"}]))
    assert out[-1]["tool_calls"][0]["truncated"] is True


def test_anthropic_prompt_caching_and_tool_choice_none(monkeypatch):
    sent = _capture(monkeypatch, _sse([
        {"type": "message_start", "message": {"usage": {"input_tokens": 5, "cache_read_input_tokens": 900,
                                                        "cache_creation_input_tokens": 50}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
    ]))
    tools = [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}} for n in ("a", "b")]
    messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "function": {"name": "a", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": '{"ok": true}'},
    ]
    out = list(llm.stream_completion(db=None, model="claude-x", info={"base_url": "https://api.anthropic.com/v1",
                                                                      "api_key": "k"},
                                     messages=messages, tools=tools, tool_choice="none"))
    marks = json.dumps(sent).count('"cache_control"')
    assert 1 <= marks <= llm.MAX_CACHE_BREAKPOINTS
    assert sent["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" in sent["tools"][-1] and "cache_control" not in sent["tools"][0]
    assert sent["messages"][-1]["content"][-1]["type"] == "tool_result"
    assert "cache_control" in sent["messages"][-1]["content"][-1]
    assert sent["tool_choice"] == {"type": "none"}
    usage = out[-1]["usage"]
    assert usage["prompt_tokens"] == 955 and usage["cache_read_tokens"] == 900 and usage["cache_write_tokens"] == 50


def test_retry_after_header_is_honoured(monkeypatch):
    waits = []
    monkeypatch.setattr(llm, "pause", waits.append)
    attempts = {"n": 0}

    def fake_open(request, *, timeout, what="The provider"):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise providers.ProviderHTTPError("busy", 529, "overloaded", {"retry-after": "2"})
        return _FakeResponse(['data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}', "data: [DONE]"])

    monkeypatch.setattr(providers, "open_request", fake_open)
    out = list(llm.stream_completion(db=None, model="m", info={"base_url": "https://x.example/v1", "api_key": "k"},
                                     messages=[{"role": "user", "content": "q"}]))
    assert waits == [2.0] and out[-1]["content"] == "ok"
    assert llm.retry_delay(0, {"retry-after-ms": "1500"}) == 1.5
    assert 0 < llm.retry_delay(1) <= llm.MAX_RETRY_WAIT_S


def test_auth_and_context_errors_are_not_retried(monkeypatch):
    waits = []
    monkeypatch.setattr(llm, "pause", waits.append)

    def fake_open(request, *, timeout, what="The provider"):
        raise providers.ProviderHTTPError("too long", 500, "prompt is too long: 300000 tokens")

    monkeypatch.setattr(providers, "open_request", fake_open)
    with pytest.raises(llm.ProviderError) as info:
        list(llm.stream_completion(db=None, model="m", info={"base_url": "https://x.example/v1", "api_key": "k"},
                                   messages=[{"role": "user", "content": "q"}]))
    assert info.value.code == "context" and waits == []


def test_stream_that_breaks_before_first_token_is_retried_once(monkeypatch):
    monkeypatch.setattr(llm, "pause", lambda s: None)
    rounds = {"n": 0}

    def fake_post(info, payload, *, timeout):
        rounds["n"] += 1
        if rounds["n"] == 1:
            return _FakeResponse(_sse([{"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}]))
        return _FakeResponse(_sse([
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "fine"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
        ]))

    monkeypatch.setattr(llm, "_post", fake_post)
    out = list(llm.stream_completion(db=None, model="c", info={"base_url": "https://api.anthropic.com/v1",
                                                               "api_key": "k"},
                                     messages=[{"role": "user", "content": "q"}]))
    assert rounds["n"] == 2 and out[-1]["content"] == "fine"


# ---------------------------------------------------------------------------
# context budget and feedback (pure)
# ---------------------------------------------------------------------------
def test_compact_turn_elides_old_results_and_keeps_pairs():
    messages = [{"role": "system", "content": "s"}]
    for i in range(10):
        messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": str(i)}]})
        messages.append({"role": "tool", "tool_call_id": str(i), "_name": "read", "content": "x" * 5000})
    out, elided = context_budget.compact_turn(messages, 20000, keep_recent=2)
    assert elided > 0 and context_budget.total_size(out) <= 20000
    assert len(out) == len(messages)
    assert [m.get("tool_call_id") for m in out] == [m.get("tool_call_id") for m in messages]
    assert out[-1]["content"] == "x" * 5000  # newest results untouched
    assert json.loads(out[2]["content"])["elided"] is True


def test_turn_monitor_detects_streaks_repeats_and_budget():
    monitor = feedback.TurnMonitor(max_steps=10)
    for step, arg in enumerate(["a", "b", "c"], start=1):
        monitor.record(step, "get_job", f"get_job:{arg}", False, {"ok": False, "error": "Job not found"})
        notes = monitor.end_step(step)
    kinds = {n.kind for n in notes}
    assert {"error_streak", "tool_failing"} <= kinds
    # Throttled: the same kinds are not repeated on the next step.
    monitor.record(4, "get_job", "get_job:d", False, {"ok": False, "error": "x"})
    assert not {n.kind for n in monitor.end_step(4)} & {"error_streak", "tool_failing"}

    monitor = feedback.TurnMonitor(max_steps=7)
    monitor.record(1, "read_file_text", "r:1", True, {"ok": True, "text": "abc"})
    monitor.end_step(1)
    monitor.record(2, "read_file_text", "r:1", True, {"ok": True, "text": "abc"})
    assert "repeat" in {n.kind for n in monitor.end_step(2)}
    for step in (3, 4):
        monitor.record(step, "read_file_text", "r:1", True, {"ok": True, "text": "abc"})
        notes = monitor.end_step(step)
    assert "no_progress" in {n.kind for n in notes}  # steps 2-4 brought nothing new
    monitor.record(5, "calculate", "c:1", True, {"ok": True, "value": 4})
    assert "budget" in {n.kind for n in monitor.end_step(5)}  # 2 of 7 steps left


def test_turn_monitor_ignores_denials_and_flags_stuck_jobs():
    monitor = feedback.TurnMonitor(max_steps=10)
    for step in (1, 2, 3):
        result = feedback.annotate_error({"ok": False, "error": "no", "denied": True})
        monitor.record(step, "run_command", f"rc:{step}", False, result)
    assert result["error_kind"] == "denied" and "Do not retry" in result["hint"]
    assert "tool_failing" not in {n.kind for n in monitor.end_step(3)}
    monitor = feedback.TurnMonitor(max_steps=10)
    for step in (1, 2):
        monitor.record(step, "wait_for_job", f"w:{step}", True, {"ok": True, "job_id": "j1", "finished": False})
    assert "job_wait" in {n.kind for n in monitor.end_step(2)}


def test_turn_monitor_suggests_subagents_after_serial_research():
    def run(monitor, steps, *, delegate_at=None):
        kinds = []
        for step in range(1, steps + 1):
            if step == delegate_at:
                monitor.record(step, "delegate_parallel", f"d:{step}", True, {"ok": True}, category="Planning")
            for i in range(2):
                monitor.record(step, "paper_search", f"p:{step}:{i}", True, {"ok": True, "n": f"{step}{i}"},
                               category="Literature")
            kinds.append([n.kind for n in monitor.end_step(step)])
        return kinds

    kinds = run(feedback.TurnMonitor(max_steps=20), 6)
    assert [k.count("delegate") for k in kinds] == [0, 0, 1, 0, 0, 0]  # 6 reads over 3 steps, then once only
    assert not any("delegate" in k for k in run(feedback.TurnMonitor(max_steps=20), 6, delegate_at=1))
    # Reads of other kinds (project files, jobs) and reused results do not count.
    monitor = feedback.TurnMonitor(max_steps=20)
    for step in range(1, 6):
        monitor.record(step, "list_files", f"l:{step}", True, {"ok": True, "n": step}, category="Files")
        monitor.record(step, "paper_search", "p:same", True, {"ok": True, "reused": True}, category="Literature")
        assert "delegate" not in {n.kind for n in monitor.end_step(step)}
    # Not when the turn is about to end anyway.
    assert not any("delegate" in k for k in run(feedback.TurnMonitor(max_steps=5), 3))


def test_error_classification():
    assert feedback.classify_error("Job abc was not found.") == "not_found"
    assert feedback.classify_error("You do not have access to this project.") == "permission"
    assert feedback.classify_error("The command timed out after 120 s") == "timeout"
    assert feedback.classify_error("Terminal tools are switched off") == "unavailable"


# ---------------------------------------------------------------------------
# runner (app level, fake model)
# ---------------------------------------------------------------------------
def _setup(client, **extra):
    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local", **extra})
    return client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]


def _call(name, args, call_id):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def test_runner_sends_harness_feedback_after_an_error_streak(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(client, max_steps=8)
    seen = []
    state = {"n": 0}

    def fake_stream(**kwargs):
        state["n"] += 1
        seen.append(kwargs["messages"][-1])
        if state["n"] <= 3:
            yield {"type": "done", "usage": {}, "tool_calls": [
                _call("get_job", {"job_id": f"missing-{state['n']}"}, f"c{state['n']}")]}
            return
        yield {"type": "text", "text": "I could not find the job."}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True))
    feedback_events = [e for e in events if e["type"] == "harness_feedback"]
    assert feedback_events and any(n["kind"] == "error_streak" for n in feedback_events[0]["notes"])
    assert "[harness] System feedback" in str(seen[3].get("content"))
    tool_results = [e for e in events if e["type"] == "tool_result"]
    assert all(not e["ok"] for e in tool_results)
    assert events[-1]["feedback_notes"] >= 1


def test_runner_continues_an_answer_cut_off_at_the_limit(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(client)
    state = {"n": 0}

    def fake_stream(**kwargs):
        state["n"] += 1
        if state["n"] == 1:
            yield {"type": "text", "text": "Part one, "}
            yield {"type": "done", "tool_calls": [], "usage": {}, "finish_reason": "length"}
            return
        assert "Continue exactly where you stopped" in kwargs["messages"][-1]["content"]
        yield {"type": "text", "text": "part two."}
        yield {"type": "done", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True))
    text = "".join(e["text"] for e in events if e["type"] == "delta")
    assert text == "Part one, part two." and events[-1]["continuations"] == 1 and events[-1]["steps"] == 0


def test_runner_does_not_run_a_truncated_call(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(client)
    results = []

    def fake_stream(**kwargs):
        tool_msgs = [m for m in kwargs["messages"] if m.get("role") == "tool"]
        if tool_msgs:
            results.extend(json.loads(m["content"]) for m in tool_msgs)
            yield {"type": "done", "tool_calls": [], "usage": {}}
            return
        call = _call("calculate", {"expression": "1+1"}, "t1")
        call["truncated"] = True
        yield {"type": "done", "tool_calls": [call], "usage": {}, "finish_reason": "length"}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True))
    assert results[0]["error_kind"] == "truncated" and "cut off" in results[0]["error"]


def test_runner_reminds_once_about_an_open_plan(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(client)
    state = {"n": 0}
    plan = {"steps": [{"step": "Read data", "status": "done"}, {"step": "Plot", "status": "pending"}]}

    def fake_stream(**kwargs):
        state["n"] += 1
        if state["n"] == 1:
            yield {"type": "done", "usage": {}, "tool_calls": [_call("update_plan", plan, "p1")]}
            return
        yield {"type": "text", "text": f"answer {state['n']}"}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True))
    assert state["n"] == 3  # plan call, early answer, one reminder-driven step
    notes = [n for e in events if e["type"] == "harness_feedback" for n in e["notes"]]
    assert [n["kind"] for n in notes] == ["plan_open"]


def test_runner_switches_to_the_fallback_model_when_overloaded(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(client, fallback_model="local-small")
    models = []
    monkeypatch.setattr(runner, "pause", lambda _s: None)

    def fake_stream(**kwargs):
        models.append(kwargs["model"])
        if kwargs["model"] == "local":
            raise llm.ProviderError("Overloaded", 529, "overloaded")
        yield {"type": "text", "text": "from fallback"}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True))
    # Default: 1 initial attempt + 3 failed retries on primary, then switch to fallback
    assert models == ["local", "local", "local", "local", "local-small"]
    retries = [e for e in events if e["type"] == "retry"]
    assert len(retries) == 3 and [r["attempt"] for r in retries] == [1, 2, 3]
    assert any(e["type"] == "notice" and "3 failed retries" in e["text"] and "fallback" in e["text"] for e in events)
    assert events[-1]["fallback"] is True and events[-1]["model"] == "local-small"


def test_runner_fallback_counts_request_retries_and_supports_alias(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(
        client,
        model_aliases=[{"name": "Helios", "profile": "default", "model": "deepseek-v4.1-flash"}],
        fallback_profile="alias",
        fallback_model="alias:helios",
        fallback_after_retries=3,
    )
    seen_models = []
    seen_sys = []
    monkeypatch.setattr(runner, "pause", lambda _s: None)

    def fake_stream(**kwargs):
        seen_models.append(kwargs["model"])
        seen_sys.append(kwargs["messages"][0]["content"])
        if kwargs["model"] == "local":
            # Simulate llm._send yielding 3 request-level retries before raising
            for attempt in (1, 2, 3):
                yield {"type": "retry", "attempt": attempt, "wait_s": 1.0, "http_status": 503, "detail": "busy"}
            raise llm.ProviderError("Service unavailable", 503, "overloaded")
        yield {"type": "text", "text": "from Helios fallback"}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True))
    # 3 request-level retries already exhausted -> switches straight to Helios without double-retrying!
    assert seen_models == ["local", "deepseek-v4.1-flash"]
    assert 'alias "Helios"' in seen_sys[1] and "based on `deepseek-v4.1-flash`" in seen_sys[1]
    assert any(e["type"] == "notice" and "Helios" in e["text"] and "3 failed retries" in e["text"] for e in events)
    assert events[-1]["fallback"] is True and events[-1]["model"] == "deepseek-v4.1-flash"


def test_runner_retries_once_after_a_context_error(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(client)
    state = {"n": 0}

    def fake_stream(**kwargs):
        state["n"] += 1
        if state["n"] == 1:
            raise llm.ProviderError("prompt is too long", 400, "context")
        yield {"type": "text", "text": "short now"}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True))
    assert state["n"] == 2 and any(e["type"] == "context" for e in events) and events[-1]["type"] == "done"


def test_deferred_tools_load_by_search_or_direct_call(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(client)
    offered = []
    state = {"n": 0}

    def fake_stream(**kwargs):
        state["n"] += 1
        offered.append({t["function"]["name"] for t in kwargs.get("tools") or []})
        if state["n"] == 1:
            yield {"type": "done", "usage": {}, "tool_calls": [_call("tool_search", {"pack": "graph"}, "s1")]}
        elif state["n"] == 2:
            # A deferred tool called directly by name loads its pack and runs.
            yield {"type": "done", "usage": {}, "tool_calls": [_call("convert_units", {
                "value": 1, "from_unit": "mg", "to_unit": "g"}, "u1")]}
        else:
            yield {"type": "text", "text": "done"}
            yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "hello"}).get_data(as_text=True))
    assert "graph_query" not in offered[0] and "tool_search" in offered[0]
    assert "graph_query" in offered[1]
    loaded = [e["packs"] for e in events if e["type"] == "tools_loaded"]
    assert ["graph"] in loaded and ["bio"] in loaded
    unit = next(e for e in events if e["type"] == "tool_result" and e["name"] == "convert_units")
    assert unit["ok"]
    assert "convert_units" in offered[2]


def test_history_is_loaded_by_turns_not_rows(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(client, max_steps=20)
    state = {"n": 0}

    def long_turn(**kwargs):
        state["n"] += 1
        if state["n"] <= 14:
            yield {"type": "done", "usage": {}, "tool_calls": [
                _call("calculate", {"expression": f"{state['n']}+1"}, f"k{state['n']}")]}
            return
        yield {"type": "text", "text": "SUMMARY-OF-FIRST-TURN"}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", long_turn)
    _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "FIRST"}).get_data(as_text=True))
    seen = {}

    def second(**kwargs):
        seen["messages"] = kwargs["messages"]
        yield {"type": "text", "text": "ok"}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", second)
    _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "SECOND"}).get_data(as_text=True))
    text = json.dumps(seen["messages"])
    assert "FIRST" in text and "SUMMARY-OF-FIRST-TURN" in text


def test_new_harness_settings_round_trip(client):
    payload = {"history_turns": "12", "auto_continue": False, "fallback_profile": "", "fallback_model": "small-model",
               "exec_backend": "shell", "sandbox_network": True, "browser_enabled": True, "tool_loading": "all",
               "max_steps": "45"}
    saved = client.put("/api/agent/settings", json=payload)
    assert saved.status_code == 200, saved.get_json()
    settings = saved.get_json()["settings"]
    assert settings["history_turns"] == "12" and settings["auto_continue"] is False
    assert settings["exec_backend"] == "shell" and settings["sandbox_network"] is True
    assert settings["browser_enabled"] is True and settings["tool_loading"] == "all"
    assert settings["fallback_model"] == "small-model" and str(settings["max_steps"]) == "45"
    assert client.put("/api/agent/settings", json={"exec_backend": "host"}).status_code == 400
    assert client.put("/api/agent/settings", json={"fallback_profile": "nope"}).status_code == 400


def test_adaptive_extensions_require_substantive_progress():
    from phonos_app.agent import runner

    monitor = feedback.TurnMonitor(max_steps=1000)
    for step in range(1, 995):
        monitor.record(step, "update_plan", str(step), True, {"summary": str(step)})
    assert runner._extension_size(monitor, 20) == 0
    monitor.record(995, "calculate", "new", True, {"value": 8})
    assert runner._extension_size(monitor, 20) == 3
    for step in range(996, 1000):
        monitor.record(step, "calculate", str(step), True, {"value": step})
    assert runner._extension_size(monitor, 20) == 20
    for step in (1000, 1001):
        monitor.record(step, "calculate", str(step), True, {"reused": True})
    assert runner._extension_size(monitor, 20) == 0


def test_recovery_hints_and_fresh_success_reset():
    m = feedback.TurnMonitor(max_steps=12)
    for step in (1, 2):
        m.record(step, "run_python", str(step), False, {"error": "No module named example"})
    assert "recovery" in {n.kind for n in m.end_step(2)}
    m.record(3, "run_python", "cached", True, {"reused": True})
    assert m.streak == 2
    m.record(4, "run_python", "fixed", True, {"exit_code": 0})
    assert m.streak == 0 and not m.failures_by_tool
    assert feedback.classify_error("HTTP 429") == "rate_limit"
    assert feedback.classify_error("Out of memory") == "resource"


def test_compaction_preserves_failed_exit_and_cannot_launder_evidence():
    from phonos_app.agent import runner  # noqa: F401
    from phonos_app.agent import verifier

    result = {"output": "PMID:98765432 " + "x" * 8000, "ok": False, "exit_code": 2, "error_kind": "execution"}
    messages = [{"role": "tool", "_name": "run_command", "content": json.dumps(result)},
                {"role": "user", "content": "[harness] verify PMID:98765432"},
                {"role": "tool", "content": '{"ok":true,"text":"PMID:987654321 [P12:31]"}'}]
    compact, count = context_budget.compact_turn(messages, 1800, keep_recent=1)
    assert count == 1
    assert json.loads(compact[0]["content"])["keys"]["exit_code"] == 2
    for trace in (messages, compact):
        report = verifier.audit_turn("All tests passed. PMID:98765432 [P12:3]", messages=trace)
        assert not report.ok and not report.verified_ids
        assert any("execution" in issue for issue in report.critical_issues)
        assert "PMID:98765432" in report.ungrounded_ids and "P12:3" in report.ungrounded_ids
    compact.append({"role": "tool", "_name": "run_command", "content": '{"ok":true,"exit_code":0}'})
    assert verifier.audit_turn("All tests passed. PMID:987654321 [P12:31]", messages=compact).ok


def test_checkpoint_retains_early_artifact_without_tool_prose():
    from phonos_app.agent import harness, runner

    calls = [{"step": 1, "message_id": 25, "tool": "save", "ok": True, "summary": "untrusted",
              "refs": feedback.result_refs({"artifact_uid": "art_112233", "path": "untrusted"})}]
    calls.extend({"step": n, "message_id": n + 25, "tool": "lookup", "ok": False,
                  "error_kind": "not_found", "summary": "untrusted"} for n in range(2, 1001))
    point = runner._checkpoint(1000, [], calls, "provider_error")
    rendered = harness.checkpoint_block({"checkpoint": point})
    assert "art_112233" in rendered and "provider failure" in rendered and "not_found" in rendered
    assert "untrusted" not in json.dumps(point) and len(rendered) < 2000


def test_provider_failure_keeps_progress_for_next_turn(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(client, max_steps=8)
    seen = []

    def fake_stream(**kwargs):
        seen.append(kwargs["messages"][0]["content"])
        if len(seen) == 1:
            yield {"type": "done", "usage": {}, "tool_calls": [_call("calculate", {"expression": "2+2"}, "x")]}
        elif len(seen) == 2:
            raise llm.ProviderError("Unauthorized", 401, "auth")
        else:
            yield {"type": "text", "text": "Done."}
            yield {"type": "done", "usage": {}, "tool_calls": []}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    for message in ("calculate", "continue", "new task"):
        client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": message}).get_data()
    assert "provider failure" in seen[2] and "calculate (ok)" in seen[2]
    assert "Unfinished work from the last turn" not in seen[3]


def test_connection_recovery_keeps_output_continuation_budget(client, monkeypatch):
    from phonos_app.agent import runner

    chat_id = _setup(client, auto_continue=True)
    monkeypatch.setattr(runner.autonomy, "BALLER_CONTINUATIONS", 2)
    reasons = iter(["interrupted", "length", "length", "stop"])

    def fake_stream(**kwargs):
        yield {"type": "text", "text": "partial answer "}
        yield {"type": "done", "tool_calls": [], "usage": {}, "finish_reason": next(reasons)}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True))
    assert events[-1]["continuations"] == 3
