"""Tests for Helios parallel Session Visualizer, artifact diffing, tool-calling upgrades, and health redaction."""

from __future__ import annotations

import json
import pytest

from phonos_app.agent import helios, routing, toolcalls


def test_helios_should_run_and_orchestrator_yield():
    # Off mode never runs
    assert helios.should_run(mode="off", answer_text="x" * 600, tool_steps=2, route_source="helios alias") == (False, "disabled")
    # Orchestrator suppressed this turn
    assert helios.should_run(mode="auto", suppressed=True, answer_text="x" * 600, tool_steps=2, route_source="helios alias") == (False, "suppressed_by_orchestrator")
    # Orchestrator already produced a visual artifact -> Helios yields in auto mode
    assert helios.should_run(
        mode="auto", orchestrator_visual_artifacts=1, answer_text="x" * 600, tool_steps=2, route_source="helios alias"
    ) == (False, "orchestrator_handled_visuals")
    # Always mode still runs even if orchestrator made an artifact
    assert helios.should_run(
        mode="always", orchestrator_visual_artifacts=1, answer_text="x" * 600, tool_steps=2, route_source="follows the chat"
    ) == (True, "ready")
    # Dedicated Helios alias route runs in auto mode on substantive turns
    assert helios.should_run(
        mode="auto", orchestrator_visual_artifacts=0, answer_text="x" * 600, tool_steps=2, route_source="helios alias"
    ) == (True, "ready")
    # Trivial small-talk turn with 0 tools is skipped
    assert helios.should_run(
        mode="auto", orchestrator_visual_artifacts=0, answer_text="Hello!", tool_steps=0, tool_calls=0, route_source="helios alias"
    ) == (False, "trivial_turn")
    # Auto mode without a dedicated Helios route yields quietly (no surprise calls)
    assert helios.should_run(
        mode="auto", orchestrator_visual_artifacts=0, answer_text="x" * 600, tool_steps=2, route_source="follows the chat"
    ) == (False, "no_dedicated_route")


def test_helios_sanitize_html_and_fallback():
    dirty = (
        "Here is your canvas:\n```html\n"
        "<!DOCTYPE html><html><head><title>EGFR Docking Brief</title></head>"
        "<body onclick=\"alert(1)\"><script>evil()</script>"
        "<a href=\"javascript:void(0)\">bad</a><img src=\"file:///etc/passwd\">"
        "<div class='ok'>pLDDT 91.4</div></body></html>\n```"
    )
    clean = helios.sanitize_html(dirty)
    assert clean.startswith("<!DOCTYPE html>")
    assert "<script" not in clean.lower()
    assert "onclick" not in clean.lower()
    assert "javascript:" not in clean.lower()
    assert "file:///" not in clean.lower()
    assert "pLDDT 91.4" in clean
    assert helios.extract_title(clean) == "Helios · EGFR Docking Brief"

    digest = helios.build_session_digest(
        chat_title="TP53 Stability Scan",
        request="Run ThermoMPNN on PDB 1TUP",
        answer="- Found stabilizing mutation R175A (PDB 1TUP, UniProt P04637)\n- Job job_abc123 completed cleanly.",
        tool_calls=[
            {"tool": "uniprot_entry", "ok": True, "summary": "Fetched UniProt P04637"},
            {"tool": "run_model", "ok": True, "summary": "Submitted job_abc123"},
        ],
        plan=[{"step": "Fetch structure", "status": "done"}, {"step": "Score mutations", "status": "in_progress"}],
    )
    title, doc = helios.render_fallback_html(digest)
    assert title.startswith("Helios · TP53")
    assert "<svg" in doc and "P04637" in doc and "1TUP" in doc and "<script" not in doc.lower()


def test_toolcalls_multiline_json_and_coercion():
    # Unescaped newlines inside JSON string values (common in HTML/Markdown artifact creation)
    raw = '{"kind": "html", "title": "Brief", "content": "<div>\n  <h1>Hello</h1>\n</div>"}'
    parsed = toolcalls.parse_arguments(raw)
    assert parsed["kind"] == "html"
    assert "<h1>Hello</h1>" in parsed["content"]

    assert toolcalls.normalize_name("call:pdb_search()", {"pdb_search"}) == "pdb_search"
    assert toolcalls.normalize_name("pandora.create-artifact", {"create_artifact"}) == "create_artifact"

    schema = {
        "type": "object",
        "properties": {
            "flag": {"type": "boolean"},
            "items": {"type": "array"},
            "q": {"type": "string"},
        },
        "required": ["q"],
    }
    fixed, problems = toolcalls.validate({"flag": "yes", "items": '["a", "b",]', "q": "TP53"}, schema)
    assert problems == []
    assert fixed["flag"] is True
    assert fixed["items"] == ["a", "b"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    import os
    import tempfile
    from production.database import init_db
    from production.main import app
    from phonos_app.helpers.database import get_db
    from phonos_app.agent import db as agent_db
    from phonos_app.agent import runner

    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    agent_db._READY.clear()
    runner._TEXT_MODE.clear()
    with app.app_context():
        init_db()
        db = get_db()
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("admin_h", "admin_h", "free", 100, 1, 10_000_000, 0),
        )
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("user_h", "user_h", "free", 100, 0, 10_000_000, 0),
        )
        db.commit()
        admin_id = db.execute("SELECT id FROM users WHERE username = 'admin_h'").fetchone()["id"]
        user_id = db.execute("SELECT id FROM users WHERE username = 'user_h'").fetchone()["id"]
    client = app.test_client()

    def login(uid, uname, is_admin):
        with client.session_transaction() as sess:
            sess["user_id"] = uid
            sess["username"] = uname
            sess["is_admin"] = bool(is_admin)

    login(admin_id, "admin_h", True)
    yield client, admin_id, user_id, login
    try:
        os.unlink(path)
    except OSError:
        pass


def _parse_sse(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        if line.startswith("data: "):
            try:
                events.append(json.loads(line[6:]))
            except ValueError:
                pass
    return events


def test_helios_route_auto_alias_and_health_redaction(env):
    client, admin_id, user_id, login = env
    res = client.put("/api/agent/settings", json={
        "provider_label": "SecretVendor",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "kimi-k3.1-pro",
        "show_provider": False,
        "hindsight_review": "off",
        "model_aliases": [
            {"id": "helios", "name": "Helios", "profile": "default", "model": "deepseek-v4.1-flash", "enabled": True},
        ],
    })
    assert res.status_code == 200
    data = res.get_json()
    assert data["routes"]["helios"]["alias_name"] == "Helios"
    assert data["routes"]["helios"]["model"] == "deepseek-v4.1-flash"
    assert data["routes"]["helios"]["source"] == "helios alias"

    # Admin sees raw provider on /api/agent/health
    h_admin = client.get("/api/agent/health").get_json()
    assert h_admin["provider"] == "SecretVendor"

    # Non-admin must NOT see provider_label when show_provider is off
    login(user_id, "user_h", False)
    h_user = client.get("/api/agent/health").get_json()
    assert not h_user.get("provider")


def test_helios_parallel_run_and_orchestrator_yield(env, monkeypatch):
    from phonos_app.agent import llm, runner

    client, admin_id, user_id, login = env
    client.put("/api/agent/settings", json={
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "main-orch",
        "hindsight_review": "off",
        "helios_visualizer": "auto",
        "model_aliases": [
            {"id": "helios", "name": "Helios", "profile": "default", "model": "helios-fast", "enabled": True},
        ],
    })

    helios_calls = []

    def fake_helios_stream(**kwargs):
        helios_calls.append(kwargs["model"])
        html_doc = "<!DOCTYPE html><html><head><title>Kinase Analysis</title></head><body><h1>Kinase Summary</h1></body></html>"
        yield {"type": "text", "text": html_doc}
        yield {"type": "done", "content": html_doc, "tool_calls": [], "usage": {"prompt_tokens": 20, "completion_tokens": 30}}

    def fake_orch_plain(**kwargs):
        yield {"type": "text", "text": "Detailed analysis of EGFR kinase inhibition. " * 20}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 10, "completion_tokens": 40}}

    monkeypatch.setattr(runner, "stream_completion", fake_orch_plain)
    monkeypatch.setattr(llm, "stream_completion", fake_helios_stream)

    chat_id = client.post("/api/agent/chats", json={"work_mode": "semi"}).get_json()["chat"]["id"]
    events = _parse_sse(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "Summarize EGFR"}).get_data(as_text=True))
    h_events = [e for e in events if e.get("type") == "helios"]
    art_events = [e for e in events if e.get("type") == "artifact" and e.get("source") == "helios"]
    assert helios_calls == ["helios-fast"]
    assert [e["status"] for e in h_events] == ["running", "done"]
    assert len(art_events) == 1
    assert art_events[0]["title"] == "Helios · Kinase Analysis"
    uid = art_events[0]["uid"]

    # Manual refresh via POST /api/agent/chats/<id>/helios creates v2 and supports /diff
    r2 = client.post(f"/api/agent/chats/{chat_id}/helios", json={"focus": "Highlight IC50"})
    assert r2.status_code == 200
    j2 = r2.get_json()
    assert j2["artifact"]["uid"] == uid
    assert j2["artifact"]["version"] == 2
    diff_res = client.get(f"/api/agent/artifacts/{uid}/diff?from=1&to=2")
    assert diff_res.status_code == 200
    assert diff_res.get_json()["status"] == "success"

    # Now test Orchestrator Yield: when orchestrator creates its own SVG artifact, Helios defers!
    helios_calls.clear()
    step_n = {"i": 0}

    def fake_orch_with_svg(**kwargs):
        step_n["i"] += 1
        if step_n["i"] == 1:
            yield {"type": "done", "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "create_artifact", "arguments": json.dumps({
                    "kind": "svg", "title": "Custom Plot", "content": "<svg><rect width='10' height='10'/></svg>"
                })}
            }], "usage": {"prompt_tokens": 10, "completion_tokens": 10}}
        else:
            yield {"type": "text", "text": "I created the custom SVG figure directly for you. " * 15}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 10, "completion_tokens": 15}}

    monkeypatch.setattr(runner, "stream_completion", fake_orch_with_svg)
    events2 = _parse_sse(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "Draw a box"}).get_data(as_text=True))
    h_events2 = [e for e in events2 if e.get("type") == "helios"]
    assert helios_calls == []
    assert any(e.get("status") == "deferred" and e.get("reason") == "orchestrator_handled_visuals" for e in h_events2)
