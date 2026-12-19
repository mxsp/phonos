"""Comprehensive unit tests for Pandora harness hardening (OpenCode Go, thinking models,
hindsight reviewer, subagents, lessons, proposer, job polling, context budget & toolcalls)."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import (  # noqa: E402
    bio_tools,
    boundary,
    chat_summary,
    context_budget,
    feedback,
    harness,
    harness_edit as he,
    hindsight,
    lessons,
    llm,
    literature_tools,
    model_runs,
    model_tools,
    providers,
    routing,
    runner,
    scholar_tools,
    settings as agent_settings,
    store,
    subagents,
    toolcalls,
    tools as tool_registry,
)
from phonos_app.helpers.database import SQLiteCompatConnection, get_db  # noqa: E402
from production.main import app  # noqa: E402
from tests.test_agent_harness import _FakeResponse, _events, _sse, client  # noqa: E402,F401


# ---------------------------------------------------------------------------
# Batch 1: reasoning_content, OpenAI 400 retry, streaming, timeouts, DSML, stats
# ---------------------------------------------------------------------------
def test_strip_private_replays_reasoning_only_in_active_turn_with_tool_calls():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "", "_reasoning": "old think",
         "tool_calls": [{"id": "c0", "type": "function", "function": {"name": "a", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c0", "_name": "a", "content": "{}"},
        {"role": "assistant", "content": "first answer", "_reasoning": "old final think"},
        {"role": "user", "content": "second question"},
        {"role": "assistant", "content": "", "_reasoning": "active think 1",
         "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "a", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "_name": "a", "content": "{}"},
        {"role": "user", "content": "[harness] System feedback: check again"},
        {"role": "assistant", "content": "", "_reasoning": "active think 2",
         "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "b", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c2", "_name": "b", "content": "{}"},
        {"role": "assistant", "content": "no tool calls", "_reasoning": "should not replay"},
    ]
    wire = llm._strip_private(messages)
    assert "reasoning_content" not in wire[2] and "_reasoning" not in wire[2]
    assert "reasoning_content" not in wire[4]
    assert wire[6]["reasoning_content"] == "active think 1" and "_reasoning" not in wire[6]
    assert wire[9]["reasoning_content"] == "active think 2" and "_reasoning" not in wire[9]
    assert "reasoning_content" not in wire[11]


def test_strip_raw_drops_both_raw_and_reasoning():
    msgs = [
        {"role": "assistant", "content": "", "_raw": [{"type": "thinking"}], "_reasoning": "secret"},
        {"role": "user", "content": "hi"},
    ]
    cleaned = runner._strip_raw(msgs)
    assert "_raw" not in cleaned[0] and "_reasoning" not in cleaned[0]
    assert cleaned[1] == {"role": "user", "content": "hi"}


def test_context_budget_size_includes_reasoning():
    plain = {"role": "assistant", "content": "hi"}
    with_r = {"role": "assistant", "content": "hi", "_reasoning": "x" * 500}
    assert context_budget._size(with_r) == context_budget._size(plain) + 500


def test_openai_400_retry_does_not_drop_reasoning_effort_on_reasoning_content_or_tool_choice_none(monkeypatch):
    seen = []

    def fake_send(info, payload, *, timeout, url=""):
        seen.append(json.loads(json.dumps(payload)))
        if len(seen) == 1:
            raise llm.ProviderError("HTTP 400. Missing reasoning_content in assistant message", 400)
        return _FakeResponse(['data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}', "data: [DONE]"])
        yield  # pragma: no cover

    monkeypatch.setattr(llm, "_send", fake_send)
    info = {"base_url": "https://x.example/v1", "api_key": "k"}
    tools = [{"type": "function", "function": {"name": "calc", "parameters": {"type": "object"}}}]
    out = list(llm.stream_completion(
        db=None, model="deepseek-v4.1-flash", info=info, tools=tools,
        tool_choice="none", reasoning_effort="high",
        messages=[{"role": "user", "content": "wrap up"}],
    ))
    assert out[-1]["content"] == "ok"
    # First retry hit bare-minimum fallback, NOT named-field pop of reasoning_effort alone,
    # and tool_choice="none" MUST survive bare-minimum retry!
    assert seen[0]["tool_choice"] == "none"
    assert seen[1]["tool_choice"] == "none"

    # Also verify that if a 400 specifically mentions reasoning_content AND stream_options is NOT present,
    # reasoning_effort is NOT matched by the named-field loop while unknown reasoning_content IS stripped cleanly.
    seen2 = []

    def fake_send2(info, payload, *, timeout, url=""):
        seen2.append(json.loads(json.dumps(payload)))
        if len(seen2) == 1:
            raise llm.ProviderError("HTTP 400. Unknown field: reasoning_content", 400)
        return _FakeResponse(['data: {"choices":[{"delta":{"content":"ok2"},"finish_reason":"stop"}]}', "data: [DONE]"])
        yield  # pragma: no cover

    monkeypatch.setattr(llm, "_send", fake_send2)
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "_reasoning": "think",
         "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "calc", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    ]
    out2 = list(llm.stream_completion(
        db=None, model="m", info=info, reasoning_effort="high", messages=msgs,
    ))
    assert out2[-1]["content"] == "ok2"
    assert seen2[1].get("reasoning_effort") == "high"
    assert "reasoning_content" not in seen2[1]["messages"][1]


def test_streamed_tool_name_concatenation_and_reused_index_zero(monkeypatch):
    # 1. Suffix fragment "s" on "python_ses" must NOT be dropped; exact repeated full name IS skipped.
    # 2. Proxy reusing index=0 for two distinct tool call ids must allocate separate slots.
    chunks = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "function": {"name": "python_ses", "arguments": '{"co'}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"name": "s", "arguments": 'de": "1+1"}'}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"name": "ion", "arguments": ""}}
        ]}}]},
        # Second parallel call reuses index: 0 with a NEW id
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_2", "function": {"name": "calculate", "arguments": '{"expr'}}
        ]}}]},
        # Repeated full name + argument tail without id (still index: 0)
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"name": "calculate", "arguments": 'ession": "2+2"}'}}
        ]}, "finish_reason": "tool_calls"}]},
    ]
    monkeypatch.setattr(llm, "_post", lambda info, payload, *, timeout: _FakeResponse(
        ["data: " + json.dumps(c) + "\n" for c in chunks] + ["data: [DONE]\n"]
    ))
    done = list(llm.stream_completion(
        db=None, model="deepseek-v4.1-flash",
        info={"base_url": "https://opencode.ai/inference/go/openai/v1", "api_key": "k"},
        messages=[{"role": "user", "content": "q"}],
    ))[-1]
    names = [c["function"]["name"] for c in done["tool_calls"]]
    args = [json.loads(c["function"]["arguments"]) for c in done["tool_calls"]]
    assert names == ["python_session", "calculate"]
    assert args == [{"code": "1+1"}, {"expression": "2+2"}]


def test_opencode_native_api_lock_and_thread_safety(monkeypatch):
    assert hasattr(providers, "_OPENCODE_APIS_LOCK")
    monkeypatch.setattr(providers, "_OPENCODE_APIS", {})
    payload = {"data": [{"id": "m-resp", "api": {"responses": {}}}, {"id": "m-chat", "api": {"chat-completions": {}}}]}
    monkeypatch.setattr(providers, "get_json", lambda url, headers, **kw: payload)
    info = {"base_url": agent_settings.OPENCODE_GO_BASE, "api_key": "k"}
    errors = []
    results = []

    def worker(model_id):
        try:
            results.append(providers.opencode_native_api(info, model_id))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=("m-resp" if i % 2 == 0 else "m-chat",)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert results.count("responses") == 6 and results.count("chat-completions") == 6


def test_timeout_classification_retry_cap_and_default_timeout(monkeypatch):
    assert agent_settings.DEFAULTS["timeout_s"] == "180"
    assert llm._code_for(0, "The provider is not reachable: timed out") == "timeout"
    assert llm._code_for(504, "Gateway timeout") == "timeout"
    assert llm._code_for(408, "Request Timeout") == "timeout"

    monkeypatch.setattr(llm, "pause", lambda s: None)
    attempts = {"n": 0}

    def always_timeout(info, payload, *, timeout):
        attempts["n"] += 1
        raise llm.ProviderError("The provider is not reachable: timed out", 502, "timeout", http_status=0)

    monkeypatch.setattr(llm, "_post", always_timeout)
    with pytest.raises(llm.ProviderError) as exc:
        list(llm.stream_completion(
            db=None, model="m", info={"base_url": "https://x.example/v1", "api_key": "k"},
            messages=[{"role": "user", "content": "q"}],
        ))
    assert exc.value.code == "timeout"
    # 1 initial attempt + MAX_TIMEOUT_RETRIES (1) = 2 total, NOT 4!
    assert attempts["n"] == 1 + llm.MAX_TIMEOUT_RETRIES == 2


def test_mid_stream_timeout_error_classified_as_timeout(monkeypatch):
    class _TimeoutStream:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(llm, "pause", lambda s: None)
    monkeypatch.setattr(llm, "_post", lambda info, payload, *, timeout: _TimeoutStream())
    with pytest.raises(llm.ProviderError) as exc:
        list(llm.stream_completion(
            db=None, model="m", info={"base_url": "https://x.example/v1", "api_key": "k"},
            messages=[{"role": "user", "content": "q"}],
        ))
    assert exc.value.code == "timeout" and exc.value.mid_stream is True


def test_runner_caps_timeout_recoveries_and_replays_reasoning(client, monkeypatch):
    monkeypatch.setattr(runner, "pause", lambda s: None)
    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local", "hindsight_review": "off"})
    calls = {"n": 0}

    def timeout_stream(**kwargs):
        calls["n"] += 1
        raise llm.ProviderError("timed out", 504, "timeout", http_status=0)
        yield  # pragma: no cover

    monkeypatch.setattr(runner, "stream_completion", timeout_stream)
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "hi"}).get_data(as_text=True))
    assert events[-1]["type"] == "error" and events[-1]["code"] == "timeout"
    assert calls["n"] == 1 + runner.MAX_TIMEOUT_RECOVERIES == 2

    # Verify _reasoning captured on done event is stored on assistant tool_calls entry
    seen_msgs = []

    def reasoning_stream(**kwargs):
        seen_msgs.append([dict(m) for m in kwargs["messages"]])
        if len(seen_msgs) == 1:
            yield {"type": "reasoning", "text": "step 1 thought"}
            yield {"type": "done", "content": "", "reasoning": "step 1 thought", "usage": {},
                   "tool_calls": [{"id": "c1", "type": "function",
                                   "function": {"name": "calculate", "arguments": '{"expression": "2+2"}'}}]}
        else:
            yield {"type": "text", "text": "4"}
            yield {"type": "done", "content": "4", "reasoning": "", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", reasoning_stream)
    chat_id2 = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    _events(client.post(f"/api/agent/chats/{chat_id2}/messages", json={"message": "2+2?"}).get_data(as_text=True))
    assistant_msg = next(m for m in seen_msgs[1] if m.get("role") == "assistant")
    assert assistant_msg.get("_reasoning") == "step 1 thought"
    wire = llm._strip_private(seen_msgs[1])
    wire_asst = next(m for m in wire if m.get("role") == "assistant")
    assert wire_asst.get("reasoning_content") == "step 1 thought"


def test_runner_handles_reasoning_only_length_cutoff_without_consecutive_users(client, monkeypatch):
    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local", "hindsight_review": "off"})
    seen = []

    def fake_stream(**kwargs):
        seen.append([dict(m) for m in kwargs["messages"]])
        if len(seen) == 1:
            yield {"type": "reasoning", "text": "long chain of thought..."}
            yield {"type": "done", "content": "", "reasoning": "long chain of thought...",
                   "tool_calls": [], "usage": {}, "finish_reason": "length"}
        else:
            yield {"type": "text", "text": "Concise final answer."}
            yield {"type": "done", "content": "Concise final answer.", "reasoning": "",
                   "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "hard question"}).get_data(as_text=True))
    assert len(seen) == 2
    roles = [m["role"] for m in seen[1]]
    # Must NOT have consecutive user messages!
    for a, b in zip(roles, roles[1:]):
        assert not (a == "user" and b == "user"), roles
    assert "thinking reached the output token limit" in seen[1][-1]["content"].lower()
    assert "Concise final answer." in "".join(e["text"] for e in events if e["type"] == "delta")


def test_deepseek_dsml_leaked_tool_call_parsing_and_stream_filter():
    known = {"calculate", "paper_search"}
    dsml = (
        "Let me check.\n"
        "<｜DSML｜function_calls>\n"
        '<｜DSML｜invoke name="paper_search">\n'
        '<｜DSML｜parameter name="query" string="true">CRISPR 12345</｜DSML｜parameter>\n'
        '<｜DSML｜parameter name="limit" string="false">5</｜DSML｜parameter>\n'
        "</｜DSML｜invoke>\n"
        "</｜DSML｜function_calls>"
    )
    assert toolcalls.has_text_call(dsml)
    cleaned, calls = toolcalls.extract_text_calls(dsml, known)
    assert cleaned == "Let me check."
    assert len(calls) == 1 and calls[0]["function"]["name"] == "paper_search"
    assert json.loads(calls[0]["function"]["arguments"]) == {"query": "CRISPR 12345", "limit": 5}

    # ASCII pipe variant also works and StreamFilter suppresses markup mid-stream
    ascii_dsml = '<|DSML|invoke name="calculate"><|DSML|parameter name="expression" string="true">6*7</|DSML|parameter></|DSML|invoke>'
    assert toolcalls.has_text_call(ascii_dsml)
    _, calls2 = toolcalls.extract_text_calls(ascii_dsml, known)
    assert json.loads(calls2[0]["function"]["arguments"]) == {"expression": "6*7"}

    sf = toolcalls.StreamFilter()
    shown = sf.feed("Checking <｜DS") + sf.feed('ML｜function_calls><｜DSML｜invoke name="calculate"></｜DSML｜invoke>')
    assert shown == "Checking " and sf.flush() == ""


def test_store_stats_reads_normalized_and_nested_usage_and_rewind_clears_summary(client):
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM users WHERE username = 'hadmin'").fetchone()["id"]
        chat = store.create_chat(db, uid, title="Stats test")
        m1 = store.add_message(db, chat["id"], "user", "q1")
        store.add_message(db, chat["id"], "assistant", "a1", model="deepseek-v4.1-flash", usage={
            "prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150,
            "cache_read_tokens": 80, "reasoning_tokens": 30,
        })
        store.add_message(db, chat["id"], "assistant", "a2", model="gpt-5", usage={
            "prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50,
            "prompt_tokens_details": {"cached_tokens": 20},
            "completion_tokens_details": {"reasoning_tokens": 5},
        })
        st = store.stats(db, uid, days=30)
        assert st["totals"]["cache_read"] == 100
        assert st["totals"]["reasoning_tokens"] == 35

        chat_summary.save(db, chat["id"], uid, "Summary of earlier turns", m1["id"], how="model")
        assert chat_summary.load(db, chat["id"]).get("text") == "Summary of earlier turns"
        res = store.rewind(db, uid, chat["id"], m1["id"])
        assert res["ok"] is True
        assert chat_summary.load(db, chat["id"]) == {}


# ---------------------------------------------------------------------------
# Batch 1 Part 2: Hindsight & Chat Summarizer
# ---------------------------------------------------------------------------
def test_hindsight_trace_names_tools_and_notes_truncation_and_subagents():
    assert hindsight.MAX_TOKENS >= 3200
    long_content = '{"ok": true, "data": "' + ("a" * (hindsight.RESULT_CHARS + 500)) + '"}'
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "function": {"name": "uniprot_entry", "arguments": '{"accession": "P00533"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "_name": "uniprot_entry", "content": long_content},
    ]
    trace = hindsight.build_trace(msgs, 1)
    assert "[step 1] result (uniprot_entry):" in trace
    assert "NOT automatically fabrications" in trace

    seen = {}

    def fake_complete(system, user):
        seen["system"], seen["user"] = system, user
        return '{"verdict": "ok", "confirmed": ["checked"], "advice": ""}'

    hindsight.review(
        None, routing.Route("default", "judge"), request="q", trace=trace, answer="ans",
        complete=fake_complete, tools=["delegate_parallel", "calculate"],
    )
    assert "subagents" in seen["system"].lower() and "subagents" in seen["user"].lower()


def test_hindsight_and_summary_writer_interruptible_and_pass_effort_and_session(monkeypatch):
    seen_kw = {}
    stop_flag = threading.Event()

    def slow_stream(**kwargs):
        seen_kw.update(kwargs)
        time.sleep(5.0)
        yield {"type": "text", "text": '{"verdict": "ok"}'}

    monkeypatch.setattr(llm, "stream_completion", slow_stream)
    monkeypatch.setattr(agent_settings, "provider", lambda db, p: {"base_url": "https://x.example/v1", "api_key": "k"})

    threading.Timer(0.15, stop_flag.set).start()
    t0 = time.monotonic()
    rev = hindsight.review(
        None, routing.Route("default", "deepseek-v4.1-flash"),
        request="q", trace="t", answer="a" * 400,
        should_stop=stop_flag.is_set, reasoning_effort="low", session_id="phonos-hindsight-9",
    )
    elapsed = time.monotonic() - t0
    assert rev.verdict == "skipped" and rev.detail == "stopped"
    assert elapsed < 2.0
    assert seen_kw["max_tokens"] == hindsight.MAX_TOKENS
    assert seen_kw["reasoning_effort"] == "low"
    assert seen_kw["session_id"] == "phonos-hindsight-9"

    # _summary_writer also interrupts promptly and uses max_tokens=2048, reasoning_effort, session_id
    stop2 = threading.Event()
    seen_sum = {}

    def slow_sum(**kwargs):
        seen_sum.update(kwargs)
        time.sleep(5.0)
        yield {"type": "text", "text": "summary"}

    monkeypatch.setattr(llm, "stream_completion", slow_sum)
    threading.Timer(0.15, stop2.set).start()
    t1 = time.monotonic()
    writer = runner._summary_writer(
        None, model="deepseek-v4.1-flash", info={"base_url": "https://x.example/v1", "api_key": "k"},
        profile_arg=None, should_stop=stop2.is_set, session_id="phonos-summary-9", reasoning_effort="low",
    )
    assert writer("sys", "text") is None
    assert (time.monotonic() - t1) < 2.0
    assert seen_sum["max_tokens"] == 2048
    assert seen_sum["reasoning_effort"] == "low"
    assert seen_sum["session_id"] == "phonos-summary-9"


def test_hindsight_route_not_hijacked_by_composer_subagent_and_reviews_current_answer_only(client, monkeypatch):
    # Add two profiles: "judge" assigned to reviewer role, "fast" chosen in composer as sub_profile
    client.post("/api/agent/profiles", json={
        "id": "judge", "label": "Judge", "base_url": "http://127.0.0.1:11434/v1", "model": "judge-m"})
    client.post("/api/agent/profiles", json={
        "id": "fast", "label": "Fast", "base_url": "http://127.0.0.1:11434/v1", "model": "fast-m"})
    client.put("/api/agent/settings", json={
        "base_url": "http://127.0.0.1:11434/v1", "model": "main-m",
        "subagent_roles": {"reviewer": {"profile": "judge", "model": "judge-m"}},
    })
    chat_id = client.post("/api/agent/chats", json={"work_mode": "baller"}).get_json()["chat"]["id"]
    client.put(f"/api/agent/chats/{chat_id}/prefs", json={"sub_profile": "fast", "sub_model": "fast-m"})

    step_n = {"n": 0}

    def orch(**kwargs):
        step_n["n"] += 1
        if step_n["n"] == 1:
            yield {"type": "text", "text": "INTERMEDIATE_NARRATION "}
            yield {"type": "done", "usage": {}, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "calculate", "arguments": '{"expression": "6*7"}'}}]}
        elif step_n["n"] == 2:
            yield {"type": "text", "text": "WRONG_DRAFT_43"}
            yield {"type": "done", "tool_calls": [], "usage": {}}
        else:
            yield {"type": "text", "text": "CLEAN_FINAL_42"}
            yield {"type": "done", "tool_calls": [], "usage": {}}

    rev_calls = []

    def fake_rev(db, chosen, *, request, trace, answer, **kwargs):
        rev_calls.append({"model": chosen.model, "answer": answer})
        if len(rev_calls) == 1:
            return hindsight.Review("revise", ["wrong 43"], "fix to 42", model=chosen.model, audited=True)
        return hindsight.Review("ok", [], "", model=chosen.model, confirmed=["42 matches"], audited=True)

    monkeypatch.setattr(runner, "stream_completion", orch)
    monkeypatch.setattr(hindsight, "review", fake_rev)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "6*7?"}).get_data(as_text=True))
    assert len(rev_calls) == 2
    assert rev_calls[0]["model"] == "judge-m"  # NOT hijacked to fast-m!
    assert rev_calls[0]["answer"] == "WRONG_DRAFT_43" and "INTERMEDIATE_NARRATION" not in rev_calls[0]["answer"]
    assert rev_calls[1]["answer"] == "CLEAN_FINAL_42" and "WRONG_DRAFT_43" not in rev_calls[1]["answer"]
    assert events[-1]["type"] == "done"


def test_wrap_up_hindsight_revise_actually_runs_followup(client, monkeypatch):
    monkeypatch.setattr(runner, "EXTRA_MODEL_CALLS", 0)
    client.put("/api/agent/settings", json={
        "base_url": "http://127.0.0.1:11434/v1", "model": "local", "max_steps": 1, "auto_continue": False,
    })
    chat_id = client.post("/api/agent/chats", json={"work_mode": "semi"}).get_json()["chat"]["id"]
    calls = {"n": 0}

    def orch(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            yield {"type": "done", "usage": {}, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "calculate", "arguments": '{"expression": "2+2"}'}}]}
        elif calls["n"] == 2:
            # Wrap-up call (model_calls == 2 == max_steps + EXTRA_MODEL_CALLS + 1)
            assert kwargs.get("tool_choice") == "none"
            yield {"type": "text", "text": "Fabricated wrap-up: I ran docking."}
            yield {"type": "done", "tool_calls": [], "usage": {}}
        else:
            # Follow-up revise call must actually run!
            assert "Hindsight review" in kwargs["messages"][-1]["content"]
            yield {"type": "text", "text": "Corrected wrap-up: only calculate ran (4)."}
            yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", orch)
    monkeypatch.setattr(
        hindsight, "review",
        lambda *a, **kw: hindsight.Review("revise", ["Claimed docking"], "Remove docking", model="j", audited=True),
    )
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "go"}).get_data(as_text=True))
    assert calls["n"] == 3
    assert "Corrected wrap-up" in "".join(e["text"] for e in events if e["type"] == "delta")


def test_delete_profile_clears_hindsight_settings(client):
    client.post("/api/agent/profiles", json={
        "id": "revp", "label": "Rev", "base_url": "http://127.0.0.1:11434/v1", "model": "rev-m"})
    client.put("/api/agent/settings", json={"hindsight_profile": "revp", "hindsight_model": "rev-m"})
    assert client.delete("/api/agent/profiles/revp").status_code == 200
    st = client.get("/api/agent/settings").get_json()["settings"]
    assert st["hindsight_profile"] == "" and st["hindsight_model"] == ""


# ---------------------------------------------------------------------------
# Batch 2: Subagent hardening & store.trim_result
# ---------------------------------------------------------------------------
def test_subagent_tool_filtering_and_role_schema_scoping():
    user_proj = set(subagents.sub_tool_names(is_admin=False, project_scoped=True))
    admin_pers = set(subagents.sub_tool_names(is_admin=True, project_scoped=False))
    # Never available to subagents
    for forbidden in ("ui_inspect", "ui_highlight", "superadmin_system_overview", "wait_for_job", "browser_open"):
        assert forbidden not in user_proj and forbidden not in admin_pers
    # Admin-only excluded for non-admin
    assert "list_containers" not in user_proj and "list_containers" in admin_pers
    # CLOSED_IN_PROJECT excluded when project_scoped
    for closed in ("get_activity", "list_teams", "get_usage"):
        assert closed not in user_proj and closed in admin_pers

    full_schemas = subagents._schemas(True, is_admin=False, project_scoped=True, packs=None)
    coder_packs = subagents.packs_for_subagent("coder", "write a python script")
    coder_schemas = subagents._schemas(True, is_admin=False, project_scoped=True, packs=coder_packs)
    assert len(json.dumps(coder_schemas)) < len(json.dumps(full_schemas)) * 0.65


def test_subagent_validates_filters_stream_handles_truncated_and_context_recovery(client, monkeypatch):
    with app.app_context():
        uid = get_db().execute("SELECT id FROM users WHERE username = 'hadmin'").fetchone()["id"]

    seen_calls = []
    step_n = {"n": 0}

    def fake_sub_stream(**kwargs):
        step_n["n"] += 1
        seen_calls.append(kwargs)
        if step_n["n"] == 1:
            # First attempt triggers context recovery
            raise llm.ProviderError("prompt is too long", 400, "context")
        if step_n["n"] == 2:
            # Emit leaked DSML tool call + reasoning + truncated native call test next
            yield {"type": "text", "text": 'Working. <｜DSML｜invoke name="calculate"><｜DSML｜parameter name="expression" string="true">3*4</｜DSML｜parameter></｜DSML｜invoke>'}
            yield {"type": "done", "content": "", "reasoning": "sub think", "tool_calls": [], "usage": {}}
            return
        if step_n["n"] == 3:
            # Send a truncated call AND an invalid_args call (missing required parameter)
            yield {"type": "done", "content": "", "reasoning": "", "usage": {}, "tool_calls": [
                {"id": "tr1", "type": "function", "truncated": True,
                 "function": {"name": "calculate", "arguments": '{"expression": "1+'}},
                {"id": "inv1", "type": "function",
                 "function": {"name": "calculate", "arguments": "{}"}},
            ]}
            return
        yield {"type": "text", "text": "Final subagent result: 12."}
        yield {"type": "done", "content": "Final subagent result: 12.", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "stream_completion", fake_sub_stream)
    events: list[dict] = []
    res = subagents.run_one(
        app=app, user={"id": uid, "username": "hadmin", "is_admin": False},
        task="Compute 3*4", role="coder", context_text="",
        profile_id=None, model="local", web_enabled=False, reasoning_effort=None,
        emit=events.append, should_stop=lambda: False, sub_id="sub-hard-1",
    )
    assert res["ok"] is True and "12" in res["answer"]
    # StreamFilter must NOT leak DSML tags into subagent_delta!
    deltas = "".join(e.get("text", "") for e in events if e.get("type") == "subagent_delta")
    assert "DSML" not in deltas
    # Step 3 saw assistant message with _reasoning from step 2
    asst_with_r = [m for m in seen_calls[2]["messages"] if m.get("role") == "assistant" and m.get("_reasoning")]
    assert asst_with_r and asst_with_r[0]["_reasoning"] == "sub think"
    # Step 4 saw annotated truncated + invalid_args tool results
    tool_msgs = [json.loads(m["content"]) for m in seen_calls[3]["messages"] if m.get("role") == "tool"]
    kinds = [m.get("error_kind") for m in tool_msgs[-2:]]
    assert kinds == ["truncated", "invalid_args"]
    assert all(m.get("hint") for m in tool_msgs[-2:])


def test_store_trim_result_preserves_subagent_metadata():
    big = {
        "ok": True,
        "summary": "2/2 subagent(s) finished.",
        "verification": {"helpers": [{"codename": "Classic", "tools": 2}], "flags": ["Classic switched endpoint"]},
        "hint": "These are helper findings, not verified facts.",
        "results": [
            {"sub_id": "s-1", "codename": "Classic", "role": "researcher", "task": "t1", "ok": True,
             "answer": "A" * 20000, "tools_used": ["pdb_search"], "steps": 2,
             "fallback": {"from": "A", "to": "B", "reason": "503"}, "artifact_uid": "art_123"},
            {"sub_id": "s-2", "codename": "Zero", "role": "analyst", "task": "t2", "ok": True,
             "answer": "B" * 20000, "tools_used": ["calculate"], "steps": 1, "artifact_uid": "art_456"},
        ],
    }
    trimmed = json.loads(store.trim_result(big))
    assert trimmed["verification"] == big["verification"]
    assert trimmed["hint"] == big["hint"]
    assert trimmed["results"][0]["fallback"] == {"from": "A", "to": "B", "reason": "503"}
    assert trimmed["results"][0]["artifact_uid"] == "art_123"
    assert trimmed["results"][1]["artifact_uid"] == "art_456"


# ---------------------------------------------------------------------------
# Batch 3: settings cap, tools_block, lessons, harness_edit, propose_harness,
#          model_runs, bio_tools, feedback, context_budget, parallel tools, toolcalls
# ---------------------------------------------------------------------------
def test_harness_prompt_cap_32k_and_tools_block_covers_subtrees(client):
    big_prompt = "X" * 24000
    resp = client.put("/api/agent/settings", json={"harness_prompt": big_prompt})
    assert resp.status_code == 200
    assert len(resp.get_json()["settings"]["harness_prompt"]) == 24000

    # tools_block: loading "chem" covers "chem.rdkit.sar" so child nodes are NOT listed as deferred
    blk = harness.tools_block({"chem", "chem.rdkit.sar"})
    assert "Loaded packs: chem." in blk
    assert "- chem.rdkit.sar:" not in blk and "- chem.rdkit:" not in blk


def test_lessons_commits_and_mark_shown_flag():
    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    raw.execute("""
        CREATE TABLE phonos_agent_lessons (
            id INTEGER PRIMARY KEY AUTOINCREMENT, scope_key TEXT NOT NULL, cue_key TEXT NOT NULL,
            cue TEXT NOT NULL, lesson TEXT NOT NULL, evidence TEXT, confidence TEXT NOT NULL DEFAULT 'low',
            hits INTEGER NOT NULL DEFAULT 1, shown INTEGER NOT NULL DEFAULT 0, source TEXT, model TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(scope_key, cue_key)
        )
    """)
    commits = {"n": 0}

    class _TrackConn(SQLiteCompatConnection):
        def commit(self):
            commits["n"] += 1
            return super().commit()

    conn = _TrackConn(raw)
    orig_ensure = lessons.ensure_schema
    lessons.ensure_schema = lambda *a, **k: None
    try:
        lessons.record(conn, cue="a confidence score is quoted without units",
                       lesson="Always include exact units and tool source when reporting scores.", confidence="high")
        assert commits["n"] >= 1
        # Default mark_shown=False does NOT increment shown!
        assert lessons.prompt_block(conn) != ""
        assert lessons.all_rows(conn)[0]["shown"] == 0
        # mark_shown=True increments shown and commits!
        before_c = commits["n"]
        assert lessons.prompt_block(conn, mark_shown=True) != ""
        assert lessons.all_rows(conn)[0]["shown"] == 1
        assert commits["n"] > before_c
        before_clear = commits["n"]
        assert lessons.clear(conn) == 1
        assert commits["n"] > before_clear
    finally:
        lessons.ensure_schema = orig_ensure
        raw.close()


def test_harness_edit_recomputes_range_catches_wrapped_dupes_and_rejects_unsafe():
    sample = [
        'DEFAULT_HARNESS = """Intro.',
        '',
        '## Rules',
        '- Always verify every sequence coordinate against the structure \\',
        '  returned by the tool before calling RFdiffusion.',
        '"""',
    ]
    # 1. Near-duplicate of a wrapped multi-line bullet is caught!
    cand, decs, notes = he.apply_additions(sample, [{
        "section": "Rules",
        "text": "Always verify every sequence coordinate against the structure returned by the tool before calling RFdiffusion.",
        "cues": ["c1"],
    }])
    assert not decs[0].kept and "already in the prompt" in decs[0].reason

    # 2. Triple quotes and backslashes are rejected so harness.py never gets a SyntaxError!
    _, decs2, _ = he.apply_additions(sample, [
        {"section": "Rules", "text": 'Never emit """ inside a harness instruction line.', "cues": ["c"]},
        {"section": "Rules", "text": r"Never leave a trailing backslash \ in rule text.", "cues": ["c"]},
    ])
    assert not decs2[0].kept and "triple quotes" in decs2[0].reason
    assert not decs2[1].kept and "backslash" in decs2[1].reason

    # 3. Candidate length cap recomputes _literal_range(candidate) AFTER insertion!
    orig_cap = he.MAX_PROMPT_CHARS
    he.MAX_PROMPT_CHARS = len("\n".join(sample[:5])) + 10
    try:
        cand3, decs3, notes3 = he.apply_additions(sample, [{
            "section": "Rules",
            "text": "Check the job status explicitly before declaring any computation complete.",
            "cues": ["c"],
        }])
        assert not decs3[0].kept and "length cap" in decs3[0].reason
        assert cand3 == sample and notes3.startswith("KEEP_BASE")
    finally:
        he.MAX_PROMPT_CHARS = orig_cap


def test_propose_harness_script_compat_json_and_probe_without_apply(tmp_path, monkeypatch):
    scripts_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import propose_harness as ph

    # Create a small SQLite DB with settings + lessons
    db_file = str(tmp_path / "prop.db")
    raw = sqlite3.connect(db_file)
    raw.execute("CREATE TABLE phonos_agent_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT, updated_by INTEGER, updated_at TIMESTAMP)")
    raw.execute("INSERT INTO phonos_agent_settings (setting_key, setting_value) VALUES ('base_url', 'http://127.0.0.1:11434/v1')")
    raw.execute("INSERT INTO phonos_agent_settings (setting_key, setting_value) VALUES ('model', 'local')")
    raw.execute("""CREATE TABLE phonos_agent_lessons (
        id INTEGER PRIMARY KEY AUTOINCREMENT, scope_key TEXT, cue_key TEXT, cue TEXT, lesson TEXT,
        evidence TEXT, confidence TEXT, hits INTEGER, shown INTEGER, source TEXT, model TEXT,
        created_at TIMESTAMP, updated_at TIMESTAMP)""")
    raw.execute(
        "INSERT INTO phonos_agent_lessons (scope_key, cue_key, cue, lesson, evidence, confidence, hits, shown) "
        "VALUES ('harness', 'c1', 'a job was claimed done early', 'Always poll wait_for_job until terminal status.', 'ev', 'high', 3, 1)"
    )
    raw.commit()
    raw.close()

    seen = {}

    def fake_stream(**kwargs):
        seen.update(kwargs)
        yield {"type": "text", "text": 'Thinking done. {"note": 1}\n{"additions": [{"section": "Verify before you claim", "text": "Wait until wait_for_job reports finished before stating a run succeeded.", "cues": ["a job was claimed done early"]}]}'}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "stream_completion", fake_stream)
    rows = ph.load_lessons(db_file, 1)
    adds = ph.ask_model(db_file, ["Verify before you claim"], rows, "")
    assert len(adds) == 1 and adds[0]["section"] == "Verify before you claim"
    assert seen["max_tokens"] == 2400 and seen["reasoning_effort"] == "low"

    # Test --propose --probe without --apply restores target harness file unchanged
    fake_harness = tmp_path / "fake_harness.py"
    original = 'DEFAULT_HARNESS = """Intro.\n\n## Verify before you claim\n- Existing rule.\n"""\n'
    fake_harness.write_text(original, encoding="utf-8")
    probed_text = {}

    def fake_probe(candidate):
        assert fake_harness.read_text(encoding="utf-8") == original
        probed_text["seen"] = candidate
        return 0

    monkeypatch.setattr(ph, "HARNESS_PATH", str(fake_harness))
    monkeypatch.setattr(ph, "run_probe", fake_probe)
    rc = ph.main(["--db", db_file, "--propose", "--probe"])
    assert rc == 0
    assert "Wait until wait_for_job" in probed_text["seen"]
    assert fake_harness.read_text(encoding="utf-8") == original  # restored!


def test_model_runs_fleet_block_and_model_guide_custom_models(monkeypatch):
    custom = {
        "id": 7, "model_id": "abc123", "agent_model_id": "user-model-7",
        "model_name": "MyDockNet", "is_active": True,
    }
    monkeypatch.setattr(model_runs, "fleet_rows", lambda ctx: [
        {"model": {"id": "type-9", "short_name": "Boltz-2", "task": "fold"},
         "exec": {"ready": True, "mode": "nim", "endpoint": "cloud", "note": ""}}
    ])
    monkeypatch.setattr(model_tools, "accessible_custom_models", lambda ctx, include_inactive=False: [custom])
    monkeypatch.setattr(model_tools, "resolve_custom_model", lambda ctx, q, include_inactive=True: custom if q == "MyDockNet" else None)

    ctx = SimpleNamespace(db=None, user_id=1, is_admin=True, extras={})
    block = model_runs.fleet_block(ctx)
    assert "user-model-7 (MyDockNet)" in block and "None" not in block

    guide = model_runs.model_guide(ctx, {"model_id": "MyDockNet"})
    assert guide["ok"] and "MyDockNet (user-model-7)" in guide["summary"]


def test_bio_tools_poll_job_progress_and_context_job_ref(monkeypatch):
    class _FakeDB:
        def commit(self):
            pass

        def rollback(self):
            pass

        def execute(self, sql, params=()):
            return SimpleNamespace(fetchall=lambda: [])

    seen_refs = []
    prog = json.dumps({"pct": 42, "label": "Starting the FyreFly Cloud GPU", "eta_s": 180, "kind": "gpu"})

    def fake_req_job(ctx, ref):
        seen_refs.append(ref)
        return {"job_id": ref, "status": "processing", "project_id": 1, "model": "type-9",
                "progress": prog, "message": "FyreFly Cloud GPU: Starting · 42%"}

    monkeypatch.setattr(bio_tools, "_require_job", fake_req_job)
    monkeypatch.setattr(bio_tools, "_require_project", lambda ctx, pid: {"id": pid})
    monkeypatch.setattr(bio_tools, "WAIT_INTERVAL_S", 0)
    ctx = SimpleNamespace(
        db=_FakeDB(), extras={"should_stop": lambda: True},
        context={"entity": {"type": "job", "id": "job-from-page"}},
    )
    items = list(bio_tools.poll_job(ctx, {}))  # omitted job_id -> resolved via _job_ref!
    res = items[-1]
    assert seen_refs == ["job-from-page"]
    assert res["progress"]["pct"] == 42 and res["progress"]["kind"] == "gpu"
    assert "FyreFly Cloud GPU" in res["message"]

    # _poll_many also surfaces progress on running jobs
    items_many = list(bio_tools._poll_many(ctx, {}, ["j1", "j2"]))
    many_res = items_many[-1]
    assert many_res["jobs"][0]["progress"]["pct"] == 42


def test_turn_monitor_gpu_boot_baller_mode_and_waited_s_stagnation():
    # Active GPU boot progressing should NOT tell agent to abort after 2 waits and SHOULD count as progress
    mon = feedback.TurnMonitor(max_steps=20, baller=True)
    for step, pct in enumerate((10, 30, 55, 80), start=1):
        mon.record(step, "wait_for_job", "wait_for_job:j1", True, {
            "ok": True, "job_id": "j1", "status": "processing", "finished": False,
            "waited_s": step * 240.0,
            "progress": {"pct": pct, "label": "Starting the FyreFly Cloud GPU", "eta_s": 240 - pct, "kind": "gpu"},
        })
        notes = mon.end_step(step)
        assert not any(n.kind == "job_wait" for n in notes)
        assert not any(n.kind == "no_progress" for n in notes)

    # Stagnant waits where ONLY waited_s changes MUST eventually trigger no_progress
    mon_stuck = feedback.TurnMonitor(max_steps=20, baller=False)
    for step in (1, 2, 3, 4):
        mon_stuck.record(step, "wait_for_job", "wait_for_job:j2", True, {
            "ok": True, "job_id": "j2", "status": "processing", "finished": False,
            "waited_s": 240.0 + step, "summary": f"still processing after {240 + step}s",
        })
        notes = mon_stuck.end_step(step)
    assert any(n.kind == "no_progress" for n in notes)


def test_compact_history_never_drops_real_user_prompt_for_harness_note():
    messages = [
        {"role": "user", "content": "REAL_USER_PROMPT"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "a", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "x" * 5000},
        {"role": "user", "content": "[harness] System feedback: be careful"},
        {"role": "assistant", "content": "working on it"},
    ]
    out, dropped = context_budget.compact_history(messages, 2500)
    assert dropped == 0
    assert out[0]["content"] == "REAL_USER_PROMPT"


def test_parallel_research_tools_and_guarded_db_compatibility(monkeypatch):
    for name in ("paper_search", "paper_details", "citation_graph", "scholar_search", "deep_research"):
        assert tool_registry.TOOLS[name].parallel is True
    assert tool_registry.parallel_safe(tool_registry.TOOLS["scholar_search"], {"query": "crispr"}) is True
    assert tool_registry.parallel_safe(tool_registry.TOOLS["scholar_search"], {"query": "crispr", "review": "r1"}) is False
    assert tool_registry.parallel_safe(tool_registry.TOOLS["citation_graph"], {"id": "doi:10.1/x"}) is True
    assert tool_registry.parallel_safe(tool_registry.TOOLS["citation_graph"], {"id": "doi:10.1/x", "add_to_graph": True}) is False

    # Running paper_search with _GuardedDB must NOT trip guard.touched!
    monkeypatch.setattr(literature_tools.literature, "search", lambda *a, **kw: {
        "results": [{"title": "T", "ids": {"doi": "10.1/a"}, "authors": [], "year": 2025}],
        "sources": ["openalex"], "errors": {},
    })
    guard = runner._GuardedDB()
    ctx = tool_registry.ToolContext(db=guard, user_id=1, is_admin=True, extras={"web_enabled": True})
    res = literature_tools.paper_search(ctx, {"query": "egfr"})
    assert res["ok"] is True and guard.touched is False


def test_toolcalls_validate_hardening_and_malformed_text_args():
    schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer"},
            "score": {"type": "number"},
            "label": {"type": "string"},
            "items": {"type": "array"},
            "level": {"type": "integer", "enum": [1, 2, 3]},
            "params": {"type": "object"},
        },
    }
    # Grouped float, non-string enum coercion, JSON-string object with trailing comma
    fixed, probs = toolcalls.validate(
        {"score": "1,000.5", "level": "2", "params": '{"seed": 1,}'}, schema
    )
    assert probs == [] and fixed == {"score": 1000.5, "level": 2, "params": {"seed": 1}}

    # NaN / Inf rejected without crashing; bool NOT coerced to string or array
    _, probs2 = toolcalls.validate({"count": float("inf"), "score": "nan", "label": True, "items": False}, schema)
    assert len(probs2) == 4

    # extract_text_calls preserves malformed raw args so runner reports invalid_args instead of {}
    _, calls = toolcalls.extract_text_calls('<function=calculate>{not valid json</function>', {"calculate"})
    assert len(calls) == 1
    with pytest.raises(toolcalls.ArgumentError):
        toolcalls.parse_arguments(calls[0]["function"]["arguments"])


def test_runner_parallel_future_wait_honors_cancel_promptly(client, monkeypatch):
    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local", "hindsight_review": "off"})
    slow_done = threading.Event()

    def fake_start_parallel(chosen, tool_ctx, *, web_enabled, app=None):
        futs = {}
        for cid in chosen:
            fut: Future = Future()
            futs[cid] = fut
        return futs

    monkeypatch.setattr(runner, "start_parallel", fake_start_parallel)
    monkeypatch.setattr(runner, "plan_parallel", lambda calls, **kw: {c["id"]: ("web_search", {"query": "x"}) for c in calls})

    cancel = threading.Event()
    threading.Timer(0.25, cancel.set).start()

    def fake_stream(**kwargs):
        yield {"type": "done", "usage": {}, "tool_calls": [
            {"id": "p1", "type": "function", "function": {"name": "web_search", "arguments": '{"query": "a"}'}},
            {"id": "p2", "type": "function", "function": {"name": "web_search", "arguments": '{"query": "b"}'}},
        ]}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    with app.app_context():
        db = get_db()
        user = dict(db.execute("SELECT * FROM users WHERE username = 'hadmin'").fetchone())
        chat = store.create_chat(db, user["id"], title="Cancel test")
        t0 = time.monotonic()
        events = list(runner.run_stream(db=db, user=user, chat=chat, prompt="search web", context=None, cancel_event=cancel))
        elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert events[-1]["type"] == "done" and events[-1]["stopped"] is True
    assert not slow_done.is_set()


# ---------------------------------------------------------------------------
# Batch 4: Live-discovered hardening (Hindsight truncated-JSON salvage & smart retry,
#          Europe PMC unquoted PMID + OpenAlex fallback, ChEMBL compact potency summary,
#          context_budget.compact_turn summary preservation, subagent context budget)
# ---------------------------------------------------------------------------
def test_hindsight_salvages_truncated_json_and_smart_retries_on_length_or_empty(client, monkeypatch):
    # 1) Truncated JSON with verdict=revise must NEVER silently collapse into ok!
    truncated = (
        '{"verdict": "revise", "issues": ["The answer quotes pLDDT 94.2, but step 1 returned 71.3.", '
        '"The answer claims DiffDock ran, which is absent from the trace."], "confirmed": ["Job J-42 matches"], '
        '"advice": "Fix the pLDDT and remove DiffDock'
    )
    verdict, problems, confirmed, advice, _ = hindsight.parse_full(truncated)
    assert verdict == "revise"
    assert len(problems) == 2
    assert "71.3" in problems[0]
    assert confirmed == ["Job J-42 matches"]

    # 2) Truncated JSON with verdict=ok still salvages confirmed checks so audited=True
    truncated_ok = '{"verdict": "ok", "issues": [], "confirmed": ["UniProt P00533 verified in step 1", "PDB 6JX0'
    v2, p2, c2, _, _ = hindsight.parse_full(truncated_ok)
    assert v2 == "ok" and p2 == [] and c2 == ["UniProt P00533 verified in step 1"]

    # 3) Empty / finish_reason=length retry drops reasoning_effort to 'off', uses FORMAT_RETRY,
    #    and never appends an empty assistant turn!
    seen_calls = []

    def fake_stream(**kwargs):
        seen_calls.append({"messages": list(kwargs["messages"]), "effort": kwargs.get("reasoning_effort"),
                           "max_tokens": kwargs.get("max_tokens")})
        if len(seen_calls) == 1:
            yield {"type": "done", "finish_reason": "length", "usage": {"completion_tokens": 6400}}
            return
        reply = json.dumps({"verdict": "ok", "issues": [], "confirmed": ["Step 1 confirmed"], "advice": "", "lesson": None})
        yield {"type": "text", "text": reply}
        yield {"type": "done", "finish_reason": "stop", "usage": {"completion_tokens": 60}}

    monkeypatch.setattr(llm, "stream_completion", fake_stream)
    with app.app_context():
        db = get_db()
        client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "deepseek-v4.1-flash"})
        chosen = routing.route_for(db, agent_settings.read_settings(db), routing.DEFAULT, "deepseek-v4.1-flash", "reviewer")
        res = hindsight.review(db, chosen, request="check egfr", trace="[step 1] call uniprot", answer="EGFR is P00533.",
                               reasoning_effort="low")
    assert res.verdict == "ok" and res.audited is True and res.confirmed == ["Step 1 confirmed"]
    assert len(seen_calls) == 2
    assert seen_calls[0]["max_tokens"] >= 6400 and seen_calls[0]["effort"] == "low"
    assert seen_calls[1]["effort"] == "off"
    assert not any(m.get("role") == "assistant" and not str(m.get("content") or "").strip() for m in seen_calls[1]["messages"])


def test_literature_pmid_unquoted_epmc_and_openalex_fallback(monkeypatch):
    from phonos_app.agent import literature

    queries_seen = []

    def fake_epmc_search(q, limit=10, **kw):
        queries_seen.append(q)
        if q == "EXT_ID:18227510 AND SRC:MED":
            return [{"id": "pmid:18227510", "title": "EGFR T790M ATP affinity", "ids": {"pmid": "18227510"}}]
        return []

    monkeypatch.setattr(literature, "europepmc_search", fake_epmc_search)
    rec = literature.get("pmid:18227510")
    assert rec["title"] == "EGFR T790M ATP affinity"
    assert queries_seen[0] == "EXT_ID:18227510 AND SRC:MED"

    # When Europe PMC has no hit at all, pmid: falls back to OpenAlex instead of failing library_add!
    monkeypatch.setattr(literature, "europepmc_search", lambda q, limit=10, **kw: [])
    oa_calls = []
    monkeypatch.setattr(
        literature, "openalex_get",
        lambda kind, val: oa_calls.append((kind, val)) or {"id": f"{kind}:{val}", "title": "OpenAlex Fallback", "ids": {kind: val}},
    )
    rec2 = literature.get("pmid:99999999")
    assert rec2["title"] == "OpenAlex Fallback"
    assert oa_calls == [("pmid", "99999999")]


def test_chembl_activities_compact_summary_and_compact_turn_preserves_values(monkeypatch):
    from phonos_app.agent import db_tools

    fake_api = {
        "activities": [
            {
                "activity_id": 13297481, "molecule_chembl_id": "CHEMBL939", "molecule_pref_name": "GEFITINIB",
                "target_chembl_id": "CHEMBL203", "target_pref_name": "Epidermal growth factor receptor",
                "target_organism": "Homo sapiens", "standard_type": "IC50", "standard_relation": "=",
                "standard_value": "2.1", "standard_units": "nM", "pchembl_value": "8.68",
                "assay_description": "Inhibition of human EGFR kinase domain" * 4, "assay_type": "B",
                "document_chembl_id": "CHEMBL1234", "document_year": 2008, "canonical_smiles": "COc1ccc(F)cc1" * 4,
            }
            for _ in range(12)
        ]
    }
    monkeypatch.setattr(db_tools, "_get_json", lambda url: fake_api)
    ctx = tool_registry.ToolContext(db=None, user_id=1, is_admin=True, extras={})
    out = db_tools.chembl_activities(ctx, {"molecule": "CHEMBL939", "limit": 12})
    assert out["ok"] is True
    assert "IC50 =2.1 nM (pChEMBL 8.68)" in out["summary"]
    # Potency fields appear first in row and duplicate smiles omitted on rows > 0 for single-molecule queries
    assert list(out["activities"][0].keys())[:5] == ["type", "relation", "value", "units", "pchembl"]
    assert "smiles" not in out["activities"][1] and out["smiles"] == "COc1ccc(F)cc1" * 4

    # Even when compact_turn elides this tool result, both summary and head preserve numeric potency values!
    msgs = [
        {"role": "user", "content": "compare gefitinib"},
        {"role": "tool", "tool_call_id": "c1", "_name": "chembl_activities", "content": json.dumps(out)},
        {"role": "tool", "tool_call_id": "c2", "_name": "other", "content": "x" * 2000},
    ]
    compacted, elided = context_budget.compact_turn(msgs, budget_chars=1500, keep_recent=1)
    assert elided == 1
    stub = json.loads(compacted[1]["content"])
    assert stub["elided"] is True
    assert "2.1 nM" in stub["summary"] and "8.68" in stub["head"]
    assert subagents.SUB_CONTEXT_CHARS >= 200_000


def test_helper_checks_citations_and_blocks_repeated_failure(client, monkeypatch):
    with app.app_context():
        uid = get_db().execute("SELECT id FROM users WHERE username = 'hadmin'").fetchone()["id"]
    calls = []
    attempts = []

    def execute(ctx, name, args, **kwargs):
        attempts.append(args)
        if args["expression"] == "1":
            return {"ok": False, "error": "PMID:11122233 not found"}
        return {"ok": True, "pmid": "45678901"}

    def stream(**kwargs):
        calls.append(kwargs["messages"][-1])
        n = len(calls)
        if n <= 4:
            yield {"type": "done", "tool_calls": [{"id": str(n), "type": "function", "function": {
                "name": "calculate", "arguments": json.dumps({"expression": "1" if n < 4 else "2"})}}]}
            return
        yield {"type": "text", "text": "PMID:11122233" if n == 5 else "PMID:45678901"}
        yield {"type": "done", "tool_calls": []}

    monkeypatch.setattr(llm, "stream_completion", stream)
    monkeypatch.setattr(tool_registry, "execute_tool", execute)
    events = []
    result = subagents.run_one(
        app=app, user={"id": uid, "username": "hadmin"}, task="Check PMID:11122233", role="analyst",
        context_text="", profile_id=None, model="local", web_enabled=False, reasoning_effort=None,
        emit=events.append, should_stop=lambda: False, sub_id="check", max_steps=7)
    assert len(attempts) == 3 and result["tool_traces"][2]["error_kind"] == "blocked_repeat"
    assert result["ok"] and result["corrected"] and len(calls) == 6
    assert "absent from successful" in calls[-1]["content"]
    assert result["verification_report"]["sources"] == {"PMID:45678901": [4]}
    assert events[-1]["verification_report"] == result["verification_report"]


def test_helper_last_step_incomplete_text_is_partial(client, monkeypatch):
    def stream(**kwargs):
        yield {"type": "text", "text": "Unfinished analysis"}
        yield {"type": "done", "finish_reason": "length", "tool_calls": []}

    monkeypatch.setattr(llm, "stream_completion", stream)
    result = subagents.run_one(
        app=app, user={"id": 1, "username": "hadmin"}, task="Review", role="reviewer",
        context_text="", profile_id=None, model="local", web_enabled=False, reasoning_effort=None,
        emit=lambda event: None, should_stop=lambda: False, sub_id="short", max_steps=1)
    assert not result["ok"] and result["partial"] and "Unfinished analysis" in result["answer"]
