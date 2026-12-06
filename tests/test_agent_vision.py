"""Copilot vision and live view: images in tool results, the vision fallback, see_page and captures."""
from __future__ import annotations

import json
import os

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import live_view, llm  # noqa: E402
from phonos_app.agent.tools import ToolContext  # noqa: E402
from tests.test_agent_harness import _events, client  # noqa: E402,F401
from tests.test_agent_longhorizon import _call, _setup  # noqa: E402

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
IMG = {"media_type": "image/png", "data": PNG}


def _conversation(images_per_tool=1, tools=1):
    calls = [{"id": f"t{i}", "type": "function", "function": {"name": "notebook_run", "arguments": "{}"}}
             for i in range(tools)]
    msgs = [{"role": "user", "content": "plot it"}, {"role": "assistant", "content": "", "tool_calls": calls}]
    for i in range(tools):
        msgs.append({"role": "tool", "tool_call_id": f"t{i}", "content": json.dumps({"ok": True}),
                     "_images": [IMG] * images_per_tool})
    return msgs


def test_anthropic_tool_results_carry_image_blocks():
    _, out = llm.to_anthropic(_conversation())
    block = out[-1]["content"][0]
    assert block["type"] == "tool_result" and block["content"][1]["type"] == "image"
    assert block["content"][1]["source"] == {"type": "base64", "media_type": "image/png", "data": PNG}


def test_openai_gets_images_in_a_user_message_after_the_tool_batch():
    out = llm._strip_private(_conversation(tools=2))
    assert [m["role"] for m in out] == ["user", "assistant", "tool", "tool", "user"]
    parts = out[-1]["content"]
    assert parts[0]["type"] == "text" and "[harness]" in parts[0]["text"]
    assert [p["image_url"]["url"][:22] for p in parts[1:]] == ["data:image/png;base64,"] * 2
    assert not any("_images" in m for m in out)


def test_only_the_newest_images_are_sent():
    chosen = llm.select_images(_conversation(images_per_tool=3, tools=3))
    assert sum(len(v) for v in chosen.values()) == llm.MAX_IMAGES_PER_REQUEST
    assert max(chosen) == 4  # the last tool message keeps all of its images


def test_runner_attaches_tool_images_without_storing_them(client, monkeypatch):
    from phonos_app.agent import runner, store

    chat_id = _setup(client)
    seen = []

    def fake_tool(ctx, name, args, **kwargs):
        return {"ok": True, "summary": "plotted", "_images": [IMG]}

    def fake_stream(**kwargs):
        tool_msgs = [m for m in kwargs["messages"] if m.get("role") == "tool"]
        if tool_msgs:
            seen.append(tool_msgs[-1])
            yield {"type": "text", "text": "I see a plot."}
            yield {"type": "done", "tool_calls": [], "usage": {}}
            return
        yield {"type": "done", "usage": {}, "tool_calls": [_call("calculate", {"expression": "1"}, "c1")]}

    monkeypatch.setattr(runner, "execute_tool", fake_tool)
    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True))
    assert seen[0]["_images"] == [IMG] and "1 image(s) attached" in seen[0]["content"]
    from phonos_app.helpers.database import get_db

    with client.application.app_context():
        rows = [m for m in store.history(get_db(), chat_id, 50) if m.get("role") == "tool"]
    assert rows and PNG not in json.dumps(rows)


def test_runner_drops_images_when_the_model_refuses_them(client, monkeypatch):
    from phonos_app.agent import runner

    runner._NO_VISION.clear()
    chat_id = _setup(client)
    calls = []

    def fake_tool(ctx, name, args, **kwargs):
        return {"ok": True, "summary": "plotted", "_images": [IMG]}

    def fake_stream(**kwargs):
        has = llm.has_images(kwargs["messages"])
        calls.append(has)
        if any(m.get("role") == "tool" for m in kwargs["messages"]):
            if has:
                raise llm.ProviderError("This model does not support image input", 400, "")
            yield {"type": "text", "text": "text only"}
            yield {"type": "done", "tool_calls": [], "usage": {}}
            return
        yield {"type": "done", "usage": {}, "tool_calls": [_call("calculate", {"expression": "1"}, "c1")]}

    monkeypatch.setattr(runner, "execute_tool", fake_tool)
    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).get_data(as_text=True))
    assert calls == [False, True, False]
    assert any(e["type"] == "notice" and "does not accept images" in e["text"] for e in events)
    assert events[-1]["type"] == "done" and runner._NO_VISION
    runner._NO_VISION.clear()


def test_vision_off_is_a_setting(client):
    saved = client.put("/api/agent/settings", json={"vision": "off"}).get_json()["settings"]
    assert saved["vision"] == "off"
    assert client.put("/api/agent/settings", json={"vision": "always"}).status_code == 400


def test_see_page_reads_the_live_context_and_waits_for_a_capture():
    live_view._LOCAL.clear()
    live_view.put_page(41, {"route": "notebook", "title": "QC notebook", "notebook": {"id": 3, "kernel": "busy"}})
    ctx = ToolContext(db=None, user_id=41)
    result = live_view.see_page(ctx, {})
    assert "Notebook: #3" in result["view"] and result["fresh"] and "_images" not in result
    live_view.put_capture(41, {"image": "data:image/png;base64," + PNG, "kind": "plot", "label": "cell c2"})
    shot = live_view.see_page(ctx, {"capture": True, "what": "plot"})
    assert shot["capture"]["kind"] == "plot" and shot["_images"][0]["data"] == PNG
    live_view._LOCAL.clear()


def test_captures_must_be_real_images():
    import pytest

    with pytest.raises(ValueError):
        live_view.put_capture(1, {"image": "data:image/png;base64,PHN2ZyBvbmxvYWQ9YWxlcnQoMSk+"})
    with pytest.raises(ValueError):
        live_view.put_capture(1, {"image": "javascript:alert(1)"})


def test_page_routes(client):
    _setup(client)
    assert client.put("/api/agent/page-context", json={"route": "jobs", "title": "Jobs"}).get_json()["stored"]
    ok = client.post("/api/agent/page-capture", json={"image": "data:image/png;base64," + PNG, "kind": "viewer"})
    assert ok.status_code == 200 and ok.get_json()["capture"]["kind"] == "viewer"
    assert client.post("/api/agent/page-capture", json={"image": "nope"}).status_code == 400
